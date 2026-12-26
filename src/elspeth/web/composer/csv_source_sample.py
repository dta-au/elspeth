"""Read the Composer proof prefix with the run's CSV source."""

from __future__ import annotations

import codecs
import io
from typing import override

from elspeth.contracts.audit import ValidationErrorSchemaMode
from elspeth.contracts.errors import ContractViolation
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.plugin_context import PluginContext, ValidationErrorToken
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.infrastructure.text_decoding import decoding_codec
from elspeth.plugins.sources.csv_source import CSVSource, _iter_decoded_text
from elspeth.web.composer.state import SourceSpec

# Its last bytes decide the characters of the first record, so a cut file says nothing certain about any row.
_NOT_READABLE_IN_PARTS = "punycode"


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
        return ValidationErrorToken(row_id="sample", node_id="source", destination=destination)


def sample_csv_source(source: SourceSpec, *, content: bytes, total_size_bytes: int, max_rows: int = 100) -> tuple[PipelineRow, ...]:
    """Return valid rows from the CSV prefix, or none if the source refuses it."""
    # Importing tools initializes generation, which imports this module.
    from elspeth.web.composer.tools._common import _source_options_for_prevalidation

    config = {
        **deep_thaw(_source_options_for_prevalidation(source.options)),
        "on_validation_failure": source.on_validation_failure,
    }
    try:
        reader = CSVSource(config)
    except (PluginConfigError, ValueError):
        return ()

    prefix = content[: 8 * 1024]
    cut = total_size_bytes > len(prefix)
    if cut and codecs.lookup(reader._encoding).name == _NOT_READABLE_IN_PARTS:
        reader.close()
        return ()
    rows: list[PipelineRow] = []
    ctx = _SampleContext(run_id="preview", config={}, node_id="source")
    try:
        # load() opens the path itself, but only the verified prefix is available here.
        with _CutPrefix(prefix) if cut else io.BytesIO(prefix) as raw:
            for row in reader._load_from_file(_iter_decoded_text(raw, decoding_codec(reader._encoding)), ctx):
                if row.is_quarantined:
                    continue
                if len(rows) >= max_rows:
                    break
                rows.append(row.to_pipeline_row())
    except _PrefixExhausted:
        pass
    except ValueError:
        # Raised at the header, before any row: a bad byte there, a refused width or a mapping of no column.
        return ()
    finally:
        reader.close()
    return tuple(rows)
