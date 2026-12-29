"""Shared provider tool-call boundary contracts."""

import re
from collections.abc import Sequence
from types import MappingProxyType
from typing import Final, Literal, ReadOnly, TypedDict, TypeGuard

PROVIDER_TOOL_CALL_ID_MAX_LENGTH: Final[int] = 256
_SURROGATE: Final = re.compile("[\ud800-\udfff]")


class StoredToolCallFunction(TypedDict):
    """The tool a stored call names, and its redacted arguments as JSON text."""

    name: ReadOnly[str]
    arguments: ReadOnly[str]


class StoredAssistantToolCall(TypedDict):
    """One assistant request. Both wire facts are present, null when inapplicable."""

    id: ReadOnly[str]
    type: ReadOnly[Literal["function"]]
    function: ReadOnly[StoredToolCallFunction]
    strict_sent: ReadOnly[bool | None]
    wire_conformant: ReadOnly[bool | None]


class ChatSidecar(TypedDict):
    """The routing field shared by audit/receipt records. Each owner reads its own payload."""

    _kind: ReadOnly[str]


type StoredChatCalls = Sequence[StoredAssistantToolCall] | Sequence[ChatSidecar]


def is_chat_sidecar(value: object) -> TypeGuard[ChatSidecar]:
    return (type(value) is dict or type(value) is MappingProxyType) and "_kind" in value and type(value["_kind"]) is str


def chat_sidecars(entries: Sequence[object]) -> TypeGuard[Sequence[ChatSidecar]]:
    return all(is_chat_sidecar(entry) for entry in entries)


def is_utf8_encodable(text: str) -> bool:
    """Provider text and identifiers must survive transcript and audit encoding."""
    # Python str can hold isolated surrogates. Only Unicode scalar values encode as UTF-8.
    return _SURROGATE.search(text) is None


def is_valid_provider_replay_tool_call_id(value: object) -> TypeGuard[str]:
    """Return whether *value* is an admissible ephemeral replay ID.

    Provider IDs are opaque: LiteLLM may embed a Gemini thought signature in
    the ID, so replay paths must preserve IDs longer than our persisted-field
    limit. Persistence boundaries enforce their own length contract.
    """
    return type(value) is str and bool(value.strip())
