"""Whether the options of a source can read the file it is bound to.

``set_source_from_blob`` keeps a source's stored options when the call omits
them. This module reads the new file's bounded sample the way those options
would and names the settings that do not fit. For a JSON ``format``, kept or
given, it also names the one that does. No column name or cell leaves this
module.
"""

from __future__ import annotations

import codecs
import csv
import io
import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Literal, final

from elspeth.contracts.schema import SchemaConfig
from elspeth.plugins.infrastructure.config_base import declared_source_schema_field_names
from elspeth.plugins.infrastructure.config_content import reject_nonfinite_constant
from elspeth.plugins.infrastructure.text_decoding import BYTE_ESCAPE_ERRORS, contains_escaped_bytes, decoding_codec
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


def encoding_fit(encoding: str, sample: FileSample) -> RebindFit:
    """Whether the sample can be read in this encoding, and only a right one reads it like this.

    A single-byte encoding reads any file, so its reading proves something only
    while the text is ASCII. UTF-8 refuses the text of other encodings.
    """
    complete = len(sample.content) == sample.size_bytes
    try:
        text = decode_leading_text(sample.content, encoding, complete=complete, errors=BYTE_ESCAPE_ERRORS)
    except UnicodeError:
        return RebindFit(checked=True, misfits=("encoding",))
    if contains_escaped_bytes(text):
        return RebindFit(checked=True, misfits=("encoding",))
    if "\0" in text:  # wider characters read as single bytes
        return _UNCHECKED
    return _FITS if text.isascii() or codecs.lookup(encoding).name in ("utf-8", "utf-8-sig") else _UNCHECKED


def shown_encoding(sample: FileSample) -> str | None:
    """The encoding the bytes themselves show: a UTF-16 mark, or text that only UTF-8 reads like this."""
    content = sample.content
    if content.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) and not content.startswith(codecs.BOM_UTF32_LE):
        return "utf-16"
    return "utf-8" if encoding_fit("utf-8", sample) == _FITS else None


def _only_the_header_splits(config: CSVSourceConfig, sample: FileSample, delimiter: str) -> bool:
    """Whether the delimiter occurs in the one column's name alone: there are records, and it splits none."""
    try:
        text = decode_leading_text(sample.content, config.encoding, complete=sample.size_bytes == len(sample.content))
        rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
    except (UnicodeError, csv.Error):
        return False
    records = [row for row in rows[config.skip_rows :] if row][1:]
    return bool(records) and all(len(row) == 1 for row in records)


def csv_rebind_fit(config: CSVSourceConfig, sample: FileSample) -> RebindFit:
    try:
        layout = _csv_layout_fit(config, sample)
    except UnicodeError:
        return RebindFit(checked=True, misfits=("encoding",))
    encoding = encoding_fit(config.encoding, sample)
    if "schema" in layout.misfits and encoding != _FITS:
        utf8 = config.model_copy(update={"encoding": "utf-8"})
        if encoding_fit("utf-8", sample) == _FITS and _csv_layout_fit(utf8, sample) == _FITS:
            return RebindFit(checked=True, misfits=("encoding",))
    if layout.misfits and encoding.misfits:
        return RebindFit(checked=True, misfits=(*layout.misfits, "encoding"))
    return encoding if layout == _FITS or (layout == _UNCHECKED and encoding.misfits) else layout


def _csv_layout_fit(config: CSVSourceConfig, sample: FileSample) -> RebindFit:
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
    header_only = config.delimiter != usual_delimiter and _only_the_header_splits(config, sample, config.delimiter)
    if (len(kept.observed_headers) == 1 or header_only) and usual.runtime_headers is not None and len(usual.runtime_headers) > 1:
        declared = declared_source_schema_field_names(config.schema_config)
        if not (declared and names is not None and fits(names)) and not _only_the_header_splits(config, sample, usual_delimiter):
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
    return _FITS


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
    encoding = encoding_fit(config.encoding, sample)
    if encoding.misfits:
        return encoding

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
    return encoding


_RECORD: Final = object()
_LEADING_LINES: Final = 20
JsonFormatMisfit = Literal["not_one_document", "one_document", "one_object", "one_object_line"]


def _json_value(text: str) -> object:
    """The value of the text with ``_RECORD`` for each object in it, or ``None`` when it is not one JSON value."""
    try:
        return json.loads(text, parse_constant=reject_nonfinite_constant, object_pairs_hook=lambda _pairs: _RECORD)
    except (ValueError, RecursionError):
        return None


@final
@dataclass(frozen=True, slots=True)
class DamagedDocument:
    """A file that is laid out as one JSON document and cannot be read as one."""

    fault: str


def _json_document(content: bytes, codec: str) -> tuple[object, str, int]:
    """``_json_value`` of the whole file; for a file that is no document, why, and where the reading stopped."""
    try:
        text, fault = content.decode(codec), ""
    except UnicodeError:
        text, fault = content.decode(codec, errors=BYTE_ESCAPE_ERRORS), "holds bytes that are not text in its encoding"
    constants: list[str] = []
    try:
        value = json.loads(text, parse_constant=constants.append, object_pairs_hook=lambda _pairs: _RECORD)
    except json.JSONDecodeError as exc:
        return None, fault or f"has a mistake at line {exc.lineno}, column {exc.colno}", exc.pos
    except (ValueError, RecursionError):
        return None, "is nested too deeply or holds too long a number", len(text)
    if constants:
        fault = fault or "holds NaN or Infinity, which JSON does not allow"
    return None if fault else value, fault, len(text)


def json_format_misfit(config: JSONSourceConfig, content: bytes, *, kept: bool = False) -> JsonFormatMisfit | DamagedDocument | None:
    """What the whole file is, when the JSON format its source will use reads no row of it, or only a part.

    The source goes by the file name when ``config.format`` is not set. JSON
    reads one document and nothing else, so it does not fit a file that is none
    but has a JSON Lines record, nor one object without ``data_key``. JSON Lines
    does not fit one document with a list of records; a damaged line costs only
    itself. The lines are the ones the JSON Lines source takes. The whole file
    is parsed only when its leading lines leave the answer open. A file whose
    first record comes after them is not recognised.

    A document with a mistake also has records on lines of their own. It opens
    with a bracket alone, or can be read as one document into its third line;
    a damaged line in front of JSON Lines cannot.
    """
    codec = decoding_codec(config.encoding, content)
    head: list[str] = []
    offset = third_line = 0
    try:
        with io.TextIOWrapper(io.BytesIO(content), encoding=codec, errors=BYTE_ESCAPE_ERRORS, newline="") as text:
            for line in text:
                if stripped := line.strip():
                    head.append(stripped)
                    if len(head) == 3:
                        third_line = offset + line.index(stripped)
                    if len(head) == _LEADING_LINES:
                        break
                offset += len(line)
    except (LookupError, UnicodeError):
        # Not a text encoding, or not the one of this file: neither format reads it.
        return None
    if not head:
        return None
    several = len(head) > 1
    if config.format == "jsonl" or (config.format is None and config.path.endswith(".jsonl")):
        if not head[0].startswith("[") and not (kept and several and head[0].startswith("{")):
            return None
        if several and _json_value(head[0]) is not None:
            return None
        document, fault, stop = _json_document(content, codec)
        if document is _RECORD:
            return "one_object"
        looks_wrapped = head[0] == "[" or 0 < third_line < stop or head[-1].endswith("]")
        if kept and fault and looks_wrapped and any(_json_value(line) is _RECORD for line in head):
            return DamagedDocument(fault)
        return "one_document" if type(document) is list and _RECORD in document else None

    has_record = several and any(line.startswith("{") and _json_value(line) is _RECORD for line in head)
    if not has_record and (config.data_key is not None or not head[0].startswith("{")):
        return None
    # After a first line that is a value of its own nothing can follow in a document.
    if several and _json_value(head[0]) is not None:
        return "not_one_document" if has_record else None
    document, fault, stop = _json_document(content, codec)
    if fault:
        if not has_record:
            return None
        return DamagedDocument(fault) if head[0] == "[" or 0 < third_line < stop else "not_one_document"
    if document is _RECORD and config.data_key is None:
        return "one_object" if several else "one_object_line"
    return None
