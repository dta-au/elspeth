"""Read the Composer proof prefix with the run's CSV source."""

from __future__ import annotations

import codecs
import io
from dataclasses import dataclass
from typing import override

from elspeth.contracts.audit import ValidationErrorSchemaMode
from elspeth.contracts.errors import ContractViolation
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.plugin_context import PluginContext, ValidationErrorToken
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.contracts.source_end import SourceNotReadToEndError
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.infrastructure.text_decoding import EscapedTextPieces
from elspeth.plugins.sources.csv_source import CSVSource
from elspeth.web.composer.state import SourceSpec

# Its last bytes decide the characters of the first record, so a cut file says nothing certain about any row.
_NOT_READABLE_IN_PARTS = "punycode"


def can_read_csv_prefix(encoding: str, *, cut: bool) -> bool:
    return not cut or codecs.lookup(encoding).name != _NOT_READABLE_IN_PARTS


@dataclass(frozen=True, slots=True)
class CSVSourceSample:
    """Valid rows from the head of a file; ``is_every_row`` when the run hands on no other row."""

    rows: tuple[PipelineRow, ...]
    is_every_row: bool


class _PrefixExhausted(Exception):
    """The file continues, so the reader must not close an unfinished record."""


class _CutPrefix(io.BytesIO):
    @override
    def read(self, size: int | None = -1, /) -> bytes:
        chunk = super().read(size)
        if not chunk and size != 0:
            raise _PrefixExhausted
        return chunk


class _SampleContext(PluginContext):
    """Preview has no run audit store."""

    @override
    def record_validation_error(
        self,
        row: object,
        error: str,
        schema_mode: ValidationErrorSchemaMode,
        destination: str,
        *,
        contract_violation: ContractViolation | None = None,
    ) -> ValidationErrorToken:
        return ValidationErrorToken(row_id="sample", node_id="source", error_id="sample", destination=destination)


def sample_csv_source(source: SourceSpec, *, content: bytes, total_size_bytes: int, max_rows: int = 100) -> CSVSourceSample:
    """Return the rows the CSV source reads from the prefix; none when it refuses its options or the file."""
    refused = CSVSourceSample(rows=(), is_every_row=False)

    # Importing tools initializes generation, which imports this module.
    from elspeth.web.composer.tools._common import _source_options_for_prevalidation

    config = {
        **deep_thaw(_source_options_for_prevalidation(source.options)),
        "on_validation_failure": source.on_validation_failure,
    }
    try:
        reader = CSVSource(config)
    except (PluginConfigError, ValueError):
        return refused

    prefix = content[: 8 * 1024]
    cut = total_size_bytes > len(prefix)
    if not can_read_csv_prefix(reader._encoding, cut=cut):
        reader.close()
        return refused
    is_every_row = not cut
    rows: list[PipelineRow] = []
    ctx = _SampleContext(run_id="preview", config={}, node_id="source")
    try:
        # load() opens the path itself, but only the verified prefix is available here.
        with _CutPrefix(prefix) if cut else io.BytesIO(prefix) as raw:
            loaded = reader._load_from_file(EscapedTextPieces(raw, reader._encoding), ctx)
            while True:
                try:
                    row = next(loaded)
                except StopIteration as end:
                    # A stop carries its quarantined row instead of yielding it.
                    stop: SourceNotReadToEndError | None = end.value
                    if stop is not None and (reader.get_field_resolution() is None or stop.last_row is not None):
                        is_every_row = False
                    break
                if row.is_quarantined:
                    is_every_row = False
                elif len(rows) >= max_rows:
                    is_every_row = False
                    break
                else:
                    rows.append(row.to_pipeline_row())
    except _PrefixExhausted:
        return CSVSourceSample(rows=tuple(rows), is_every_row=False)
    except ValueError:
        # Raised at the header, before any row: a refused encoding, a refused width or a mapping of no column.
        return refused
    finally:
        reader.close()
    return CSVSourceSample(rows=tuple(rows), is_every_row=is_every_row)
