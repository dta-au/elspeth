"""Report assembly transform plugin.

Collate a buffer of text rows into a single report row with pagination
metadata sourced from the ``AggregationBatchContext`` exposed by
``AggregationExecutor``. Designed for narrative outputs (paginated
markdown, plain text logs, HTML fragments) where one report covers one
flush window and the next flush emits a sibling report.
"""

from __future__ import annotations

import html
from typing import Annotated, Any, Literal

from pydantic import Field, field_validator, model_validator

from elspeth.contracts import Determinism
from elspeth.contracts.contexts import TransformContext
from elspeth.contracts.emitted_option import EmittedToOutput
from elspeth.contracts.plugin_assistance import ComposerHint, PluginAssistance
from elspeth.contracts.plugin_semantics import ContentKind, FieldSemanticFacts, OutputSemanticDeclaration, SemanticValueType, TextFraming
from elspeth.contracts.schema import FieldDefinition, SchemaConfig
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.config_base import TransformDataConfig
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms._batch_row_types import BatchRowTypeError

type ReportAssembleRow = dict[str, object]

# The pagination metadata every report row carries, with the type the plugin's
# code fixes for each (ADR-050): the format is the configured label, and the
# rest are copied from the engine-owned ``AggregationBatchContext`` (a str
# trigger type, int window bounds and counters, a bool end-of-source flag).
_REPORT_METADATA_CREATED_FIELDS: tuple[FieldDefinition, ...] = (
    FieldDefinition("report_format", "str"),
    FieldDefinition("report_index", "int"),
    FieldDefinition("line_start", "int"),
    FieldDefinition("line_end", "int"),
    FieldDefinition("line_count", "int"),
    FieldDefinition("lines_seen_total", "int"),
    FieldDefinition("flush_trigger", "str"),
    FieldDefinition("is_end_of_source_report", "bool"),
)
_REPORT_METADATA_FIELDS = frozenset(field.name for field in _REPORT_METADATA_CREATED_FIELDS)


# ``title`` and ``join_with`` are rendered into user-visible report output. A
# ``${VAR}`` placeholder there would be expanded from the host environment (on
# the operator CLI loader path) and copied into a downloadable artifact, so
# these presentation fields reject env-var references outright.
class ReportAssembleConfig(TransformDataConfig):
    """Configuration for the report_assemble transform."""

    text_field: str = Field(description="Name of the string field to collate")
    output_field: str = Field(default="report_body", description="Output field for assembled text")
    format: Literal["plain_text", "markdown", "html_fragment"] = Field(
        default="plain_text",
        description="Output rendering format: 'plain_text' for newline-joined text, 'markdown' for # title prefix, or 'html_fragment' for <h1>/<p> block elements (escaped).",
    )
    join_with: Annotated[
        str,
        EmittedToOutput("report_assemble writes this separator between rows in the user-visible report body"),
    ] = Field(default="\n", description="Separator used between input rows")
    title: Annotated[
        str | None,
        EmittedToOutput("report_assemble renders this as the report's title in user-visible output"),
    ] = Field(default=None, description="Optional report title")

    @field_validator("text_field", "output_field")
    @classmethod
    def _reject_empty(cls, value: str, info: Any) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError(f"{info.field_name} must not be empty")
        return stripped

    @field_validator("output_field")
    @classmethod
    def _validate_output_identifier(cls, value: str) -> str:
        if not value.isidentifier():
            raise ValueError(f"output_field must be a valid Python identifier, got {value!r}")
        return value

    @model_validator(mode="after")
    def _reject_output_field_collision(self) -> ReportAssembleConfig:
        # Detect at config time: process() builds the output dict with the
        # custom output_field first, then overwrites with the metadata keys,
        # so a colliding output_field would silently drop the report body.
        if self.output_field in _REPORT_METADATA_FIELDS:
            raise ValueError(
                f"output_field {self.output_field!r} collides with a reserved "
                f"report metadata field. Reserved names: {sorted(_REPORT_METADATA_FIELDS)!r}"
            )
        return self


class ReportAssemble(BaseTransform):
    """Assemble a paginated report from a flushed batch of text rows."""

    # text_field is the INPUT column being collated; output_field is written.
    output_naming_config_keys = frozenset({"output_field"})
    name = "report_assemble"
    determinism = Determinism.DETERMINISTIC
    plugin_version = "2.0.0"
    source_file_hash: str | None = "sha256:e8c515adac0c085a"
    config_model = ReportAssembleConfig
    usage_when_to_use: str = (
        "Use in an aggregations node to assemble each flushed batch into a page or section of a "
        "plain-text, Markdown, or HTML-fragment report with pagination metadata."
    )
    usage_when_not_to_use: str = (
        "Not a per-row transform or a whole-run document writer: use an ordinary transform for "
        "independent rows and configure the aggregation trigger to define each report batch."
    )
    example_use: str = """aggregations:
  - name: report_pages
    plugin: report_assemble
    input: report_lines
    on_success: output
    on_error: discard
    trigger:
      count: 25
    output_mode: transform
    options:
      text_field: line
      output_field: report_body
      format: markdown
      title: Run report
      schema:
        mode: observed
"""
    capability_tags: tuple[str, ...] = ("report", "aggregation", "batch", "pagination")
    is_batch_aware = True
    # Not passthrough-capable: a flush reduces the batch to one assembled report row.
    flush_emits_one_row_per_buffered_row = False
    # Pagination reads the flush window (flush_index, row_start/row_end,
    # trigger), which a collector's end_of_group flush does not have.
    requires_aggregation_batch_context = True

    @classmethod
    def get_agent_assistance(cls, *, issue_code: str | None = None) -> PluginAssistance | None:
        if issue_code is None:
            return PluginAssistance(
                plugin_name=cls.name,
                issue_code=None,
                summary="Assembles a flushed batch of text rows into one paginated report row.",
                composer_hints=(
                    ComposerHint(
                        "Use output_mode: transform; passthrough requires one emitted row per buffered row. A failed batch applies on_error to every buffered input; discard records quarantine outcomes.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Use report_assemble under aggregations with a trigger; it requires aggregation_batch context.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint("text_field must be a string field present on every input row.", requires_tools=frozenset()),
                    ComposerHint(
                        "Choose format as plain_text, markdown, or html_fragment; html_fragment escapes text before wrapping paragraphs.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "output_field must not collide with reserved report metadata fields such as report_index or line_count.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint("Output is one report row per flush window, not the original text rows.", requires_tools=frozenset()),
                ),
            )
        return None

    @classmethod
    def probe_config(cls) -> dict[str, Any]:
        """Minimal config for the ADR-009 backward invariant."""
        return {
            "schema": {"mode": "observed"},
            "text_field": "report_assemble_probe_value",
        }

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        cfg = ReportAssembleConfig.from_dict(config, plugin_name=self.name)
        self._initialize_declared_input_fields(cfg)
        self.declared_string_input_fields = frozenset({cfg.text_field})
        self._text_field = cfg.text_field
        self._output_field = cfg.output_field
        self._format = cfg.format
        self._join_with = cfg.join_with
        self._title = cfg.title

        base_required = set(cfg.schema_config.required_fields or ())
        base_required.add(cfg.text_field)
        if base_required != set(cfg.schema_config.required_fields or ()):
            schema_config = SchemaConfig(
                mode=cfg.schema_config.mode,
                fields=cfg.schema_config.fields,
                guaranteed_fields=cfg.schema_config.guaranteed_fields,
                audit_fields=cfg.schema_config.audit_fields,
                required_fields=tuple(base_required),
            )
        else:
            schema_config = cfg.schema_config

        self._schema_config = schema_config
        self.declared_output_fields = frozenset({cfg.output_field, *_REPORT_METADATA_FIELDS})

        self.input_schema, self.output_schema = self._create_schemas(
            schema_config,
            "ReportAssemble",
            adds_fields=True,
        )
        self._output_schema_config = self._build_output_schema_config(schema_config)

    def _build_output_schema_config(self, schema_config: SchemaConfig) -> SchemaConfig:
        """Reductive override: one report row replaces N input rows.

        Mirrors ``BatchStats._build_output_schema_config`` — the user's input
        schema declares what upstream produces, but report_assemble consumes
        those rows and emits a single derived row carrying only the output
        field plus pagination metadata. Propagating input field declarations
        would cause ``SchemaConfigModeViolation`` at runtime.
        """
        return SchemaConfig(
            mode="observed",
            fields=None,
            guaranteed_fields=tuple(sorted(self.declared_output_fields)),
            required_fields=None,
            audit_fields=None,
        )

    def _render_plain_text(self, lines: list[str]) -> str:
        body = self._join_with.join(lines)
        if self._title:
            return f"{self._title}\n\n{body}" if body else self._title
        return body

    def _render_markdown(self, lines: list[str]) -> str:
        body = self._join_with.join(lines)
        if self._title:
            return f"# {self._title}\n\n{body}" if body else f"# {self._title}"
        return body

    def _render_html_fragment(self, lines: list[str]) -> str:
        # Rule (consistent across all three renderers): self._join_with separates
        # body elements; the title-to-body separator is a per-format constant
        # (plain_text/markdown use "\n\n"; html_fragment uses "\n" because
        # block-level HTML elements don't require blank-line separation).
        join_with = html.escape(self._join_with)
        paragraphs = join_with.join(f"<p>{html.escape(line)}</p>" for line in lines)
        if self._title:
            return f"<h1>{html.escape(self._title)}</h1>\n{paragraphs}" if paragraphs else f"<h1>{html.escape(self._title)}</h1>"
        return paragraphs

    def _render(self, lines: list[str]) -> str:
        if self._format == "plain_text":
            return self._render_plain_text(lines)
        if self._format == "markdown":
            return self._render_markdown(lines)
        # Literal type guarantees the only remaining value is "html_fragment".
        return self._render_html_fragment(lines)

    def created_output_fields(self) -> tuple[FieldDefinition, ...]:
        """The rendered report (``str``, every renderer returns text) plus the metadata table above (ADR-050)."""
        return (FieldDefinition(self._output_field, "str"), *_REPORT_METADATA_CREATED_FIELDS)

    def output_semantics(self) -> OutputSemanticDeclaration:
        """Declare framing without promising that arbitrary input text is compact.

        Every renderer separates a non-empty title from the body with line
        boundaries. Separators recognize the splitlines() boundary set, including CR. Otherwise
        input strings can still contain boundaries, so framing is unconstrained.
        Content kind deliberately abstains for every format: plain_text forwards
        arbitrary input markup, markdown adds presentation, and html_fragment
        wraps escaped content. None warrants a universal PLAIN_TEXT claim.
        """
        line_boundaries = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
        framing = (
            TextFraming.NEWLINE_FRAMED
            if self._title or any(char in self._join_with for char in line_boundaries)
            else TextFraming.UNCONSTRAINED
        )
        return OutputSemanticDeclaration(
            fields=(
                FieldSemanticFacts(
                    field_name=self._output_field,
                    content_kind=ContentKind.UNKNOWN,
                    text_framing=framing,
                    value_type=SemanticValueType.STR,
                    fact_code="report_assemble.output_field.rendered_text",
                    configured_by=("output_field", "title", "join_with", "format"),
                ),
            ),
        )

    def backward_invariant_probe_rows(self, probe: PipelineRow) -> list[PipelineRow]:
        # Hypothesis-generated probe rows arrive without ``text_field``, so the
        # aggregate output path can't run on them as-is. Mirror the
        # BatchStats override: graft the configured text_field with a sample
        # value so the real ``process()`` aggregate path executes during the
        # ADR-009 backward invariant sweep.
        return [
            self._augment_invariant_probe_row(
                probe,
                field_name=self._text_field,
                value="probe text",
            )
        ]

    def process(  # type: ignore[override] # Batch signature: list[PipelineRow]
        self, rows: list[PipelineRow], ctx: TransformContext
    ) -> TransformResult:
        """Assemble one report row from a flushed batch."""
        if not rows:
            return TransformResult.error({"reason": "empty_batch"}, retryable=False)
        if ctx.aggregation_batch is None:
            raise RuntimeError("report_assemble must run as an aggregation node with aggregation_batch context")

        lines: list[str] = []
        for index, row in enumerate(rows):
            value = row[self._text_field]
            if type(value) is not str:
                # A wrongly-typed row fails the WHOLE batch (ruling
                # elspeth-d5034647f0): no report is assembled over the other
                # rows, and the returned error routes every buffered row to the
                # aggregation's on_error. No coercion — a number is not text.
                # There is deliberately no None branch: None fails the batch
                # through this same guard (found "NoneType"). The reason names
                # the field, the batch row index and the types, never the value.
                return TransformResult.error(
                    BatchRowTypeError(
                        field=self._text_field,
                        row_index=index,
                        expected="a string",
                        found=type(value).__name__,
                    ).as_reason(),
                    retryable=False,
                )
            lines.append(value)

        report_text = self._render(lines)
        batch = ctx.aggregation_batch
        output: ReportAssembleRow = {
            self._output_field: report_text,
            "report_format": self._format,
            "report_index": batch.flush_index,
            "line_start": batch.row_start,
            "line_end": batch.row_end,
            "line_count": batch.batch_size,
            "lines_seen_total": batch.rows_seen_total,
            "flush_trigger": batch.trigger_type,
            "is_end_of_source_report": batch.is_end_of_source,
        }
        output_contract = self._batch_output_contract(output)
        return TransformResult.success(
            PipelineRow(output, output_contract),
            success_reason={
                "action": "assembled_report",
                "fields_added": sorted(output),
                "metadata": {
                    "batch_size": batch.batch_size,
                    "flush_trigger": batch.trigger_type,
                },
            },
        )

    def close(self) -> None:
        """No resources to release."""
        pass
