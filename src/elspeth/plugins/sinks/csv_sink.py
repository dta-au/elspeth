"""CSV sink plugin for ELSPETH.

Writes rows to CSV files with content hashing for audit integrity.

Sinks use allow_coercion=False: a row with a wrong type is refused, never
converted, and goes the output's on_write_failure way.
"""

from __future__ import annotations

import codecs
import csv
import io
import re
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field, model_validator

from elspeth.contracts import CallType, Determinism, PluginSchema
from elspeth.contracts.diversion import OutputRefusalKind, SinkWriteResult
from elspeth.contracts.errors import AuditIntegrityError, SinkEffectCapabilityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.header_modes import HeaderMode
from elspeth.contracts.plugin_assistance import ComposerHint, PluginAssistance
from elspeth.contracts.sink import SinkWriteTarget
from elspeth.contracts.sink_effects import (
    FALLBACK_ROW_FIELDS,
    SINK_EFFECT_PROTOCOL_VERSION,
    AuditExportFormat,
    FirstPublicationCapability,
    ReplanningSinkEffectCapability,
    ResolvedSinkEffectMode,
    RestrictedSinkEffectContext,
    SinkEffectAuditContextCapability,
    SinkEffectAuditExportSnapshotInput,
    SinkEffectCommitResult,
    SinkEffectExecutionPurpose,
    SinkEffectInputKind,
    SinkEffectInspection,
    SinkEffectInspectionRequest,
    SinkEffectMember,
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
from elspeth.plugins.infrastructure.config_base import CSVDelimiter, HeaderModeOption, OutputCollisionPolicy, SinkPathConfig, TextEncoding
from elspeth.plugins.infrastructure.display_headers import (
    display_name_for,
    fallback_column_name,
    get_effective_display_headers,
    init_display_headers,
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
from elspeth.plugins.infrastructure.text_decoding import (
    LineByteCodec,
    copy_for_append,
    decoding_codec,
    line_byte_codec,
    line_byte_codec_from_head,
)
from elspeth.plugins.sinks._audit_export_bundle_effects import (
    commit_audit_export_bundle,
    inspect_audit_export_bundle,
    neutralize_csv_formula,
    preflight_audit_export_bundle,
    prepare_audit_export_bundle,
    reconcile_audit_export_bundle,
)
from elspeth.plugins.sinks._csv_cells import CSVCellError, csv_cell
from elspeth.plugins.sinks._diversion_attribution import DiversionAttribution, build_diversion_attribution
from elspeth.plugins.sinks._local_file_effects import (
    commit_local_effect,
    continuation_emission,
    inspect_local_effect,
    iter_path_chunks,
    local_effect_needs_new_plan,
    predecessor_local_path,
    prepare_local_effect,
    present_before_first_publication,
    reconcile_local_effect,
    target_was_present,
)


class CSVRowRejectedError(RuntimeError):
    """A required pipeline row was refused before CSV effect publication."""


_AUDIT_CONTEXT_FIELDS = (
    "run_id",
    "row_id",
    "token_id",
    "ingest_sequence",
    "outcome",
    "path",
    "error_hash",
    "primary_effect_id",
    "row_json",
)


@dataclass(frozen=True, slots=True)
class _Columns:
    """The columns of one CSV file: row keys, their header texts, and the keys a direct row may have."""

    data_fields: tuple[str, ...]
    display_fields: tuple[str, ...]
    direct_fields: frozenset[str]


# The csv module's cell size limit is one value for the whole process.
_CELL_LIMIT_LOCK = threading.Lock()
_NO_CELL_LIMIT = 2**31 - 1


_FALLBACK_SUFFIX = "__fallback"
_RESERVED_HEADERS = (
    "Do not rename a field to a header ending in '__fallback' or to '__diversion_reason', '__diverted_from' "
    "or '__diversion_timestamp'. Mapping a field to its own name is allowed."
)
_APPEND_GUIDANCE = "When appending to an existing file, direct rows may use its fallback columns if the schema permits."


def _fallback_headers(display_map: dict[str, str]) -> dict[str, str]:
    """Only an unmapped field hidden by a display name needs a generated label."""
    hidden = {name: fallback_column_name(name, display_map) for name in display_map.values() if name not in display_map}
    return hidden | display_map


def _without_fallback_fields(candidates: set[str], history: Iterator[SinkEffectMember]) -> set[str]:
    """Stop once all candidates are accounted for. Proving absence in a mixed file can take the whole prefix."""
    for member in history:
        if member.primary_effect_id is None:
            continue
        candidates.difference_update(member.row)
        if not candidates:
            break
        if len(candidates) == 1:
            # For the last column use a key lookup instead of walking every
            # field of every remaining fallback row.
            (key,) = candidates
            for later in history:
                if later.primary_effect_id is not None and key in later.row:
                    return set()
            break
    return candidates


def _header_in_file(target: Path, *, encoding: str, delimiter: str) -> list[str]:
    """Return the first record that is not blank, as the CSV source finds its header; empty if the file has none."""
    with target.open(encoding=decoding_codec(encoding), newline="") as stream:
        line_byte_codec(stream, stream.encoding)
        return next((record for record in csv.reader(stream, delimiter=delimiter) if record), [])


def _scan_csv_end(chunks: Iterable[str], delimiter: str) -> tuple[bool, str]:
    """Return whether CSV ends inside a quoted cell and the last character, given non-empty chunks."""
    opening = re.compile(f'[{re.escape(delimiter)}\r\n]"')
    separators = {delimiter, "\r", "\n"}
    state: Literal["start", "quoted", "closing", "plain"] = "start"
    last = ""
    for chunk in chunks:
        index = 0
        last = chunk[-1]
        while index < len(chunk):
            if state == "quoted":
                quote = chunk.find('"', index)
                if quote < 0:
                    break
                state = "closing"
                index = quote + 1
            elif state == "closing":
                char = chunk[index]
                index += 1
                if char == '"':
                    state = "quoted"
                elif char in separators:
                    state = "start"
                else:
                    state = "plain"
            elif state == "start" and chunk[index] == '"':
                state = "quoted"
                index += 1
            else:
                # In plain text only a separator followed by a quote opens a quoted cell.
                match = opening.search(chunk, index)
                if match is None:
                    state = "start" if last in separators else "plain"
                    break
                state = "quoted"
                index = match.end()
                del match  # The match holds the entire chunk.
        del chunk
    return state == "quoted", last


def _append_needs_ending(target: Path, *, encoding: str, delimiter: str, widening: bool, sink_node_id: str) -> bool:
    """Inspect record boundaries only. The byte copy preserves even undecodable cells."""
    with target.open(encoding=decoding_codec(encoding), errors="replace", newline="") as stream:
        line_byte_codec(stream, stream.encoding)
        quoted, last = _scan_csv_end(iter(lambda: stream.read(64 * 1024), ""), delimiter)
    if quoted:
        message = f"Existing CSV output {sink_node_id} is incompatible: the file ends inside a quoted cell and no row can follow it."
        if widening:
            message += " It cannot get further columns."
        raise ValueError(message + " Close the quoted cell or move the file away, then start a new run.")
    return bool(last) and last not in ("\r", "\n")


@contextmanager
def _widened_records(
    target: Path, *, encoding: str, delimiter: str, added: Sequence[str], sink_node_id: str
) -> Iterator[tuple[LineByteCodec, Iterator[str]]]:
    """Provide the file's codec and its records with ``added`` columns at the right.

    Records are found by the csv reader, because a quoted cell can hold line
    breaks. The text of each record is kept as it is and only gets empty cells
    at its end.
    """
    names = io.StringIO(newline="")
    csv.writer(names, delimiter=delimiter, lineterminator="").writerow(added)
    consumed: list[str] = []
    ended = False

    def lines(stream: Iterable[str]) -> Iterator[str]:
        nonlocal ended
        for line in stream:
            consumed.append(line)
            yield line
        ended = True

    def records(stream: Iterable[str]) -> Iterator[str]:
        reader = csv.reader(lines(stream), delimiter=delimiter)
        header_width: int | None = None
        while True:
            # A cell this sink wrote may be longer than the reader's limit.
            with _CELL_LIMIT_LOCK:
                limit = csv.field_size_limit(_NO_CELL_LIMIT)
                try:
                    record = next(reader, None)
                finally:
                    csv.field_size_limit(limit)
            if record is None:
                return
            if ended:
                # The reader wanted more text to finish this record.
                raise ValueError(f"Existing CSV output {sink_node_id} ends inside a quoted cell; it cannot get further columns")
            text = "".join(consumed)
            consumed.clear()
            if not record:
                yield text
                continue
            body = text.rstrip("\r\n")
            ending = text[len(body) :] or "\r\n"
            if header_width is None:
                header_width = len(record)
                yield body + delimiter + names.getvalue() + ending
            elif len(record) > header_width:
                raise ValueError(
                    f"Existing CSV output {sink_node_id} has a record with more cells than its header; it cannot get further columns"
                )
            else:
                yield body + delimiter * (header_width - len(record) + len(added)) + ending

    with target.open(encoding=decoding_codec(encoding), newline="") as stream:
        yield line_byte_codec(stream, stream.encoding), records(stream)


class CSVSinkConfig(SinkPathConfig):
    """Configuration for CSV sink plugin.

    Inherits from SinkPathConfig, which provides:
    - Path handling (from PathConfig)
    - Schema configuration (from DataPluginConfig)
    - Header output mode (headers: normalized | original | {mapping})
    """

    headers: HeaderModeOption = Field(
        default=None,
        description="Header output mode: 'normalized', 'original', or {field: header} mapping. " + _RESERVED_HEADERS,
    )
    delimiter: CSVDelimiter = Field(default=",", description="Single-character delimiter used when writing CSV fields.")
    encoding: TextEncoding = Field(default="utf-8", description="Text encoding used when writing the CSV file.")
    mode: Literal["write", "append"] = Field(
        default="write", description="Whether to create/replace the CSV file or append rows. " + _APPEND_GUIDANCE
    )
    require_all_rows: bool = Field(
        default=False,
        strict=True,
        description=(
            "For pipeline rows, fail preparation before publication if any row cannot be represented, "
            "instead of diverting or discarding it. Use for required retention outputs. "
            "False preserves on_write_failure routing. Does not roll back earlier publications."
        ),
    )
    include_audit_context: bool = Field(
        default=False,
        strict=True,
        description=(
            "Write a fixed retention envelope with actual run/row/token identity, outcome/path, audit error reference "
            "and the complete carried row as canonical row_json. Requires require_all_rows=true, observed schema, "
            "normalized headers and mode=write. References depend on retained Landscape evidence; no raw diagnostic "
            "text or business failure explanation is synthesized."
        ),
    )
    include_error_reason: bool = Field(
        default=False,
        strict=True,
        description=(
            "Add a bounded readable error_reason backed by the exact durable source/transform failure handoff. "
            "Requires include_audit_context=true. A cause withheld by the credential scrub shows a fixed marker. "
            "Missing, ambiguous or unsupported causes stop preparation; "
            "hash-only linked sink diversions are unsupported. Earlier publications are not rolled back."
        ),
    )
    include_disposition_reason: bool = Field(
        default=False,
        strict=True,
        description=(
            "Add disposition_kind and disposition_reason backed by an exact durable source/transform failure "
            "or a unique completed Boolean gate route to this sink. Requires include_audit_context=true; "
            "mutually exclusive with include_error_reason. Gate routing remains a successful decision, not an error. "
            "A failure cause withheld by the credential scrub shows a fixed marker. "
            "Missing or ambiguous evidence and linked sink diversions stop preparation."
        ),
    )

    neutralize_formulas: bool = Field(
        default=False,
        strict=True,
        description=(
            "Prefix string cell values that start with =, +, -, @, tab, CR or LF with a single quote so spreadsheet "
            "applications read them as text, not formulas (the guard CSV audit exports always apply). Use when the "
            "file may be opened in Excel and carries untrusted text such as LLM output or uploaded data. Header "
            "names are not rewritten. The written cells then differ from the audited row values; false writes verbatim."
        ),
    )

    @model_validator(mode="after")
    def _check_reserved_headers(self) -> CSVSinkConfig:
        headers = self.headers_mapping
        if headers is not None:
            for field, header in headers.items():
                if field != header and (header.endswith(_FALLBACK_SUFFIX) or header in FALLBACK_ROW_FIELDS):
                    raise ValueError(f"Change headers[{field!r}]. The header {header!r} is reserved for CSV fallback rows.")
        return self

    @model_validator(mode="after")
    def _validate_collision_policy_mode(self) -> CSVSinkConfig:
        validate_output_collision_policy_mode(
            plugin_name="CSVSink",
            mode=self.mode,
            collision_policy=self.collision_policy,
        )
        return self

    @model_validator(mode="after")
    def _validate_audit_context_configuration(self) -> CSVSinkConfig:
        if self.include_error_reason and not self.include_audit_context:
            raise ValueError("include_error_reason requires include_audit_context=true")
        if self.include_disposition_reason and not self.include_audit_context:
            raise ValueError("include_disposition_reason requires include_audit_context=true")
        if self.include_error_reason and self.include_disposition_reason:
            raise ValueError("include_error_reason and include_disposition_reason are mutually exclusive")
        if self.include_audit_context and (
            not self.require_all_rows
            or not self.schema_config.is_observed
            or self.headers not in (None, "normalized")
            or self.mode != "write"
        ):
            raise ValueError("include_audit_context requires require_all_rows=true, observed schema, normalized headers and mode=write")
        return self


class CSVSink(BaseSink, SinkEffectAuditContextCapability, ReplanningSinkEffectCapability, FirstPublicationCapability):
    """Write rows to a CSV file.

    Returns ArtifactDescriptor with SHA-256 content hash for audit integrity.

    Creates the CSV file on first write. When schema is explicit, headers are
    derived from schema field definitions. When schema is dynamic, headers are
    inferred from the first row's keys.

    Config options:
        path: Path to output CSV file (required)
        schema: Schema configuration (required, via PathConfig)
        delimiter: Field delimiter (default: ",")
        encoding: File encoding (default: "utf-8")
        mode: "write" (truncate, default) or "append" (add to existing file)
        require_all_rows: Stop preparation if a pipeline row is refused (default: False)
        include_audit_context: Render a fixed, audit-linked retention envelope (default: False)
        include_error_reason: Require a readable durable source/transform cause (default: False)
        include_disposition_reason: Require a verified failure or Boolean gate reason (default: False)
        neutralize_formulas: Quote-prefix formula-leading string cells (default: False)

    The schema can be (all use infer-and-lock pattern):
        - Fixed: {"mode": "fixed", "fields": [...]} - columns from config, extras rejected
        - Flexible: {"mode": "flexible", "fields": [...]} - declared + first-row extras, then locked
        - Observed: {"mode": "observed"} - columns from first row, then locked

    Append mode behavior:
        - If file exists: reads headers from it and appends rows without header
        - If file doesn't exist or is empty: creates file with header (like write mode)
    """

    name = "csv"
    determinism = Determinism.IO_WRITE
    plugin_version = "1.0.0"
    source_file_hash: str | None = "sha256:6d310f90c5357c06"
    config_model = CSVSinkConfig
    effect_protocol_version = SINK_EFFECT_PROTOCOL_VERSION
    effect_call_type = CallType.FILESYSTEM
    supported_effect_modes = frozenset({"append", "write"})
    supported_effect_input_kinds = frozenset({SinkEffectInputKind.PIPELINE_MEMBERS, SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT})
    supported_audit_export_formats = frozenset({AuditExportFormat.CSV})

    usage_when_to_use: str = (
        "Use for portable flat tabular output with controlled columns and headers, including append/resume workflows "
        "whose first accepted row can lock an observed schema. For heterogeneous retained failures, explicitly select "
        "include_audit_context with require_all_rows to preserve carried rows and their audit references."
    )
    usage_when_not_to_use: str = (
        "Do not use raw-column CSV for nested or binary values, or when columns may drift after the first accepted row. "
        "Choose a structured format, or the explicit audit-context retention envelope for canonical carried rows."
    )
    example_use: str = """sinks:
  results:
    plugin: csv
    options:
      path: outputs/results.csv
      collision_policy: auto_increment
      schema:
        mode: observed
"""
    capability_tags: tuple[str, ...] = ("csv", "file", "batch", "tabular")

    @classmethod
    def _resolve_sink_effect_mode(
        cls,
        config: Mapping[str, object],
        *,
        purpose: SinkEffectExecutionPurpose,
    ) -> ResolvedSinkEffectMode | None:
        cfg = CSVSinkConfig.from_dict(dict(config), plugin_name=cls.name)
        if purpose is SinkEffectExecutionPurpose.AUDIT_EXPORT:
            cls._validate_audit_export_config(cfg)
        # Every purpose but the audit export runs the configured mode. A
        # resumed run does too: the effect chain in the Landscape carries the
        # rows this run already delivered, so resume never needs "append".
        return ResolvedSinkEffectMode(cfg.mode)

    @classmethod
    def _validate_audit_export_config(cls, cfg: CSVSinkConfig) -> None:
        if cfg.include_audit_context:
            raise SinkEffectCapabilityError("CSV audit-context envelopes are for pipeline rows, not audit exports")
        if cfg.mode != "write" or cfg.collision_policy not in {None, "fail_if_exists"}:
            raise SinkEffectCapabilityError(
                "CSV audit export requires mode='write' and create-only collision policy 'fail_if_exists' or null"
            )

    def _resolve_audit_export_publication_preflight(
        self,
        export_format: AuditExportFormat,
    ) -> Callable[[], None] | None:
        if type(export_format) is not AuditExportFormat:
            raise TypeError("audit export format must be an exact AuditExportFormat")
        if export_format is not AuditExportFormat.CSV:
            return None
        target_path = self._requested_path

        def run_preflight() -> None:
            preflight_audit_export_bundle(target_path)

        return run_preflight

    def _validate_sink_effect_capability_configuration(
        self,
        *,
        mode: str,
        required_input_kind: SinkEffectInputKind,
    ) -> None:
        if mode != self._mode:
            raise SinkEffectCapabilityError("CSV sink effect mode does not match configured mode")
        if required_input_kind is SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT:
            self._validate_audit_export_config(CSVSinkConfig.from_dict(dict(self.config), plugin_name=self.name))

    # determinism inherited from BaseSink (IO_WRITE)

    # The command line resumes a CSV output in its configured mode.
    supports_resume: bool = True
    _collision_policy: OutputCollisionPolicy | None

    @property
    def needs_first_publication(self) -> bool:
        return self._mode == "append"

    @property
    def requires_audit_context(self) -> bool:
        return self._include_audit_context

    @property
    def requires_error_reason(self) -> bool:
        return self._include_error_reason

    @property
    def requires_disposition_reason(self) -> bool:
        return self._include_disposition_reason

    def _audit_context_fields(self) -> tuple[str, ...]:
        if self._include_disposition_reason:
            return (*_AUDIT_CONTEXT_FIELDS, "disposition_kind", "disposition_reason")
        return (*_AUDIT_CONTEXT_FIELDS, "error_reason") if self._include_error_reason else _AUDIT_CONTEXT_FIELDS

    def configure_for_resume(self) -> None:
        """Configure CSV sink for resume: nothing to switch.

        A resumed run keeps the configured mode and collision policy. The
        rows this run already delivered come back from its effect chain, so
        a write-mode sink rebuilds exactly this run's rows and an append-mode
        sink keeps the earlier content once. Switching a write-mode sink to
        append here would keep another run's bytes under this run's rows.
        """

    def validate_output_target(self) -> OutputValidationResult:
        """Validate existing CSV file headers against configured schema.

        Checks that:
        - Strict mode: Headers match schema fields exactly (including order);
          a file that holds fallback rows has their columns to the right
        - Free mode: All schema fields present (extras allowed)
        - Dynamic mode: No validation (schema adapts to existing headers)

        When display headers are configured (headers: original or headers: {mapping}),
        the existing file headers are display names, so we map expected schema fields
        to their display equivalents before comparison.

        Returns:
            OutputValidationResult indicating compatibility.
        """
        from elspeth.contracts.sink import OutputValidationResult

        # No file = valid (will create with correct headers)
        if stat_if_present(self._path) is None:
            return OutputValidationResult.success()

        try:
            existing = _header_in_file(self._path, encoding=self._encoding, delimiter=self._delimiter)
        except UnicodeError:
            return OutputValidationResult.failure(message=f"Existing CSV file is not valid {self._encoding}")
        except csv.Error as exc:
            return OutputValidationResult.failure(message=f"Existing CSV header cannot be read: {exc}")

        # File without a record = valid (will write headers on first write)
        if not existing:
            return OutputValidationResult.success()

        return self._validate_header(existing)

    def _validate_header(self, existing: list[str]) -> OutputValidationResult:
        from elspeth.contracts.sink import OutputValidationResult

        seen: set[str] = set()
        for header in existing:
            if header and header in seen:
                return OutputValidationResult.failure(
                    message=f"CSV header names must be unique. Repeated {header!r}.", target_fields=existing
                )
            seen.add(header)

        # Dynamic schema = no declared fields to check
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
        display_map = get_effective_display_headers(self)
        if display_map is not None:
            # Map normalized -> display for comparison against file headers
            expected = [display_name_for(display_map, f) for f in expected_normalized]
        elif self._headers_mode == HeaderMode.ORIGINAL:
            return OutputValidationResult.failure(
                message="CSV headers: original requires source field resolution before resume validation",
                target_fields=existing,
                schema_fields=expected_normalized,
            )
        else:
            expected = expected_normalized

        existing_set, expected_set = set(existing), set(expected)

        if self._schema_config.mode == "fixed":
            # Fixed: exact match including order. Fallback rows add their
            # columns to the right, always with the three that say why a row
            # is there; without those the extra columns are not ours.
            fallback_map = _fallback_headers(display_map or {})
            fallback_columns = {display_name_for(fallback_map, field) for field in FALLBACK_ROW_FIELDS}
            if existing != expected and not (existing[: len(expected)] == expected and fallback_columns <= set(existing[len(expected) :])):
                return OutputValidationResult.failure(
                    message="CSV headers do not match schema (fixed mode)",
                    target_fields=existing,
                    schema_fields=expected,
                    missing_fields=sorted(expected_set - existing_set),
                    extra_fields=sorted(existing_set - expected_set),
                    order_mismatch=(existing_set == expected_set),
                )
        else:  # mode == "flexible"
            # Flexible: schema fields must exist (extras allowed)
            missing = expected_set - existing_set
            if missing:
                return OutputValidationResult.failure(
                    message="CSV missing required schema fields (flexible mode)",
                    target_fields=existing,
                    schema_fields=expected,
                    missing_fields=sorted(missing),
                )

        return OutputValidationResult.success(target_fields=existing)

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        cfg = CSVSinkConfig.from_dict(config, plugin_name=self.name)

        self._path = cfg.resolved_path()
        self._requested_path = self._path
        self._delimiter = cfg.delimiter
        self._encoding = cfg.encoding
        self._mode = cfg.mode
        self._require_all_rows = cfg.require_all_rows
        self._include_audit_context = cfg.include_audit_context
        self._include_error_reason = cfg.include_error_reason
        self._include_disposition_reason = cfg.include_disposition_reason
        self._neutralize_formulas = cfg.neutralize_formulas
        self._collision_policy = cfg.collision_policy
        if self._mode != "append" and not plugin_preflight_mode_enabled():
            self._path = resolve_output_collision_path(self._requested_path, self._collision_policy)

        # Display header state (shared module handles all modes)
        init_display_headers(self, cfg.headers_mode, cfg.headers_mapping)

        # Store schema config for audit trail
        # PathConfig (via DataPluginConfig) ensures schema_config is not None
        self._schema_config = cfg.schema_config

        # CSV supports all schema modes via infer-and-lock:
        # - mode='fixed': columns from config, extras rejected at write time
        # - mode='flexible': declared columns + extras from first row, then locked
        # - mode='observed': columns from first row, then locked
        #
        # DictWriter's default extrasaction='raise' enforces the lock - any row
        # with fields not in the established fieldnames will error.

        # allow_coercion=False: a row with a wrong type is refused, never converted
        # Sinks receive PIPELINE DATA (already validated by source)
        self._schema_class: type[PluginSchema] = create_schema_from_config(
            self._schema_config,
            "CSVRowSchema",
            allow_coercion=False,
        )

        # Set input_schema for protocol compliance
        self.input_schema = self._schema_class
        self.declared_header_fields = frozenset(self.input_schema.model_fields)

        # Required-field enforcement (centralized in SinkExecutor)
        self.declared_required_fields = self._schema_config.get_effective_required_fields()

    def write_target(self) -> SinkWriteTarget:
        return local_write_target(self._requested_path, mode=self._mode, collision_policy=self._collision_policy, file_format="csv")

    def inspect_effect(
        self,
        request: SinkEffectInspectionRequest,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectInspection:
        del ctx
        if request.input_kind is SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT:
            self._path = self._requested_path
            return inspect_audit_export_bundle(target_path=self._path, request=request)
        predecessor_path = predecessor_local_path(request)
        if predecessor_path is not None:
            self._path = predecessor_path
        elif self._mode != "append":
            self._path = resolve_output_collision_path(self._requested_path, self._collision_policy)
        return inspect_local_effect(target_path=self._path, request=request)

    def _divert_row(
        self,
        row_data: dict[str, object],
        *,
        row_index: int,
        reason: str,
        kind: OutputRefusalKind = OutputRefusalKind.REJECTED,
        type_fields: tuple[str, ...] = (),
    ) -> None:
        if self._require_all_rows:
            raise CSVRowRejectedError(f"CSV row {row_index} refused with require_all_rows=true: {reason}") from None
        super()._divert_row(row_data, row_index=row_index, reason=reason, kind=kind, type_fields=type_fields)

    def prepare_effect(
        self,
        request: SinkEffectPrepareRequest,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectPlan:
        if type(request.effect_input) is SinkEffectAuditExportSnapshotInput:
            return prepare_audit_export_bundle(target_path=self._requested_path, request=request)
        if type(request.effect_input) is not SinkEffectPipelineMembersInput:
            raise TypeError("CSVSink effects require pipeline member input")
        members = request.effect_input.members
        target_snapshot_members = request.effect_input.target_snapshot_members
        current_by_effect_id = {member.member_effect_id: member for member in members}
        target = Path(str(request.inspection.evidence["target_path"]))
        predecessor_declared = bool(request.inspection.evidence["predecessor_declared"])
        include_baseline, emitted_members = continuation_emission(
            append_mode=self._mode == "append",
            predecessor_declared=predecessor_declared,
            current_member_effect_ids=current_by_effect_id.keys(),
            target_snapshot_members=target_snapshot_members,
        )
        existing_headers: list[str] = []
        has_baseline = include_baseline and target_was_present(request.inspection)
        if has_baseline:
            existing_headers = _header_in_file(target, encoding=self._encoding, delimiter=self._delimiter)
        # A file that holds blank lines only has no record to keep: it gets a header, like an empty file.
        baseline_nonempty = bool(existing_headers)
        if self._include_audit_context:
            rows = []
            for member in emitted_members:
                routing = member.routing_context
                if routing is None:
                    raise CSVRowRejectedError("CSV audit-context envelope requires verified routing context")
                rows.append(
                    {
                        "run_id": ctx.run_id,
                        "row_id": member.row_id,
                        "token_id": member.token_id,
                        "ingest_sequence": member.ingest_sequence,
                        "outcome": routing.outcome.value,
                        "path": routing.path.value,
                        "error_hash": routing.error_hash,
                        "primary_effect_id": routing.primary_effect_id,
                        "row_json": canonical_json(deep_thaw(member.row)),
                    }
                )
                if self._include_error_reason:
                    if routing.error_reason is None:
                        raise CSVRowRejectedError("Readable CSV error retention requires a verified durable cause")
                    rows[-1]["error_reason"] = routing.error_reason.text
                if self._include_disposition_reason:
                    from elspeth.contracts.sink_effects import SinkEffectErrorReason

                    if routing.disposition_reason is None:
                        raise CSVRowRejectedError("Readable CSV disposition retention requires a verified durable reason")
                    rows[-1]["disposition_kind"] = "error" if type(routing.disposition_reason) is SinkEffectErrorReason else "gate_route"
                    rows[-1]["disposition_reason"] = routing.disposition_reason.text
        else:
            rows = [dict(member.row) for member in emitted_members]

        if baseline_nonempty:
            validation = self._validate_header(existing_headers)
            if not validation.valid:
                raise ValueError(f"Existing CSV output {ctx.sink_node_id} is incompatible: {validation.error_message}")
        if self._include_audit_context:
            audit_fields = tuple(self._audit_context_fields())
            columns = _Columns(audit_fields, audit_fields, frozenset(audit_fields))
        else:
            preexisting = has_baseline
            if self._mode == "append" and predecessor_declared:
                if request.first_publication is None:
                    raise AuditIntegrityError("CSV append is missing the first publication plan")
                preexisting = present_before_first_publication(request.first_publication, target)
            columns = self._columns(existing_headers, target_snapshot_members, emitted_members, preexisting=preexisting)
        data_fields = columns.data_fields
        display_fields = columns.display_fields
        widening = len(display_fields) != len(existing_headers)
        # A declared predecessor pins a file whose last row this sink terminated.
        needs_ending = (
            baseline_nonempty
            and not predecessor_declared
            and _append_needs_ending(
                target, encoding=self._encoding, delimiter=self._delimiter, widening=widening, sink_node_id=ctx.sink_node_id
            )
        )

        accepted: list[int] = []
        diverted: list[int] = []
        diversion_attribution: list[DiversionAttribution] = []

        def header_encoder(line_codec: LineByteCodec) -> tuple[bytes, codecs.IncrementalEncoder]:
            # Restore a mark the decoder consumed. A new file uses the configured encoder.
            mark = line_codec.first_line_prefix
            return mark, codecs.getincrementalencoder(line_codec.codec if mark else self._encoding)()

        def chunks() -> Iterator[bytes]:
            if baseline_nonempty and not widening:
                encoder = yield from copy_for_append(iter_path_chunks(target), self._encoding)
                if needs_ending:
                    yield encoder.encode("\r\n")
            elif baseline_nonempty:
                with _widened_records(
                    target,
                    encoding=self._encoding,
                    delimiter=self._delimiter,
                    added=display_fields[len(existing_headers) :],
                    sink_node_id=ctx.sink_node_id,
                ) as (line_codec, records):
                    mark, encoder = header_encoder(line_codec)
                    yield mark
                    for text in records:
                        yield encoder.encode(text)
            else:
                head = b""
                if has_baseline:
                    with target.open("rb") as raw:
                        head = raw.read(4)
                mark, encoder = header_encoder(line_byte_codec_from_head(head, decoding_codec(self._encoding, head)))
                yield mark
                buffer = io.StringIO(newline="")
                csv.writer(buffer, delimiter=self._delimiter).writerow(display_fields)
                yield encoder.encode(buffer.getvalue())
            all_fields = frozenset(data_fields)
            for snapshot_member, row in zip(emitted_members, rows, strict=True):
                if snapshot_member.member_effect_id in current_by_effect_id:
                    current_member = current_by_effect_id[snapshot_member.member_effect_id]
                else:
                    current_member = None
                extra_fields = set(row) - (all_fields if snapshot_member.primary_effect_id is not None else columns.direct_fields)
                if extra_fields:
                    missing = None
                    if snapshot_member.primary_effect_id is None:
                        missing = missing_header_reason(self, extra_fields, self._schema_config)
                    reason = missing or "CSV row contains fields outside the established columns: " + ", ".join(
                        sorted(str(field) for field in extra_fields)
                    )
                    if current_member is None:
                        raise ValueError(f"Predecessor CSV snapshot is incompatible: {reason}")
                    self._divert_row(row, row_index=current_member.ordinal, reason=reason, kind=OutputRefusalKind.SCHEMA)
                    diverted.append(current_member.ordinal)
                    diversion_attribution.append(build_diversion_attribution(ordinal=current_member.ordinal, reason=reason))
                    continue
                row_buffer = io.StringIO(newline="")
                writer = csv.DictWriter(row_buffer, fieldnames=data_fields, delimiter=self._delimiter)
                try:
                    if self._neutralize_formulas:
                        writer.writerow({key: neutralize_csv_formula(csv_cell(value)) for key, value in row.items()})
                    else:
                        writer.writerow({key: csv_cell(value) for key, value in row.items()})
                    row_text = row_buffer.getvalue()
                    row_text.encode(self._encoding)
                except UnicodeEncodeError:
                    # Value-free: the codec's own text quotes the character it
                    # could not encode, a fragment of the row's value.
                    reason = f"CSV encoding ({self._encoding}) failed: UnicodeEncodeError"
                    if current_member is None:
                        raise ValueError(f"Predecessor CSV snapshot is incompatible: {reason}") from None
                    self._divert_row(
                        row,
                        row_index=current_member.ordinal,
                        reason=reason,
                        kind=OutputRefusalKind.ENCODING,
                    )
                    diverted.append(current_member.ordinal)
                    diversion_attribution.append(build_diversion_attribution(ordinal=current_member.ordinal, reason=reason))
                    continue
                except (csv.Error, CSVCellError) as exc:
                    reason = str(exc) if type(exc) is CSVCellError else "CSV serialization failed: csv.Error"
                    if current_member is None:
                        raise ValueError(f"Predecessor CSV snapshot is incompatible: {reason}") from None
                    self._divert_row(row, row_index=current_member.ordinal, reason=reason, kind=OutputRefusalKind.ENCODING)
                    diverted.append(current_member.ordinal)
                    diversion_attribution.append(build_diversion_attribution(ordinal=current_member.ordinal, reason=reason))
                    continue
                if current_member is not None:
                    accepted.append(current_member.ordinal)
                yield encoder.encode(row_text)
            final = encoder.encode("", final=True)
            if final:
                yield final

        return prepare_local_effect(
            effect_id=request.effect_id,
            input_kind=request.input_kind,
            inspection=request.inspection,
            chunks=chunks(),
            row_count=len(members),
            accepted_ordinals=lambda: accepted,
            diverted_ordinals=lambda: diverted,
            encoding=self._encoding,
            format_name="csv",
            stream_sequence=1 if predecessor_declared else 0,
            diversion_attribution=lambda: diversion_attribution,
        )

    def commit_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectCommitResult:
        del ctx
        if plan.input_kind is SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT:
            return commit_audit_export_bundle(plan)
        return commit_local_effect(plan)

    def reconcile_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectReconcileResult:
        del ctx
        if plan.input_kind is SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT:
            return reconcile_audit_export_bundle(plan, plugin_name=self.name)
        return reconcile_local_effect(plan, plugin_name=self.name, replaces_target=self._replaces_target())

    def _replaces_target(self) -> bool:
        return self._mode != "append" and self._collision_policy != "fail_if_exists"

    def effect_needs_new_plan(self, plan: SinkEffectPlan, *, commit_started: bool) -> bool:
        return self._replaces_target() and local_effect_needs_new_plan(plan, commit_started=commit_started)

    def write(self, rows: list[dict[str, Any]], ctx: SinkContext) -> SinkWriteResult:
        del rows, ctx
        raise RuntimeError("CSVSink publication requires the recoverable sink effect coordinator") from None

    def _first_direct(self, members: Sequence[SinkEffectMember]) -> SinkEffectMember | None:
        for member in members:
            if member.primary_effect_id is None and missing_header_reason(self, member.row, self._schema_config) is None:
                return member
        return None

    def _columns(
        self,
        existing: Sequence[str],
        snapshot: Sequence[SinkEffectMember],
        emitted: Sequence[SinkEffectMember],
        *,
        preexisting: bool,
    ) -> _Columns:
        """Keep physical order separate from the fields a direct row may supply.

        The coordinator puts earlier accepted members before this effect's
        members, including on resume. A fallback member never locks the direct
        schema. Empty cells cannot tell us which keys a direct row supplied.
        """
        display_map = get_effective_display_headers(self) or {}
        fallback_map = _fallback_headers(display_map)
        by_header = {header: field for field, header in fallback_map.items()}
        first = None
        if preexisting and existing and self._schema_config.mode != "fixed":
            # This stream did not establish the header. Even an unmapped
            # column or one empty in every earlier record remains usable.
            labels = [header for header in existing if header]
            direct = [display_name_for(by_header, header) for header in labels]
        else:
            # Fallback-only batches need no direct permissions or history scan.
            has_direct = any(member.primary_effect_id is None for member in emitted)
            if has_direct:
                # A row without a header for one of its fields is refused and
                # cannot decide the columns.
                first = self._first_direct(snapshot)
            row = dict(first.row) if first is not None else {}
            if existing and self._schema_config.mode == "flexible" and self._headers_mode is HeaderMode.CUSTOM:
                # Leave unmapped extras to the per-row check against direct_fields.
                row = {key: value for key, value in row.items() if key in display_map}
            direct, labels = self._get_field_names_and_display(row, fallback_only=not has_direct)

        # Resolve known keys forwards. A literal x__fallback is a real key,
        # never an instruction to strip a suffix from a header.
        fields = dict(zip(labels, direct, strict=True))
        if len(fields) != len(direct):
            raise ValueError("CSV header names must be unique")
        known = set(direct)
        for member in emitted:
            if member.primary_effect_id is None:
                continue
            for field in member.row:
                if field in known:
                    continue
                header = display_name_for(fallback_map, field)
                if header in fields or (header in by_header and by_header[header] != field):
                    # No position for this key. The extra-fields check will
                    # refuse only the rows that carry it.
                    continue
                fields[header] = field
                known.add(field)

        # Existing positions are immutable. Append only genuinely new labels.
        positions = set(existing)
        ordered = (*existing, *(header for header in fields if header not in positions))
        keys = tuple(fields[header] if header in fields else display_name_for(by_header, header) for header in ordered)
        if len(set(keys)) != len(positions | fields.keys()):
            raise ValueError("Existing CSV header maps multiple columns to the same field. Choose a new output file.")
        allowed = frozenset(direct)
        if first is not None and existing and self._schema_config.mode != "fixed":
            # The row that set the header can fail encoding, leaving a sparse
            # first accepted row. Keep its missing columns unless an accepted
            # fallback carried them. Every fallback carries all three markers.
            undecided = set(keys[: len(existing)]) - allowed
            if undecided and all(field in keys for field in FALLBACK_ROW_FIELDS):
                # Only earlier members are known to have been accepted.
                undecided = _without_fallback_fields(undecided, islice(snapshot, len(snapshot) - len(emitted)))
            if undecided:
                allowed = allowed.union(undecided)
        return _Columns(keys, ordered, allowed)

    def _get_field_names_and_display(self, row: dict[str, Any], *, fallback_only: bool = False) -> tuple[list[str], list[str]]:
        """Get data field names and display names for CSV output.

        Field selection depends on schema mode:
        - fixed: Only declared fields (extras rejected)
        - flexible: Declared fields first, then extras from first row
        - observed: All fields from first row (infer and lock)

        Returns:
            Tuple of (data_fields, display_fields):
            - data_fields: Field names matching row dict keys (for DictWriter)
            - display_fields: Display names for CSV header row
            When no display headers are configured, both lists are identical.
        """
        # Get base field names based on schema mode
        if self._schema_config.is_observed:
            # Observed mode: infer all fields from row keys
            data_fields = list(row.keys())
        elif self._schema_config.fields:
            # Explicit schema: start with declared field names in schema order
            declared_fields = [field_def.name for field_def in self._schema_config.fields]
            declared_set = set(declared_fields)

            if self._schema_config.mode == "flexible":
                # Flexible mode: declared fields first, then extras from row
                extras = [key for key in row if key not in declared_set]
                data_fields = declared_fields + extras
            else:
                # Fixed mode: only declared fields (extras will be rejected by DictWriter)
                data_fields = declared_fields
        else:
            # Fallback (shouldn't happen with valid config): use row keys
            data_fields = list(row.keys())

        # Apply display header mapping if configured
        display_map = get_effective_display_headers(self)
        if display_map is None:
            return data_fields, data_fields

        if self._headers_mode == HeaderMode.CUSTOM:
            if fallback_only:
                return data_fields, [display_map[f] if f in display_map else fallback_column_name(f, display_map) for f in data_fields]
            for field in data_fields:
                if field not in display_map:
                    raise ValueError(
                        f"CUSTOM header mode has no mapping for field '{field}'. "
                        f"All fields must be explicitly mapped — silent fallback to normalized "
                        f"names risks data corruption in external system handover. "
                        f"Mapped fields: {sorted(display_map.keys())}"
                    )

        # ORIGINAL mode falls back to the normalized field name for
        # transform-added fields that have no source header.
        display_fields = [display_name_for(display_map, field) for field in data_fields]
        return data_fields, display_fields

    def set_resume_field_resolution(self, resolution_mapping: dict[str, str]) -> None:
        set_resume_field_resolution(self, resolution_mapping)

    def flush(self) -> None:
        """No-op: ``commit_effect`` performs synchronous publication.

        Direct ``write`` publication is forbidden. The recoverable sink-effect
        coordinator owns inspection, intent recording, synchronous commit, and
        reconciliation, so there is no independent buffered state to flush.
        """
        pass

    def close(self) -> None:
        """No-op: file handles are opened and closed inside the effect commit path."""

    @classmethod
    def get_agent_assistance(cls, *, issue_code: str | None = None) -> PluginAssistance | None:
        if issue_code is None:
            return PluginAssistance(
                plugin_name="csv",
                issue_code=None,
                summary="Write rows as CSV. Configurable delimiter, encoding, mode, collision_policy, and header-display overrides.",
                composer_hints=(
                    ComposerHint(
                        "delimiter (default ',', single character) is an operator concern — pick for the consuming tool (Excel: ','; analytics tools may prefer '\\t'). Quoting is fixed (standard csv quoting); only delimiter and encoding are configurable.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "collision_policy: 'fail_if_exists', 'auto_increment', or 'append_or_create' (only with mode: append). Unset is the default and OVERWRITES/truncates an existing file — set it deliberately to protect prior runs.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "To guarantee column order, set schema.mode='fixed' and order schema.fields explicitly, including quarantine sinks. 'observed' infers order from first-row keys. headers changes display names only. Appends must preserve established order.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Do not rename a field to a header ending in '__fallback' or to '__diversion_reason', '__diverted_from' or '__diversion_timestamp'. Mapping a field to its own name is allowed. When appending to an existing file, direct rows may use its fallback columns if the schema permits.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "on_write_failure is REQUIRED (no default): set 'discard' (drop with an audit record) or a quarantine sink name for per-row write errors; omitting it fails validation.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Cells are written verbatim by default, so text starting with =, +, -, @ or a tab can run as a formula in a spreadsheet. Set options.neutralize_formulas=true when output carries untrusted text (LLM output, scraped or uploaded data) bound for Excel; it quote-prefixes those cells.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Set options.require_all_rows=true when every pipeline row must be retained: a row refusal then stops preparation before publication instead of routing or discarding it. Earlier publications are not rolled back.",
                        requires_tools=frozenset(),
                    ),
                ),
            )
        return None
