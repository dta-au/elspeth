"""What a metadata edit has to mean, on every path that runs it."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Any
from uuid import UUID

from elspeth.web.composer.tool_batch import NO_CHANGE_HINT_TEXT
from elspeth.web.composer.tool_dictionary.eligibility import EntryPath, Lifecycle
from elspeth.web.composer.tool_dictionary.records import ProofCell, RequirementKind, Scenario
from tests.unit.web.composer.tool_dictionary.claim_rules import (
    APPROVALS,
    COMPARED,
    DRAFTS,
    LEFT_OUT,
    NO_DIFFERENCE,
    PROPOSALS,
    ClaimRule,
    Facet,
    Ground,
    Shown,
    argument_refusal,
    assert_refused_outside_the_offer,
    decided,
    measured,
    never_filled,
    refused_call_kept,
    result_rule,
    said,
    semantic,
    writes_only,
)
from tests.unit.web.composer.tool_dictionary.drafts import findings
from tests.unit.web.composer.tool_dictionary.evidence import Run, Step
from tests.unit.web.composer.tool_dictionary.metadata_cases import NOTHING_CHANGED
from tests.unit.web.composer.tool_dictionary.observations import Missing

_FIELDS = ("name", "description")


def _patch(step: Step) -> dict[str, str]:
    """The fields that the call speaks of. Null on the strict wire says the same as an absent field."""
    return {field: value for field, value in step.received["patch"].items() if value is not None}


def _changed(step: Step) -> list[str]:
    patch, before = _patch(step), step.before["metadata"]
    return [field for field in _FIELDS if field in patch and patch[field] != before[field]]


def _blank_name(step: Step) -> bool:
    arguments = step.received
    patch = arguments["patch"] if type(arguments) is dict and "patch" in arguments else None
    return type(patch) is dict and "name" in patch and type(patch["name"]) is str and not patch["name"].strip()


def _refusal_code(step: Step) -> tuple[str, str]:
    return ("invalid_metadata_name", "model_validation") if _blank_name(step) else ("schema_validation", "schema_shape")


def metadata_refusal(run: Run, cell: ProofCell, ground: Ground) -> Shown:
    """A blank name has a code of its own, because the schema alone cannot say what is wrong with it."""
    return argument_refusal(run, cell, ground, _refusal_code)


def _assert_applied(step: Step) -> None:
    """Exactly the named fields change, and every admitted edit is a new version of the draft."""
    before, after = step.before, step.after
    assert after["metadata"] == {**before["metadata"], **_patch(step)}
    assert after["version"] == before["version"] + 1
    assert {key: value for key, value in after.items() if key not in ("metadata", "version")} == {
        key: value for key, value in before.items() if key not in ("metadata", "version")
    }
    assert step.actual["members"]["updated_state"] == after


def _stores(run: Run, step: Step, edits_before: int) -> dict[str, int]:
    """What a call of this tool leaves in the session store, beside what any turn writes.

    An applied edit is a new version of the draft. The first one also retires a request to approve a run, which only a
    complete draft can have. An edit that waits is one proposal and its first event.
    """
    if not step.succeeded:
        return refused_call_kept(run, step)
    if _staged(run):
        return {PROPOSALS: 1, "proposal_events": 1} if _changed(step) else {}
    return {DRAFTS: 1, **({APPROVALS: 0} if step.before["outputs"] and not edits_before else {})}


def metadata_writes(run: Run) -> None:
    """Every call of every run changes the tables that the claims on effects name, and no other."""
    edits = 0
    for step in run.steps:
        # A session that approves each change starts without a proposal, because only one can wait.
        compared = COMPARED - {PROPOSALS} if _staged(run) else COMPARED
        writes_only(run, step, _stores(run, step, edits), compared)
        edits += step.succeeded


def edits_metadata_only(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """A call edits the draft at once and touches nothing else. A refused call leaves everything as it was."""
    if cell.kind is not RequirementKind.EFFECTS or run.surface.lifecycle is not Lifecycle.CALL:
        return None
    assert ground.facts is not None and ground.facts.mutating is True
    shown = None
    for step in run.steps:
        if not step.executed:
            assert step.unchanged
            shown = Facet.SHOWN if cell.scenario is Scenario.REFUSAL else shown
            continue
        assert step.succeeded
        _assert_applied(step)
        if (cell.scenario in (Scenario.SUCCESS, Scenario.LIFECYCLE) and _changed(step)) or (
            cell.scenario is Scenario.EQUAL_CONTENT and not _changed(step)
        ):
            shown = Facet.SHOWN
    return shown


def _staged(run: Run) -> bool:
    return run.surface.lifecycle is Lifecycle.STAGE


# A model that reads this has to know that nothing is applied yet, what the validation beside it speaks of, and to wait.
_WAITS = ("has not been applied", "describes the unchanged current pipeline", "until the user accepts or rejects this proposal")


def _proposal(step: Step, value: Any) -> None:
    assert set(value) == {"status", "proposal_id", "tool_name", "summary", "message"}
    assert value["status"] == "APPROVAL_REQUIRED" and value["tool_name"] == "set_metadata"
    assert str(UUID(value["proposal_id"])) == value["proposal_id"]
    assert value["summary"].strip() and all(part in value["message"] for part in _WAITS)


def _refused_while_waiting(step: Step) -> bool:
    """One proposal waits at a time. A further change is refused whole until the user has decided."""
    if not step.executed or step.succeeded:
        return False
    told = step.actual["members"]["validation"]["errors"]
    assert told and told[0]["error_code"] == "approval_proposal_pending", told
    # Behind the refusal stand the errors that the draft itself has.
    standing = [(entry["component"], entry["message"], entry["severity"], entry["error_code"]) for entry in told[1:]]
    assert tuple(standing) == findings(step.before).errors, standing
    return True


def stages_an_edit(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """While approval is needed an edit leaves the draft alone. A change waits as one proposal, equal content makes none."""
    if cell.kind is not RequirementKind.EFFECTS or not _staged(run):
        return None
    shown = None
    for step in run.steps:
        assert step.unchanged
        if _refused_while_waiting(step):
            assert PROPOSALS in measured(step, "held")
            continue
        changes = step.executed and bool(_changed(step))
        if not step.executed:
            shown = Facet.SHOWN if cell.scenario is Scenario.REFUSAL else shown
            continue
        assert step.succeeded
        if (cell.scenario in (Scenario.SUCCESS, Scenario.LIFECYCLE) and changes) or (
            cell.scenario is Scenario.EQUAL_CONTENT and not changes
        ):
            shown = Facet.SHOWN
    return shown


def _receipt(run: Run, step: Step, path: tuple[str, ...], value: Any) -> None:
    """The fields that changed. While approval is pending a change is answered with its proposal instead."""
    changed = _changed(step)
    if path == ("post_call_hints",):
        assert _staged(run) and not changed and said(value) == [NO_CHANGE_HINT_TEXT]
        return
    assert path[0] == "data", f"a metadata edit fills {path[0]}"
    if _staged(run) and changed:
        data = step.actual["members"]["data"]
        _proposal(step, data)
        assert value == (data if path == ("data",) else data[path[1]])
        return
    expected: dict[str, Any] = {"changed_fields": changed} if changed else {"changed_fields": [], "message": NOTHING_CHANGED}
    if path == ("data",):
        assert value == expected
    else:
        assert value == expected[path[1]]


def _new_version_and_nothing_else(run: Run, step: Step) -> Mapping[str, Any]:
    """An edit is a new version. It touches no step and changes nothing in the validation. A proposal edits nothing yet."""
    staged = _staged(run)
    return {
        "version": step.before["version"] + (0 if staged else 1),
        "affected_nodes": [],
        "applied_component": LEFT_OUT,
        "post_call_hints": [NO_CHANGE_HINT_TEXT] if staged and step.succeeded and not _changed(step) else LEFT_OUT,
        "validation_delta": LEFT_OUT if staged else NO_DIFFERENCE,
    }


def metadata_never_fills(run: Run, cell: ProofCell, ground: Ground) -> Shown:
    """No edit of the metadata touches a step or a plugin. Only a staged edit with equal content carries a hint."""
    keys = ("affected_nodes", "applied_component", "validation_guidance")
    return never_filled(*keys, *(() if _staged(run) else ("post_call_hints",)))(run, cell, ground)


def staged_receipt_says_unchanged(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """While approval is needed only equal content keeps the receipt. Its list is then always empty, and a message is always there."""
    if (
        not _staged(run)
        or cell.kind is not RequirementKind.RESULT
        or cell.subject[1:] not in (("data", "changed_fields"), ("data", "message"))
    ):
        return None
    data = [step.product(cell.subject[0])["data"] for step in run.steps if step.succeeded]
    for item in data:
        assert item["message"].strip() and ("changed_fields" not in item or item["changed_fields"] == [])
    wanted = (cell.scenario is Scenario.PRESENT) is (cell.subject[-1] == "changed_fields")
    return Facet.SHOWN if wanted and any("changed_fields" in item for item in data) else None


def no_runtime_check_without_an_applied_web_edit(run: Run, cell: ProofCell, ground: Ground) -> Shown:
    """Only a Web turn checks the draft at runtime, and only after it applied an edit. Nowhere else can the key be filled."""
    if run.surface.member.path is EntryPath.WEB and not _staged(run):
        return None
    return never_filled("runtime_preflight")(run, cell, ground)


def repeated_edit(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """The same edit twice runs twice: no cache answers for a write, and no information is credited for it."""
    if cell.scenario is not Scenario.IDENTITY or len(run.steps) != 2 or not run.steps[0].succeeded or not run.steps[1].executed:
        return None
    first, second = run.steps
    assert cell.subject == ("no-cache", "no-credit") and first.received == second.received
    if _staged(run):
        assert _waits(first) and _refused_while_waiting(second) and second.after == first.before
    else:
        assert second.succeeded and second.before == first.after and second.after["version"] == first.before["version"] + 2
        assert first.actual["members"]["data"] != second.actual["members"]["data"]
    for step in run.steps:
        assert step.resources["information"] == Missing.ABSENT
        row = step.receipt("settled")
        assert row is None or '"cache_hit":false' in row["reloaded_json"].replace(" ", "")
    return Facet.SHOWN


def omitted_field_stays(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """The schema lets every field out, and the strict wire writes null for that. Either way the field stays as it is."""
    if cell.scenario is not Scenario.WIDENING:
        return None
    layer, _, rest = cell.subject[0].partition(":")
    pointer, _, operation = rest.rpartition(":")
    shown = None
    for step in run.steps:
        if not step.succeeded:
            continue
        if (layer, operation) == ("wire", "strip-null"):
            field = pointer.rpartition("/")[2]
            if field in step.received["patch"] and step.received["patch"][field] is None:
                assert field not in step.admitted["patch"] and step.after["metadata"][field] == step.before["metadata"][field]
                shown = Facet.SHOWN
        else:
            assert (pointer, operation) == ("/properties/patch", "all-optional") and layer in ("semantic", "model")
            if semantic(run, step.received, ground.facts) == {"patch": {}}:
                assert step.after["metadata"] == step.before["metadata"]
                shown = Facet.SHOWN
    return shown


def refused_outside_writes(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """The planner is not offered an edit of the draft, and the executor for reads refuses one."""
    if cell.scenario is Scenario.SIBLING:
        return Facet.SHOWN if any(step.succeeded for step in run.steps) else None
    if cell.scenario is not Scenario.EXCLUDED:
        return None
    if cell.surface.member.path is EntryPath.PLANNER:
        for step in run.steps:
            assert step.actual["kind"] == "raised" and step.actual["code"] == "tool_not_offered"
            assert_refused_outside_the_offer(run, step, ground)
        return Facet.SHOWN
    assert cell.surface.member.path is EntryPath.DISCOVERY
    for step in run.steps:
        assert step.actual["kind"] == "raised" and step.actual["code"] == "discovery_only"
        assert step.unchanged and step.admitted is None
    return Facet.SHOWN


# Teaching -------------------------------------------------------------------------------------------------------------


def _kept(field: str) -> Callable[[Step], bool]:
    def shows(step: Step) -> bool:
        if not step.succeeded or field in _patch(step):
            return False
        assert step.after["metadata"][field] == step.before["metadata"][field]
        return True

    return shows


def _null_kept(step: Step) -> bool:
    return step.succeeded and None in step.received["patch"].values() and any(_kept(field)(step) for field in _FIELDS)


def _waits(step: Step) -> bool:
    """The answer is a proposal. It holds the edit as it was sent, and nothing is applied yet."""
    return step.succeeded and "proposal_id" in step.actual["members"]["data"]


def _cleared(step: Step) -> bool:
    if not step.succeeded or "description" not in _patch(step) or _patch(step)["description"]:
        return False
    if _waits(step):
        assert step.admitted["patch"]["description"] == "" and step.unchanged
        return True
    assert step.before["metadata"]["description"] and step.after["metadata"]["description"] == ""
    return True


def _blank_refused(step: Step) -> bool:
    if not _blank_name(step):
        return False
    assert not step.executed and step.after["metadata"]["name"].strip()
    return True


def _edited(step: Step) -> bool:
    return step.succeeded and bool(_changed(step))


def _only_metadata(step: Step) -> bool:
    """An edit that changed something, and nothing but the two fields and the version."""
    if not _edited(step):
        return False
    assert step.before["metadata"].keys() == step.after["metadata"].keys() == set(_FIELDS)
    apart = {"metadata", "version"}
    assert {key: value for key, value in step.after.items() if key not in apart} == {
        key: value for key, value in step.before.items() if key not in apart
    }
    return True


def _partial(step: Step) -> bool:
    """An edit that changed one field while the other one was left out and stayed."""
    return _edited(step) and any(_kept(field)(step) for field in _FIELDS)


def _listed(step: Step) -> bool:
    if not _edited(step):
        return False
    data = step.actual["members"]["data"]
    if _waits(step):
        # The sentence speaks of an applied change. Here nothing is applied, and no list may say otherwise.
        assert "changed_fields" not in data and step.unchanged
    else:
        assert data == {"changed_fields": _changed(step)}
    return True


def _nothing_changed(step: Step) -> bool:
    if not step.succeeded or _changed(step):
        return False
    assert step.actual["members"]["data"] == {"changed_fields": [], "message": NOTHING_CHANGED}
    return True


# Every sentence that a model gets about this tool, and the kind of call that shows it to be true.
_SENTENCES: Mapping[str, Callable[[Step], bool]] = MappingProxyType(
    {
        "Update pipeline metadata (name and description only).": _only_metadata,
        "Omit description to leave it unchanged.": _kept("description"),
        "Pass an empty string to clear it.": _cleared,
        "Name can only be replaced with a nonblank string.": _blank_refused,
        "When the change is applied, `changed_fields` lists the fields whose values changed.": _listed,
        "When nothing changed it is empty, and `message` says so.": _nothing_changed,
        "Partial metadata update.": _partial,
        "Only included fields are changed.": lambda step: _kept("name")(step) or _kept("description")(step),
        "Pipeline name.": lambda step: _edited(step) and "name" in _changed(step),
        "Cannot be cleared; a pipeline always has a name.": _blank_refused,
        "Send null for an unchanged patch field.": _null_kept,
        "Send an empty string for description to clear it.": _cleared,
        "Send null to leave the description unchanged.": lambda step: _null_kept(step) and _kept("description")(step),
        "Send an empty string to clear it.": _cleared,
    }
)


def _sentences(cell: ProofCell) -> frozenset[str]:
    return frozenset(re.split(r"(?<=\.)\s+", cell.subject[0].strip()))


def metadata_is_taught(run: Run, cell: ProofCell, ground: Ground) -> frozenset[str] | None:
    """Each sentence needs a run of its own that shows it. A sentence without a stated meaning is an error."""
    if cell.scenario is not Scenario.TEACHING:
        return None
    sentences = _sentences(cell)
    unknown = sentences - _SENTENCES.keys()
    assert not unknown, f"no meaning is stated for {sorted(unknown)}"
    return frozenset(sentence for sentence in sentences if any(_SENTENCES[sentence](step) for step in run.steps)) or None


METADATA_RULES: Mapping[str, ClaimRule] = MappingProxyType(
    {
        "metadata_refusal": ClaimRule(RequirementKind.REFUSAL, metadata_refusal),
        "edits_metadata_only": ClaimRule(RequirementKind.EFFECTS, edits_metadata_only, every=metadata_writes),
        "stages_an_edit": ClaimRule(RequirementKind.EFFECTS, stages_an_edit, every=metadata_writes),
        "metadata_receipt": ClaimRule(RequirementKind.RESULT, result_rule(_receipt)),
        "metadata_decides": ClaimRule(RequirementKind.RESULT, decided(_new_version_and_nothing_else)),
        "metadata_never_fills": ClaimRule(RequirementKind.RESULT, metadata_never_fills),
        "staged_receipt_says_unchanged": ClaimRule(RequirementKind.RESULT, staged_receipt_says_unchanged),
        "no_runtime_check_without_an_applied_web_edit": ClaimRule(RequirementKind.RESULT, no_runtime_check_without_an_applied_web_edit),
        "repeated_edit": ClaimRule(RequirementKind.IDENTITY, repeated_edit),
        "omitted_field_stays": ClaimRule(RequirementKind.WIDENING, omitted_field_stays),
        "refused_outside_writes": ClaimRule(RequirementKind.REACH, refused_outside_writes),
        "metadata_is_taught": ClaimRule(RequirementKind.TEACHING, metadata_is_taught, owed=_sentences),
    }
)
