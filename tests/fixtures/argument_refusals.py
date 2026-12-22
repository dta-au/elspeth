"""Typed assertions for tool calls refused before their handler runs."""

from __future__ import annotations

from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.tools import ToolResult


def assert_schema_refusal(
    result: ToolResult,
    *,
    violation: tuple[tuple[str, ...], str] | None = None,
    withheld: tuple[str, ...] = (),
) -> None:
    """Check the refusal's codes and that no part of it repeats a rejected value.

    ``violation`` is the ``(location, code)`` of the only expected violation.
    """
    assert result.success is False
    (entry,) = result.validation.errors
    assert entry.error_code == "schema_validation"
    body = deep_thaw(result.data)
    assert body["error_code"] == "schema_validation"
    if violation is not None:
        assert [(tuple(item["loc"]), item["type"]) for item in body["validation_errors"]] == [violation]
    for value in withheld:
        assert value not in entry.message
        assert value not in repr(body)
