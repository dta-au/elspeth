"""Read approved observation files back into runs, and show each result as its caller receives it."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, fields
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
from elspeth.web.composer.tool_dictionary.yaml_contracts import (
    WITNESS_ROOT,
    Admitted,
    Failed,
    Outcome,
    Refused,
    StatedError,
    decode_witness_identities,
)
from tests.unit.web.composer.tool_dictionary.blocks import FORM, unfold
from tests.unit.web.composer.tool_dictionary.observations import (
    EvidenceObservation,
    Missing,
    Receipt,
    ResourceObservation,
    StepObservation,
    TerminalObservation,
    WireObservation,
)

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
    def outcome(self) -> Outcome:
        """What came of the call. The errors of a failed one are all that its answer has, those of the draft too."""
        if self.succeeded:
            return Admitted()
        if self.actual["kind"] == "raised" and self.admitted is not None:
            raise ValueError(f"handler raised an argument error after admission: {self.call_id}")
        if self.actual["kind"] != "returned":
            return Refused(str(self.actual["code"]))
        members = self.actual["members"]
        errors = members["validation"]["errors"]
        if self.admitted is None:
            code = errors[0]["error_code"] if errors and "error_code" in errors[0] else None
            if type(code) is not str or not code.strip():
                raise ValueError(f"refusal has no first error code: {self.call_id}")
            return Refused(code)
        return Failed(
            tuple(
                StatedError(None, entry["message"]) if entry["error_code"] is None else StatedError(entry["error_code"], None)
                for entry in errors
            )
        )

    @property
    def refusal(self) -> str | None:
        """The code of a call that the tool did not receive, or ``None`` if the tool ran."""
        outcome = self.outcome
        return outcome.code if isinstance(outcome, Refused) else None

    def receipt(self, name: str) -> Mapping[str, Any] | None:
        item = self.evidence[name]
        if item["availability"] == Missing.ABSENT:
            return None
        if item["availability"] != "present":
            raise ValueError(f"{self.call_id}: nobody measured evidence/{name}")
        return item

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
        for row in unfold(json.loads(raw))
    )


def _recorded_parts(call: Mapping[str, Any]) -> Iterator[tuple[str, Mapping[str, Any], type, frozenset[str]]]:
    """Each part of a recorded call with the class that the recorder writes there, and the keys that it adds."""
    yield "", call, StepObservation, frozenset()
    yield "resources/", call["resources"], ResourceObservation, frozenset()
    yield "evidence/", call["evidence"], EvidenceObservation, frozenset()
    wire = {"present": WireObservation, "absent-terminal": TerminalObservation}
    parts: list[tuple[str, Mapping[str, Any], Mapping[str, type]]] = [
        ("wire/", call["wire"], wire),
        *((f"evidence/{name}/", item, {"present": Receipt}) for name, item in call["evidence"].items()),
    ]
    for place, part, written in parts:
        yield place, part, written.get(part.get("availability", ""), _Nothing), frozenset({"availability"})


@dataclass(frozen=True, slots=True)
class _Nothing:
    """A part that says only that there is nothing to record."""


def wrong_form(raw: bytes) -> str | None:
    """Where a recorded file has another form than the one that the recorder writes today."""
    document = json.loads(raw)
    if document["schema_version"] != FORM:
        return f"the file has form {document['schema_version']}"
    for row in unfold(document):
        for number, call in enumerate(row["steps"], 1):
            for place, part, written, added in _recorded_parts(call):
                expected = {field.name for field in fields(written)} | added
                wrong = [f"{place}{name} is missing" for name in sorted(expected - part.keys())]
                wrong += [f"{place}{name} is unknown" for name in sorted(part.keys() - expected)]
                if wrong:
                    return f"{row['variant_id']}: call {number}: {', '.join(wrong)}"
    return None


def approved_runs(repo: Path, tool: ToolId) -> tuple[Run, ...]:
    """Every approved run of one tool. ``audit_observations`` holds the files to the claims that name them."""
    found: list[Run] = []
    for path in sorted((repo / WITNESS_ROOT / tool.value).glob("*.json")):
        raw = path.read_bytes()
        decode_witness_identities(raw, tool, path.stem)
        # An older form is not read. The case is recorded again.
        if wrong := wrong_form(raw):
            raise ValueError(f"{path.relative_to(repo).as_posix()}: {wrong}. Record this case again")
        found.extend(decode_runs(raw, tool, path.stem))
    return tuple(found)
