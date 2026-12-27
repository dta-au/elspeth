"""Plain-text line source plugin for ELSPETH.

Reads ``.txt`` / ``.md`` style line-oriented files and emits one row per line
into a single configured column.

IMPORTANT: Sources use allow_coercion=True to normalize external data.
This is the ONLY place in the pipeline where coercion is allowed.
"""

from __future__ import annotations

import keyword
from collections.abc import Iterator, Mapping
from dataclasses import replace
from typing import Annotated, Any

from pydantic import Field, ValidationError, field_validator, model_validator

from elspeth.contracts import Determinism, PluginSchema, SourceRow
from elspeth.contracts.contexts import SourceContext
from elspeth.contracts.contract_builder import ContractBuilder, ContractRowRejected
from elspeth.contracts.emitted_option import EmittedToOutput
from elspeth.contracts.plugin_assistance import ComposerHint, PluginAssistance
from elspeth.contracts.safe_validation_errors import safe_validation_error_text
from elspeth.contracts.schema_contract_factory import create_contract_from_config
from elspeth.contracts.source_end import SourceNotReadToEndError
from elspeth.plugins.infrastructure.base import BaseSource
from elspeth.plugins.infrastructure.config_base import SourceDataConfig, TextEncoding
from elspeth.plugins.infrastructure.schema_factory import create_schema_from_config
from elspeth.plugins.infrastructure.text_decoding import (
    BYTE_ESCAPE_ERRORS,
    contains_escaped_bytes,
    decoding_codec,
    escaped_line_to_bytes,
    is_misread_to_the_end,
    line_byte_codec,
)
from elspeth.plugins.sources._early_end import LoadedRows, StopEvidence, end_early, misread_reason, shift_damage_reason
from elspeth.plugins.sources._schema_admission import admit_source_row, refuse_unmeetable_guarantees


class TextSourceConfig(SourceDataConfig):
    """Configuration for the plain-text line source plugin."""

    column: Annotated[
        str,
        EmittedToOutput("the text source uses this as the output row key for every emitted line and as a downstream artifact column"),
    ] = Field(description="Pipeline field name that receives each emitted text line.")
    encoding: TextEncoding = Field(default="utf-8", description="Text encoding used to decode the input file.")
    strip_whitespace: bool = Field(default=True, description="Whether to trim leading and trailing whitespace from each line.")
    skip_blank_lines: bool = Field(default=True, description="Whether to drop blank lines after optional whitespace trimming.")

    @field_validator("column")
    @classmethod
    def _validate_column(cls, v: str) -> str:
        if not v.isidentifier():
            raise ValueError(f"column '{v}' is not a valid Python identifier")
        if keyword.iskeyword(v):
            raise ValueError(f"column '{v}' is a Python keyword")
        return v

    @model_validator(mode="after")
    def _refuse_unmeetable_guarantees(self) -> TextSourceConfig:
        refuse_unmeetable_guarantees(self.schema_config, source_name="text", source_written_fields=frozenset({self.column}))
        return self


class TextSource(BaseSource):
    """Load one output row per text line into a configured column."""

    name = "text"
    determinism = Determinism.IO_READ
    plugin_version = "1.0.0"
    source_file_hash: str | None = "sha256:34b664bafa95f7b5"
    config_model = TextSourceConfig
    _on_validation_failure: str

    usage_when_to_use: str = "Use for a bounded plain-text or Markdown file when each retained line should become one row in a named field."
    usage_when_not_to_use: str = (
        "Do not use for structured or multi-field records, or when preserving the whole document as one value is required."
    )
    example_use: str = """sources:
  url_lines:
    plugin: text
    on_success: output
    options:
      path: data/urls.txt
      column: url
      schema:
        mode: observed
      on_validation_failure: discard
"""
    capability_tags: tuple[str, ...] = ("text", "file", "line-oriented", "batch")

    def __init__(self, config: dict[str, Any]) -> None:
        cfg = TextSourceConfig.from_dict(config, plugin_name=self.name)
        schema_config = cfg.schema_config
        stored_config = config

        # Auto-declare {column} as a guaranteed output field only for the
        # shared observed-text contract case: observed schema, no explicit
        # guaranteed_fields, non-empty column. TextSource always produces
        # {column: value} for every row, so this is a provable invariant.
        # Keep this narrow: fixed/flexible schemas already express their
        # guarantees through normal SchemaConfig semantics and must not be
        # rewritten into an explicit guaranteed_fields declaration.
        if schema_config.mode == "observed" and not schema_config.declares_guaranteed_fields and cfg.column:
            schema_config = replace(
                schema_config,
                guaranteed_fields=(cfg.column,),
            )
            # DAG builder currently reads source.config["schema"], not the
            # plugin's private _schema_config. Only the observed/no-explicit-
            # guarantees path needs a copied raw-config rewrite so runtime
            # validation sees the same contract the composer reports, without
            # mutating the caller-supplied config dict or changing node IDs for
            # unrelated fixed/flexible or explicit-guarantee cases.
            stored_config = dict(config)
            stored_config["schema"] = schema_config.to_dict()
        super().__init__(stored_config)

        self._path = cfg.resolved_path()
        self._column = cfg.column
        self._written_fields = frozenset({cfg.column})
        self._encoding = cfg.encoding
        self._strip_whitespace = cfg.strip_whitespace
        self._skip_blank_lines = cfg.skip_blank_lines
        self._schema_config = schema_config
        self._initialize_declared_guaranteed_fields(self._schema_config)
        self._on_validation_failure = cfg.on_validation_failure

        self._schema_class: type[PluginSchema] = create_schema_from_config(
            self._schema_config,
            "TextRowSchema",
            allow_coercion=True,
        )
        self.output_schema = self._schema_class

        initial_contract = create_contract_from_config(self._schema_config)
        if initial_contract.locked:
            self.set_schema_contract(initial_contract)
            self._contract_builder: ContractBuilder | None = None
        else:
            self._contract_builder = ContractBuilder(initial_contract)

        self._first_valid_row_processed = False

    def load(self, ctx: SourceContext) -> Iterator[SourceRow]:
        """Read the configured file line-by-line."""
        if not self._path.exists():
            raise FileNotFoundError(f"Text file not found: {self._path}")

        self._first_valid_row_processed = False
        stop = yield from self._load_lines(ctx)

        if not self._first_valid_row_processed and self._contract_builder is not None:
            self.set_schema_contract(self._contract_builder.contract.with_locked())
        if stop is not None:
            raise stop

    def _load_lines(self, ctx: SourceContext) -> LoadedRows:
        line_num = 0
        skipped_blank_lines = 0
        try:
            # BYTE_ESCAPE_ERRORS keeps an undecodable code unit on its own line
            # for every codec; surrogateescape cannot for UTF-16/UTF-32, where
            # the decode error aborted the whole read-ahead chunk. A leading
            # UTF-8 BOM is consumed, never emitted as row data.
            read_encoding = decoding_codec(self._encoding)
            line_codec = line_byte_codec(self._path, read_encoding)
            with open(self._path, encoding=read_encoding, errors=BYTE_ESCAPE_ERRORS, newline="") as f:
                for line_num, raw_line in enumerate(f, start=1):
                    if contains_escaped_bytes(raw_line):
                        if reason := shift_damage_reason(self._encoding, line_num):
                            self._record_skipped_blank_lines(ctx, skipped_blank_lines)
                            return self._end_early(ctx, {"__line_number__": line_num}, reason, line_number=line_num)
                        raw_bytes = escaped_line_to_bytes(raw_line, line_codec, line_number=line_num)
                        if is_misread_to_the_end(raw_bytes, line_codec.codec):
                            evidence: StopEvidence = {"__line_number__": line_num, "__raw_bytes_hex__": raw_bytes.hex()}
                            self._record_skipped_blank_lines(ctx, skipped_blank_lines)
                            return self._end_early(ctx, evidence, misread_reason(self._encoding, line_num), line_number=line_num)
                        quarantined = self._record_parse_error(
                            ctx=ctx,
                            row={
                                "file_path": str(self._path),
                                "__line_number__": line_num,
                                "__raw_bytes_hex__": raw_bytes.hex(),
                            },
                            error_msg=f"Text parse error at line {line_num}: invalid {self._encoding} encoding",
                            source_row_index=line_num - 1,
                        )
                        if quarantined is not None:
                            yield quarantined
                        continue

                    value = raw_line.rstrip("\r\n")
                    if self._strip_whitespace:
                        value = value.strip()

                    if self._skip_blank_lines and value == "":
                        skipped_blank_lines += 1
                        continue

                    # Shared composer/runtime contract helper depends on this:
                    # elspeth.contracts.schema.get_raw_producer_guaranteed_fields()
                    # infers {self._column} for observed text sources only.
                    # If you change which key the row uses, update that helper
                    # and its agreement tests.
                    yield from self._validate_and_yield(
                        {self._column: value},
                        ctx,
                        source_row_index=line_num - 1,
                    )
        except UnicodeDecodeError as exc:
            # Reached only when a codec refuses the stream outright, bypassing
            # the error handler (utf-16/utf-32 without a BOM raise at the start
            # of the stream, before any line is read).
            error_line = line_num + 1
            reason = f"Text parse error at line {error_line}: invalid {self._encoding} encoding ({exc.reason})"
            self._record_skipped_blank_lines(ctx, skipped_blank_lines)
            return self._end_early(ctx, {"__line_number__": error_line}, reason, line_number=error_line)

        self._record_skipped_blank_lines(ctx, skipped_blank_lines)
        return None

    def _record_skipped_blank_lines(self, ctx: SourceContext, skipped_blank_lines: int) -> None:
        if skipped_blank_lines > 0:
            # Audit the source-boundary filtering decision without inventing
            # synthetic quarantine rows for intentionally skipped blanks.
            ctx.record_validation_error(
                row={
                    "file_path": str(self._path),
                    "__skipped_blank_lines__": skipped_blank_lines,
                },
                error=f"Text source skipped {skipped_blank_lines} blank line(s) due to skip_blank_lines=True",
                schema_mode="parse",
                destination="discard",
            )

    def _end_early(self, ctx: SourceContext, evidence: StopEvidence, reason: str, *, line_number: int) -> SourceNotReadToEndError:
        """Record why the rest cannot be read. It is the last record of the source, after the skipped blank lines."""
        return end_early(
            ctx,
            row={"file_path": str(self._path), **evidence},
            reason=reason,
            destination=self._on_validation_failure,
            source_row_index=line_number - 1,
        )

    @classmethod
    def get_agent_assistance(cls, *, issue_code: str | None = None) -> PluginAssistance | None:
        if issue_code is None:
            return PluginAssistance(
                plugin_name=cls.name,
                issue_code=None,
                summary="Reads a plain-text file and emits one row per line into the configured column.",
                composer_hints=(
                    ComposerHint(
                        "Use text for line-oriented files; it does not parse CSV headers, delimiters, or JSON structures.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Set column to the exact downstream field name; every emitted row has that one field.", requires_tools=frozenset()
                    ),
                    ComposerHint(
                        "With skip_blank_lines=True, blank lines are discarded and audited instead of emitted as rows.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Use strip_whitespace=False when leading or trailing whitespace is meaningful data.", requires_tools=frozenset()
                    ),
                    ComposerHint(
                        "Set on_validation_failure to a quarantine sink unless deliberate discard is acceptable.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "If you have been asked to generate text rows yourself (the invented_source path): emit one record per line with no blank padding between rows, and choose a `column` value that names what each line contains (e.g. `url`, `prompt`, `line_text`).",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "The chosen `column` must be a valid Python identifier and must not be a Python keyword. Declare that column in `schema.fields` or `schema.guaranteed_fields` so downstream nodes can resolve it by name.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Do not insert a header line — `text` source treats every non-blank line as a data row.", requires_tools=frozenset()
                    ),
                ),
            )
        return None

    def _validate_and_yield(self, row: dict[str, Any], ctx: SourceContext, *, source_row_index: int) -> Iterator[SourceRow]:
        """Validate a line row and quarantine schema failures."""
        try:
            validated = self._schema_class.model_validate(row)
        except ValidationError as exc:
            # Input-free text: str(exc) echoes the offending Tier-3 value
            # into audit surfaces (elspeth-a300402c58).
            error_text = safe_validation_error_text(exc, self._schema_class)
            ctx.record_validation_error(
                row=row,
                error=error_text,
                schema_mode=self._schema_config.mode,
                destination=self._on_validation_failure,
            )
            if self._on_validation_failure != "discard":
                yield SourceRow.quarantined(
                    row=row,
                    error=error_text,
                    destination=self._on_validation_failure,
                    source_row_index=source_row_index,
                )
            return
        try:
            admitted = admit_source_row(
                validated,
                schema_config=self._schema_config,
                guaranteed_fields=self.declared_guaranteed_fields,
                source_written_fields=self._written_fields,
                builder=self._contract_builder,
                contract=self.get_schema_contract(),
                resolution=None,
                infer_sparse=False,
                source_row_index=source_row_index,
            )
        except ContractRowRejected as exc:
            # A contract rejection names fields and types, never a value.
            validated_row = validated.to_row()
            ctx.record_validation_error(
                row=validated_row,
                error=str(exc),
                schema_mode=self._schema_config.mode,
                destination=self._on_validation_failure,
            )
            if self._on_validation_failure != "discard":
                yield SourceRow.quarantined(
                    row=validated_row,
                    error=str(exc),
                    destination=self._on_validation_failure,
                    source_row_index=source_row_index,
                )
            return
        self._contract_builder = admitted.builder
        self.set_schema_contract(admitted.contract)
        self._first_valid_row_processed = True
        yield admitted.source_row

    def _record_parse_error(
        self,
        ctx: SourceContext,
        row: Mapping[str, object],
        error_msg: str,
        source_row_index: int,
    ) -> SourceRow | None:
        """Record a parse error and quarantine unless discard mode."""
        row_payload = dict(row)
        ctx.record_validation_error(
            row=row_payload,
            error=error_msg,
            schema_mode="parse",
            destination=self._on_validation_failure,
        )
        if self._on_validation_failure == "discard":
            return None
        return SourceRow.quarantined(
            row=row_payload,
            error=error_msg,
            destination=self._on_validation_failure,
            source_row_index=source_row_index,
        )

    def close(self) -> None:
        """Release resources (no-op for file iteration source)."""
        pass
