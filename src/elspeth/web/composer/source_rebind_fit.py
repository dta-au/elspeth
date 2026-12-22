"""Whether the options a source rebind keeps can read the new file.

``set_source_from_blob`` keeps a source's stored options when the call omits
them. This module reads the new file's bounded sample the way those options
would and names the settings that do not fit. It reports; it never proposes a
value. No column name or cell leaves this module.
"""

from __future__ import annotations

import codecs
from collections.abc import Sequence
from dataclasses import dataclass

from elspeth.contracts.schema import SchemaConfig
from elspeth.plugins.infrastructure.config_base import declared_source_schema_field_names
from elspeth.plugins.infrastructure.text_decoding import BYTE_ESCAPE_ERRORS, contains_escaped_bytes
from elspeth.plugins.sources.csv_source import CSVSourceConfig
from elspeth.plugins.sources.field_normalization import FieldMappingCollisionError, resolve_field_names
from elspeth.plugins.sources.json_source import JSONSourceConfig
from elspeth.web.composer.source_inspection import (
    ConfiguredJsonInspection,
    SourceInspectionFacts,
    decode_leading_text,
    delimiter_for_filename,
    inspect_csv_source_content,
    inspect_json_source_content,
)


@dataclass(frozen=True, slots=True)
class RebindFit:
    """``misfits`` names config settings; ``checked`` is False when the sample does not show whether they all fit."""

    checked: bool
    misfits: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class FileSample:
    """The bounded start of a stored file and the record facts needed to read it."""

    content: bytes
    filename: str
    mime_type: str
    size_bytes: int


_UNCHECKED = RebindFit(checked=False)
_FITS = RebindFit(checked=True)


def _schema_fits(schema: SchemaConfig, rows: Sequence[frozenset[str]]) -> bool:
    """Whether rows with these field names can satisfy the declared fields.

    A CSV header is one row. JSON records may differ, so a field counts as
    present when any sampled record has it, and undeclared fields break a fixed
    schema only when every sampled record has one.
    """
    present = frozenset[str]().union(*rows)
    fields = schema.fields or ()
    needed = {field.name for field in fields if field.required}
    needed.update(schema.guaranteed_fields or (), schema.required_fields or ())
    if not needed <= present:
        return False
    declared = frozenset(declared_source_schema_field_names(schema))
    if declared and not declared & present:
        return False
    return schema.mode != "fixed" or any(row <= declared for row in rows)


def _names_a_field(schema: SchemaConfig) -> bool:
    return bool(schema.fields or schema.guaranteed_fields or schema.required_fields)


def _encoding_shown(encoding: str, sample: FileSample) -> bool:
    """Whether the sample can be read in this encoding, and only a right one reads it like this.

    A single-byte encoding reads any file, so its reading proves something only
    while the text is ASCII. UTF-8 refuses the text of other encodings.
    """
    complete = len(sample.content) == sample.size_bytes
    text = decode_leading_text(sample.content, encoding, complete=complete, errors=BYTE_ESCAPE_ERRORS)
    if contains_escaped_bytes(text):
        return False
    return text.isascii() or codecs.lookup(encoding).name in ("utf-8", "utf-8-sig")


def csv_rebind_fit(config: CSVSourceConfig, sample: FileSample) -> RebindFit:
    """Check kept CSV settings against the new file's header, or its first record when ``columns`` is set."""
    usual_delimiter = delimiter_for_filename(sample.filename) or ","

    def read(delimiter: str, *, skip_rows: int = config.skip_rows, columns: tuple[str, ...] | None = None) -> SourceInspectionFacts:
        return inspect_csv_source_content(
            content=sample.content,
            filename=sample.filename,
            mime_type=sample.mime_type,
            delimiter=delimiter,
            skip_rows=skip_rows,
            columns=columns,
            encoding=config.encoding,
            total_size_bytes=sample.size_bytes,
        )

    kept = read(config.delimiter)
    usual = read(usual_delimiter)
    if kept.observed_headers is None:
        # Nothing is left to read. Only a kept skip_rows can hide a header that is there.
        hidden = config.skip_rows > 0 and read(config.delimiter, skip_rows=0).runtime_headers is not None
        return RebindFit(checked=True, misfits=("skip_rows",)) if hidden else _UNCHECKED
    if config.columns is not None:
        columns = tuple(config.columns)
        if read(config.delimiter, columns=columns).sample_row_count == 0:
            return _UNCHECKED
        return _headerless_fit(columns, kept=kept, usual=usual)

    def fits(names: Sequence[str]) -> bool:
        mapped, _mapping_fits = _mapped_names(names, config.field_mapping)
        return _schema_fits(config.schema_config, (mapped,))

    names = kept.runtime_headers
    misfits: list[str] = []
    if len(kept.observed_headers) == 1 and usual.runtime_headers is not None and len(usual.runtime_headers) > 1:
        declared = declared_source_schema_field_names(config.schema_config)
        if not (declared and names is not None and fits(names)):
            misfits.append("delimiter")
            names = usual.runtime_headers
    if names is None:
        return _UNCHECKED
    if not fits(names) and config.skip_rows:
        first = read(usual_delimiter if misfits else config.delimiter, skip_rows=0).runtime_headers
        if first is not None and fits(first):
            misfits.append("skip_rows")
            names = first
    _mapped, mapping_fits = _mapped_names(names, config.field_mapping)
    if not mapping_fits:
        misfits.append("field_mapping")
    if not fits(names):
        misfits.append("schema")
    if misfits:
        return RebindFit(checked=True, misfits=tuple(misfits))
    # With no column named by the options, the line read may be data (skip_rows) or a line that was never split.
    named = bool(config.field_mapping) or _names_a_field(config.schema_config)
    if not named and (config.skip_rows or len(names) == 1):
        return _UNCHECKED
    return _FITS if _encoding_shown(config.encoding, sample) else _UNCHECKED


def _headerless_fit(columns: tuple[str, ...], *, kept: SourceInspectionFacts, usual: SourceInspectionFacts) -> RebindFit:
    if kept.runtime_headers is not None and set(kept.runtime_headers) == set(columns):
        return RebindFit(checked=True, misfits=("columns",))  # the file has a header row, which would be read as data
    if kept.observed_headers is not None and len(kept.observed_headers) == len(columns):
        return _UNCHECKED  # the width fits; no file shows whether its first line is a header or its columns moved
    if usual.observed_headers is not None and len(usual.observed_headers) == len(columns):
        return RebindFit(checked=True, misfits=("delimiter",))
    return RebindFit(checked=True, misfits=("columns",))


def _mapped_names(names: Sequence[str], field_mapping: dict[str, str] | None) -> tuple[frozenset[str], bool]:
    """Names after the mapping entries that apply, and whether the whole mapping applies as the source needs."""
    try:
        applied = resolve_field_names(raw_headers=None, columns=list(names), field_mapping=field_mapping, require_all_mapping_keys=False)
    except FieldMappingCollisionError:
        return frozenset(names), False
    return frozenset(applied.final_headers), not field_mapping or field_mapping.keys() <= set(names)


def json_rebind_fit(config: JSONSourceConfig, sample: FileSample) -> RebindFit:
    """Check kept JSON settings against the keys of the sampled records."""

    def read(read_config: JSONSourceConfig) -> ConfiguredJsonInspection:
        return inspect_json_source_content(
            content=sample.content,
            filename=sample.filename,
            mime_type=sample.mime_type,
            config=read_config,
            total_size_bytes=sample.size_bytes,
            leading_records=True,
        )

    def rows(inspection: ConfiguredJsonInspection) -> tuple[frozenset[str], ...]:
        return tuple(frozenset(fields) for fields in inspection.row_fields if fields is not None)

    try:
        records = rows(read(config))
        if not records:
            hidden = config.data_key is not None and bool(rows(read(config.model_copy(update={"data_key": None}))))
            return RebindFit(checked=True, misfits=("data_key",)) if hidden else _UNCHECKED
    except FieldMappingCollisionError:
        return RebindFit(checked=True, misfits=("field_mapping",))
    if not _schema_fits(config.schema_config, records):
        return RebindFit(checked=True, misfits=("schema",))
    return _FITS if _encoding_shown(config.encoding, sample) else _UNCHECKED
