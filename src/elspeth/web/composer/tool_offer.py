"""The tools offered with one provider request, and the refusal of any other call.

One :class:`ToolOffer` is built from the tool list a provider request carries.
The answer to that request keeps it, and every dispatcher asks it whether a
call may run. A call whose tool is not in the offer runs nothing: it is
answered with :meth:`ToolOffer.refusal_payload`, which names the offered
tools, and is recorded as an ``ARG_ERROR`` with the
``tool_not_offered`` category. Its arguments are recorded and stored as
:func:`refused_call_arguments`, on every path.

The comparison is exact. A tool name is never trimmed, re-cased or otherwise
normalised before it is compared.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, final

from elspeth.contracts.composer_audit import ComposerArgErrorPayload, ToolArgumentErrorCategory
from elspeth.contracts.composer_provider_request import FunctionTool
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.composer.protocol import ToolArgumentError

TOOL_NOT_OFFERED_CODE: Final[str] = "tool_not_offered"
TOOL_NOT_OFFERED_ERROR: Final[str] = "This tool was not offered in this request. Nothing ran and nothing changed."
_NO_TOOLS_INSTRUCTION: Final[str] = "No tools are offered in this request. Reply in text."


def refused_call_arguments() -> dict[str, str]:
    """Return the one value-free marker for the arguments of a call outside its offer."""
    return {"_redaction_status": TOOL_NOT_OFFERED_CODE}


@final
@dataclass(frozen=True, slots=True)
class ToolOffer:
    """The exact tool names one provider request offered, in the order sent."""

    names: tuple[str, ...]

    def __post_init__(self) -> None:
        if type(self.names) is not tuple or any(type(name) is not str or not name for name in self.names):
            raise AuditIntegrityError("A tool offer must hold the exact names that were sent")
        if len(frozenset(self.names)) != len(self.names):
            raise AuditIntegrityError("A tool offer cannot name one tool twice")

    @classmethod
    def from_sent_tools(cls, tools: Sequence[FunctionTool] | None) -> ToolOffer:
        """Read the offer from the tool list of the request itself (``None`` or empty: no tools).

        Each entry must be the function form this server sends:
        ``{"type": "function", "function": {"name": ...}}``. Any other shape
        is refused, so a list that cannot be read never yields an offer.
        """
        names: list[str] = []
        for tool in tools or ():
            function = tool["function"] if type(tool) is dict and "function" in tool else None
            name = function["name"] if type(function) is dict and "name" in function else None
            if type(name) is not str:
                raise AuditIntegrityError("A sent tool list entry does not name its function")
            names.append(name)
        return cls(tuple(names))

    @property
    def name_set(self) -> frozenset[str]:
        return frozenset(self.names)

    def admits(self, tool_name: str) -> bool:
        """Return whether the request offered exactly ``tool_name``."""
        return type(tool_name) is str and tool_name in self.names

    def refusal(self) -> ToolArgumentError:
        """Return the value-free refusal of a call outside this offer."""
        return ToolArgumentError(
            argument="tool_calls",
            expected="a tool offered in this request",
            actual_type="a tool outside the offer",
            code=TOOL_NOT_OFFERED_CODE,
            category=ToolArgumentErrorCategory.TOOL_NOT_OFFERED,
        )

    def refusal_payload(self) -> ComposerArgErrorPayload:
        """Return the answer for a refused call: a closed code and the offered names, never the name received."""
        instruction = "Call only a tool offered in this request: " + ", ".join(self.names) + "." if self.names else _NO_TOOLS_INSTRUCTION
        return {
            "success": False,
            "error_code": TOOL_NOT_OFFERED_CODE,
            "error": TOOL_NOT_OFFERED_ERROR,
            "repair_instruction": instruction,
        }


__all__ = ["TOOL_NOT_OFFERED_CODE", "TOOL_NOT_OFFERED_ERROR", "ToolOffer", "refused_call_arguments"]
