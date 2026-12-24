"""Make tool-call argument records for tests that do not run their preparation."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from elspeth.web.composer import received_arguments
from elspeth.web.composer.call_arguments import _SEAL, CustodySafeArguments, RedactedToolArguments
from elspeth.web.composer.received_arguments import ReviewedPipelineArguments


def stand_in_custody_safe(value: Mapping[str, Any]) -> CustodySafeArguments:
    """Hold ``value`` as if its inline content had been taken out."""
    return CustodySafeArguments(_SEAL, value)


def stand_in_redacted(value: Mapping[str, Any]) -> RedactedToolArguments:
    """Hold ``value`` as if the redaction manifest had returned it."""
    return RedactedToolArguments(_SEAL, value)


def stand_in_reviewed(value: Mapping[str, Any]) -> ReviewedPipelineArguments:
    """Hold ``value`` as if this server had accepted its review rows."""
    return ReviewedPipelineArguments(received_arguments._SEAL, value)
