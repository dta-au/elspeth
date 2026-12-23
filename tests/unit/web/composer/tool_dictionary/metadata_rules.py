"""What a metadata edit has to mean, on every path that runs it."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Any

from elspeth.web.composer.tool_dictionary.eligibility import EntryPath, Lifecycle
from elspeth.web.composer.tool_dictionary.records import ProofCell, RequirementKind, Scenario
from tests.unit.web.composer.tool_dictionary.claim_rules import (
    LEFT_OUT,
    NO_DIFFERENCE,
    ClaimRule,
    Facet,
    Ground,
    Shown,
    argument_refusal,
    decided,
    never_filled,
    result_rule,
    semantic,
)
from tests.unit.web.composer.tool_dictionary.evidence import Run, Step
from tests.unit.web.composer.tool_dictionary.metadata_cases import NOTHING_CHANGED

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


def metadata_refusal(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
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


def edits_metadata_only(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """A call edits the draft at once and touches nothing else. A refused call leaves everything as it was."""
    if cell.kind is not RequirementKind.EFFECTS or run.surface.lifecycle is not Lifecycle.CALL:
        return None
    assert ground.facts is not None and ground.facts.mutating is True
    shown = None
    for step in run.steps:
        for name in ("pending_proposals", "blob_writes", "review_writes"):
            pair = step.resources[name]
            assert pair is None or pair[0] == pair[1], name
        if not step.executed:
            assert step.before == step.after
            shown = Facet.SHOWN if cell.scenario is Scenario.REFUSAL else shown
            continue
        assert step.succeeded
        _assert_applied(step)
        if (cell.scenario in (Scenario.SUCCESS, Scenario.LIFECYCLE) and _changed(step)) or (
            cell.scenario is Scenario.EQUAL_CONTENT and not _changed(step)
        ):
            shown = Facet.SHOWN
    return shown


def _receipt(step: Step, path: tuple[str, ...], value: Any) -> None:
    assert path[0] == "data", f"a metadata edit fills {path[0]}"
    changed = _changed(step)
    expected: dict[str, Any] = {"changed_fields": changed} if changed else {"changed_fields": [], "message": NOTHING_CHANGED}
    if path == ("data",):
        assert value == expected
    else:
        assert value == expected[path[1]]


def _new_version_and_nothing_else(run: Run, step: Step) -> Mapping[str, Any]:
    """An edit is a new version. It touches no step and changes nothing in the validation. A proposal edits nothing yet."""
    staged = run.surface.lifecycle is Lifecycle.STAGE
    return {
        "version": step.before["version"] + (0 if staged else 1),
        "affected_nodes": [],
        "applied_component": LEFT_OUT,
        "post_call_hints": LEFT_OUT,
        "validation_delta": LEFT_OUT if staged else NO_DIFFERENCE,
    }


def no_runtime_check_outside_the_web(run: Run, cell: ProofCell, ground: Ground) -> Shown:
    """Only a Web turn checks a draft at runtime after an edit. No other path can fill the key."""
    if run.surface.member.path is EntryPath.WEB:
        return None
    return never_filled("runtime_preflight")(run, cell, ground)


def repeated_edit(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """The same edit twice runs twice: no cache answers for a write, and no information is credited for it."""
    if cell.scenario is not Scenario.IDENTITY or len(run.steps) != 2 or not all(step.succeeded for step in run.steps):
        return None
    first, second = run.steps
    assert cell.subject == ("no-cache", "no-credit") and first.received == second.received
    assert second.before == first.after and second.after["version"] == first.before["version"] + 2
    assert first.actual["members"]["data"] != second.actual["members"]["data"]
    for step in run.steps:
        assert step.resources["information"] is None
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
        assert ground.tool not in (*ground.snapshot.planner_none, *ground.snapshot.planner_strict)
        return Facet.SHOWN
    assert cell.surface.member.path is EntryPath.DISCOVERY
    for step in run.steps:
        assert step.actual["kind"] == "raised" and step.actual["code"] == "discovery_only"
        assert step.before == step.after and step.admitted is None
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


def _cleared(step: Step) -> bool:
    if not step.succeeded or "description" not in _patch(step) or _patch(step)["description"]:
        return False
    assert step.before["metadata"]["description"] and step.after["metadata"]["description"] == ""
    return True


def _blank_refused(step: Step) -> bool:
    if not _blank_name(step):
        return False
    assert not step.executed and step.after["metadata"]["name"].strip()
    return True


def _edited(step: Step) -> bool:
    return step.succeeded and bool(_changed(step))


def _listed(step: Step) -> bool:
    if not _edited(step):
        return False
    assert step.actual["members"]["data"] == {"changed_fields": _changed(step)}
    return True


def _nothing_changed(step: Step) -> bool:
    if not step.succeeded or _changed(step):
        return False
    assert step.actual["members"]["data"] == {"changed_fields": [], "message": NOTHING_CHANGED}
    return True


# Every sentence that a model gets about this tool, and the kind of call that shows it to be true.
_SENTENCES: Mapping[str, Callable[[Step], bool]] = MappingProxyType(
    {
        "Update pipeline metadata (name and description only).": _edited,
        "Omit description to leave it unchanged.": _kept("description"),
        "Pass an empty string to clear it.": _cleared,
        "Name can only be replaced with a nonblank string.": _blank_refused,
        "Result `changed_fields` lists the fields whose values changed.": _listed,
        "When it is empty nothing changed, and `message` says so.": _nothing_changed,
        "Partial metadata update.": _edited,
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
        "edits_metadata_only": ClaimRule(RequirementKind.EFFECTS, edits_metadata_only),
        "metadata_receipt": ClaimRule(RequirementKind.RESULT, result_rule(_receipt)),
        "metadata_decides": ClaimRule(RequirementKind.RESULT, decided(_new_version_and_nothing_else)),
        "metadata_never_fills": ClaimRule(
            RequirementKind.RESULT, never_filled("affected_nodes", "applied_component", "post_call_hints", "validation_guidance")
        ),
        "no_runtime_check_outside_the_web": ClaimRule(RequirementKind.RESULT, no_runtime_check_outside_the_web),
        "repeated_edit": ClaimRule(RequirementKind.IDENTITY, repeated_edit),
        "omitted_field_stays": ClaimRule(RequirementKind.WIDENING, omitted_field_stays),
        "refused_outside_writes": ClaimRule(RequirementKind.REACH, refused_outside_writes),
        "metadata_is_taught": ClaimRule(RequirementKind.TEACHING, metadata_is_taught, owed=_sentences),
    }
)
