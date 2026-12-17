"""CSV source plugin for ELSPETH.

Loads rows from CSV files using csv.reader for proper multiline quoted field support.

IMPORTANT: Sources may use allow_coercion=True to normalize external data.
For CSV, only fixed and flexible schemas declare types to coerce into;
observed schemas preserve parsed cells as strings.
"""

import codecs
import csv
import re
from collections.abc import Iterator, Mapping
from typing import Any, BinaryIO

from pydantic import Field, ValidationError

from elspeth.contracts import (
    AuditCharacteristic,
    DeclaredAuditCharacteristics,
    Determinism,
    PluginSchema,
    SourceRow,
)
from elspeth.contracts.contexts import SourceContext
from elspeth.contracts.contract_builder import ContractBuilder, ContractRowRejected
from elspeth.contracts.plugin_assistance import ComposerHint, PluginAssistance
from elspeth.contracts.safe_validation_errors import safe_validation_error_text
from elspeth.contracts.schema_contract_factory import create_contract_from_config
from elspeth.plugins.infrastructure.base import BaseSource
from elspeth.plugins.infrastructure.config_base import CSVDelimiter, TabularSourceDataConfig, TextEncoding
from elspeth.plugins.infrastructure.schema_factory import create_schema_from_config
from elspeth.plugins.infrastructure.text_decoding import decoding_codec
from elspeth.plugins.sources._schema_admission import admit_source_row
from elspeth.plugins.sources.field_normalization import ExternalHeaderError, FieldResolution, UnencodableHeaderError, resolve_field_names

_DECODE_CHUNK_BYTES = 64 * 1024
_LINE_TERMINATOR = re.compile(r"\r\n|\r|\n")


def _iter_decoded_text(raw: BinaryIO, encoding: str) -> Iterator[str]:
    """Strictly decode ``raw`` and raise only once the text before the bad byte is out.

    A text-mode ``open()`` decodes ~8 KB chunks and raises when the first line
    of the failing chunk is requested, so the error lands on an earlier, clean
    line and the rows in between are lost. Here a failing chunk is replayed one
    byte at a time from the decoder state before it, so every character ahead
    of the bad byte is yielded before the ``UnicodeDecodeError`` propagates.
    """
    decoder = codecs.getincrementaldecoder(encoding)(errors="strict")
    while True:
        chunk = raw.read(_DECODE_CHUNK_BYTES)
        final = chunk == b""
        state = decoder.getstate()
        try:
            text = decoder.decode(chunk, final=final)
        except UnicodeDecodeError:
            decoder.setstate(state)
            for index in range(len(chunk)):
                yield decoder.decode(chunk[index : index + 1])
            yield decoder.decode(b"", final=final)
            raise
        yield text
        if final:
            return


def _iter_physical_lines(pieces: Iterator[str]) -> Iterator[str]:
    """Split decoded text into physical lines, keeping terminators.

    Matches a text-mode ``open(..., newline="")``: lines end at ``\\r\\n``,
    ``\\r`` or ``\\n`` and the terminator is kept for csv.reader. A line is
    yielded as soon as its terminator is seen, so when decoding fails,
    ``csv.reader.line_num`` counts exactly the lines that decoded cleanly.
    """
    partial: list[str] = []
    held_cr = False  # partial ends in "\r" that may still become "\r\n"
    try:
        for text in pieces:
            start = 0
            if held_cr and text:
                held_cr = False
                if text[0] == "\n":
                    partial.append("\n")
                    start = 1
                yield "".join(partial)
                partial = []
            for match in _LINE_TERMINATOR.finditer(text, start):
                end = match.end()
                partial.append(text[start:end])
                start = end
                if match.group() == "\r" and end == len(text):
                    held_cr = True
                    break
                yield "".join(partial)
                partial = []
            if start < len(text):
                partial.append(text[start:])
    except UnicodeDecodeError:
        if held_cr:
            # The bad byte follows a bare "\r", so that line is complete.
            yield "".join(partial)
        raise
    if partial:
        yield "".join(partial)


class CSVSourceConfig(TabularSourceDataConfig):
    """Configuration for CSV source plugin.

    Inherits from TabularSourceDataConfig, which provides:
    - schema and on_validation_failure (from SourceDataConfig)
    - columns, field_mapping (field normalization is mandatory)
    """

    snapshot_for_resume: bool = Field(
        default=False,
        strict=True,
        description="For a single-source pipeline, materialize at most 64 MiB of immutable rows before processing so a failed run can resume unread rows.",
        json_schema_extra={"composer_tier": "advanced"},
    )

    delimiter: CSVDelimiter = Field(
        default=",",
        description="Single-character delimiter used to split CSV fields.",
        json_schema_extra={"composer_tier": "advanced"},
    )
    encoding: TextEncoding = Field(
        default="utf-8",
        description="Text encoding used to decode the CSV file.",
        json_schema_extra={"composer_tier": "advanced"},
    )
    skip_rows: int = Field(
        default=0,
        ge=0,
        description="Number of leading physical rows to skip before reading headers or data.",
        json_schema_extra={"composer_tier": "advanced"},
    )


class CSVSource(BaseSource):
    """Load rows from a CSV file.

    Config options:
        path: Path to CSV file (required)
        schema: Schema configuration (required, via SourceDataConfig)
        delimiter: Field delimiter (default: ",")
        encoding: File encoding (default: "utf-8")
        skip_rows: Number of header rows to skip (default: 0)

    Field normalization:
        Headers are always normalized to valid Python identifiers at the
        source boundary. This is mandatory and not configurable.
        field_mapping: Override specific normalized names (optional)
        columns: Explicit column names for headerless files (optional)

    The schema can be:
        - Observed: {"mode": "observed"} - accept any fields
        - Fixed: {"mode": "fixed", "fields": ["id: int", "name: str"]}
        - Flexible: {"mode": "flexible", "fields": ["id: int"]} - at least these fields
    """

    name = "csv"
    determinism = Determinism.IO_READ
    plugin_version = "1.0.0"
    source_file_hash: str | None = "sha256:b54b68b32f2547b5"
    # Structural observed-cell fact (elspeth-e6e552ce34): csv.reader yields
    # strings, and observed schemas preserve parsed cells untouched (module
    # docstring), so under mode: observed EVERY emitted cell is str by
    # construction. Fixed/flexible schemas coerce declared columns and are
    # unaffected — the declaration carries their types.
    observed_value_type = "str"
    config_model = CSVSourceConfig
    # Override parent type - SourceDataConfig requires this to be set
    _on_validation_failure: str

    usage_when_to_use: str = (
        "Use for a finite tabular file that should be read incrementally. Observed schemas preserve CSV cells as strings; "
        "fixed and flexible schemas can coerce declared columns at the source boundary. Invalid records can be quarantined."
    )
    usage_when_not_to_use: str = (
        "Do not use for inline records, live or unbounded streams, or direct HTTP input; materialize a bounded CSV file first."
    )
    example_use: str = """sources:
  primary:
    plugin: csv
    on_success: output
    options:
      path: data/input.csv
      schema:
        mode: observed
      on_validation_failure: discard
"""
    capability_tags: tuple[str, ...] = ("csv", "file", "batch", "tabular")

    audit_characteristics: DeclaredAuditCharacteristics = frozenset({AuditCharacteristic.COERCE, AuditCharacteristic.QUARANTINE})
    # "io_read" is *inferred* by the catalog service from
    # determinism=IO_READ. "coerce" and "quarantine" are declared here:
    #   - "coerce" describes the CSV source's Tier-3 boundary capability:
    #     fixed/flexible schemas coerce string cells into declared column
    #     types, while observed schemas preserve strings. This capability
    #     cannot be inferred from determinism alone.
    #   - "quarantine" describes the runtime behaviour configured via
    #     `on_validation_failure`. The catalog service cannot infer this
    #     from the class because `_on_validation_failure` is a
    #     per-instance attribute set in `__init__`, not a class
    #     attribute. Authors of sources that support non-discard
    #     quarantine routing must declare `"quarantine"` themselves.

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        cfg = CSVSourceConfig.from_dict(config, plugin_name=self.name)

        self._path = cfg.resolved_path()
        self._delimiter = cfg.delimiter
        self._encoding = cfg.encoding
        self._skip_rows = cfg.skip_rows

        # Store normalization config for use in load()
        self._columns = cfg.columns
        self._field_mapping = cfg.field_mapping
        # Headerless (explicit columns): field_mapping keys are the columns as written.
        self._field_mapping_keys = "as_written" if cfg.columns is not None else "normalized"
        self._normalizes_external_names = cfg.columns is None

        # Field resolution computed at load() time - includes version for audit
        self._field_resolution: FieldResolution | None = None

        # Store schema config for audit trail (required by DataPluginConfig)
        self._schema_config = cfg.schema_config
        self._initialize_declared_guaranteed_fields(self._schema_config)

        # Store quarantine routing destination
        self._on_validation_failure = cfg.on_validation_failure
        # on_success is injected by the instantiation bridge (runtime_factory.py)

        # CSV may coerce at this Tier-3 source boundary, but only explicit
        # fixed/flexible fields provide target types. Observed mode has no
        # declared types, so its cells remain strings.
        self._schema_class: type[PluginSchema] = create_schema_from_config(
            self._schema_config,
            "CSVRowSchema",
            allow_coercion=True,
        )

        # Set output_schema for protocol compliance
        self.output_schema = self._schema_class

        # Create initial schema contract (may be updated after first row)
        # Contract creation deferred until load() when field_resolution is known
        self._contract_builder: ContractBuilder | None = None

    def load(self, ctx: SourceContext) -> Iterator[SourceRow]:
        """Load rows from CSV file with mandatory field normalization.

        Uses csv.reader over the decoded physical lines to properly support
        multiline quoted fields (e.g., "field with\nembedded newline").

        Field resolution modes:
        - Headers from file: Always normalized to valid Python identifiers
        - columns=[...]: Headerless file, use explicit column names

        Each row is validated against the configured schema:
        - Valid rows are yielded as SourceRow.valid()
        - Invalid rows are yielded as SourceRow.quarantined()

        Yields:
            SourceRow for each row (valid or quarantined).

        Raises:
            FileNotFoundError: If CSV file does not exist.
            ValueError: If field collision detected after normalization,
                       or column count mismatch in headerless mode.
        """
        if not self._path.exists():
            raise FileNotFoundError(f"CSV file not found: {self._path}")

        # The file is opened in binary and decoded by _iter_decoded_text so a
        # decode failure is attributed to the physical line holding the bad
        # byte (a text-mode open() decodes ~8 KB chunks and raises early).
        # _iter_physical_lines keeps line terminators, as newline='' would, which
        # csv.reader needs for embedded newlines in quoted fields.
        with open(self._path, "rb") as f:
            try:
                yield from self._load_from_file(_iter_physical_lines(_iter_decoded_text(f, decoding_codec(self._encoding))), ctx)
            except UnicodeDecodeError as e:
                # A decode failure that escapes _load_from_file happened before
                # any data row was read (skip_rows or the header line itself);
                # data-row failures are recorded there with their exact line.
                # Record a file-level parse error and stop.
                raw_row = {
                    "file_path": str(self._path),
                    "__encoding__": self._encoding,
                }
                error_msg = f"CSV decode error (encoding '{self._encoding}'): {e}"
                ctx.record_validation_error(
                    row=raw_row,
                    error=error_msg,
                    schema_mode="parse",
                    destination=self._on_validation_failure,
                )
                if self._on_validation_failure != "discard":
                    yield SourceRow.quarantined(
                        row=raw_row,
                        error=error_msg,
                        destination=self._on_validation_failure,
                        source_row_index=0,
                    )

    def _load_from_file(self, f: Iterator[str], ctx: SourceContext) -> Iterator[SourceRow]:
        """Load rows from an iterator of physical CSV lines.

        Extracted from load() to allow UnicodeDecodeError handling at the
        file-reading boundary (Tier 3 external data). All csv.Error and
        StopIteration handling remains here.

        The caller (load()) is responsible for closing the underlying file.

        Args:
            f: Physical lines of the CSV file, terminators included
            ctx: Plugin context for recording errors

        Yields:
            SourceRow for each row (valid or quarantined)
        """
        # Create csv.reader on the line iterator for multiline field support.
        # strict=True is required so malformed quoted input fails at the
        # source boundary instead of being silently merged into later rows.
        reader = csv.reader(f, delimiter=self._delimiter, strict=True)

        # Skip CSV records as configured (not raw lines), preserving multiline alignment.
        # skip_rows targets non-CSV metadata preamble (comments, version headers, etc.)
        # that may contain unmatched quotes or other RFC 4180 violations.
        #
        # CRITICAL: csv.Error during skip means the parser consumed an unknown amount
        # of data (e.g., an unmatched quote swallowed subsequent lines). We record the
        # error and stop processing to avoid silent data loss from corrupted parser state.
        for skip_idx in range(self._skip_rows):
            try:
                if next(reader, None) is None:
                    # Fewer rows than skip_rows — file exhausted during skip.
                    # Record that we ran out of data so the audit trail shows
                    # skip_rows consumed everything (no silent empty result).
                    skip_count = skip_idx  # rows successfully skipped before exhaustion
                    error_msg = (
                        f"CSV file exhausted during skip_rows; "
                        f"skip_rows={self._skip_rows} requested but file "
                        f"only had {skip_count} row(s) to skip "
                        f"(no header or data rows remain)"
                    )
                    raw_row = {
                        "file_path": str(self._path),
                        "skip_rows": self._skip_rows,
                        "rows_skipped": skip_count,
                    }
                    ctx.record_validation_error(
                        row=raw_row,
                        error=error_msg,
                        schema_mode="parse",
                        destination=self._on_validation_failure,
                    )
                    return
            except csv.Error as e:
                # Parser error during skip — the csv reader state may be corrupted
                # (e.g., unmatched quote consumed subsequent lines). Record the error
                # and stop processing to prevent silent data loss.
                physical_line = reader.line_num if reader.line_num > 0 else skip_idx + 1
                raw_row = {
                    "file_path": str(self._path),
                    "__line_number__": physical_line,
                    "__raw_line__": f"(csv.Error during skip_rows at row {skip_idx + 1})",
                }
                error_msg = f"CSV parse error during skip_rows at row {skip_idx + 1} (line {physical_line}): {e}"
                ctx.record_validation_error(
                    row=raw_row,
                    error=error_msg,
                    schema_mode="parse",
                    destination=self._on_validation_failure,
                )
                if self._on_validation_failure != "discard":
                    yield SourceRow.quarantined(
                        row=raw_row,
                        error=error_msg,
                        destination=self._on_validation_failure,
                        source_row_index=skip_idx,
                    )
                return  # Don't continue with corrupted parser state

        def next_nonblank_record() -> list[str] | None:
            """Return the next nonblank CSV record, or None at end of file.

            csv.reader yields [] for blank physical lines. We apply the same
            skip rule before header discovery and during data iteration so a
            leading blank line cannot become a zero-column header.

            Returns None when the reader is exhausted (end-of-file). We use the
            ``next(reader, None)`` sentinel form rather than catching
            StopIteration: the StopIteration here is an iteration-protocol
            signal (normal EOF), not a Tier-3 data error to record. csv.Error
            (malformed external CSV) still propagates — the ``None`` default
            only suppresses StopIteration — so the boundary catches below still
            see and quarantine genuine parse failures.
            """
            while True:
                values = next(reader, None)
                if values is None:
                    return None  # End of file
                if values:
                    return values

        # Determine headers based on config
        if self._columns is not None:
            # Headerless mode - use explicit columns
            raw_headers = None
        else:
            # Read header row from file
            try:
                raw_headers = next_nonblank_record()
            except csv.Error as e:
                # Header parse failure at source boundary (Tier 3): record and quarantine/discard
                physical_line = reader.line_num if reader.line_num > 0 else self._skip_rows + 1
                raw_row = {
                    "file_path": str(self._path),
                    "__line_number__": physical_line,
                    "__raw_line__": "(unparseable CSV header)",
                }
                error_msg = f"CSV parse error at line {physical_line}: {e}"

                ctx.record_validation_error(
                    row=raw_row,
                    error=error_msg,
                    schema_mode="parse",
                    destination=self._on_validation_failure,
                )

                if self._on_validation_failure != "discard":
                    yield SourceRow.quarantined(
                        row=raw_row,
                        error=error_msg,
                        destination=self._on_validation_failure,
                        source_row_index=0,
                    )
                return

            if raw_headers is None:
                # File exhausted after skip_rows — no header row remains.
                # (next_nonblank_record() returns None at EOF.) This is distinct
                # from headerless mode, which set raw_headers=None above without
                # reading the file; here we are in the headered branch, so None
                # means the file ran out of content before a header appeared.
                # Record so the audit trail shows skip_rows consumed all content.
                if self._skip_rows > 0:
                    error_msg = (
                        f"CSV file has no header row after skipping {self._skip_rows} row(s); skip_rows may exceed available content"
                    )
                    ctx.record_validation_error(
                        row={
                            "file_path": str(self._path),
                            "skip_rows": self._skip_rows,
                        },
                        error=error_msg,
                        schema_mode="parse",
                        destination=self._on_validation_failure,
                    )
                return
        # Resolve field names (normalization + mapping).
        # External-header faults (normalization collision, empty/duplicate headers) are
        # Tier 3 (the source's own header bytes are bad): record + quarantine/discard
        # like a malformed data row — a collision means no rows are parseable. Config
        # faults (a bad field_mapping) raise plain ValueError and crash; they are ours.
        try:
            self._field_resolution = resolve_field_names(
                raw_headers=raw_headers,
                field_mapping=self._field_mapping,
                columns=self._columns,
            )
        except UnencodableHeaderError:
            # The single file header supplies the original spelling for every row.
            raise
        except ExternalHeaderError as e:
            # ExternalHeaderError is only raised on the normalization path, which
            # resolve_field_names takes exclusively when raw_headers is not None.
            assert raw_headers is not None, "ExternalHeaderError implies raw_headers was present"
            raw_row = {
                "file_path": str(self._path),
                "__raw_line__": self._delimiter.join(raw_headers),
            }
            error_msg = f"CSV header could not be resolved: {e}"
            ctx.record_validation_error(
                row=raw_row,
                error=error_msg,
                schema_mode="parse",
                destination=self._on_validation_failure,
            )
            if self._on_validation_failure != "discard":
                yield SourceRow.quarantined(
                    row=raw_row,
                    error=error_msg,
                    destination=self._on_validation_failure,
                    source_row_index=0,
                )
            return
        headers = self._field_resolution.final_headers
        expected_count = len(headers)

        # Create initial contract with field resolution
        initial_contract = create_contract_from_config(
            self._schema_config,
            field_resolution=self._field_resolution.resolution_mapping,
        )
        self._contract_builder = ContractBuilder(initial_contract)
        # Width is a file-level property: every row of an over-wide file would
        # exceed the inference cap, so refuse at header read, before any row
        # (valid or quarantined) is yielded and then abandoned.
        self._contract_builder.refuse_uninferable_width(
            headers,
            subject="CSV header" if raw_headers is not None else "CSV columns",
        )

        # Track whether first valid row has been processed (for type inference)
        first_valid_row_processed = False

        # Process data rows with manual iteration to catch csv.Error per row
        row_num = 0  # Logical row number (data rows only)
        while True:
            try:
                # Try to read next row - csv.Error raised here for malformed rows.
                # next_nonblank_record() returns None at EOF (iteration-protocol
                # signal, not a Tier-3 data error); csv.Error still propagates.
                values = next_nonblank_record()
            except UnicodeDecodeError as e:
                # Decode failure while reading the next data row. At this point
                # row_num counts data rows already emitted/quarantined, so it is
                # also the correct zero-based SourceRow identity for this failed
                # next row.
                source_row_index = row_num
                physical_line = reader.line_num + 1 if reader.line_num > 0 else self._skip_rows + 1
                raw_row = {
                    "file_path": str(self._path),
                    "__encoding__": self._encoding,
                    "__line_number__": physical_line,
                    "__row_number__": source_row_index + 1,
                }
                error_msg = f"CSV decode error (encoding '{self._encoding}') at line {physical_line}: {e}"
                ctx.record_validation_error(
                    row=raw_row,
                    error=error_msg,
                    schema_mode="parse",
                    destination=self._on_validation_failure,
                )
                if self._on_validation_failure != "discard":
                    yield SourceRow.quarantined(
                        row=raw_row,
                        error=error_msg,
                        destination=self._on_validation_failure,
                        source_row_index=source_row_index,
                    )
                return
            except csv.Error as e:
                # CSV parsing error (bad quoting, unmatched quotes, etc.)
                # CRITICAL: csv.Error can leave the parser in a corrupted state where
                # subsequent next() calls skip, merge, or misattribute rows.  The
                # skip_rows path already stops on csv.Error for this reason (see above).
                # We must do the same here — record the failure and stop processing.
                row_num += 1
                physical_line = reader.line_num
                raw_row = {
                    "__raw_line__": "(unparseable due to csv.Error)",
                    "__line_number__": physical_line,
                    "__row_number__": row_num,
                }
                error_msg = (
                    f"CSV parse error at line {physical_line}: {e}. "
                    f"Stopping file processing — csv.Error can corrupt parser state, "
                    f"making subsequent rows untrustworthy."
                )

                ctx.record_validation_error(
                    row=raw_row,
                    error=error_msg,
                    schema_mode="parse",
                    destination=self._on_validation_failure,
                )

                if self._on_validation_failure != "discard":
                    yield SourceRow.quarantined(
                        row=raw_row,
                        error=error_msg,
                        destination=self._on_validation_failure,
                        source_row_index=row_num - 1,
                    )
                return  # Don't continue with corrupted parser state

            if values is None:
                break  # End of file

            row_num += 1
            # reader.line_num tracks physical file line position (including multiline fields)
            physical_line = reader.line_num

            # Column count validation - quarantine malformed rows in both header and headerless modes
            # Per Three-Tier Trust Model: source data is Tier 3 (zero trust), quarantine bad rows
            if len(values) != expected_count:
                raw_row = {
                    "__raw_line__": self._delimiter.join(values),
                    "__line_number__": physical_line,
                    "__row_number__": row_num,
                }
                error_msg = f"CSV parse error at line {physical_line}: expected {expected_count} fields, got {len(values)}"

                ctx.record_validation_error(
                    row=raw_row,
                    error=error_msg,
                    schema_mode="parse",
                    destination=self._on_validation_failure,
                )

                if self._on_validation_failure != "discard":
                    yield SourceRow.quarantined(
                        row=raw_row,
                        error=error_msg,
                        destination=self._on_validation_failure,
                        source_row_index=row_num - 1,
                    )
                continue

            # Build row dict
            row = dict(zip(headers, values, strict=False))

            # Validate row against schema
            try:
                validated = self._schema_class.model_validate(row)

                # The contract enforces inferred types: pydantic extra="allow"
                # accepts any type for extras. Inference from the first valid
                # row is committed only once that row passes this check.
                try:
                    admitted = admit_source_row(
                        validated,
                        schema_config=self._schema_config,
                        builder=self._contract_builder,
                        contract=self.get_schema_contract(),
                        resolution=self._field_resolution,
                        infer_sparse=False,
                        source_row_index=row_num - 1,
                    )
                except ContractRowRejected as exc:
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
                            header_contract=self._field_resolution.quarantine_headers(validated_row),
                            error=str(exc),
                            destination=self._on_validation_failure,
                            source_row_index=row_num - 1,
                        )
                    continue
                self._contract_builder = admitted.builder
                self.set_schema_contract(admitted.contract)
                first_valid_row_processed = True

                yield admitted.source_row
            except ValidationError as e:
                # Input-free text: str(e) echoes the offending Tier-3 value
                # into audit surfaces (elspeth-a300402c58).
                error_text = safe_validation_error_text(e, self._schema_class)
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
                        header_contract=self._field_resolution.quarantine_headers(row),
                        destination=self._on_validation_failure,
                        source_row_index=row_num - 1,
                    )

        # CRITICAL: Handle empty source case (all rows quarantined or no rows)
        # If no valid rows were processed, the contract is still unlocked.
        # Lock it now so downstream consumers have a consistent contract state.
        if not first_valid_row_processed and self._contract_builder is not None:
            self.set_schema_contract(self._contract_builder.contract.with_locked())

    def close(self) -> None:
        """Release resources (no-op for CSV source)."""
        pass

    def get_field_resolution(self) -> tuple[Mapping[str, str], str | None] | None:
        """Return field resolution mapping for audit trail.

        Returns the mapping from original CSV headers to final field names,
        computed during load() via mandatory field normalization or field_mapping.

        Returns:
            Tuple of (resolution_mapping, normalization_version) if field resolution
            was computed, or None if load() hasn't been called yet or no normalization
            was needed.
        """
        if self._field_resolution is None:
            return None

        return (
            self._field_resolution.resolution_mapping,
            self._field_resolution.normalization_version,
        )

    @classmethod
    def get_agent_assistance(cls, *, issue_code: str | None = None) -> PluginAssistance | None:
        if issue_code is None:
            return PluginAssistance(
                plugin_name="csv",
                issue_code=None,
                summary=(
                    "Load tabular data from a CSV file. Observed schemas preserve cells as strings; fixed and flexible "
                    "schemas coerce declared fields at the Tier-3 boundary. Malformed rows can be quarantined."
                ),
                composer_hints=(
                    ComposerHint(
                        "Use schema.mode 'observed' when no explicit runtime field contract is required; if downstream transforms require uploaded columns, prefer 'flexible' with non-optional schema.fields.",
                        frozenset(),
                    ),
                    ComposerHint(
                        "Use 'fixed' only for an explicitly required closed schema. To keep fewer columns, use a field_mapper downstream — a fixed source schema rejects extras rather than projecting them away.",
                        frozenset(),
                    ),
                    ComposerHint(
                        "Call inspect_source before declaring schema.mode: 'fixed'.",
                        frozenset({"inspect_source"}),
                    ),
                    ComposerHint(
                        "Fixed mode rejects rows that don't match; on_validation_failure routes them to quarantine or discards them with audit.",
                        frozenset(),
                    ),
                    ComposerHint(
                        "Decide whether the CSV is headered: without columns CSVSource treats the first non-skipped row as headers; for headerless data set columns=[...] so the first data row stays data. Do not copy a header row into inline source data unless it is real headered CSV.",
                        frozenset(),
                    ),
                    ComposerHint(
                        "If you have been asked to generate CSV rows yourself (the invented_source path): always emit a header row as the first non-skipped line of the generated CSV, and always leave the `columns` option unset so CSVSource treats your first row as headers.",
                        frozenset(),
                    ),
                    ComposerHint(
                        "CSV headers are normalized to lowercase identifiers at the source boundary (TicketID -> ticketid, 'User ID' -> user_id, case_study_ -> case_study). Leading/trailing underscores are stripped.",
                        frozenset(),
                    ),
                    ComposerHint(
                        "inspect_source returns raw observed_headers, runtime_headers and field_name_mapping.",
                        frozenset({"inspect_source"}),
                    ),
                    ComposerHint(
                        "Declare the runtime (normalized) header name, or preserve an identifier via field_mapping: {case_study: case_study_}. Other declared names are rejected at config time.",
                        frozenset(),
                    ),
                    ComposerHint(
                        "When generating CSV rows yourself, declare the NORMALIZED form of those generated column names in `schema.fields` (or `schema.guaranteed_fields`) — or generate already-lowercase headers. The header row, the `columns` decision, and the schema must all agree.",
                        frozenset(),
                    ),
                    ComposerHint(
                        "Never generate headerless CSV — the audit trail and downstream contracts need the header to be self-describing.",
                        frozenset(),
                    ),
                    ComposerHint(
                        "columns tells CSVSource how to parse headerless rows, but downstream DAG validation still needs a field contract.",
                        frozenset(),
                    ),
                    ComposerHint(
                        "For uploaded/path-bound CSV, an inspected header is only a sample: you must not author schema.guaranteed_fields.",
                        frozenset(),
                    ),
                    ComposerHint(
                        "Declare a flexible/fixed runtime contract with non-optional schema.fields.",
                        frozenset(),
                    ),
                    ComposerHint(
                        "In observed mode, call request_interpretation_review with affected_node_id='source' (or 'source:<name>' for a named source), "
                        "kind='source_data_contract', user_term='source_data_contract'; let the server supply the draft the user acknowledges.",
                        frozenset({"request_interpretation_review"}),
                    ),
                    ComposerHint(
                        "This review requires the intended source and demanding consumers to be saved already; it cannot review a rejected candidate or a scaffold without those consumers.",
                        frozenset({"request_interpretation_review"}),
                    ),
                    ComposerHint(
                        "For a rejected full replacement, prefer an explicit runtime contract.",
                        frozenset(),
                    ),
                    ComposerHint(
                        "Composer-authored content receives verified guarantees through source binding.",
                        frozenset(),
                    ),
                    ComposerHint(
                        "CSV source options do not have url_field; if a downstream web_scrape needs URLs, keep the URL column in the CSV schema and set url_field on the web_scrape node.",
                        frozenset(),
                    ),
                    ComposerHint(
                        "If you authored CSV rows or chose source values for this CSV, bind the exact artifact as a blob-backed source and keep the invented_source requirement the server stages on source.options.interpretation_requirements; never author that row yourself.",
                        frozenset(),
                    ),
                    ComposerHint(
                        "Then call request_interpretation_review with affected_node_id='source' (or 'source:<name>' for a named source), "
                        "kind='invented_source', the staged source's exact user_term, and let the server supply the draft; "
                        "the server uses the exact staged source draft, avoiding newline or escaping drift.",
                        frozenset({"request_interpretation_review"}),
                    ),
                    ComposerHint(
                        "For source-level interpretation reviews, source is not a transform node; do not search nodes[] for source before calling the review tool.",
                        frozenset({"request_interpretation_review"}),
                    ),
                    ComposerHint(
                        "Excel-exported CSVs are often cp1252 or have a UTF-16 BOM — verify encoding before pinning schema.",
                        frozenset(),
                    ),
                    ComposerHint(
                        "Raw CSV config in a submitted pipeline requires on_validation_failure "
                        "(a quarantine sink name or 'discard' for audited drops).",
                        frozenset(),
                    ),
                    ComposerHint(
                        "With set_source_from_blob, provide on_validation_failure for a new source or omit it "
                        "to keep the existing source's route.",
                        frozenset({"set_source_from_blob"}),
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
        # Trigger: operator/LLM declared a fixed schema without first
        # observing the actual columns. The validator can't catch this
        # because the schema is *structurally* valid — it's just likely
        # to be wrong.
        if "schema" not in config_snapshot:
            return ()
        schema = config_snapshot["schema"]
        if not isinstance(schema, Mapping):
            return ()
        if "mode" in schema and schema["mode"] == "fixed":
            return (
                ComposerHint(
                    "You declared schema.mode: 'fixed'. Did you call inspect_source first?",
                    requires_tools=frozenset({"inspect_source"}),
                ),
                ComposerHint(
                    "Fixed mode rejects nonconforming rows, including unexpected columns; "
                    "on_validation_failure selects quarantine or audited discard. It does not project columns away.",
                    requires_tools=frozenset(),
                ),
            )
        return ()
