"""Validated, bounded primitives for the optional AWS S3 source plugin."""

from __future__ import annotations

import csv
import enum
import hashlib
import hmac
import io
import json
import math
import re
import tempfile
import time
from collections.abc import Callable, Mapping
from collections.abc import Iterator as ABCIterator
from dataclasses import dataclass
from decimal import Decimal
from types import TracebackType
from typing import Any, BinaryIO, ClassVar, Literal, Never, Protocol, Self, cast
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, JsonValue, ValidationError, field_validator, model_validator

from elspeth.contracts import CallStatus, CallType, Determinism, PluginSchema, RunMode, SourceRow
from elspeth.contracts.audit import ValidationErrorSchemaMode
from elspeth.contracts.aws_s3 import (
    S3_PRIVATE_BINDING_OPTION_NAMES,
    S3_PROFILED_AUDIT_SAFE_OPTION_NAMES,
    S3ProfiledAuditIdentity,
    s3_profiled_binding_fingerprint,
)
from elspeth.contracts.contexts import SourceContext
from elspeth.contracts.contract_builder import ContractBuilder, ContractFieldLimitExceeded, ContractRowRejected
from elspeth.contracts.enums import CallEffect
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.identifiers import validate_field_names
from elspeth.contracts.json_parser import load_source_json
from elspeth.contracts.plugin_assistance import ComposerHint, PluginAssistance
from elspeth.contracts.plugin_capabilities import WebConfigAuthority
from elspeth.contracts.safe_validation_errors import safe_validation_error_text
from elspeth.contracts.schema_contract_factory import create_contract_from_config
from elspeth.contracts.source_end import SourceNotReadToEndError
from elspeth.contracts.wire_visible_identity import reject_operator_required_placeholder_value
from elspeth.plugins.aws_s3_common import build_s3_client
from elspeth.plugins.infrastructure.base import BaseSource
from elspeth.plugins.infrastructure.config_base import (
    CSVDelimiter,
    DataPluginConfig,
    NormalizedColumnsOption,
    NormalizedFieldMappingOption,
    TextEncoding,
    declared_source_schema_field_names,
)
from elspeth.plugins.infrastructure.config_content import reject_nonfinite_constant
from elspeth.plugins.infrastructure.sample_connection_options import require_deployment_connection_value
from elspeth.plugins.infrastructure.schema_factory import create_schema_from_config
from elspeth.plugins.infrastructure.text_decoding import (
    BYTE_ESCAPE_ERRORS,
    EscapedTextPieces,
    code_unit_bytes,
    contains_escaped_bytes,
    decoding_codec,
    escaped_line_to_bytes,
    hides_line_end,
    is_misread_to_the_end,
    line_byte_codec_from_head,
)
from elspeth.plugins.sources._csv_records import CSVRecordReader, CSVSizeError
from elspeth.plugins.sources._early_end import (
    LoadedRows,
    StopEvidence,
    csv_header_names_reason,
    csv_stop_reason,
    end_early,
    header_is_the_whole_file,
    misread_reason,
    no_line_end_reason,
    record_fault,
    refuse_record,
    rest_in_last_line,
    rest_in_last_record,
    shift_damage_reason,
)
from elspeth.plugins.sources._schema_admission import admit_source_row
from elspeth.plugins.sources.field_normalization import (
    ExternalHeaderError,
    FieldMappingCollisionError,
    FieldResolution,
    check_declared_fields_reachable,
    extend_field_resolution,
    normalize_field_name,
    resolve_field_names,
)

_DOWNLOAD_CHUNK_BYTES = 64 * 1024
_SPOOL_MEMORY_BYTES = 8 * 1024 * 1024
_MAX_ETAG_BYTES = 1024
_MAX_BUCKET_CHARS = 2048
_EXAMPLE_BUCKET = "audit-input"
SAMPLE_CONNECTION_VALUES = frozenset({_EXAMPLE_BUCKET})
_MAX_KEY_BYTES = 1024
_MAX_ENDPOINT_CHARS = 2048
_MAX_REGION_CHARS = 64
_MAX_JSON_DEPTH = 64
_SAFE_ERROR_TYPE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}\Z")


class _RowSentinel(enum.Enum):
    EXHAUSTED = enum.auto()


_ROW_EXHAUSTED = _RowSentinel.EXHAUSTED


class CSVOptions(BaseModel):
    """CSV parsing options for S3 objects."""

    model_config = {"extra": "forbid", "frozen": True}

    delimiter: CSVDelimiter = ","
    has_header: bool = True
    encoding: TextEncoding = "utf-8"


class JSONOptions(BaseModel):
    """JSON and JSONL parsing options for S3 objects."""

    model_config = {"extra": "forbid", "frozen": True}

    encoding: TextEncoding = "utf-8"
    data_key: str | None = None


class AWSS3SourceConfig(DataPluginConfig):
    """Strict AWS S3 source configuration with no credential surface."""

    _plugin_component_type: ClassVar[str | None] = "source"

    bucket: str = Field(..., description="S3 bucket name or access-point identifier")
    key: str = Field(..., description="S3 object key")
    format: Literal["csv", "json", "jsonl"] = Field(default="csv", description="S3 object data format")
    csv_options: CSVOptions = Field(default_factory=CSVOptions, description="CSV parsing options")
    json_options: JSONOptions = Field(default_factory=JSONOptions, description="JSON and JSONL parsing options")
    columns: NormalizedColumnsOption = Field(default=None, description="Explicit columns for headerless CSV")
    field_mapping: NormalizedFieldMappingOption = Field(default=None, description="Overrides for normalized source fields")
    on_validation_failure: str = Field(..., description="Quarantine sink name or explicit discard")
    region_name: str | None = Field(default=None, description="AWS signing region override")
    endpoint_url: str | None = Field(default=None, description="CLI/batch-only S3-compatible HTTP endpoint", repr=False)
    max_object_bytes: int = Field(
        default=256 * 1024 * 1024,
        gt=0,
        le=1024 * 1024 * 1024,
        strict=True,
        description="Maximum S3 object bytes accepted",
    )
    max_record_chars: int = Field(
        default=1_000_000,
        gt=0,
        le=8_000_000,
        strict=True,
        description="Maximum decoded characters in one source record",
    )

    @field_validator("bucket")
    @classmethod
    def _validate_bucket(cls, value: str) -> str:
        if not value.strip() or len(value) > _MAX_BUCKET_CHARS:
            raise ValueError("bucket must be nonblank and at most 2048 characters")
        return reject_operator_required_placeholder_value(value, field_name="bucket")

    @field_validator("bucket")
    @classmethod
    def require_deployment_bucket(cls, value: str) -> str:
        return require_deployment_connection_value(value, field_name="bucket", samples=SAMPLE_CONNECTION_VALUES)

    @field_validator("key")
    @classmethod
    def _validate_key(cls, value: str) -> str:
        if not value.strip() or len(value.encode("utf-8")) > _MAX_KEY_BYTES:
            raise ValueError("key must be nonblank and at most 1024 UTF-8 bytes")
        if any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
            raise ValueError("key must not contain control characters")
        return reject_operator_required_placeholder_value(value, field_name="key")

    @field_validator("region_name")
    @classmethod
    def _validate_region(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value or len(value) > _MAX_REGION_CHARS or re.fullmatch(r"[A-Za-z0-9-]+", value) is None:
            raise ValueError("region_name must be a bounded AWS region identifier")
        return value

    @field_validator("endpoint_url")
    @classmethod
    def _validate_endpoint(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value or len(value) > _MAX_ENDPOINT_CHARS:
            raise ValueError("endpoint_url must be a bounded HTTP(S) URL")
        if any(character.isspace() or ord(character) < 0x20 or ord(character) == 0x7F for character in value):
            raise ValueError("endpoint_url must not contain whitespace or control characters")
        try:
            parsed = urlsplit(value)
            _ = parsed.port
        except ValueError as exc:
            raise ValueError("endpoint_url must be a valid HTTP(S) URL") from exc
        if parsed.scheme not in {"http", "https"} or parsed.hostname is None:
            raise ValueError("endpoint_url must be an HTTP(S) URL with a hostname")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("endpoint_url must not contain userinfo")
        if parsed.query or parsed.fragment:
            raise ValueError("endpoint_url must not contain a query or fragment")
        return value

    @field_validator("on_validation_failure")
    @classmethod
    def _validate_failure_destination(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("on_validation_failure must be a sink name or 'discard'")
        return value.strip()

    @model_validator(mode="after")
    def _validate_field_options(self) -> Self:
        if self.format != "csv" and self.columns is not None:
            raise ValueError("columns is only supported for CSV format")
        if self.format == "csv" and self.csv_options.has_header and self.columns is not None:
            raise ValueError("columns requires csv_options.has_header: false")
        if self.format == "csv" and not self.csv_options.has_header and self.columns is None:
            schema = self.schema_config
            if schema is not None and (schema.is_observed or not schema.fields):
                raise ValueError("headerless CSV requires columns or declared schema fields")
        if self.columns is not None:
            validate_field_names(self.columns, "columns")
        if self.field_mapping:
            validate_field_names(list(self.field_mapping.values()), "field_mapping values")

        # Reject declared schema names the resolution can never produce
        # (elspeth-3664e213c4). Headered CSV and JSON object keys are
        # normalized to lowercase identifiers; headerless CSV resolves the
        # explicit columns — or, absent columns, the declared schema names
        # themselves (guaranteed non-empty by the check above) — verbatim.
        declared = declared_source_schema_field_names(self.schema_config)
        if declared:
            if self.format == "csv" and not self.csv_options.has_header:
                schema_fields = self.schema_config.fields
                effective_columns = self.columns if self.columns is not None else [fd.name for fd in schema_fields or ()]
                check_declared_fields_reachable(
                    declared,
                    columns=effective_columns,
                    field_mapping=self.field_mapping,
                    header_kind="CSV headers",
                )
            else:
                check_declared_fields_reachable(
                    declared,
                    columns=None,
                    field_mapping=self.field_mapping,
                    header_kind="CSV headers" if self.format == "csv" else "JSON object keys",
                )
        return self


AWSS3SourceConfig.model_rebuild()


def _normalize_error_type(exc: Exception) -> str:
    name = type(exc).__name__
    return name if _SAFE_ERROR_TYPE.fullmatch(name) is not None else "ProviderError"


def _s3_provider_exception_types() -> tuple[type[Exception], ...]:
    """Return the declared SDK/transport failures at the optional AWS seam."""
    from botocore.exceptions import BotoCoreError, ClientError

    return (BotoCoreError, ClientError, ConnectionError, TimeoutError)


class _S3Client(Protocol):
    def head_object(self, **kwargs: Any) -> object: ...

    def get_object(self, **kwargs: Any) -> object: ...

    def close(self) -> None: ...


@dataclass(frozen=True, slots=True)
class _AdmittedS3Body:
    """The SDK response Body reduced to the two bound methods ELSPETH calls.

    Every ``read`` result is still checked (``type(chunk) is bytes``): the
    admission proves only that the methods exist and are callable.
    """

    read: Callable[[int], object]
    close: Callable[[], object]


_MISSING_BODY_MEMBER = object()


def _s3_body_member(raw_body: object, name: Literal["read", "close"]) -> object:
    """Read one member of the SDK-owned Body once; an absent member is a sentinel, never a default."""
    try:
        return getattr(raw_body, name)
    except AttributeError:
        return _MISSING_BODY_MEMBER


def _admit_s3_body(raw_body: object) -> tuple[_AdmittedS3Body | None, Callable[[], object] | None]:
    """Parse the SDK-owned Body at the boundary (ADR-032): sentinel read plus callable checks.

    Returns the admitted body, or ``None`` with the body's own callable
    ``close`` (when it has one) so the caller can release the stream it is
    rejecting.
    """
    read = _s3_body_member(raw_body, "read")
    close = _s3_body_member(raw_body, "close")
    usable_close = close if callable(close) else None
    if not callable(read) or usable_close is None:
        return None, usable_close
    return _AdmittedS3Body(read=read, close=usable_close), usable_close


class S3SourceReadError(RuntimeError):
    """Static, redacted failure to obtain an S3 object's exact bytes."""

    def __init__(
        self,
        *,
        provider_error_type: str,
        bytes_read: int = 0,
        max_object_bytes: int,
        cleanup_error_type: str | None = None,
    ) -> None:
        super().__init__("Failed to read S3 object.")
        self.provider_error_type = provider_error_type
        self.bytes_read = bytes_read
        self.max_object_bytes = max_object_bytes
        self.cleanup_error_type = cleanup_error_type


class S3ObjectSizeLimitError(S3SourceReadError):
    """An S3 object's announced or observed bytes exceed the configured cap."""

    def __init__(
        self,
        *,
        observed_bytes: int,
        limit_bytes: int,
        cleanup_error_type: str | None = None,
    ) -> None:
        RuntimeError.__init__(self, f"S3 object size {observed_bytes} bytes exceeds limit {limit_bytes} bytes.")
        self.provider_error_type = "S3ObjectSizeLimitError"
        self.bytes_read = observed_bytes
        self.max_object_bytes = limit_bytes
        self.cleanup_error_type = cleanup_error_type
        self.observed_bytes = observed_bytes
        self.limit_bytes = limit_bytes


class _DownloadedObject:
    """Exclusive owner of a rewound spooled S3 object and its safe metadata."""

    def __init__(self, handle: BinaryIO, *, size_bytes: int, content_hash: str) -> None:
        self.handle = handle
        self.size_bytes = size_bytes
        self.content_hash = content_hash
        self._closed = False

    @property
    def spool(self) -> BinaryIO:
        return self.handle

    @property
    def audit_metadata(self) -> dict[str, int | str]:
        return {"size_bytes": self.size_bytes, "content_hash": self.content_hash}

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.handle.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        self.close()


def _read_error(
    error_type: str,
    *,
    max_object_bytes: int,
    bytes_read: int = 0,
    cleanup_error_type: str | None = None,
) -> S3SourceReadError:
    return S3SourceReadError(
        provider_error_type=error_type,
        bytes_read=bytes_read,
        max_object_bytes=max_object_bytes,
        cleanup_error_type=cleanup_error_type,
    )


def _close_body(close: Callable[[], object]) -> str | None:
    try:
        close()
    except _s3_provider_exception_types() as exc:
        return _normalize_error_type(exc)
    return None


def _new_spool() -> BinaryIO:
    """Create a spool whose ownership is transferred to ``_DownloadedObject``."""
    return cast(BinaryIO, tempfile.SpooledTemporaryFile(max_size=_SPOOL_MEMORY_BYTES, mode="w+b"))


def _raise_safe(error: S3SourceReadError) -> Never:
    raise error from None


def _validated_length(response: Mapping[str, object]) -> int | None:
    if "ContentLength" not in response:
        return None
    value = response["ContentLength"]
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _valid_encoding(response: Mapping[str, object]) -> bool:
    if "ContentEncoding" not in response:
        return True
    value = response["ContentEncoding"]
    return type(value) is str and value == ""


def _validated_etag(response: Mapping[str, object]) -> str | None:
    if "ETag" not in response:
        return None
    value = response["ETag"]
    if not isinstance(value, str) or not value.strip():
        return None
    # Printable ASCII only, so every character is exactly one byte and the
    # character count is the encoded length.
    if not 1 <= len(value) <= _MAX_ETAG_BYTES:
        return None
    if any(not 0x20 <= ord(character) <= 0x7E for character in value):
        return None
    return value


def _download_s3_object(client: _S3Client, *, bucket: str, key: str, max_object_bytes: int) -> _DownloadedObject:
    """Download one immutable S3 object into a bounded spooled file."""
    head_error_type: str | None = None
    try:
        head_response = client.head_object(Bucket=bucket, Key=key)
    except _s3_provider_exception_types() as exc:
        head_error_type = _normalize_error_type(exc)
    if head_error_type is not None:
        _raise_safe(_read_error(head_error_type, max_object_bytes=max_object_bytes))
    if not isinstance(head_response, Mapping):
        _raise_safe(_read_error("InvalidS3Metadata", max_object_bytes=max_object_bytes))

    head_length = _validated_length(head_response)
    head_etag = _validated_etag(head_response)
    if head_length is None:
        _raise_safe(_read_error("InvalidS3Metadata", max_object_bytes=max_object_bytes))
    if head_etag is None or not _valid_encoding(head_response):
        _raise_safe(_read_error("InvalidS3Metadata", max_object_bytes=max_object_bytes))
    if head_length > max_object_bytes:
        _raise_safe(S3ObjectSizeLimitError(observed_bytes=head_length, limit_bytes=max_object_bytes))

    get_error_type: str | None = None
    try:
        get_response = client.get_object(Bucket=bucket, Key=key, IfMatch=head_etag)
    except _s3_provider_exception_types() as exc:
        get_error_type = _normalize_error_type(exc)
    if get_error_type is not None:
        _raise_safe(_read_error(get_error_type, max_object_bytes=max_object_bytes))
    if not isinstance(get_response, Mapping):
        _raise_safe(_read_error("InvalidS3Metadata", max_object_bytes=max_object_bytes))

    if "Body" not in get_response:
        _raise_safe(_read_error("InvalidS3Body", max_object_bytes=max_object_bytes))
    body, raw_close = _admit_s3_body(get_response["Body"])
    if body is None:
        interface_error = _read_error("InvalidS3Body", max_object_bytes=max_object_bytes)
        if raw_close is not None:
            interface_error.cleanup_error_type = _close_body(raw_close)
        _raise_safe(interface_error)

    get_length = _validated_length(get_response)
    validation_error: S3SourceReadError | None = None
    if get_length is None or not _valid_encoding(get_response):
        validation_error = _read_error("InvalidS3Metadata", max_object_bytes=max_object_bytes)
    elif get_length > max_object_bytes:
        validation_error = S3ObjectSizeLimitError(observed_bytes=get_length, limit_bytes=max_object_bytes)
    elif get_length != head_length:
        validation_error = _read_error("InvalidS3Metadata", max_object_bytes=max_object_bytes)
    if validation_error is not None:
        validation_error.cleanup_error_type = _close_body(body.close)
        _raise_safe(validation_error)

    spool_created = False
    try:
        spool = _new_spool()
        spool_created = True
    finally:
        if not spool_created:
            _close_body(body.close)

    digest = hashlib.sha256()
    total = 0
    primary_error: S3SourceReadError | None = None
    body_closed = False
    transfer_spool = False
    try:
        while primary_error is None:
            try:
                chunk = body.read(_DOWNLOAD_CHUNK_BYTES)
            except _s3_provider_exception_types() as exc:
                primary_error = _read_error(
                    _normalize_error_type(exc),
                    max_object_bytes=max_object_bytes,
                    bytes_read=total,
                )
                break
            if type(chunk) is not bytes or len(chunk) > _DOWNLOAD_CHUNK_BYTES:
                primary_error = _read_error("InvalidS3Body", max_object_bytes=max_object_bytes, bytes_read=total)
                break
            if not chunk:
                break
            observed = total + len(chunk)
            if observed > max_object_bytes:
                primary_error = S3ObjectSizeLimitError(observed_bytes=observed, limit_bytes=max_object_bytes)
                break
            write_result = spool.write(chunk)
            if type(write_result) is not int or write_result != len(chunk):
                raise AssertionError("S3 private spool violated the BinaryIO.write contract")
            digest.update(chunk)
            total = observed

        try:
            cleanup_error_type = _close_body(body.close)
        except Exception as exc:
            if primary_error is None:
                raise
            cleanup_error_type = _normalize_error_type(exc)
        finally:
            body_closed = True
        if primary_error is None and total != head_length:
            primary_error = _read_error("S3ContentLengthMismatch", max_object_bytes=max_object_bytes, bytes_read=total)
        if primary_error is None and cleanup_error_type is not None:
            primary_error = _read_error(cleanup_error_type, max_object_bytes=max_object_bytes, bytes_read=total)
        elif primary_error is not None:
            primary_error.cleanup_error_type = cleanup_error_type

        if primary_error is not None:
            _raise_safe(primary_error)

        spool.seek(0)
        transfer_spool = True
        return _DownloadedObject(spool, size_bytes=total, content_hash=digest.hexdigest())
    finally:
        if not body_closed:
            _close_body(body.close)
        if not transfer_spool:
            spool.close()


class _RecordLimitExceeded(ValueError):
    """A decoded parser record exceeded its configured character cap."""


class _JSONBoundaryError(ValueError):
    """A JSON document violated a bounded structural parsing rule."""


class _BoundedDecodedLineIterator:
    """Yield physical lines while bounding each logical parser record."""

    def __init__(self, stream: io.TextIOWrapper, max_record_chars: int) -> None:
        self._stream = stream
        self._max_record_chars = max_record_chars
        self._logical_chars = 0
        self._pending_terminator_chars = 0
        self._last_read_ended_line = True
        self._last_read_ended_cr = False
        # Whether the line skipped last hides a line end (see ``hides_line_end``).
        self.skipped_line_end = False
        self.skipped_undecodable = False

    def _readline(self, limit: int) -> str:
        """Read one bounded physical line, treating CR+LF as one terminator.

        ``readline(limit)`` can stop between the CR and LF of a CRLF when the
        limit falls there. The lone LF that the next read returns completes
        that terminator; it is not an empty line, so it is consumed here
        rather than advancing the caller's line count.
        """
        line = self._stream.readline(limit)
        if self._last_read_ended_cr and line == "\n":
            if self._pending_terminator_chars:
                self._pending_terminator_chars += 1
            line = self._stream.readline(limit)
        self._last_read_ended_cr = line.endswith("\r")
        return line

    def __iter__(self) -> Self:
        return self

    def __next__(self) -> str:
        # Defer the previous physical terminator until another physical line
        # proves it was embedded in this logical CSV record. finish_record()
        # drops the final framing terminator for both CSV and JSONL.
        line = self._readline(self._max_record_chars + 1)
        if line == "":
            raise StopIteration
        self._logical_chars += self._pending_terminator_chars
        self._pending_terminator_chars = 0
        self._last_read_ended_line = line.endswith(("\n", "\r"))
        if line.endswith("\r\n"):
            content_chars, self._pending_terminator_chars = len(line) - 2, 2
        elif self._last_read_ended_line:
            content_chars, self._pending_terminator_chars = len(line) - 1, 1
        else:
            content_chars = len(line)
        self._logical_chars += content_chars
        if self._logical_chars > self._max_record_chars:
            self.skipped_line_end = hides_line_end(line)
            self.skipped_undecodable = contains_escaped_bytes(line)
            raise _RecordLimitExceeded("decoded record exceeds configured character limit")
        return line

    def finish_record(self) -> None:
        self._logical_chars = 0
        self._pending_terminator_chars = 0

    def skip_rest_of_line(self) -> bool:
        """Discard the unread remainder of an oversized physical line; say whether the text ended with it.

        Reads in chunks bounded by the record limit so an oversized line is
        never held in memory whole, then resets the record budget so the next
        physical line starts a fresh record. Only valid for newline-framed
        formats (JSONL); CSV records may span lines.
        """
        while not self._last_read_ended_line:
            chunk = self._readline(self._max_record_chars + 1)
            if chunk == "":
                break
            self.skipped_line_end = self.skipped_line_end or hides_line_end(chunk)
            self.skipped_undecodable = self.skipped_undecodable or contains_escaped_bytes(chunk)
            self._last_read_ended_line = chunk.endswith(("\n", "\r"))
        text_ended = not self._last_read_ended_line
        self._last_read_ended_line = True
        self.finish_record()
        return text_ended


class _BoundedJSONTokenReader:
    """Bound ijson reads and reject oversized lexical tokens before release."""

    def __init__(self, stream: io.TextIOWrapper, max_token_chars: int) -> None:
        self._stream = stream
        self._max_token_chars = max_token_chars
        self._in_string = False
        self._escape = False
        self._unicode_escape_remaining = 0
        self._token_chars = 0
        self._in_primitive = False

    def read(self, size: int = -1) -> bytes:
        if size == 0:
            return b""
        bounded_size = _DOWNLOAD_CHUNK_BYTES if size < 0 else min(size, _DOWNLOAD_CHUNK_BYTES)
        # ijson's stable binary-reader contract expects UTF-8 bytes. Decode the
        # configured source codec first, scan decoded tokens, then re-encode.
        # Four is the maximum UTF-8 byte width of one Unicode scalar.
        decoded_size = max(1, bounded_size // 4)
        chunk = self._stream.read(decoded_size)
        self._scan(chunk)
        return chunk.encode("utf-8")

    def _increment_token(self) -> None:
        self._token_chars += 1
        if self._token_chars > self._max_token_chars:
            raise _RecordLimitExceeded("JSON token exceeds configured character limit")

    def _scan(self, chunk: str) -> None:
        for character in chunk:
            if self._in_string:
                if self._unicode_escape_remaining:
                    self._unicode_escape_remaining -= 1
                    if self._unicode_escape_remaining == 0:
                        self._increment_token()
                    continue
                if self._escape:
                    self._escape = False
                    if character == "u":
                        self._unicode_escape_remaining = 4
                    else:
                        self._increment_token()
                    continue
                if character == "\\":
                    self._escape = True
                elif character == '"':
                    self._in_string = False
                    self._token_chars = 0
                else:
                    self._increment_token()
                continue

            if self._in_primitive:
                if character.isspace() or character in ",]}:":
                    self._in_primitive = False
                    self._token_chars = 0
                else:
                    self._increment_token()
                    continue

            if character == '"':
                self._in_string = True
                self._token_chars = 0
            elif not character.isspace() and character not in "[]{}:,":
                self._in_primitive = True
                self._token_chars = 0
                self._increment_token()


def _checked_json_events(events: ABCIterator[tuple[str, Any]]) -> ABCIterator[tuple[str, Any]]:
    names: list[set[str]] = []
    for event, value in events:
        if event == "start_map":
            names.append(set())
        elif event == "end_map":
            names.pop()
        elif event == "map_key":
            if value in names[-1]:
                raise _JSONBoundaryError("A JSON key appears twice in one object")
            names[-1].add(value)
        yield event, value


def _next_json_event(events: ABCIterator[tuple[str, Any]]) -> tuple[str, Any]:
    try:
        return next(events)
    except StopIteration:
        raise _JSONBoundaryError("JSON document ended before its structure completed") from None


def _budget_add(budget: list[int], amount: int, limit: int) -> None:
    budget[0] += amount
    if budget[0] > limit:
        raise _RecordLimitExceeded("JSON item exceeds configured character limit")


def _normalize_json_scalar(value: Any) -> Any:
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise _JSONBoundaryError("JSON number must be finite")
        converted = float(value)
        if not math.isfinite(converted):
            raise _JSONBoundaryError("JSON number cannot be represented as a finite float")
        return converted
    if isinstance(value, float) and not math.isfinite(value):
        raise _JSONBoundaryError("JSON number must be finite")
    return value


def _rendered_json_cost(value: Any) -> int:
    try:
        return len(json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
    except (TypeError, ValueError) as exc:
        raise _JSONBoundaryError("JSON value cannot be represented safely") from exc


def _new_json_object() -> dict[str, Any]:
    return {}


def _new_json_array() -> list[Any]:
    return []


def _build_json_value(
    first_event: tuple[str, Any],
    events: ABCIterator[tuple[str, Any]],
    *,
    max_record_chars: int,
    budget: list[int],
    depth: int = 0,
) -> Any:
    event, value = first_event
    if event in {"string", "number", "boolean", "null"}:
        normalized = _normalize_json_scalar(value)
        _budget_add(budget, _rendered_json_cost(normalized), max_record_chars)
        return normalized

    if event == "start_map":
        if depth >= _MAX_JSON_DEPTH:
            raise _JSONBoundaryError("JSON nesting exceeds configured depth")
        # Reserve both delimiters before retaining any member. Each member then
        # reserves its optional comma, rendered key (including quotes/escapes),
        # and colon before its value is constructed or stored.
        _budget_add(budget, 2, max_record_chars)
        result = _new_json_object()
        first_member = True
        while True:
            key_event, key = _next_json_event(events)
            if key_event == "end_map":
                return result
            if key_event != "map_key" or not isinstance(key, str):
                raise _JSONBoundaryError("JSON object structure is invalid")
            member_syntax_cost = (0 if first_member else 1) + _rendered_json_cost(key) + 1
            _budget_add(budget, member_syntax_cost, max_record_chars)
            value_event = _next_json_event(events)
            built = _build_json_value(
                value_event,
                events,
                max_record_chars=max_record_chars,
                budget=budget,
                depth=depth + 1,
            )
            result[key] = built
            first_member = False

    if event == "start_array":
        if depth >= _MAX_JSON_DEPTH:
            raise _JSONBoundaryError("JSON nesting exceeds configured depth")
        # Reserve both delimiters before retaining any item. Commas are charged
        # before constructing the following item.
        _budget_add(budget, 2, max_record_chars)
        result_list = _new_json_array()
        first_item = True
        while True:
            item_event = _next_json_event(events)
            if item_event[0] == "end_array":
                return result_list
            if not first_item:
                _budget_add(budget, 1, max_record_chars)
            built_item = _build_json_value(
                item_event,
                events,
                max_record_chars=max_record_chars,
                budget=budget,
                depth=depth + 1,
            )
            result_list.append(built_item)
            first_item = False

    raise _JSONBoundaryError("JSON value structure is invalid")


def _skip_json_value(first_event: tuple[str, Any], events: ABCIterator[tuple[str, Any]], *, depth: int = 0) -> None:
    event, _value = first_event
    if event in {"string", "number", "boolean", "null"}:
        return
    if event not in {"start_map", "start_array"}:
        raise _JSONBoundaryError("JSON value structure is invalid")
    if depth >= _MAX_JSON_DEPTH:
        raise _JSONBoundaryError("JSON nesting exceeds configured depth")
    end_event = "end_map" if event == "start_map" else "end_array"
    while True:
        child = _next_json_event(events)
        if child[0] == end_event:
            return
        if event == "start_map":
            if child[0] != "map_key":
                raise _JSONBoundaryError("JSON object structure is invalid")
            child = _next_json_event(events)
        _skip_json_value(child, events, depth=depth + 1)


def _iter_json_array_items(
    events: ABCIterator[tuple[str, Any]],
    *,
    max_record_chars: int,
) -> ABCIterator[Any]:
    while True:
        event = _next_json_event(events)
        if event[0] == "end_array":
            return
        budget = [0]
        item = _build_json_value(event, events, max_record_chars=max_record_chars, budget=budget)
        try:
            rendered = json.dumps(item, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        except (TypeError, ValueError) as exc:
            raise _JSONBoundaryError("JSON item cannot be represented safely") from exc
        if len(rendered) > max_record_chars:
            raise _RecordLimitExceeded("JSON item exceeds configured character limit")
        yield item


def _iter_selected_json_items(
    events: ABCIterator[tuple[str, Any]],
    *,
    data_key: str | None,
    max_record_chars: int,
) -> ABCIterator[Any]:
    root_event = _next_json_event(events)
    if data_key is None:
        if root_event[0] != "start_array":
            raise _JSONBoundaryError("JSON root must be an array")
        yield from _iter_json_array_items(events, max_record_chars=max_record_chars)
    else:
        if root_event[0] != "start_map":
            raise _JSONBoundaryError("JSON root must be an object when data_key is configured")
        found = False
        while True:
            key_event, key = _next_json_event(events)
            if key_event == "end_map":
                break
            if key_event != "map_key" or not isinstance(key, str):
                raise _JSONBoundaryError("JSON object structure is invalid")
            value_event = _next_json_event(events)
            if key == data_key:
                found = True
                if value_event[0] != "start_array":
                    raise _JSONBoundaryError("JSON data_key must contain an array")
                yield from _iter_json_array_items(events, max_record_chars=max_record_chars)
            else:
                _skip_json_value(value_event, events)
        if not found:
            raise _JSONBoundaryError("JSON data_key was not found")

    if next(events, None) is not None:
        raise _JSONBoundaryError("JSON document contains trailing data")


def _record_download_call(
    ctx: SourceContext,
    *,
    status: CallStatus,
    audit_identity: dict[str, str],
    latency_ms: float,
    response_data: dict[str, Any] | None = None,
    error_data: dict[str, Any] | None = None,
) -> None:
    request_data = {"operation": "read_object", **audit_identity}
    call = ctx.record_call(
        effect_class=CallEffect.READS,
        call_type=CallType.HTTP,
        status=status,
        request_data=request_data,
        response_data=response_data,
        error=error_data,
        latency_ms=latency_ms,
        provider="aws_s3",
    )
    if ctx.run_mode is RunMode.VERIFY:
        session = ctx.call_mode_session
        if session is None or ctx.operation_id is None or call is None:
            raise AuditIntegrityError("S3 source verify call lacks audited operation and call identity")
        session.admit_verify_call(
            call_type=CallType.HTTP,
            request_data=request_data,
            current_state_id=None,
            current_operation_id=ctx.operation_id,
            current_call_index=call.call_index,
        )
        session.verify_call(
            call_type=CallType.HTTP,
            request_data=request_data,
            current_state_id=None,
            current_operation_id=ctx.operation_id,
            current_call_index=call.call_index,
            current_call_id=call.call_id,
            live_status=status,
            live_response_data=response_data,
            live_error_data=error_data,
        )


class AWSS3Source(BaseSource):
    """Load bounded CSV, JSON-array, or JSONL rows from one immutable S3 object."""

    name = "aws_s3"
    determinism = Determinism.IO_READ
    plugin_version = "1.0.0"
    source_file_hash: str | None = "sha256:b2edc8bbf1184470"
    config_model = AWSS3SourceConfig
    web_config_authority = WebConfigAuthority.OPERATOR_PROFILED

    usage_when_to_use: str = (
        "Use for trusted CLI or batch ingestion of one bounded CSV, JSON-array, or JSONL S3 object through the "
        "default AWS credential chain. The read is ETag-pinned, normalized, and validated at the source boundary."
    )
    usage_when_not_to_use: str = (
        "Ordinary Web Composer cannot use this source. Do not use it for streams, prefixes or multi-object reads, "
        "or AWS credentials embedded in YAML."
    )
    example_use: str = (
        """sources:
  s3_input:
    plugin: aws_s3
    on_success: output
    options:
      bucket: """
        + _EXAMPLE_BUCKET
        + """
      key: incoming/records.jsonl
      format: jsonl
      schema:
        mode: observed
      on_validation_failure: discard
"""
    )
    capability_tags: tuple[str, ...] = ("aws", "s3", "object-storage", "batch")

    @classmethod
    def get_agent_assistance(cls, *, issue_code: str | None = None) -> PluginAssistance | None:
        if issue_code is not None:
            return None
        return PluginAssistance(
            plugin_name=cls.name,
            issue_code=None,
            summary="Loads bounded CSV, JSON, or JSONL rows from a pre-existing AWS S3 object.",
            composer_hints=(
                ComposerHint(
                    "Use the AWS default credential chain; never place access keys or session tokens in pipeline options.",
                    requires_tools=frozenset(),
                ),
                ComposerHint(
                    "Use endpoint_url only for trusted CLI or batch S3-compatible endpoints; web-authored endpoint overrides are rejected.",
                    requires_tools=frozenset(),
                ),
                ComposerHint(
                    "Choose format explicitly; csv uses csv_options, while json and jsonl use json_options.", requires_tools=frozenset()
                ),
                ComposerHint(
                    "Reference a real pre-existing S3 bucket and object key; this source does not create source data.",
                    requires_tools=frozenset(),
                ),
                ComposerHint(
                    "Use field_mapping only to override normalized field names at the source boundary.", requires_tools=frozenset()
                ),
                ComposerHint(
                    "Route validation failures to a quarantine sink unless deliberate discard is acceptable.", requires_tools=frozenset()
                ),
            ),
        )

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        cfg = AWSS3SourceConfig.from_dict(config, plugin_name=self.name)
        self._bucket = cfg.bucket
        self._key = cfg.key
        self._format = cfg.format
        self._csv_options = cfg.csv_options
        self._json_options = cfg.json_options
        self._columns = cfg.columns
        self._field_mapping = cfg.field_mapping
        # Headerless CSV (columns, or the schema's field names): field_mapping keys are matched as written.
        self._field_mapping_keys = "as_written" if cfg.format == "csv" and not cfg.csv_options.has_header else "normalized"
        self._normalizes_external_names = self._field_mapping_keys == "normalized"
        self._region_name = cfg.region_name
        self._endpoint_url = cfg.endpoint_url
        self._max_object_bytes = cfg.max_object_bytes
        self._max_record_chars = cfg.max_record_chars
        self._on_validation_failure = cfg.on_validation_failure
        self._profiled_audit_identity: S3ProfiledAuditIdentity | None = None
        self._schema_config = cfg.schema_config
        self._initialize_declared_guaranteed_fields(self._schema_config)
        self._field_resolution: FieldResolution | None = None
        self._contract_builder: ContractBuilder | None = None
        self._first_valid_row_processed = False

        self._schema_class: type[PluginSchema] = create_schema_from_config(
            self._schema_config,
            "AWSS3RowSchema",
            allow_coercion=True,
        )
        self.output_schema = self._schema_class
        if self._format != "csv":
            initial_contract = create_contract_from_config(self._schema_config)
            if initial_contract.locked:
                self.set_schema_contract(initial_contract)

        self._s3_client: _S3Client | None = None
        self._active_download: _DownloadedObject | None = None
        self._closed = False

    def _bind_profiled_audit_identity(
        self,
        identity: object,
        *,
        audit_safe_config: object,
    ) -> None:
        """Bind Web-only audit authority without adding a forgeable config field."""
        if not isinstance(identity, S3ProfiledAuditIdentity):
            raise TypeError("profiled S3 audit authority must be an S3ProfiledAuditIdentity")
        if self._profiled_audit_identity is not None:
            raise RuntimeError("profiled S3 audit authority is already bound")
        if type(audit_safe_config) is not dict:
            raise TypeError("profiled S3 audit-safe config must be an exact dict")
        safe_config = cast(dict[str, object], audit_safe_config)
        if set(safe_config) & S3_PRIVATE_BINDING_OPTION_NAMES:
            raise ValueError("profiled S3 audit-safe config contains a private binding field")
        if set(safe_config) - S3_PROFILED_AUDIT_SAFE_OPTION_NAMES:
            raise ValueError("profiled S3 audit-safe config contains a private binding field")
        if "profile" not in safe_config or "key" not in safe_config:
            raise ValueError("profiled S3 audit-safe config must carry profile and key")
        if safe_config["profile"] != identity.profile_alias or safe_config["key"] != identity.relative_key:
            raise ValueError("profiled S3 audit-safe config does not match its nominal identity")
        if self._endpoint_url is not None:
            raise ValueError("profiled S3 executable binding includes a custom endpoint")
        actual_binding_fingerprint = s3_profiled_binding_fingerprint(
            bucket=self._bucket,
            executable_key=self._key,
            region_name=self._region_name or "",
            endpoint_url=self._endpoint_url,
        )
        if not hmac.compare_digest(identity.binding_fingerprint, actual_binding_fingerprint):
            raise ValueError("profiled S3 executable binding does not match its nominal identity")
        self._profiled_audit_identity = identity
        self.config = dict(safe_config)

    def _audit_object_identity(self) -> dict[str, str]:
        identity = self._profiled_audit_identity
        if identity is None:
            return {"bucket": self._bucket, "key": self._key}
        return {"profile": identity.profile_alias, "key": identity.relative_key}

    def _get_s3_client(self) -> _S3Client:
        if self._s3_client is None:
            client_error_type: str | None = None
            try:
                client = cast(_S3Client, build_s3_client(self._region_name, self._endpoint_url))
            except ImportError:
                raise
            except _s3_provider_exception_types() as exc:
                client_error_type = _normalize_error_type(exc)
            if client_error_type is not None:
                _raise_safe(_read_error(client_error_type, max_object_bytes=self._max_object_bytes))
            self._s3_client = client
        return self._s3_client

    def _is_closed(self) -> bool:
        """Read lifecycle state at generator suspension boundaries."""
        return self._closed

    def load(self, ctx: SourceContext) -> ABCIterator[SourceRow]:
        """Download, audit, incrementally parse, and validate one S3 object."""
        if self._closed:
            raise RuntimeError("aws_s3 source is closed")
        if self._active_download is not None:
            raise RuntimeError("aws_s3 source load is already active")

        if ctx.run_mode is RunMode.REPLAY:
            raise AuditIntegrityError("S3 source replay must consume archived source rows")
        if ctx.run_mode is RunMode.VERIFY:
            session = ctx.call_mode_session
            if session is None or ctx.operation_id is None:
                raise AuditIntegrityError("S3 source verify requires an audited source_load operation")
            session.preflight_verify_request(
                call_type=CallType.HTTP,
                request_data={"operation": "read_object", **self._audit_object_identity()},
                current_state_id=None,
                current_operation_id=ctx.operation_id,
            )

        self._first_valid_row_processed = False
        started = time.perf_counter()
        try:
            download = _download_s3_object(
                self._get_s3_client(),
                bucket=self._bucket,
                key=self._key,
                max_object_bytes=self._max_object_bytes,
            )
        except S3SourceReadError as failure:
            error_data: dict[str, Any] = {
                "type": failure.provider_error_type,
                "bytes_read": failure.bytes_read,
                "max_object_bytes": failure.max_object_bytes,
            }
            if failure.cleanup_error_type is not None:
                error_data["cleanup_error_type"] = failure.cleanup_error_type
            _record_download_call(
                ctx,
                status=CallStatus.ERROR,
                audit_identity=self._audit_object_identity(),
                latency_ms=(time.perf_counter() - started) * 1000,
                error_data=error_data,
            )
            # The redacted error was raised outside any handler, so it carries
            # no provider exception in __context__; a bare re-raise keeps it so.
            raise

        latency_ms = (time.perf_counter() - started) * 1000
        self._active_download = download
        parser: LoadedRows | None = None
        stop: SourceNotReadToEndError | None = None
        try:
            _record_download_call(
                ctx,
                status=CallStatus.SUCCESS,
                audit_identity=self._audit_object_identity(),
                latency_ms=latency_ms,
                response_data=download.audit_metadata,
            )

            if self._format == "csv":
                parser = self._load_csv(download.handle, ctx)
            elif self._format == "json":
                parser = self._load_json_array(download.handle, ctx)
            else:
                parser = self._load_jsonl(download.handle, ctx)

            while not self._is_closed():
                try:
                    row = next(parser)
                except StopIteration as end:
                    stop = end.value
                    break
                if self._is_closed():
                    break
                yield row

            if not self._first_valid_row_processed:
                if self._contract_builder is not None:
                    self.set_schema_contract(self._contract_builder.contract.with_locked())
                elif self.get_schema_contract() is None:
                    self.set_schema_contract(create_contract_from_config(self._schema_config).with_locked())
            if stop is not None:
                raise stop
        finally:
            if parser is not None:
                parser.close()
            if self._active_download is download:
                self._active_download = None
            download.close()

    def _end_early(
        self,
        ctx: SourceContext,
        reason: str,
        evidence: StopEvidence | None = None,
        *,
        source_row_index: int = 0,
    ) -> SourceNotReadToEndError:
        """Record why the rest of the object cannot be read.

        ``source_row_index`` must be the next index this load has not yet
        used: a streaming parser can fail after earlier records were already
        yielded, and reusing index 0 would collide with the first emitted row
        (landscape rows are unique per run, source node and source row index).
        """
        return end_early(
            ctx,
            row={**self._audit_object_identity(), "error": reason, **(evidence or {})},
            reason=reason,
            destination=self._on_validation_failure,
            source_row_index=source_row_index,
        )

    def _load_csv(self, handle: BinaryIO, ctx: SourceContext) -> LoadedRows:
        encoding = self._csv_options.encoding
        pieces = EscapedTextPieces(handle, encoding)
        reader = CSVRecordReader(pieces, delimiter=self._csv_options.delimiter, max_record_chars=self._max_record_chars)
        if self._csv_options.has_header:
            try:
                # CSVRecordReader yields [] for a blank physical line. Skip those
                # before header discovery (as the data loop below and
                # csv_source do) so a leading blank line cannot become a
                # zero-column header; a blank-only object reaches EOF and
                # takes the empty-file path.
                while True:
                    raw_headers = next(reader, _ROW_EXHAUSTED)
                    if raw_headers != []:
                        break
            except csv.Error as exc:
                return self._end_early(ctx, csv_stop_reason(reader, exc))
            except UnicodeDecodeError:
                return self._end_early(ctx, f"CSV decode error: the codec refuses the object as {encoding}")
            if raw_headers is _ROW_EXHAUSTED:
                # Read to its end: there is nothing in it.
                message = "CSV parse error: empty file contains no header row"
                empty = {**self._audit_object_identity(), "error": message}
                return (yield from self._refuse(ctx, empty, message, source_row_index=0, rest=None))
            if reader.record_is_undecodable:
                return self._end_early(
                    ctx, f"CSV decode error at {reader.record_lines}: the header holds bytes that are not valid {encoding}"
                )
            if header_is_the_whole_file(reader, raw_headers):
                evidence: dict[str, str | int] = {"__raw_header_preview__": reader.raw_record[:200]}
                return self._end_early(ctx, no_line_end_reason(encoding, reader.start_line), evidence)
            try:
                self._field_resolution = resolve_field_names(
                    raw_headers=raw_headers,
                    field_mapping=self._field_mapping,
                    columns=None,
                )
            except ExternalHeaderError:
                return self._end_early(ctx, csv_header_names_reason(reader))
            headers = self._field_resolution.final_headers
        elif self._columns is not None:
            self._field_resolution = resolve_field_names(
                raw_headers=None,
                field_mapping=self._field_mapping,
                columns=self._columns,
            )
            headers = self._field_resolution.final_headers
        elif not self._schema_config.is_observed and self._schema_config.fields:
            schema_names = [field_definition.name for field_definition in self._schema_config.fields]
            self._field_resolution = resolve_field_names(
                raw_headers=None,
                field_mapping=self._field_mapping,
                columns=schema_names,
            )
            headers = self._field_resolution.final_headers
        else:
            raise AssertionError("headerless CSV field names must be validated before loading")

        if self._contract_builder is None:
            initial_contract = create_contract_from_config(
                self._schema_config,
                field_resolution=self._field_resolution.resolution_mapping,
            )
            if initial_contract.locked:
                self.set_schema_contract(initial_contract)
            else:
                self._contract_builder = ContractBuilder(initial_contract)

        row_count = 0
        while True:
            try:
                values = next(reader, _ROW_EXHAUSTED)
            except CSVSizeError as exc:
                # The reader read this record to its verified end in
                # bounded pieces and kept nothing of it.
                row_count += 1
                evidence = {"__row_number__": str(row_count)}
                if reader.at_end and pieces.ends_in_half_a_character:
                    reason = misread_reason(encoding, reader.start_line)
                    return self._end_early(ctx, reason, evidence, source_row_index=row_count - 1)
                rest = rest_in_last_record(reader, codec=pieces.line_codec.codec, encoding=encoding)
                stop = yield from self._refuse(ctx, evidence, str(exc), source_row_index=row_count - 1, rest=rest)
                if stop is not None:
                    return stop
                continue
            # A CSV record may span physical lines and a csv.Error or
            # decode failure leaves the reader state untrustworthy, so the
            # loader cannot resync: it stops and says so.
            except (csv.Error, UnicodeDecodeError) as exc:
                row_count += 1
                reason = (
                    csv_stop_reason(reader, exc)
                    if isinstance(exc, csv.Error)
                    else f"CSV decode error at line {reader.line_num + 1}: the codec refuses the text as {encoding}"
                )
                return self._end_early(ctx, reason, {"__row_number__": str(row_count)}, source_row_index=row_count - 1)
            if values is _ROW_EXHAUSTED:
                return None
            if not values:
                continue
            row_count += 1
            rest = rest_in_last_record(reader, codec=pieces.line_codec.codec, encoding=encoding)
            if reader.record_is_undecodable:
                if shift_error := shift_damage_reason(encoding, reader.start_line):
                    return self._end_early(ctx, shift_error, {"__line_number__": reader.start_line}, source_row_index=row_count - 1)
                raw_bytes = escaped_line_to_bytes(reader.raw_record, pieces.line_codec, line_number=reader.start_line)
                evidence = {
                    "__raw_bytes_hex__": raw_bytes.hex(),
                    "__line_number__": str(reader.line_num),
                    "__row_number__": str(row_count),
                }
                if is_misread_to_the_end(raw_bytes, pieces.line_codec.codec):
                    reason = misread_reason(encoding, reader.start_line)
                    return self._end_early(ctx, reason, evidence, source_row_index=row_count - 1)
                message = f"CSV decode error at {reader.record_lines}: the record holds bytes that are not valid {encoding}"
                stop = yield from self._refuse(ctx, evidence, message, source_row_index=row_count - 1, rest=rest)
                if stop is not None:
                    return stop
                continue
            if len(values) != len(headers):
                evidence = {"__row_number__": str(row_count), "__field_count__": len(values)}
                message = f"CSV parse error: expected {len(headers)} fields, got {len(values)}"
                stop = yield from self._refuse(ctx, evidence, message, source_row_index=row_count - 1, rest=rest)
                if stop is not None:
                    return stop
                continue
            row = dict(zip(headers, values, strict=True))
            stop = yield from self._validate_and_yield(row, ctx, source_row_index=row_count - 1, rest=rest)
            if stop is not None:
                return stop

    def _load_jsonl(self, handle: BinaryIO, ctx: SourceContext) -> LoadedRows:
        # BYTE_ESCAPE_ERRORS keeps an undecodable code unit on its own line for
        # every codec; surrogateescape cannot for UTF-16/UTF-32, where the
        # decode error aborted the whole read-ahead chunk.
        encoding = self._json_options.encoding
        head = handle.read(4)
        read_encoding = decoding_codec(encoding, head)
        line_codec = line_byte_codec_from_head(head, read_encoding)
        ends_in_half_a_character = handle.seek(0, io.SEEK_END) % code_unit_bytes(line_codec.codec) != 0
        handle.seek(0)
        stream = io.TextIOWrapper(
            handle,
            encoding=read_encoding,
            errors=BYTE_ESCAPE_ERRORS,
            newline="",
        )
        lines = _BoundedDecodedLineIterator(stream, self._max_record_chars)
        line_number = 0
        try:
            while True:
                try:
                    raw_line = next(lines, _ROW_EXHAUSTED)
                    lines.finish_record()
                except _RecordLimitExceeded:
                    # JSONL is newline-framed: drop the rest of this line and
                    # carry on with the next one rather than abandoning the
                    # remainder of the object.
                    text_ended = lines.skip_rest_of_line()
                    line_number += 1
                    if lines.skipped_undecodable and (reason := shift_damage_reason(encoding, line_number)):
                        return self._end_early(ctx, reason, {"__line_number__": line_number}, source_row_index=line_number - 1)
                    if text_ended and ends_in_half_a_character:
                        return self._end_early(
                            ctx,
                            misread_reason(encoding, line_number),
                            {"__line_number__": line_number},
                            source_row_index=line_number - 1,
                        )
                    wide = code_unit_bytes(line_codec.codec) > 1
                    rest = no_line_end_reason(encoding, line_number) if text_ended and wide and lines.skipped_line_end else None
                    message = "JSONL record exceeds configured character limit"
                    stop = yield from self._refuse(
                        ctx, {"__line_number__": line_number}, message, source_row_index=line_number - 1, rest=rest
                    )
                    if stop is not None:
                        return stop
                    continue
                except UnicodeDecodeError:
                    line_number += 1
                    return self._end_early(
                        ctx,
                        f"JSONL decode error at line {line_number}: the codec refuses the text as {encoding}",
                        {"__line_number__": line_number},
                        source_row_index=line_number - 1,
                    )
                if raw_line is _ROW_EXHAUSTED:
                    return None
                line_number += 1
                line = raw_line.strip()
                if not line:
                    continue
                rest = rest_in_last_line(raw_line, line_number, codec=line_codec.codec, encoding=encoding)
                if contains_escaped_bytes(raw_line):
                    if reason := shift_damage_reason(encoding, line_number):
                        return self._end_early(ctx, reason, {"__line_number__": line_number}, source_row_index=line_number - 1)
                    raw_bytes = escaped_line_to_bytes(raw_line.rstrip("\r\n"), line_codec, line_number=line_number)
                    evidence: dict[str, str | int] = {"__raw_bytes_hex__": raw_bytes.hex(), "__line_number__": line_number}
                    if is_misread_to_the_end(raw_bytes, line_codec.codec):
                        reason = misread_reason(encoding, line_number)
                        return self._end_early(ctx, reason, evidence, source_row_index=line_number - 1)
                    message = f"JSON parse error at line {line_number}: invalid {encoding} encoding"
                    stop = yield from self._refuse(ctx, evidence, message, source_row_index=line_number - 1, rest=rest)
                    if stop is not None:
                        return stop
                    continue
                try:
                    row = load_source_json(line, parse_constant=reject_nonfinite_constant)
                except (json.JSONDecodeError, ValueError):
                    evidence = {"__raw_line__": line, "__line_number__": str(line_number)}
                    message = f"JSON parse error at line {line_number}"
                    stop = yield from self._refuse(ctx, evidence, message, source_row_index=line_number - 1, rest=rest)
                    if stop is not None:
                        return stop
                    continue
                stop = yield from self._validate_and_yield(row, ctx, source_row_index=line_number - 1, rest=rest)
                if stop is not None:
                    return stop
        finally:
            if not stream.closed:
                stream.detach()

    def _load_json_array(self, handle: BinaryIO, ctx: SourceContext) -> LoadedRows:
        try:
            import ijson
        except ImportError as exc:
            raise ImportError('ijson is required for aws_s3 JSON sources; install Elspeth with the "aws" extra') from exc

        head = handle.read(4)
        handle.seek(0)
        stream = io.TextIOWrapper(handle, encoding=decoding_codec(self._json_options.encoding, head), errors="strict", newline="")
        bounded = _BoundedJSONTokenReader(stream, self._max_record_chars)
        events = _checked_json_events(ijson.basic_parse(bounded, use_float=False))
        items = _iter_selected_json_items(
            events,
            data_key=self._json_options.data_key,
            max_record_chars=self._max_record_chars,
        )
        source_row_index = 0
        try:
            while True:
                try:
                    row = next(items, _ROW_EXHAUSTED)
                except (ijson.JSONError, UnicodeDecodeError, _RecordLimitExceeded, _JSONBoundaryError) as exc:
                    # Items are streamed, so the document can prove invalid
                    # after earlier items were already emitted. Those rows
                    # stand; the file error takes the next unused index and
                    # says so, rather than colliding with row 0.
                    if isinstance(exc, UnicodeDecodeError):
                        message = f"JSON decode error: the document is not valid {self._json_options.encoding} ({exc.reason})"
                    elif isinstance(exc, ijson.JSONError):
                        # The parser's own text quotes the document.
                        message = "JSON parse error: the document is not valid JSON"
                    else:
                        message = str(exc)
                    if source_row_index:
                        message = f"{message}; {source_row_index} rows were already emitted from this document before it proved invalid"
                    return self._end_early(ctx, message, source_row_index=source_row_index)
                if row is _ROW_EXHAUSTED:
                    return None
                yield from self._validate_and_yield(row, ctx, source_row_index=source_row_index)
                source_row_index += 1
        finally:
            if not stream.closed:
                stream.detach()

    def _prepare_normalized_row_keys(self, row: Any) -> tuple[Mapping[str, JsonValue], FieldResolution]:
        try:
            row_items = list(row.items())
        except AttributeError:
            raise ExternalHeaderError(f"Expected JSON object, got {type(row).__name__}") from None

        raw_keys = [key for key, _ in row_items]
        if self._field_resolution is None:
            prospective_resolution = self._resolve_json_field_names(raw_keys)
        else:
            prospective_resolution = self._field_resolution

        mapping = prospective_resolution.resolution_mapping
        normalized: dict[str, JsonValue] = {}
        new_raw_keys: list[str] = []
        for key, value in row_items:
            if not isinstance(key, str):
                raise ExternalHeaderError("JSON object keys must be strings")
            if key in mapping:
                normalized[mapping[key]] = value
            else:
                normalized_key = normalize_field_name(key)
                final_name = (
                    self._field_mapping[normalized_key]
                    if self._field_mapping is not None and normalized_key in self._field_mapping
                    else normalized_key
                )
                normalized[final_name] = value
                new_raw_keys.append(key)

        if new_raw_keys:
            try:
                prospective_resolution = extend_field_resolution(
                    prospective_resolution,
                    raw_headers=new_raw_keys,
                    field_mapping=self._field_mapping,
                )
            except FieldMappingCollisionError as exc:
                raise ExternalHeaderError(str(exc)) from exc
        return normalized, prospective_resolution

    def _normalize_row_keys(self, row: Any) -> Mapping[str, Any]:
        """Preview normalized values without publishing row metadata."""
        normalized, _ = self._prepare_normalized_row_keys(row)
        return normalized

    def _resolve_json_field_names(self, raw_keys: list[str]) -> FieldResolution:
        try:
            return resolve_field_names(
                raw_headers=raw_keys,
                field_mapping=self._field_mapping,
                columns=None,
                require_all_mapping_keys=False,
            )
        except FieldMappingCollisionError as exc:
            raise ExternalHeaderError(str(exc)) from exc

    def _refuse(
        self,
        ctx: SourceContext,
        row: Any,
        error: str,
        schema_mode: ValidationErrorSchemaMode = "parse",
        *,
        source_row_index: int,
        rest: str | None,
        resolution: FieldResolution | None = None,
    ) -> LoadedRows:
        return refuse_record(
            ctx,
            row=row,
            error=error,
            destination=self._on_validation_failure,
            source_row_index=source_row_index,
            rest=rest,
            schema_mode=schema_mode,
            header_contract=resolution.quarantine_headers(row) if resolution is not None else None,
        )

    def _validate_and_yield(self, row: Any, ctx: SourceContext, *, source_row_index: int, rest: str | None = None) -> LoadedRows:
        prospective_resolution: FieldResolution | None
        try:
            if self._format in ("json", "jsonl"):
                row_to_validate, prospective_resolution = self._prepare_normalized_row_keys(row)
            else:
                row_to_validate = row
                prospective_resolution = self._field_resolution
        except ExternalHeaderError as exc:
            message = f"Field normalization failed: {record_fault(exc, rest=rest)}"
            return (
                yield from self._refuse(
                    ctx,
                    row,
                    message,
                    "field_normalization",
                    source_row_index=source_row_index,
                    rest=rest,
                )
            )

        try:
            validated = self._schema_class.model_validate(row_to_validate)
        except ValidationError as exc:
            message = safe_validation_error_text(exc, self._schema_class)
            return (
                yield from self._refuse(
                    ctx,
                    row_to_validate,
                    message,
                    self._schema_config.mode,
                    source_row_index=source_row_index,
                    rest=rest,
                    resolution=prospective_resolution,
                )
            )
        try:
            admitted = admit_source_row(
                validated,
                schema_config=self._schema_config,
                guaranteed_fields=self.declared_guaranteed_fields,
                source_written_fields=frozenset(),
                builder=self._contract_builder,
                contract=self.get_schema_contract(),
                resolution=prospective_resolution,
                infer_sparse=self._format in ("json", "jsonl"),
                source_row_index=source_row_index,
            )
        except ContractRowRejected as exc:
            # The text names fields and types, never a value.
            validated_row = validated.to_row()
            return (
                yield from self._refuse(
                    ctx,
                    validated_row,
                    record_fault(exc, rest=rest),
                    self._schema_config.mode,
                    source_row_index=source_row_index,
                    rest=rest,
                    resolution=prospective_resolution,
                )
            )
        except ContractFieldLimitExceeded as exc:
            return (
                yield from self._refuse(
                    ctx,
                    row_to_validate,
                    record_fault(exc, rest=rest),
                    self._schema_config.mode,
                    source_row_index=source_row_index,
                    rest=rest,
                    resolution=prospective_resolution,
                )
            )
        self._contract_builder = admitted.builder
        self.set_schema_contract(admitted.contract)
        self._field_resolution = admitted.resolution
        self._first_valid_row_processed = True
        yield admitted.source_row
        return None

    def get_field_resolution(self) -> tuple[Mapping[str, str], str | None] | None:
        if self._field_resolution is None:
            return None
        return self._field_resolution.resolution_mapping, self._field_resolution.normalization_version

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        download = self._active_download
        self._active_download = None
        client = self._s3_client
        self._s3_client = None

        try:
            if download is not None:
                download.close()
        finally:
            if client is not None:
                try:
                    client.close()
                except _s3_provider_exception_types() as exc:
                    error_type = _normalize_error_type(exc)
                    raise RuntimeError(f"Failed to close aws_s3 source resources ({error_type}).") from None
