"""Do what a refusal tells the caller to do, word for word, as a model would that has nothing else to go by."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

_CALL = "Call it with "
_ALLOWED = "Allowed properties: "
_OFFERED = "Call only a tool offered in this request: "


_DECISION = re.compile(
    r"Proposal (?P<id>[0-9a-f-]{36}) \(.*they must (?P<verb>accept or reject the pending proposal|reject it) first, then ask again"
)


def instructed_tools(answer: Mapping[str, Any]) -> tuple[str, ...]:
    """The tools that a refused call outside the offer may be replaced with."""
    text: str = answer["repair_instruction"]
    assert text.startswith(_OFFERED)
    return tuple(text.removeprefix(_OFFERED).removesuffix(".").split(", "))


def instructed_decision(answer: Mapping[str, Any]) -> tuple[str, str] | None:
    """The proposal that the user has to decide before the same call is asked again, and the first decision that is named."""
    (error,) = answer["validation"]["errors"]
    found = _DECISION.search(error["message"])
    return None if found is None else (found["id"], found["verb"].split()[0])


def instructed_arguments(answer: Mapping[str, Any], sent: Any) -> Any | None:
    """The arguments of the call that a refusal asks for, or ``None`` if it does not say which call to make.

    An instruction either writes the call out or says which of the sent properties may stay. A refusal without an
    instruction of its own may still give one in its reason.
    """
    text: str = answer["repair_instruction"] if "repair_instruction" in answer else answer["error"]
    if _CALL in text:
        arguments, _ = json.JSONDecoder().raw_decode(text.partition(_CALL)[2])
        return arguments
    if _ALLOWED in text:
        allowed = text.partition(_ALLOWED)[2].removesuffix(".").split(", ")
        return {name: value for name, value in sent.items() if name in allowed}
    return None
