"""Read the Composer proof prefix with the run's CSV source."""

from __future__ import annotations

import codecs
import io
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import override

from elspeth.contracts.audit import ValidationErrorSchemaMode
from elspeth.contracts.errors import ContractViolation
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.plugin_context import PluginContext, ValidationErrorToken
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.contracts.source_end import SourceNotReadToEndError
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.infrastructure.text_decoding import EscapedTextPieces, decoding_codec
from elspeth.plugins.sources.csv_source import CSVSource
from elspeth.plugins.sources.json_source import JSONSource
from elspeth.plugins.sources.text_source import TextSource
from elspeth.web.composer.state import SourceSpec

# Its last bytes decide the characters of the first record, so a cut file says nothing certain about any row.
_NOT_READABLE_IN_PARTS = "punycode"
FILE_READERS: dict[str, type[CSVSource | JSONSource | TextSource]] = {cls.name: cls for cls in (CSVSource, JSONSource, TextSource)}
READ_SETTINGS = frozenset({"encoding", "delimiter", "skip_rows", "columns", "format", "data_key", "skip_blank_lines", "strip_whitespace"})
type _ReadSettingValue = str | int | bool | list[str] | None


def source_read_settings(source: SourceSpec) -> tuple[tuple[str, _ReadSettingValue], ...]:
    """Return the settings that decide which rows a file gives, as the reader resolves them."""
    if source.plugin not in FILE_READERS:
        return ()
    config = {k: deep_thaw(v) for k, v in source.options.items() if k in READ_SETTINGS or k in {"path", "column"}}
    config.update(schema={"mode": "observed"}, on_validation_failure="discard")
    settings = FILE_READERS[source.plugin].config_model.model_validate(config).model_dump(include=set(READ_SETTINGS))
    settings["encoding"] = codecs.lookup(decoding_codec(settings["encoding"])).name
    if "format" in settings and settings["format"] is None:
        with closing(JSONSource(config)) as reader:
            settings["format"] = reader._format
    return tuple(sorted(settings.items()))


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


def source_card_summary(source: SourceSpec, draft: str) -> str:
    filename = Path(source.options["path"]).name.removeprefix(f"{source.options['blob_ref']}_")
    count = count_file_rows(source, filename, draft)
    if count is None:
        return f"{filename}: rows couldn't be counted"
    return f"{filename}: {count} {'row' if count == 1 else 'rows'}"


def count_file_rows(source: SourceSpec, filename: str, draft: str) -> int | None:
    """Return how many rows the source reads from this text, or nothing when it can't read it to the end."""
    from elspeth.web.composer.tools._common import _source_options_for_prevalidation

    config = deep_thaw(_source_options_for_prevalidation(source.options))
    try:
        with TemporaryDirectory() as directory:
            copy = Path(directory) / f"review{Path(filename).suffix}"
            copy.write_bytes(draft.encode("utf-8"))
            with closing(FILE_READERS[source.plugin]({**config, "path": str(copy), "on_validation_failure": "count"})) as reader:
                return sum(1 for _ in reader.load(_SampleContext(run_id="preview", config={}, node_id="source")))
    except (PluginConfigError, SourceNotReadToEndError, ValueError, OSError):
        return None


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
