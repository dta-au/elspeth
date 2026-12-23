"""State by type what has been done to the arguments of a tool call.

The arguments of one call exist in several forms: as the model sent them, as
the audit row and the transcript may hold them, and as they are stored and
shown. All of them are JSON objects, so only the type can keep them apart.

- :class:`CustodySafeArguments`: inline content is taken out.
- :class:`RedactedToolArguments`: the redaction manifest has been applied.
- :class:`RecordedArguments`: read back from a checked audit record.

Where no usable object exists, a record of this module says why. Each one
writes a fixed form with its ``to_wire``; that form is stored, so a change to
it is a change to stored data.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Literal, NotRequired, TypedDict, cast, final

from pydantic import JsonValue

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw, freeze_fields
from elspeth.web.composer.inline_content import holds_inline_content, mark_inline_content
from elspeth.web.composer.redaction import redact_tool_call_arguments
from elspeth.web.composer.tool_offer import TOOL_NOT_OFFERED_CODE

if TYPE_CHECKING:
    from elspeth.web.composer.redaction_telemetry import RedactionTelemetry
    from elspeth.web.sessions.protocol import AuthoritativePipelineProposal

INVALID_TOOL_ARGUMENTS_REDACTION_STATUS: Final = "invalid_tool_arguments"
UNKNOWN_TOOL_REDACTION_STATUS: Final = "unknown_tool"

_UNDECODED_TEXT_LIMIT: Final = 4096
_SEAL: Final = object()


@dataclass(frozen=True, slots=True, init=False)
class _HeldArguments:
    """One JSON object whose keys the tool's schema decides, held frozen.

    Only the named constructors of a subclass hold the seal, so an instance
    proves that its preparation ran.
    """

    value: Mapping[str, Any] = field(repr=False)

    def __init__(self, seal: object, value: Mapping[str, Any]) -> None:
        if seal is not _SEAL:
            raise AuditIntegrityError("Tool-call arguments are made by the named constructors of their type")
        object.__setattr__(self, "value", value)
        self.__post_init__()

    def __post_init__(self) -> None:
        freeze_fields(self, "value")

    def to_wire(self) -> dict[str, Any]:
        """Return a fresh plain copy in the authored key order."""
        return cast(dict[str, Any], deep_thaw(self.value))


@final
@dataclass(frozen=True, slots=True, init=False)
class CustodySafeArguments(_HeldArguments):
    """Arguments without inline content, for the audit row and the transcript."""

    @classmethod
    def of_call(cls, tool_name: str, arguments: Mapping[str, Any]) -> CustodySafeArguments:
        """Take the inline content out of a call. Only ``set_pipeline`` can carry it."""
        if tool_name != "set_pipeline":
            return cls(_SEAL, arguments)
        plain: dict[str, Any] = deep_thaw(arguments)
        mark_inline_content(plain)
        return cls(_SEAL, plain)

    @classmethod
    def of_rewritten(cls, arguments: Mapping[str, Any]) -> CustodySafeArguments:
        """Take the plain draft in which custody replaced inline content with file ids."""
        if type(arguments) is not dict:
            raise AuditIntegrityError("Pipeline custody rewrite must be a plain JSON object")
        if holds_inline_content(arguments):
            raise AuditIntegrityError("Pipeline custody rewrite left an inline_blob member in proposal arguments")
        return cls(_SEAL, arguments)

    @classmethod
    def of_stored_proposal(cls, authority: AuthoritativePipelineProposal) -> CustodySafeArguments:
        """Take the pipeline of a verified stored proposal; it was custody-safe when it was stored."""
        return cls(_SEAL, authority.proposal.pipeline)


@final
@dataclass(frozen=True, slots=True, init=False)
class RedactedToolArguments(_HeldArguments):
    """Arguments after the redaction manifest, for storage, chat and proposals."""

    @classmethod
    def of_call(cls, tool_name: str, arguments: Mapping[str, Any], *, telemetry: RedactionTelemetry) -> RedactedToolArguments:
        """Apply the manifest. Raises what :func:`redact_tool_call_arguments` raises."""
        return cls(_SEAL, redact_tool_call_arguments(tool_name, cast(dict[str, Any], deep_thaw(arguments)), telemetry=telemetry))

    def with_inline_content_marked(self) -> RedactedToolArguments:
        """Put the custody marker back where the manifest needed a valid shell."""
        plain = self.to_wire()
        mark_inline_content(plain)
        return RedactedToolArguments(_SEAL, plain)

    def text(self, *path: str) -> str | None:
        """Return the text at ``path``, or ``None`` when it is absent, empty or redacted."""
        value: object = self.value
        for key in path:
            if not isinstance(value, Mapping) or key not in value:
                return None
            value = value[key]
        return value if type(value) is str and value and not value.startswith("<redacted") else None


@final
@dataclass(frozen=True, slots=True, init=False)
class RecordedArguments(_HeldArguments):
    """Arguments read back from an audit record.

    The record does not say whether they were real arguments or one of the
    forms below, and their keys must not be used to guess it: a model can
    send an object with the same keys.
    """

    @classmethod
    def of_checked_record(cls, value: Mapping[str, Any]) -> RecordedArguments:
        """Take the object of a record whose hashes the caller has checked."""
        return cls(_SEAL, value)


class RedactionStatusWire(TypedDict):
    _redaction_status: str


class InvalidArgumentsWire(TypedDict):
    _redaction_status: Literal["invalid_tool_arguments"]
    error_class: str | None
    field_count: NotRequired[int]


class UndecodedTextWire(TypedDict):
    _unparseable_arguments: str
    _truncated: bool


class NonObjectWire(TypedDict):
    _decoded_non_object: JsonValue


class RefusedWireArgumentsWire(TypedDict):
    _invalid_wire_arguments: Literal[True]
    field_count: int


class RawTextWire(TypedDict):
    _raw_arguments: str


@final
@dataclass(frozen=True, slots=True)
class RefusedCallArguments:
    """The arguments of a call outside its offer: never decoded, and nothing of them is kept."""

    def to_wire(self) -> RedactionStatusWire:
        return {"_redaction_status": TOOL_NOT_OFFERED_CODE}


@final
@dataclass(frozen=True, slots=True)
class UnknownToolArguments:
    """The arguments of a tool without a manifest entry: nothing of them is kept."""

    def to_wire(self) -> RedactionStatusWire:
        return {"_redaction_status": UNKNOWN_TOOL_REDACTION_STATUS}


@final
@dataclass(frozen=True, slots=True, kw_only=True)
class InvalidCallArguments:
    """Refused arguments: the class of the refusal and, where it is recorded, a number of fields.

    Keyword-only, because the census of recorded error classes finds its
    producers by the name ``error_class``. ``sent_field_count`` counts the
    fields of the refused object. It is not written, because this form also
    stands in the transcript and in the audit row, where two equal refusals
    must stay equal.
    """

    error_class: str | None
    field_count: int | None = None
    sent_field_count: int | None = None

    def to_wire(self) -> InvalidArgumentsWire:
        wire: InvalidArgumentsWire = {
            "_redaction_status": INVALID_TOOL_ARGUMENTS_REDACTION_STATUS,
            "error_class": self.error_class,
        }
        if self.field_count is not None:
            wire["field_count"] = self.field_count
        return wire


@final
@dataclass(frozen=True, slots=True)
class UndecodedCallText:
    """The text of a call that was refused before it became a JSON object.

    It can be valid JSON: a refusal of the whole batch comes before decoding.
    The recorded text is bounded, so that a very long reply cannot make a
    very large audit row. ``sent_field_count`` counts the fields of the
    object it holds, where the refusing step looked; it is not written.
    """

    text: str = field(repr=False)
    sent_field_count: int | None = None

    def to_wire(self) -> UndecodedTextWire:
        return {"_unparseable_arguments": self.text[:_UNDECODED_TEXT_LIMIT], "_truncated": len(self.text) > _UNDECODED_TEXT_LIMIT}


@final
@dataclass(frozen=True, slots=True)
class NonObjectCallArguments:
    """Valid JSON that is not an object."""

    value: JsonValue = field(repr=False)

    def __post_init__(self) -> None:
        freeze_fields(self, "value")

    def to_wire(self) -> NonObjectWire:
        return {"_decoded_non_object": cast(JsonValue, deep_thaw(self.value))}


@final
@dataclass(frozen=True, slots=True)
class RefusedWireArguments:
    """An object whose wire wrapper was refused; ``field_count`` counts the object as it was sent."""

    field_count: int

    def to_wire(self) -> RefusedWireArgumentsWire:
        return {"_invalid_wire_arguments": True, "field_count": self.field_count}


@final
@dataclass(frozen=True, slots=True)
class RawCallText:
    """The text of a completed call for which no decoded arguments were kept."""

    text: str = field(repr=False)

    def to_wire(self) -> RawTextWire:
        return {"_raw_arguments": self.text}


type TurnCallArguments = CustodySafeArguments | RefusedCallArguments | InvalidCallArguments
"""What one turn keeps for each of its calls until the turn is stored."""

type DispatchArguments = TurnCallArguments | UndecodedCallText | NonObjectCallArguments | RefusedWireArguments
"""What an audit envelope can be opened with."""

type TranscriptArguments = TurnCallArguments | RedactedToolArguments
"""What can replace the arguments of a call in the provider transcript."""

type StoredCallArguments = RedactedToolArguments | RefusedCallArguments | InvalidCallArguments | UnknownToolArguments
"""What is stored with a chat message or a tool invocation."""


def sent_field_count(arguments: DispatchArguments | RawCallText) -> int | None:
    """Count the tool's own top-level fields that the model sent.

    The wire wrapper is not counted, except where the wrapper itself was
    refused: then the object counts as it was sent. ``None`` means that no
    object was decoded.
    """
    match arguments:
        case CustodySafeArguments():
            return len(arguments.value)
        case RefusedWireArguments():
            return arguments.field_count
        case InvalidCallArguments() | UndecodedCallText():
            return arguments.sent_field_count
        case RefusedCallArguments() | NonObjectCallArguments() | RawCallText():
            return None
