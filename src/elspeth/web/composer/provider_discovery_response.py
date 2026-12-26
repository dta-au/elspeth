"""Policy-owned discovery response envelopes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from elspeth.contracts.composer_audit import ComposerArgErrorPayload
from elspeth.contracts.freeze import deep_thaw, freeze_fields
from elspeth.web.composer.tool_error_payloads import arg_error_payload

if TYPE_CHECKING:
    from elspeth.web.composer.protocol import ToolArgumentError
    from elspeth.web.composer.tools.wire_projection import WireTool


@dataclass(frozen=True, slots=True)
class ArgumentErrorResponse:
    """One ordered refusal snapshot for the dispatch audit and the receiving turn."""

    _payload: ComposerArgErrorPayload

    def __post_init__(self) -> None:
        freeze_fields(self, "_payload")

    def to_wire(self) -> ComposerArgErrorPayload:
        return cast(ComposerArgErrorPayload, deep_thaw(self._payload))


def argument_error_response(error: ToolArgumentError, tool_name: str, *, wire_tool: WireTool | None = None) -> ArgumentErrorResponse:
    return ArgumentErrorResponse(arg_error_payload(error, tool_name, wire_tool=wire_tool))
