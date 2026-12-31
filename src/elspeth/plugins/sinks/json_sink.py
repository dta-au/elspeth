"""JSON sink plugin for ELSPETH.

Writes rows to JSON files. Supports JSON array and JSONL formats.

Sinks use allow_coercion=False: a row with a wrong type is refused, never
converted, and goes the output's on_write_failure way.
"""

import codecs
import json
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field, model_validator

from elspeth.contracts import CallType, Determinism, PluginSchema
from elspeth.contracts.diversion import OutputRefusalKind, SinkWriteResult
from elspeth.contracts.errors import FrameworkBugError, SinkEffectCapabilityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.header_modes import HeaderMode
from elspeth.contracts.plugin_assistance import ComposerHint, PluginAssistance
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.sink import SinkWriteTarget
from elspeth.contracts.sink_effects import (
    FALLBACK_ROW_FIELDS,
    SINK_EFFECT_PROTOCOL_VERSION,
    AuditExportFormat,
    ReplanningSinkEffectCapability,
    ResolvedSinkEffectMode,
    RestrictedSinkEffectContext,
    SinkEffectAuditExportSnapshotInput,
    SinkEffectCommitResult,
    SinkEffectExecutionPurpose,
    SinkEffectInputKind,
    SinkEffectInspection,
    SinkEffectInspectionRequest,
    SinkEffectPipelineMembersInput,
    SinkEffectPlan,
    SinkEffectPrepareRequest,
    SinkEffectReconcileResult,
)

if TYPE_CHECKING:
    from elspeth.contracts.sink import OutputValidationResult
from elspeth.contracts.contexts import SinkContext
from elspeth.core.file_queries import stat_if_present
from elspeth.plugins.infrastructure.base import BaseSink
from elspeth.plugins.infrastructure.config_base import OutputCollisionPolicy, SinkPathConfig, TextEncoding
from elspeth.plugins.infrastructure.display_headers import (
    HeaderCollision,
    display_name_for,
    fallback_headers,
    get_effective_display_headers,
    init_display_headers,
    map_display_row,
    missing_header_reason,
    set_resume_field_resolution,
)
from elspeth.plugins.infrastructure.output_paths import (
    local_write_target,
    resolve_output_collision_path,
    validate_output_collision_policy_mode,
)
from elspeth.plugins.infrastructure.preflight import plugin_preflight_mode_enabled
from elspeth.plugins.infrastructure.schema_factory import create_schema_from_config
from elspeth.plugins.infrastructure.text_decoding import checked_append_text, copy_for_append, line_byte_codec
from elspeth.plugins.sinks._diversion_attribution import DiversionAttribution, build_diversion_attribution
from elspeth.plugins.sinks._local_file_effects import (
    commit_local_effect,
    continuation_emission,
    inspect_local_effect,
    iter_path_chunks,
    local_effect_needs_new_plan,
    predecessor_local_path,
    prepare_local_effect,
    reconcile_local_effect,
    target_was_present,
)


def _indent_json_value(serialized: str, indent: int) -> str:
    prefix = " " * indent
    return "\n".join(prefix + line for line in serialized.splitlines())


class JSONSinkConfig(SinkPathConfig):
    """Configuration for JSON sink plugin.

    Inherits from SinkPathConfig, which provides:
    - Path handling (from PathConfig)
    - Schema configuration (from DataPluginConfig)
    - Header output mode (headers: normalized | original | {mapping})
    """

    format: Literal["json", "jsonl"] | None = Field(
        default=None,
        description="Output JSON format. When omitted, the sink auto-detects JSONL from a .jsonl filename and JSON otherwise.",
    )
    indent: int | None = Field(default=None, description="Indentation level for JSON array output; null writes compact JSON.")
    encoding: TextEncoding = Field(
        default="utf-8",
        strict=True,
        description="Text encoding used when writing JSON output.",
    )
    mode: Literal["write", "append"] = Field(
        default="write",
        description="Whether to create/replace the JSON output file or append JSONL rows.",
    )

    @model_validator(mode="after")
    def _validate_mode_format_compatibility(self) -> "JSONSinkConfig":
        """Reject append mode for JSON array format."""
        fmt = self.format
        if fmt is None:
            fmt = "jsonl" if Path(self.path).suffix == ".jsonl" else "json"

        if fmt == "json" and self.mode == "append":
            raise ValueError("JSONSink format='json' does not support mode='append'. Use format='jsonl' for append/resume output.")

        validate_output_collision_policy_mode(
            plugin_name="JSONSink",
            mode=self.mode,
            collision_policy=self.collision_policy,
        )
        return self


class JSONSink(BaseSink, ReplanningSinkEffectCapability):
    """Write rows to a JSON file.

    Returns ArtifactDescriptor with SHA-256 content hash for audit integrity.

    Config options:
        path: Path to output JSON file (required)
        schema: Schema configuration (required, via PathConfig)
        format: "json" (array) or "jsonl" (lines). Auto-detected from extension.
        indent: Indentation for pretty-printing (default: None for compact)
        encoding: File encoding (default: "utf-8")

    The schema can be:
        - Observed: {"mode": "observed"} - accept any fields
        - Fixed: {"mode": "fixed", "fields": ["id: int", "name: str"]}
        - Flexible: {"mode": "flexible", "fields": ["id: int"]} - at least these fields
    """

    name = "json"
    determinism = Determinism.IO_WRITE
    plugin_version = "1.0.0"
    source_file_hash: str | None = "sha256:fcb8317695897607"
    config_model = JSONSinkConfig
    effect_protocol_version = SINK_EFFECT_PROTOCOL_VERSION
    effect_call_type = CallType.FILESYSTEM
    supported_effect_modes = frozenset({"append", "write"})
    supported_effect_input_kinds = frozenset({SinkEffectInputKind.PIPELINE_MEMBERS, SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT})
    supported_audit_export_formats = frozenset({AuditExportFormat.JSON})

    usage_when_to_use: str = (
        "Use for structured JSON output: choose JSONL for resumable append, or a JSON array when each run should publish "
        "one complete artifact."
    )
    usage_when_not_to_use: str = (
        "Do not use JSON arrays for resume or long append workloads, do not publish non-finite values, and prefer CSV or "
        "text for consumers that require a flat table or line."
    )
    example_use: str = """sinks:
  results:
    plugin: json
    options:
      path: outputs/results.jsonl
      format: jsonl
      mode: write
      collision_policy: auto_increment
      schema:
        mode: observed
"""
    capability_tags: tuple[str, ...] = ("json", "jsonl", "file", "structured")

    @classmethod
    def _resolve_sink_effect_mode(
        cls,
        config: Mapping[str, object],
        *,
        purpose: SinkEffectExecutionPurpose,
    ) -> ResolvedSinkEffectMode | None:
        cfg = JSONSinkConfig.from_dict(dict(config), plugin_name=cls.name)
        if purpose is SinkEffectExecutionPurpose.AUDIT_EXPORT:
            cls._validate_audit_export_config(cfg)
        # Every purpose but the audit export runs the configured mode. A
        # resumed run does too: the effect chain in the Landscape carries the
        # rows this run already delivered, so resume never needs "append".
        return ResolvedSinkEffectMode(cfg.mode)

    @classmethod
    def _validate_audit_export_config(cls, cfg: JSONSinkConfig) -> None:
        if cfg.mode != "write" or cfg.collision_policy not in {None, "fail_if_exists"}:
            raise SinkEffectCapabilityError("JSON audit export requires mode='write' and collision policy 'fail_if_exists' or null")

    def _validate_sink_effect_capability_configuration(
        self,
        *,
        mode: str,
        required_input_kind: SinkEffectInputKind,
    ) -> None:
        if mode != self._mode:
            raise SinkEffectCapabilityError("JSON sink effect mode does not match configured mode")
        if required_input_kind is SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT:
            self._validate_audit_export_config(JSONSinkConfig.from_dict(dict(self.config), plugin_name=self.name))

    # determinism inherited from BaseSink (IO_WRITE)

    # Note: supports_resume is set per-instance in __init__ based on format.
    # The command line resumes a JSONL output and refuses a JSON array output.
    _format: Literal["json", "jsonl"]
    _schema_config: SchemaConfig
    _collision_policy: OutputCollisionPolicy | None

    def configure_for_resume(self) -> None:
        """Configure JSON sink for resume: nothing to switch for JSONL.

        A resumed JSONL run keeps the configured mode and collision policy;
        the rows this run already delivered come back from its effect chain.
        The command line does not resume a JSON array output.

        Raises:
            NotImplementedError: If format is JSON array (not JSONL).
        """
        if self._format != "jsonl":
            raise NotImplementedError(
                f"JSONSink with format='{self._format}' does not support resume. "
                f"JSON array format rewrites the entire file and cannot append. "
                f"Use format='jsonl' for resumable JSON output."
            )

    def _scan_existing_jsonl(self) -> tuple[str | None, list[str] | None]:
        """Scan a non-empty JSONL baseline; return (refusal reason, first-line keys).

        An append streams the baseline byte-for-byte and writes the new records
        straight after it, so every existing line must be a JSON object and the
        file must end at an LF record boundary; otherwise the first new record
        is glued onto the last existing line and the artifact is corrupt JSONL.
        The keys are those of the first line's record, or None when the first
        line is blank.
        """
        first_line_keys: list[str] | None = None
        final_character = ""
        try:
            with open(self._path, encoding=self._encoding, newline="") as f:
                mark = line_byte_codec(f, self._encoding).first_line_prefix
                for line_index, line in enumerate(f):
                    final_character = line[-1]
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        record = json.loads(stripped)
                    except json.JSONDecodeError:
                        return "Existing JSONL file contains invalid JSON", None
                    # JSONL should contain objects
                    if not isinstance(record, dict):
                        return "Existing JSONL file contains non-object records", None
                    if line_index == 0:
                        first_line_keys = list(record.keys())
        except UnicodeError:
            return f"Existing JSONL file is not valid {self._encoding}", None
        if not final_character and mark:
            return None, None
        if final_character != "\n":
            return "Existing JSONL output does not end at an LF record boundary", None
        return None, first_line_keys

    def validate_output_target(self, *, fresh: bool = False) -> "OutputValidationResult":
        """Validate existing JSONL file structure against configured schema.

        Scans every line so a baseline that cannot be appended to byte-for-byte
        (an invalid or non-object line, or no trailing LF) is refused, and
        takes the first line's keys to check field structure.

        Checks that:
        - Strict mode: Record fields match schema fields exactly (set comparison)
        - Free mode: All schema fields present (extras allowed)
        - Dynamic mode: No validation (schema adapts to existing structure)

        When display headers are configured (headers: original or headers: {mapping}),
        the existing file keys are display names, so we map expected schema fields
        to their display equivalents before comparison.

        Note: Only JSONL format supports resume. JSON array returns valid=True
        (it will overwrite anyway).

        Returns:
            OutputValidationResult indicating compatibility.
        """
        return self._validate_output_target(*self._header_maps(), fresh=fresh)

    def _header_maps(self) -> tuple[dict[str, str] | None, dict[str, str] | None]:
        display_map = get_effective_display_headers(self)
        if self._headers_mode is HeaderMode.CUSTOM and display_map is not None:
            return display_map, fallback_headers(display_map)
        return display_map, display_map

    def _check_boundary(self, target: Path, sink_node_id: str) -> None:
        for _ in checked_append_text(iter_path_chunks(target), self._encoding, f"JSONL output {sink_node_id}", start='{"'):
            pass

    def _validate_output_target(
        self, display_map: dict[str, str] | None, fallback_map: dict[str, str] | None, *, fresh: bool = False
    ) -> "OutputValidationResult":
        from elspeth.contracts.sink import OutputValidationResult

        # Only JSONL supports resume - JSON array rewrites entirely
        if self._format != "jsonl":
            return OutputValidationResult.success()

        # No file or empty file = valid (will create on first write)
        present = stat_if_present(self._path)
        if present is None or present.st_size == 0:
            return OutputValidationResult.success()

        if fresh:
            self._check_boundary(self._path, self.name)
        baseline_failure, existing = self._scan_existing_jsonl()
        if baseline_failure is not None:
            return OutputValidationResult.failure(message=baseline_failure)
        if existing is None:
            # Blank first line: no field structure to compare against.
            return OutputValidationResult.success()

        # Dynamic schema = no validation needed
        if self._schema_config.is_observed:
            return OutputValidationResult.success(target_fields=existing)

        # Get expected fields from schema (guaranteed non-None when not dynamic)
        fields = self._schema_config.fields
        if fields is None:
            return OutputValidationResult.success(target_fields=existing)

        # Base expected fields are normalized schema names
        expected_normalized = [f.name for f in fields]

        # When display headers are configured, the file contains display names
        # Map expected fields to their display equivalents for comparison
        if display_map is not None:
            # Map normalized -> display for comparison against file keys
            expected = [display_name_for(display_map, f) for f in expected_normalized]
        elif self._headers_mode == HeaderMode.ORIGINAL:
            if fresh:
                return OutputValidationResult.success(target_fields=existing)
            return OutputValidationResult.failure(
                message="JSONL headers: original requires source field resolution before resume validation",
                target_fields=existing,
                schema_fields=expected_normalized,
            )
        else:
            expected = expected_normalized

        existing_set, expected_set = set(existing), set(expected)
        required = {display_name_for(display_map, name) for name in self.declared_required_fields}
        missing = required - existing_set

        if self._schema_config.mode == "fixed":
            # A declared diversion field is part of the record but not an extra.
            extra = existing_set - expected_set
            fallback_fields = {display_name_for(fallback_map, field) for field in FALLBACK_ROW_FIELDS}
            if missing or (extra and not fallback_fields <= existing_set):
                return OutputValidationResult.failure(
                    message="JSONL record fields do not match schema (fixed mode)",
                    target_fields=existing,
                    schema_fields=expected,
                    missing_fields=sorted(missing),
                    extra_fields=sorted(extra),
                )
        else:  # mode == "flexible"
            # Flexible: schema fields must exist (extras allowed)
            if missing:
                return OutputValidationResult.failure(
                    message="JSONL record missing required schema fields (flexible mode)",
                    target_fields=existing,
                    schema_fields=expected,
                    missing_fields=sorted(missing),
                )

        return OutputValidationResult.success(target_fields=existing)

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        cfg = JSONSinkConfig.from_dict(config, plugin_name=self.name)

        self._path = cfg.resolved_path()
        self._requested_path = self._path
        self._encoding = cfg.encoding
        self._indent = cfg.indent
        self._mode = cfg.mode
        self._collision_policy = cfg.collision_policy
        if self._mode != "append" and not plugin_preflight_mode_enabled():
            self._path = resolve_output_collision_path(self._requested_path, self._collision_policy)

        # Display header state (shared module handles all modes)
        init_display_headers(self, cfg.headers_mode, cfg.headers_mapping)

        # Auto-detect format from extension if not specified
        fmt = cfg.format
        if fmt is None:
            fmt = "jsonl" if self._path.suffix == ".jsonl" else "json"
        self._format = fmt

        # Set resume capability based on format
        # The command line resumes JSONL and refuses a JSON array output
        self.supports_resume = fmt == "jsonl"

        # Store schema config for audit trail
        # PathConfig (via DataPluginConfig) ensures schema_config is not None
        self._schema_config = cfg.schema_config

        # allow_coercion=False: a row with a wrong type is refused, never converted
        # Sinks receive PIPELINE DATA (already validated by source)
        self._schema_class: type[PluginSchema] = create_schema_from_config(
            self._schema_config,
            "JSONRowSchema",
            allow_coercion=False,
        )

        # Set input_schema for protocol compliance
        self.input_schema = self._schema_class

        # Required-field enforcement (centralized in SinkExecutor)
        self.declared_required_fields = self._schema_config.get_effective_required_fields()

    def write_target(self) -> SinkWriteTarget:
        return local_write_target(self._requested_path, mode=self._mode, collision_policy=self._collision_policy, file_format=self._format)

    def inspect_effect(
        self,
        request: SinkEffectInspectionRequest,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectInspection:
        del ctx
        predecessor_path = predecessor_local_path(request)
        if predecessor_path is not None:
            self._path = predecessor_path
        elif self._mode != "append":
            self._path = resolve_output_collision_path(self._requested_path, self._collision_policy)
        return inspect_local_effect(target_path=self._path, request=request)

    def prepare_effect(
        self,
        request: SinkEffectPrepareRequest,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectPlan:
        effect_input = request.effect_input
        if type(effect_input) is SinkEffectAuditExportSnapshotInput:
            if effect_input.export_format is not AuditExportFormat.JSON:
                raise TypeError("JSONSink audit effects require a JSON audit snapshot")

            def audit_export_chunks() -> Iterator[bytes]:
                yield from effect_input.reader.iter_verified_chunks()
                manifest = effect_input.reader.read_verified_signed_manifest()
                if manifest.endswith(b"\n"):
                    raise ValueError("audit export final manifest must not carry a trailing newline")
                yield manifest

            return prepare_local_effect(
                effect_id=request.effect_id,
                input_kind=request.input_kind,
                inspection=request.inspection,
                chunks=audit_export_chunks(),
                row_count=0,
                accepted_ordinals=(),
                diverted_ordinals=(),
                encoding="utf-8",
                format_name="audit_export_jsonl",
                stream_sequence=0,
            )
        if type(effect_input) is not SinkEffectPipelineMembersInput:
            raise TypeError("JSONSink effects require a closed supported effect input")

        members = effect_input.members
        target_snapshot_members = effect_input.target_snapshot_members
        current_by_effect_id = {member.member_effect_id: member for member in members}
        target = Path(str(request.inspection.evidence["target_path"]))
        predecessor_declared = bool(request.inspection.evidence["predecessor_declared"])
        include_baseline, emitted_members = continuation_emission(
            append_mode=self._mode == "append",
            predecessor_declared=predecessor_declared,
            current_member_effect_ids=current_by_effect_id.keys(),
            target_snapshot_members=target_snapshot_members,
        )
        accepted: list[int] = []
        diverted: list[int] = []
        diversion_attribution: list[DiversionAttribution] = []
        display_map, fallback_map = self._header_maps()
        custom = self._headers_mode is HeaderMode.CUSTOM

        def serialized_rows() -> Iterator[tuple[int, str]]:
            for snapshot_member in emitted_members:
                # A predecessor snapshot member is not in this effect's members:
                # it re-emits but has no ordinal here to accept or divert.
                member_effect_id = snapshot_member.member_effect_id
                current_member = current_by_effect_id[member_effect_id] if member_effect_id in current_by_effect_id else None
                original = deep_thaw(snapshot_member.row)
                fallback = snapshot_member.primary_effect_id is not None
                reason = None if fallback or current_member is None else missing_header_reason(self, original, self._schema_config)
                if reason is None:
                    try:
                        output = map_display_row(
                            original, fallback_map if fallback else display_map, require_mapping=custom and not fallback
                        )
                    except HeaderCollision as exc:
                        reason = f"Two fields of this row need the same output key: {exc.key}"
                if reason is not None:
                    if current_member is None:
                        raise ValueError(f"Predecessor JSON snapshot is incompatible: {reason}")
                    self._divert_row(original, row_index=current_member.ordinal, reason=reason, kind=OutputRefusalKind.SCHEMA)
                    diverted.append(current_member.ordinal)
                    diversion_attribution.append(build_diversion_attribution(ordinal=current_member.ordinal, reason=reason))
                    continue
                try:
                    serialized = json.dumps(output, indent=self._indent if self._format == "json" else None, allow_nan=False)
                    serialized.encode(self._encoding)
                except UnicodeEncodeError:
                    # Value-free: the codec's own text quotes the character it
                    # could not encode, a fragment of the row's value.
                    reason = f"JSON encoding ({self._encoding}) failed: UnicodeEncodeError"
                    if current_member is None:
                        raise ValueError(f"Predecessor JSON snapshot is incompatible: {reason}") from None
                    self._divert_row(original, row_index=current_member.ordinal, reason=reason, kind=OutputRefusalKind.ENCODING)
                    diverted.append(current_member.ordinal)
                    diversion_attribution.append(build_diversion_attribution(ordinal=current_member.ordinal, reason=reason))
                    continue
                except (ValueError, TypeError) as exc:
                    # Class only: json's ValueError text quotes a non-finite
                    # float of the row ("... not JSON compliant: nan").
                    reason = f"JSON serialization failed: {type(exc).__name__}"
                    if current_member is None:
                        raise ValueError(f"Predecessor JSON snapshot is incompatible: {reason}") from None
                    self._divert_row(original, row_index=current_member.ordinal, reason=reason, kind=OutputRefusalKind.ENCODING)
                    diverted.append(current_member.ordinal)
                    diversion_attribution.append(build_diversion_attribution(ordinal=current_member.ordinal, reason=reason))
                    continue
                if current_member is not None:
                    accepted.append(current_member.ordinal)
                yield snapshot_member.ordinal, serialized

        def jsonl_chunks() -> Iterator[bytes]:
            if include_baseline and target_was_present(request.inspection):
                if not predecessor_declared:
                    self._check_boundary(target, ctx.sink_node_id)
                validation = self._validate_output_target(display_map, fallback_map)
                if not validation.valid:
                    raise ValueError(f"Existing JSONL output is incompatible: {validation.error_message}")
                encoder = yield from copy_for_append(iter_path_chunks(target), self._encoding)
            else:
                encoder = codecs.getincrementalencoder(self._encoding)()
            for _ordinal, serialized in serialized_rows():
                yield encoder.encode(serialized + "\n")
            final = encoder.encode("", final=True)
            if final:
                yield final

        def json_array_chunks() -> Iterator[bytes]:
            # A JSON array is always rebuilt from the full cumulative snapshot:
            # the config refuses format=json with mode=append and resume keeps
            # the configured mode, so continuation_emission never asks an
            # array to keep file bytes.
            if include_baseline:
                raise FrameworkBugError(
                    "JSONSink format='json' reached a baseline-append rebuild; JSON arrays never append "
                    "(mode='append' is refused for format='json')."
                )
            encoder = codecs.getincrementalencoder(self._encoding)()
            iterator = iter(serialized_rows())
            try:
                _first_ordinal, first = next(iterator)
            except StopIteration:
                yield encoder.encode("[]", final=True)
                return

            yield encoder.encode("[" if self._indent is None else "[\n")

            if self._indent is None:
                yield encoder.encode(first)
            else:
                yield encoder.encode(_indent_json_value(first, self._indent))
            for _ordinal, serialized in iterator:
                yield encoder.encode(", " if self._indent is None else ",\n")
                if self._indent is None:
                    yield encoder.encode(serialized)
                else:
                    yield encoder.encode(_indent_json_value(serialized, self._indent))
            yield encoder.encode("]" if self._indent is None else "\n]", final=True)

        return prepare_local_effect(
            effect_id=request.effect_id,
            input_kind=request.input_kind,
            inspection=request.inspection,
            chunks=jsonl_chunks() if self._format == "jsonl" else json_array_chunks(),
            row_count=len(members),
            accepted_ordinals=lambda: accepted,
            diverted_ordinals=lambda: diverted,
            encoding=self._encoding,
            format_name=self._format,
            stream_sequence=1 if predecessor_declared else 0,
            diversion_attribution=lambda: diversion_attribution,
        )

    def commit_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectCommitResult:
        del ctx
        return commit_local_effect(plan)

    def reconcile_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectReconcileResult:
        del ctx
        return reconcile_local_effect(plan, plugin_name=self.name, replaces_target=self._replaces_target())

    def _replaces_target(self) -> bool:
        return self._mode != "append" and self._collision_policy != "fail_if_exists"

    def effect_needs_new_plan(self, plan: SinkEffectPlan, *, commit_started: bool) -> bool:
        return self._replaces_target() and local_effect_needs_new_plan(plan, commit_started=commit_started)

    def write(self, rows: list[dict[str, Any]], ctx: SinkContext) -> SinkWriteResult:
        del rows, ctx
        raise RuntimeError("JSONSink publication requires the recoverable sink effect coordinator") from None

    def flush(self) -> None:
        """No-op: ``commit_effect`` performs synchronous publication.

        Direct ``write`` publication is forbidden. The recoverable sink-effect
        coordinator owns inspection, intent recording, synchronous commit, and
        reconciliation, so there is no independent buffered state to flush.
        """
        pass

    def close(self) -> None:
        """No-op: file handles are opened and closed inside the effect commit path."""

    def set_resume_field_resolution(self, resolution_mapping: dict[str, str]) -> None:
        set_resume_field_resolution(self, resolution_mapping)

    @classmethod
    def get_agent_assistance(cls, *, issue_code: str | None = None) -> PluginAssistance | None:
        if issue_code is None:
            return PluginAssistance(
                plugin_name="json",
                issue_code=None,
                summary="Write rows as JSON-array or JSONL (newline-delimited). Configurable collision_policy, encoding, and on_write_failure routing.",
                composer_hints=(
                    ComposerHint(
                        "Choose format: 'jsonl' for resumable output. JSON-array rewrites the entire file on every checkpoint — not resumable.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "collision_policy: 'fail_if_exists', 'auto_increment', or 'append_or_create' (mode: append only). REQUIRED explicitly with mode: write — the composer rejects an implicit collision policy; 'auto_increment' is the safe default.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "JSON sink writes the row it receives; schema, format, sink name, and output name do not drop fields. Use field_mapper before the sink when the user wants to remove or whitelist fields.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "For web_scrape results saved without raw page bodies, route the final path through field_mapper(select_only=true) before this sink; a sink named cleanup is not a cleanup transform.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "on_write_failure is REQUIRED (no default): set 'discard' (drop with an audit record) or a quarantine sink name so single-row write errors don't crash the run; omitting it fails validation.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "path templating supports {run_id}, {date}, {sink_name} — use these to avoid collision in concurrent or scheduled runs.",
                        requires_tools=frozenset(),
                    ),
                ),
            )
        return None

    @classmethod
    def get_post_call_hints(
        cls,
        *,
        tool_name: str,
        config_snapshot: Mapping[str, object],
    ) -> tuple[ComposerHint, ...]:
        hints: list[ComposerHint] = []
        if "format" in config_snapshot and config_snapshot["format"] == "json":
            hints.append(
                ComposerHint(
                    "format: 'json' (array mode) rewrites the entire file at every checkpoint and is not resumable. "
                    "If the run might be interrupted or long-running, switch to format: 'jsonl'.",
                    requires_tools=frozenset(),
                )
            )
        if "on_write_failure" not in config_snapshot:
            hints.append(
                ComposerHint(
                    "on_write_failure is not set, but it is REQUIRED — there is no default. Set it to 'discard' to drop failed rows (with an audit record) or to a quarantine sink name to divert and audit them; a run without it fails validation.",
                    requires_tools=frozenset(),
                )
            )
        return tuple(hints)
