"""Durable provider-visible composer control-message contracts.

Control messages are stored as audit rows so they remain operator-generated
evidence rather than being misattributed to the human user.  The envelope
records the provider role needed to reconstruct the exact outbound message.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final, Literal, TypedDict

from elspeth.contracts.composer_messages import UserMessage
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.open_mappings import UnparsedObject

COMPOSER_CONTROL_MESSAGE_KIND: Final = "composer_control_message"
COMPOSER_CONTROL_MESSAGE_SCHEMA: Final = "composer.control-message.v2"
_ANTI_ANCHOR_ORIGIN: Final = "anti_anchor"
_ADVISOR_SIGNOFF_WITHHELD_ORIGIN: Final = "advisor_signoff_withheld"
ComposerControlOrigin = Literal["anti_anchor", "advisor_signoff_withheld"]
# Closed origin vocabulary: every registered origin pins the exact provider
# role its replayed message carries. An origin outside this mapping (or a
# role that disagrees with it) fails replay closed — see
# ``replay_composer_control_message``.
_CONTROL_ORIGIN_PROVIDER_ROLES: dict[ComposerControlOrigin, Literal["user"]] = {
    _ANTI_ANCHOR_ORIGIN: "user",
    _ADVISOR_SIGNOFF_WITHHELD_ORIGIN: "user",
}
_ANTI_ANCHOR_PROVIDER_ROLE = _CONTROL_ORIGIN_PROVIDER_ROLES[_ANTI_ANCHOR_ORIGIN]
_CONTROL_ENVELOPE_KEYS = frozenset({"_kind", "schema", "origin", "provider_role", "content_hash"})


class ComposerControlEnvelope(TypedDict):
    """The stored ``tool_calls`` envelope of one control message."""

    _kind: Literal["composer_control_message"]
    schema: Literal["composer.control-message.v2"]
    origin: ComposerControlOrigin
    provider_role: Literal["user"]
    content_hash: str


def _control_hash(origin: ComposerControlOrigin, content: str) -> str:
    """Bind exact content to its closed provenance contract.

    The v2 ``content_hash`` includes the envelope metadata: registered origins
    can share a provider role but must not share a checksum for the same text.
    """
    return stable_hash(
        {
            "_kind": COMPOSER_CONTROL_MESSAGE_KIND,
            "schema": COMPOSER_CONTROL_MESSAGE_SCHEMA,
            "origin": origin,
            "provider_role": _CONTROL_ORIGIN_PROVIDER_ROLES[origin],
            "content": content,
        }
    )


def _control_envelope(origin: ComposerControlOrigin, content: str) -> ComposerControlEnvelope:
    if type(content) is not str or not content:
        raise ValueError(f"{origin} control content must be a non-empty string")
    return {
        "_kind": COMPOSER_CONTROL_MESSAGE_KIND,
        "schema": COMPOSER_CONTROL_MESSAGE_SCHEMA,
        "origin": origin,
        "provider_role": _CONTROL_ORIGIN_PROVIDER_ROLES[origin],
        "content_hash": _control_hash(origin, content),
    }


def anti_anchor_control_envelope(content: str) -> ComposerControlEnvelope:
    """Return bounded provenance for one redacted anti-anchor hint."""

    return _control_envelope(_ANTI_ANCHOR_ORIGIN, content)


def advisor_signoff_withheld_control_envelope(content: str) -> ComposerControlEnvelope:
    """Return bounded provenance for one advisor-withheld disclosure.

    elspeth-2306940c70 introduced this row to stand in for the prose the
    END advisor gate's terminal block withheld, so the next turn's model
    would not read an empty assistant turn as silent compliance. Since the
    2026-09-22 ruling (elspeth-032ec69c41) the block publishes the model's
    prose, and the row's job changed: that prose may itself claim the
    refused change landed, and this disclosure — fixed backend copy,
    replayed as a user-role control message — is the backend's own
    assertion to the next turn that completion was withheld. Written on
    every terminal block.
    """

    return _control_envelope(_ADVISOR_SIGNOFF_WITHHELD_ORIGIN, content)


def replay_composer_control_message(
    *,
    stored_role: str,
    writer_principal: str,
    content: str,
    tool_calls: Sequence[UnparsedObject] | None,
) -> UserMessage | None:
    """Decode a durable control row without granting human authorship.

    Non-control rows return ``None``.  A row that claims the control-message
    kind but violates the closed schema fails closed: silently dropping or
    reinterpreting it would make historical provider context unverifiable.
    """

    if not tool_calls:
        return None
    claimed = [item for item in tool_calls if "_kind" in item and item["_kind"] == COMPOSER_CONTROL_MESSAGE_KIND]
    if not claimed:
        return None
    if len(tool_calls) != 1 or len(claimed) != 1:
        raise AuditIntegrityError("composer control audit row must contain exactly one control envelope")
    envelope = claimed[0]
    if frozenset(envelope) != _CONTROL_ENVELOPE_KEYS:
        raise AuditIntegrityError("composer control audit envelope fields do not match the closed schema")
    if stored_role != "audit" or writer_principal != "compose_loop":
        raise AuditIntegrityError("composer control message lacks system-origin audit attribution")
    if envelope["schema"] != COMPOSER_CONTROL_MESSAGE_SCHEMA:
        raise AuditIntegrityError("composer control audit envelope has an unsupported schema")
    if envelope["origin"] not in _CONTROL_ORIGIN_PROVIDER_ROLES:
        raise AuditIntegrityError("composer control audit envelope has an unsupported origin or provider role")
    expected_role = _CONTROL_ORIGIN_PROVIDER_ROLES[envelope["origin"]]
    if expected_role != UserMessage.role or envelope["provider_role"] != expected_role:
        raise AuditIntegrityError("composer control audit envelope has an unsupported origin or provider role")
    if envelope["content_hash"] != _control_hash(envelope["origin"], content):
        raise AuditIntegrityError("composer control audit hash does not match stored content and provenance")
    return UserMessage(content)
