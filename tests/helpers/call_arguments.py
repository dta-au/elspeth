"""Make tool-call argument records for tests that do not run their preparation."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from elspeth.web.composer.call_arguments import _SEAL, RedactedToolArguments


def stand_in_redacted(value: Mapping[str, Any]) -> RedactedToolArguments:
    """Hold ``value`` as if the redaction manifest had returned it."""
    return RedactedToolArguments(_SEAL, value)
