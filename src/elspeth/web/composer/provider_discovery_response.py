"""Policy-owned discovery response envelopes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from pydantic import JsonValue

from elspeth.contracts.composer_audit import ComposerArgErrorPayload
from elspeth.contracts.errors import FrameworkBugError
from elspeth.contracts.freeze import deep_thaw, freeze_fields
from elspeth.web.composer.response_contracts import AdmittedResponse, ResponseContract
from elspeth.web.composer.tool_error_payloads import arg_error_payload

if TYPE_CHECKING:
    from elspeth.web.composer.planner_authoring_aids import PlannerPluginContract
    from elspeth.web.composer.protocol import ToolArgumentError
    from elspeth.web.composer.tools.wire_projection import WireTool


class _UncachedProjection(AdmittedResponse):
    def readmit(self, contract: ResponseContract) -> AdmittedResponse:
        raise FrameworkBugError("Policy-owned provider projections cannot be cached as producer responses")


@dataclass(frozen=True, slots=True)
class _ProjectedPluginContractResponse(_UncachedProjection):
    contract: PlannerPluginContract

    def to_wire(self) -> dict[str, JsonValue]:
        # The owned bounded projection has already admitted its schema leaves.
        # This cast narrows serialization output, never an admitted input root.
        return cast(dict[str, JsonValue], self.contract.to_dict())


def projected_plugin_contract_response(contract: PlannerPluginContract) -> AdmittedResponse:
    return _ProjectedPluginContractResponse(contract)


@dataclass(frozen=True, slots=True)
class ArgumentErrorResponse(_UncachedProjection):
    """One ordered refusal snapshot for the dispatch audit and the receiving turn."""

    _payload: ComposerArgErrorPayload

    def __post_init__(self) -> None:
        freeze_fields(self, "_payload")

    def to_wire(self) -> dict[str, JsonValue]:
        return cast(dict[str, JsonValue], deep_thaw(self._payload))


def argument_error_response(error: ToolArgumentError, tool_name: str, *, wire_tool: WireTool | None = None) -> ArgumentErrorResponse:
    return ArgumentErrorResponse(arg_error_payload(error, tool_name, wire_tool=wire_tool))
