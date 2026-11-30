"""Prompt guard audit record shapes and physical call coverage assertions."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

PROMPT_GUARD_AUDIT_SCHEMA_VERSION = 3

PROMPT_GUARD_AUDIT_CHECK_KEYS_V2 = frozenset(
    {
        "schema_version",
        "audit_id",
        "operation_id",
        "operation_epoch",
        "role",
        "adapter",
        "mode",
        "policy_fingerprint",
        "request_hash",
        "disposition",
        "reason",
        "started_at",
        "duration_ms",
        "units_scanned",
        "units_reused",
    }
)
PROMPT_GUARD_AUDIT_CALL_COUNT_FIELDS = frozenset(
    {
        "calls_planned",
        "calls_sent",
        "calls_reused",
        "calls_retried",
        "window_units",
        "window_characters",
    }
)
PROMPT_GUARD_AUDIT_CHECK_KEYS = PROMPT_GUARD_AUDIT_CHECK_KEYS_V2 | PROMPT_GUARD_AUDIT_CALL_COUNT_FIELDS
# Every count field of a current-version check.
PROMPT_GUARD_AUDIT_CHECK_COUNT_FIELDS = frozenset({"units_scanned", "units_reused"}) | PROMPT_GUARD_AUDIT_CALL_COUNT_FIELDS


def assert_prompt_guard_check_shape(check: Mapping[str, Any], *, schema_version: int = PROMPT_GUARD_AUDIT_SCHEMA_VERSION) -> None:
    """Validate a check of the expected stored version with its exact key set.

    A check written by the code under test has the current version, the
    default. Only a test that reads a stored version 2 record passes 2.
    """
    assert schema_version in (2, 3)
    assert type(check["schema_version"]) is int
    assert check["schema_version"] == schema_version
    expected = PROMPT_GUARD_AUDIT_CHECK_KEYS_V2 if schema_version == 2 else PROMPT_GUARD_AUDIT_CHECK_KEYS
    assert set(check) == expected
    assert type(check["units_scanned"]) is int and check["units_scanned"] >= 0
    assert type(check["units_reused"]) is int and check["units_reused"] >= 0
    if schema_version == 3:
        for field in PROMPT_GUARD_AUDIT_CALL_COUNT_FIELDS:
            assert type(check[field]) is int and check[field] >= 0
        # A stopping call or a failed transport open leaves planned calls unsent; an allow sent or reused every one.
        # This is the shape bound only; tests assert each case's exact counts.
        assert check["calls_sent"] + check["calls_reused"] <= check["calls_planned"]
        if check["disposition"] == "allow":
            assert check["calls_sent"] + check["calls_reused"] == check["calls_planned"]


def unscanned_check_counts() -> dict[str, int]:
    """Every count field of a current-version check that planned no call (unconfigured, or refused before planning)."""
    return dict.fromkeys(sorted(PROMPT_GUARD_AUDIT_CHECK_COUNT_FIELDS), 0)


def assert_prompt_guard_wire_payload(payload: Mapping[str, Any], *, user_prompt: str) -> None:
    """A guarded physical call carries the check prompt with any documents."""
    assert set(payload) == {"userPrompt", "documents"}
    assert payload["userPrompt"] == user_prompt


def assert_prompt_guard_wire_payloads(payloads: Sequence[Mapping[str, Any]], *, user_prompt: str) -> None:
    """Every sent call carries the check prompt."""
    for payload in payloads:
        assert_prompt_guard_wire_payload(payload, user_prompt=user_prompt)
