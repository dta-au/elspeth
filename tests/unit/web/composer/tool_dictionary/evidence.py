"""Read approved observation files back into runs, and show each result as its caller receives it."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.web.composer.tool_dictionary.eligibility import (
    AdmissionMode,
    Carrier,
    EntryMember,
    EntryPath,
    Lifecycle,
    OfferProfile,
    SurfaceKey,
)
from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.records import ObservationRef
from elspeth.web.composer.tool_dictionary.yaml_contracts import WITNESS_ROOT, decode_witness_identities

_WIRE_PATHS = frozenset({EntryPath.WEB, EntryPath.PLANNER, EntryPath.MCP})
_WHEN_FILLED = ("runtime_preflight", "post_call_hints", "plugin_schemas", "validation_guidance", "applied_component")


def same(one: Any, other: Any) -> bool:
    """Equal as JSON. Python takes true, 1 and 1.0 for the same value, and a caller does not."""
    return json.dumps(one, sort_keys=True) == json.dumps(other, sort_keys=True)


@dataclass(frozen=True, slots=True)
class Step:
    """One call of an approved run."""

    call_id: str
    received: Any
    admitted: Any
    actual: Mapping[str, Any]
    wire: Mapping[str, Any]
    before: Mapping[str, Any]
    after: Mapping[str, Any]
    resources: Mapping[str, Any]
    evidence: Mapping[str, Any]
    # The request left the arguments out. Then ``received`` is None, as it is for a request that sent null.
    left_out: bool = False

    @property
    def unread(self) -> bool:
        """The arguments were not an object, so that no tool received a call."""
        return bool(self.actual["kind"] == "refused-frame")

    @property
    def refused_arguments(self) -> bool:
        """The tool's arguments were refused, by an exception or by a result that names the refusal."""
        kind = self.actual["kind"]
        return kind == "raised" or (kind == "returned" and "argument_error_category" in self.actual["members"])

    @property
    def executed(self) -> bool:
        return self.actual["kind"] == "returned" and not self.refused_arguments

    @property
    def succeeded(self) -> bool:
        return self.executed and self.actual["members"]["success"] is True

    @property
    def unchanged(self) -> bool:
        """The call left the draft as it was."""
        return same(self.before, self.after)

    @property
    def refusal(self) -> str | None:
        """The one code that says why the call was refused, or ``None`` if the tool ran and succeeded."""
        if self.succeeded:
            return None
        if self.actual["kind"] != "returned":
            return str(self.actual["code"])
        members = self.actual["members"]
        if self.refused_arguments:
            return str(members["data"]["error_code"])
        codes = {entry["error_code"] for entry in members["validation"]["errors"] if entry["error_code"] is not None}
        if len(codes) != 1:
            raise ValueError(f"a failed call names no single code: {sorted(codes)}")
        return str(*codes)

    def receipt(self, name: str) -> Mapping[str, Any] | None:
        item = self.evidence[name]
        return item if item["availability"] == "present" else None

    def answer(self) -> Any:
        """The JSON body that answered this call on its wire."""
        (block,) = (block for block in self.wire["blocks"] if block["call_id"] == self.call_id and block["role"] in ("tool", "text"))
        return json.loads(block["text"])

    def product(self, projection: str) -> Mapping[str, Any]:
        """The result under one projection. ``result`` is the Python result as ``ToolResult.to_dict`` shows it."""
        if projection != "result":
            body = self.answer()
            if projection != "mcp":
                return dict(body)
            content = [{"type": block["role"], "text": block["text"]} for block in self.wire["blocks"]]
            return {**body, "isError": self.wire["sdk_is_error"], "content": content}
        members = self.actual["members"]
        shown = members["_wire_validation"] if "_wire_validation" in members else members["validation"]
        product = {
            "success": members["success"],
            "validation": shown,
            "affected_nodes": members["affected_nodes"],
            "version": members["updated_state"]["version"],
        }
        # to_dict sends any data that is not null, and each of the other keys only if it is filled.
        product.update({key: members[key] for key in _WHEN_FILLED if key in members and members[key]})
        if "data" in members:
            product["data"] = members["data"]
        if "prior_validation" in members:
            product["validation_delta"] = members["prior_validation"]
        return product


@dataclass(frozen=True, slots=True)
class Run:
    """One approved variant of a case."""

    ref: ObservationRef
    surface: SurfaceKey
    steps: tuple[Step, ...]

    @property
    def strict(self) -> bool:
        return self.surface.member.dialect is ToolContractDialect.OPENAI_STRICT

    @property
    def has_wire(self) -> bool:
        return self.surface.member.path in _WIRE_PATHS


def _surface(row: Mapping[str, Any]) -> SurfaceKey:
    dialect = None if row["dialect"] is None else ToolContractDialect(row["dialect"])
    return SurfaceKey(
        EntryMember(EntryPath(row["path"]), dialect),
        AdmissionMode(row["admission"]),
        Lifecycle(row["lifecycle"]),
        OfferProfile(row["offer_profile"]),
        Carrier(row["carrier"]),
    )


def _step(row: Mapping[str, Any]) -> Step:
    admitted = row["admitted_arguments_json"]
    return Step(
        row["call_id"],
        None if row["received_arguments_json"] is None else json.loads(row["received_arguments_json"]),
        None if admitted is None else json.loads(admitted),
        row["actual"],
        row["wire"],
        row["state"]["before"],
        row["state"]["after"],
        row["resources"],
        row["evidence"],
        row["received_arguments_json"] is None,
    )


def decode_runs(raw: bytes, tool: ToolId, case_id: str) -> tuple[Run, ...]:
    decode_witness_identities(raw, tool, case_id)
    return tuple(
        Run(ObservationRef(tool, case_id, row["variant_id"]), _surface(row), tuple(_step(step) for step in row["steps"]))
        for row in json.loads(raw)["variants"]
    )


def approved_runs(repo: Path, tool: ToolId) -> tuple[Run, ...]:
    """Every approved run of one tool. ``audit_observations`` holds the files to the claims that name them."""
    folder = repo / WITNESS_ROOT / tool.value
    return tuple(run for path in sorted(folder.glob("*.json")) for run in decode_runs(path.read_bytes(), tool, path.stem))
