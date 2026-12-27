"""What the claims about metadata edits earn from live Python calls, and what takes it away again."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.eligibility import EntryPath
from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.records import FloorAssessment, ProofCell, Scenario
from tests.unit.web.composer.tool_dictionary import binder, facts
from tests.unit.web.composer.tool_dictionary.claim_rules import FAILED
from tests.unit.web.composer.tool_dictionary.claim_samples import altered, assess_sample, rewritten, sample_entry, sample_record
from tests.unit.web.composer.tool_dictionary.discovery_cases import discovery_observation, run_discovery_case
from tests.unit.web.composer.tool_dictionary.evidence import Run, decode_runs
from tests.unit.web.composer.tool_dictionary.metadata_cases import EDITS, NAME, REFUSALS
from tests.unit.web.composer.tool_dictionary.observations import REVISION, case_bytes
from tests.unit.web.composer.tool_dictionary.reference_cases import direct_observations, run_direct_case
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars

_TOOL = ToolId(NAME)
_SINGLE = tuple(case for case in EDITS if case != "repeat")
_CLAIMS: dict[str, tuple[str, ...]] = {
    "constraint": (*_SINGLE, *REFUSALS),
    "admitted_unchanged": _SINGLE,
    "omitted_field_stays": _SINGLE,
    "metadata_refusal": tuple(REFUSALS),
    "edits_metadata_only": (*EDITS, *REFUSALS),
    "metadata_receipt": tuple(EDITS),
    "metadata_decides": tuple(EDITS),
    "metadata_never_fills": _SINGLE,
    "no_runtime_check_without_an_applied_web_edit": _SINGLE,
    "carried_unchanged": ("rename",),
    "recorded": ("rename", "extra", "blank-name"),
    "repeated_edit": ("repeat",),
    "refused_outside_writes": ("rename",),
    "metadata_is_taught": (*_SINGLE, "blank-name"),
}


@pytest.fixture(scope="module")
def live() -> RegistrarSnapshot:
    return snapshot_live_registrars()


@pytest.fixture(scope="module")
def runs(live: RegistrarSnapshot, tmp_path_factory: pytest.TempPathFactory) -> tuple[Run, ...]:
    root: Path = tmp_path_factory.mktemp("metadata")
    found: list[Run] = []
    for case in (*EDITS, *REFUSALS):
        rounds = tuple(run_direct_case(live, _TOOL, case, again=again) for again in ((False, True) if case == "repeat" else (False,)))
        variants = direct_observations(rounds)
        if case == "rename":
            variants = (*variants, discovery_observation(run_discovery_case(live, _TOOL, case, root)))
        found.extend(decode_runs(case_bytes(_TOOL, case, REVISION, variants), _TOOL, case))
    return tuple(found)


def _owed(result: FloorAssessment) -> set[ProofCell]:
    python = {cell for cell in result.missing if cell.surface.member.path in (EntryPath.DIRECT, EntryPath.DISCOVERY)}
    failures = {cell for cell in python if cell.subject == (FAILED,)}
    assert len(failures) == 4 and all(cell.surface.member.path is EntryPath.DIRECT for cell in failures)
    return python - failures


def _assess(live: RegistrarSnapshot, runs: tuple[Run, ...], claims: dict[str, tuple[str, ...]] | None = None) -> FloorAssessment:
    return assess_sample(live, runs, sample_entry(_TOOL, runs, _CLAIMS if claims is None else claims))


def test_live_python_runs_meet_every_obligation_of_the_python_paths(live: RegistrarSnapshot, runs: tuple[Run, ...]) -> None:
    result = _assess(live, runs)
    assert not _owed(result) and not result.complete
    assert {cell.surface.member.path for cell in result.missing} == {
        EntryPath.DIRECT,
        EntryPath.WEB,
        EntryPath.PLANNER,
        EntryPath.MCP,
        EntryPath.APPROVAL_REPLAY,
    }


@pytest.mark.parametrize("name", _CLAIMS)
def test_a_removed_claim_takes_its_obligations_away(live: RegistrarSnapshot, runs: tuple[Run, ...], name: str) -> None:
    assert _owed(_assess(live, runs, {other: cases for other, cases in _CLAIMS.items() if other != name}))


@pytest.mark.parametrize(
    ("case", "sentences"),
    [
        ("clear", ("Pass an empty string to clear it.",)),
        ("empty", ("When nothing changed it is empty, and `message` says so.",)),
        ("blank-name", ("Name can only be replaced with a nonblank string.", "Cannot be cleared; a pipeline always has a name.")),
    ],
)
def test_a_text_is_proven_only_when_each_of_its_sentences_is(
    live: RegistrarSnapshot, runs: tuple[Run, ...], case: str, sentences: tuple[str, ...]
) -> None:
    def texts(kept: tuple[str, ...]) -> set[str]:
        owed = _owed(_assess(live, runs, {**_CLAIMS, "metadata_is_taught": kept}))
        assert {cell.scenario for cell in owed} == {Scenario.TEACHING}
        return {cell.subject[0] for cell in owed}

    # Without any case, every text is owed. Without this one, exactly the texts are owed that hold a sentence of its own.
    every = texts(("extra",))
    owed = texts(tuple(name for name in _CLAIMS["metadata_is_taught"] if name != case))
    assert owed == {text for text in every if any(sentence in text for sentence in sentences)}
    assert owed and owed != every


def test_no_tool_is_assessed_with_the_facts_of_another(
    live: RegistrarSnapshot, runs: tuple[Run, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The graph edits have the same kind and the same paths, so that only the name in the facts tells them apart."""
    record = sample_record(live, sample_entry(_TOOL, runs, _CLAIMS))
    own, foreign = facts.surface_facts(live, record), facts.surface_facts(live, replace(record, tool=ToolId("clear_source")))
    assert {fact.surface for fact in foreign} == {fact.surface for fact in own}
    monkeypatch.setattr(binder, "surface_facts", lambda snapshot, record: foreign)
    with pytest.raises(ValueError, match="facts belong to another tool: set_metadata"):
        _assess(live, runs)


def test_a_new_sentence_needs_a_stated_meaning(live: RegistrarSnapshot, runs: tuple[Run, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    derived = facts._properties
    monkeypatch.setattr(facts, "_properties", lambda schema: (*derived(schema), (("tags",), {"description": "Tags are kept."})))
    with pytest.raises(ValueError, match=r"no meaning is stated for \['Tags are kept\.'\]"):
        _assess(live, runs)


def _metadata(**fields: str) -> Callable[[dict[str, Any]], None]:
    def change(step: dict[str, Any]) -> None:
        for draft in (step["after"], step["actual"]["members"]["updated_state"]):
            draft["metadata"].update(fields)

    return change


def _data(**fields: Any) -> Callable[[dict[str, Any]], None]:
    return lambda step: step["actual"]["members"]["data"].update(fields)


def _record_tells_a_difference(step: dict[str, Any]) -> None:
    body = json.loads(step["evidence"]["settled"]["canonical"])
    body["validation_delta"]["resolved_errors"] = body["validation"]["errors"][:1]
    rewritten(step["evidence"], "settled", json.dumps(body))


def _record_tells_more(step: dict[str, Any]) -> None:
    body = json.loads(step["evidence"]["settled"]["canonical"])
    rewritten(step["evidence"], "settled", json.dumps({**body, "note": "Nobody was told."}))


_ALTERATIONS: dict[str, tuple[str, str, Callable[[dict[str, Any]], None]]] = {
    "edit-lost": ("rename", "direct.default", _metadata(name="Orders")),
    "other-field-changed": ("rename", "direct.default", _metadata(description="")),
    "no-new-version": ("empty", "direct.default", lambda step: step["after"].update(version=step["before"]["version"])),
    "step-added": ("rename", "direct.default", lambda step: step["after"].update(edges=[{"id": "e"}])),
    "receipt-names-too-much": ("rename", "direct.default", _data(changed_fields=["name", "description"])),
    "receipt-silent": ("rename", "direct.default", _data(changed_fields=[])),
    "message-on-a-change": ("rename", "direct.default", _data(message="No field changed.")),
    "message-missing": ("empty", "direct.default", lambda step: step["actual"]["members"]["data"].pop("message")),
    "hint-sent": ("rename", "direct.default", lambda step: step["actual"]["members"].update(post_call_hints=[{"text": "x"}])),
    "preflight-sent": ("rename", "direct.default", lambda step: step["actual"]["members"].update(runtime_preflight={"is_valid": True})),
    "record-tells-another-difference": ("rename", "direct.audited", _record_tells_a_difference),
    "record-tells-more": ("rename", "direct.audited", _record_tells_more),
    "delta-dropped": ("rename", "direct.default", lambda step: step["actual"]["members"].pop("prior_validation")),
    "draft-changed-by-a-refusal": ("blank-name", "direct.default", lambda step: step["after"].update(version=99)),
    "blank-name-without-its-code": ("blank-name", "direct.default", lambda step: step["actual"].update(code="schema_validation")),
    "read-executor-lets-it-in": ("rename", "discovery", lambda step: step["actual"].update(code="schema_validation")),
}


@pytest.mark.parametrize("name", _ALTERATIONS)
def test_a_run_that_contradicts_a_metadata_claim_is_an_error(live: RegistrarSnapshot, runs: tuple[Run, ...], name: str) -> None:
    case, variant, change = _ALTERATIONS[name]
    with pytest.raises(ValueError, match=rf"contradicts [a-z_.]+: set_metadata/{case}/{variant}: "):
        _assess(live, altered(runs, case, variant, change))


_NEW_ERROR = {"component": "source", "message": "No source."}
_DECIDED: dict[str, Callable[[dict[str, Any]], None]] = {
    "version": lambda members: members["updated_state"].update(version=99),
    "affected_nodes": lambda members: members.update(affected_nodes=["a"]),
    "applied_component": lambda members: members.update(applied_component={"nodes": [{"id": "a"}]}),
    "post_call_hints": lambda members: members.update(post_call_hints=[{"text": "x"}]),
    "validation_delta": lambda members: members["prior_validation"]["errors"].append(_NEW_ERROR),
}


@pytest.mark.parametrize("key", _DECIDED)
def test_the_tool_s_own_claim_alone_holds_each_key_to_its_value(live: RegistrarSnapshot, runs: tuple[Run, ...], key: str) -> None:
    changed = altered(runs, "rename", "direct.default", lambda step: _DECIDED[key](step["actual"]["members"]))
    alone = {"metadata_decides": tuple(EDITS)}
    _assess(live, runs, alone)
    with pytest.raises(ValueError, match=rf"contradicts result\.metadata_decides: .*: result/{key}: {key} says"):
        _assess(live, changed, alone)
