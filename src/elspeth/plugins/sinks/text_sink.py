"""Strict, line-oriented local text sink."""

from __future__ import annotations

import keyword
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from elspeth.contracts import CallType, Determinism, PluginSchema
from elspeth.contracts.contexts import SinkContext
from elspeth.contracts.diversion import OutputRefusalKind, SinkWriteResult
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.plugin_assistance import ComposerHint, PluginAssistance
from elspeth.contracts.plugin_semantics import InputSemanticRequirements
from elspeth.contracts.sink import OutputValidationResult, SinkWriteTarget
from elspeth.contracts.sink_effects import (
    SINK_EFFECT_PROTOCOL_VERSION,
    ReplanningSinkEffectCapability,
    ResolvedSinkEffectMode,
    RestrictedSinkEffectContext,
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
from elspeth.core.file_queries import stat_if_present
from elspeth.plugins.infrastructure.base import BaseSink
from elspeth.plugins.infrastructure.config_base import LocalFileSinkConfig, OutputCollisionPolicy
from elspeth.plugins.infrastructure.output_paths import (
    local_write_target,
    resolve_output_collision_path,
    validate_output_collision_policy_mode,
)
from elspeth.plugins.infrastructure.schema_factory import create_schema_from_config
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


class TextSinkConfig(LocalFileSinkConfig):
    """Configuration for one-field, line-oriented text output."""

    field: str = Field(description="String field written as one line per row.")
    encoding: Literal["utf-8", "ascii", "latin-1", "cp1252"] = Field(
        default="utf-8",
        description="Character encoding used for every emitted line.",
    )
    mode: Literal["write", "append"] = Field(
        default="write",
        description="Write a new output or append lines to an existing output.",
    )

    @field_validator("field")
    @classmethod
    def _validate_field(cls, value: str) -> str:
        if not value.isidentifier() or keyword.iskeyword(value):
            raise ValueError(f"field {value!r} must be a non-keyword Python identifier")
        return value

    @model_validator(mode="after")
    def _validate_collision_mode(self) -> TextSinkConfig:
        validate_output_collision_policy_mode(
            plugin_name="TextSink",
            mode=self.mode,
            collision_policy=self.collision_policy,
        )
        return self


class TextSink(BaseSink, ReplanningSinkEffectCapability):
    """Write one configured string field per canonical LF-delimited record."""

    name = "text"
    determinism = Determinism.IO_WRITE
    plugin_version = "1.0.0"
    source_file_hash: str | None = "sha256:b8163ba9c162daa8"
    config_model = TextSinkConfig
    supports_resume = True
    effect_protocol_version = SINK_EFFECT_PROTOCOL_VERSION
    effect_call_type = CallType.FILESYSTEM
    supported_effect_modes = frozenset({"append", "write"})
    supported_effect_input_kinds = frozenset({SinkEffectInputKind.PIPELINE_MEMBERS})

    usage_when_to_use: str = "Use when exactly one existing string field from each row should become one canonical LF-delimited text line."
    usage_when_not_to_use: str = (
        "Do not use for multi-field, nested, binary, or multiline values, or as a generic rejected-row sink that must "
        "preserve the whole row. A multiline value is not a dead end: put line_explode in front to turn one multiline "
        "value into one row per line, then set this sink's field to that transform's output_field — that is how "
        "generated or scraped multiline text gets written to a file."
    )
    example_use: str = """sinks:
  lines:
    plugin: text
    options:
      path: outputs/lines.txt
      field: line_text
      schema:
        mode: fixed
        fields:
          - "line_text: str"
"""
    capability_tags: tuple[str, ...] = ("text", "file", "line-oriented", "single-field")

    @classmethod
    def probe_config(cls) -> dict[str, Any]:
        """Minimal config for the semantic-satisfiability invariant.

        Constructs nothing on disk: ``resolved_path`` only resolves a Path and
        the schema factory builds a model in memory.
        """
        return {
            "path": "text_sink_probe.txt",
            "field": "text_sink_probe_line",
            "schema": {"mode": "fixed", "fields": ["text_sink_probe_line: str"]},
        }

    @classmethod
    def _resolve_sink_effect_mode(
        cls,
        config: Mapping[str, object],
        *,
        purpose: SinkEffectExecutionPurpose,
    ) -> ResolvedSinkEffectMode | None:
        # Every purpose runs the configured mode. A resumed run does too: the
        # effect chain in the Landscape carries the rows this run already
        # delivered, so resume never needs "append".
        del purpose
        cfg = TextSinkConfig.from_dict(dict(config), plugin_name=cls.name)
        return ResolvedSinkEffectMode(cfg.mode)

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        cfg = TextSinkConfig.from_dict(config, plugin_name=self.name)
        self._path = cfg.resolved_path()
        self._requested_path = self._path
        self._field = cfg.field
        self._encoding = cfg.encoding
        self._mode = cfg.mode
        self._collision_policy: OutputCollisionPolicy | None = cfg.collision_policy
        self._schema_config = cfg.schema_config
        self._schema_class: type[PluginSchema] = create_schema_from_config(
            self._schema_config,
            "TextSinkRowSchema",
            allow_coercion=False,
        )
        self.input_schema = self._schema_class
        self.declared_required_fields = self._schema_config.get_effective_required_fields() | {self._field}

    def configure_for_resume(self) -> None:
        """Configure text sink for resume: nothing to switch.

        A resumed run keeps the configured mode and collision policy; the
        rows this run already delivered come back from its effect chain.
        """

    def validate_output_target(self) -> OutputValidationResult:
        """Validate that an existing target is canonical for safe append."""
        present = stat_if_present(self._path)
        if present is None or present.st_size == 0:
            return OutputValidationResult.success()
        try:
            saw_content = False
            final_character = ""
            with open(self._path, encoding=self._encoding, newline="") as stream:
                for chunk in iter(lambda: stream.read(64 * 1024), ""):
                    if chunk:
                        saw_content = True
                        if "\r" in chunk:
                            return OutputValidationResult.failure(message="Existing text output contains non-canonical CR separators")
                        final_character = chunk[-1]
        except UnicodeError:
            return OutputValidationResult.failure(message=f"Existing text output is not valid {self._encoding}")
        if saw_content and final_character != "\n":
            return OutputValidationResult.failure(message="Existing text output does not end at an LF record boundary")
        return OutputValidationResult.success(target_fields=[self._field])

    def write_target(self) -> SinkWriteTarget:
        return local_write_target(self._requested_path, mode=self._mode, collision_policy=self._collision_policy, file_format="text")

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
        del ctx
        if type(request.effect_input) is not SinkEffectPipelineMembersInput:
            raise TypeError("TextSink effects require pipeline member input")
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
        accepted: list[int] = []
        diverted: list[int] = []
        diversion_attribution: list[DiversionAttribution] = []

        def chunks() -> Iterator[bytes]:
            if include_baseline and target_was_present(request.inspection):
                validation = self.validate_output_target()
                if not validation.valid:
                    raise ValueError(f"Existing text output is incompatible: {validation.error_message}")
                yield from iter_path_chunks(target)
            missing = object()
            for snapshot_member in emitted_members:
                # A predecessor snapshot member is not in this effect's members:
                # it re-emits but has no ordinal here to accept or divert.
                member_effect_id = snapshot_member.member_effect_id
                current_member = current_by_effect_id[member_effect_id] if member_effect_id in current_by_effect_id else None
                row = deep_thaw(snapshot_member.row)
                value = row[self._field] if self._field in row else missing
                reason: str | None = None
                encoded: bytes | None = None
                if type(value) is not str:
                    kind = OutputRefusalKind.MISSING_FIELD if value is missing else OutputRefusalKind.WRONG_TYPE
                    reason = f"Text field {self._field!r} must be a string"
                elif "\r" in value or "\n" in value:
                    kind = OutputRefusalKind.SCHEMA
                    reason = "Text values cannot contain CR or LF record separators"
                else:
                    try:
                        encoded = (value + "\n").encode(self._encoding)
                    except UnicodeEncodeError:
                        kind = OutputRefusalKind.ENCODING
                        reason = f"Text value is not representable in configured codec {self._encoding}"
                if reason is not None:
                    if current_member is None:
                        raise ValueError(f"Predecessor text snapshot is incompatible: {reason}")
                    self._divert_row(
                        row,
                        row_index=current_member.ordinal,
                        reason=reason,
                        kind=kind,
                        type_fields=(self._field,) if kind is OutputRefusalKind.WRONG_TYPE else (),
                    )
                    diverted.append(current_member.ordinal)
                    diversion_attribution.append(build_diversion_attribution(ordinal=current_member.ordinal, reason=reason))
                    continue
                assert encoded is not None
                if current_member is not None:
                    accepted.append(current_member.ordinal)
                yield encoded

        return prepare_local_effect(
            effect_id=request.effect_id,
            input_kind=request.input_kind,
            inspection=request.inspection,
            chunks=chunks(),
            row_count=len(members),
            accepted_ordinals=lambda: accepted,
            diverted_ordinals=lambda: diverted,
            encoding=self._encoding,
            format_name="text",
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
        raise RuntimeError("TextSink publication requires the recoverable sink effect coordinator") from None

    def flush(self) -> None:
        """No-op: ``commit_effect`` performs synchronous publication.

        Direct ``write`` publication is forbidden. The recoverable sink-effect
        coordinator owns inspection, intent recording, synchronous commit, and
        reconciliation, so there is no independent buffered state to flush.
        """
        pass

    def close(self) -> None:
        """No-op: file handles are opened and closed inside the effect commit path."""

    def input_semantic_requirements(self) -> InputSemanticRequirements:
        """Require the configured field to be single-line, compact text.

        ``accepted_text_framings={COMPACT}`` — COMPACT ONLY. This is the
        authoring-time statement of the runtime invariant in ``prepare_effect``:
        a value carrying CR or LF is diverted, so a pipeline that routes
        newline-bearing text here publishes nothing. ``LINE_COMPATIBLE`` is
        deliberately EXCLUDED: it is the newline-BEARING side of the vocabulary
        (``line_explode`` accepts it as line-splittable, and ``web_scrape``
        declares it for markdown). Accepting it would bless
        ``web_scrape(markdown) -> text``, which is the exact zero-byte failure
        this requirement exists to prevent (ADR-039, elspeth-afdf55a17c).

        ``accepted_content_kinds`` is DELIBERATELY empty, which
        ``compare_semantic`` reads as "dimension unconstrained". Stated as a
        decision, not left blank by omission: this sink cares about FRAMING and
        about the value being a string, never about whether the line is prose,
        markdown, or a JSON fragment — one compact line of JSON is JSONL, and
        writing it is correct. Enumerating the acceptable kinds would block
        nothing extra (every kind this sink cannot write — raw HTML, binary —
        already conflicts on framing or value_type) while downgrading to
        UNKNOWN every producer that declares framing but honestly abstains on
        kind. ``line_explode`` reached the same conclusion for the same reason.

        ``unknown_policy=WARN`` because a producer that declares nothing must
        not be blocked: only a positive conflicting claim blocks. That is what
        keeps ``csv -> text`` — the ordinary single-field extract — authorable.
        """
        from elspeth.contracts.plugin_semantics import (
            FieldSemanticRequirement,
            InputSemanticRequirements,
            SemanticValueType,
            TextFraming,
            UnknownSemanticPolicy,
        )

        return InputSemanticRequirements(
            fields=(
                FieldSemanticRequirement(
                    field_name=self._field,
                    accepted_content_kinds=frozenset(),
                    accepted_text_framings=frozenset({TextFraming.COMPACT}),
                    accepted_value_types=frozenset({SemanticValueType.STR}),
                    requirement_code="text.field.single_line_text",
                    unknown_policy=UnknownSemanticPolicy.WARN,
                    configured_by=("field",),
                ),
            )
        )

    @classmethod
    def get_agent_assistance(cls, *, issue_code: str | None = None) -> PluginAssistance | None:
        if issue_code == "text.field.single_line_text":
            return PluginAssistance(
                plugin_name=cls.name,
                issue_code=issue_code,
                summary=(
                    "The text sink writes one LF-delimited record per row, so a value whose line breaks are content "
                    "cannot go straight into it — rows containing CR or LF are diverted; single-line rows can still publish. Two remedies: "
                    "put line_explode between the producer and this sink and set field to line_explode's output_field, "
                    "which writes one line per line; or send the value to the document sink instead, which writes one "
                    "row's whole value to the file byte-for-byte with its line breaks preserved. "
                    "The document sink accepts a single report row per file, not paginated reports: multiple pages "
                    "delivered together are diverted without a file; if a first page already published, later pages divert."
                ),
                suggested_fixes=(
                    "Insert a line_explode transform before this sink and point the sink's field at its output_field.",
                    "Replace this sink with the document sink only for one whole document row per file; configure report_assemble to flush once at end of source, not paginate.",
                ),
            )
        if issue_code is None:
            return PluginAssistance(
                plugin_name=cls.name,
                issue_code=None,
                summary="Write one configured string field per row as canonical LF-delimited text.",
                composer_hints=(
                    ComposerHint(
                        "Set field to the configured field whose value should become each output line; every accepted value must be a string.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Text values containing CR or LF are rejected rather than escaped, so one input row always maps to exactly one output record.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "To write multiline values, put line_explode in front and set field to its output_field; values containing CR or LF divert, while single-line values can still publish.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Choose only utf-8, ascii, latin-1, or cp1252; values not representable in the configured encoding are diverted without leaking their content.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Use mode: append with collision_policy: append_or_create to add to an existing file; its bytes must decode cleanly and end with canonical LF. A resumed run keeps the configured mode, so resume does not need append.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Text is not a generic failure sink because it deliberately writes only one configured field and cannot preserve a rejected row losslessly.",
                        requires_tools=frozenset(),
                    ),
                ),
            )
        return None
