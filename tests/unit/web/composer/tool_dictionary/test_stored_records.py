"""A stored record is held to the class that the product writes, and its note on the wire form to the call."""

from __future__ import annotations

import json
from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import pytest
from rfc8785 import IntegerDomainError

from elspeth.contracts.composer_audit import ToolArgumentErrorCategory
from elspeth.core.canonical import canonical_json
from elspeth.web.composer.audit import begin_dispatch_or_arg_error, finish_arg_error
from elspeth.web.composer.call_arguments import CustodySafeArguments
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.eligibility import EntryPath, Lifecycle
from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.yaml_contracts import EntryDocument, parse_entry
from elspeth.web.composer.tool_error_payloads import argument_refusal_body
from tests.unit.web.composer.tool_dictionary import binder
from tests.unit.web.composer.tool_dictionary.claim_samples import altered, rewritten, sample_claim, sample_record
from tests.unit.web.composer.tool_dictionary.evidence import Run, approved_runs
from tests.unit.web.composer.tool_dictionary.observations import Receipt, ToolArgumentErrorObservation
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars

_REPO = Path(__file__).parents[5]
_TOOL = ToolId("get_expression_grammar")
_RECORDED = ("direct.audited", "web.none", "web.openai_strict", "planner.none", "planner.openai_strict", "senior.none", "mcp")
# Written out by hand from the record that a plain read leaves. The class of the product has to say the same.
_KEYS = (
    "actor",
    "arguments_canonical",
    "arguments_hash",
    "cache_hit",
    "error_category",
    "error_class",
    "error_message",
    "finished_at",
    "latency_ms",
    "result_canonical",
    "result_hash",
    "started_at",
    "status",
    "strict_sent",
    "tool_call_id",
    "tool_name",
    "version_after",
    "version_before",
    "wire_conformant",
)
type _Change = Callable[[dict[str, Any]], None]


@pytest.fixture(scope="module")
def runs() -> tuple[Run, ...]:
    return approved_runs(_REPO, _TOOL)


@pytest.fixture(scope="module")
def tool() -> binder._Tool:
    live: RegistrarSnapshot = snapshot_live_registrars()
    entry: EntryDocument = parse_entry(_REPO / f"config/cicd/composer-tool-contracts/{_TOOL.value}.yaml")
    return binder._live_tool(live, sample_record(live, entry))


def _one(runs: tuple[Run, ...], case_id: str, variant: str) -> Run:
    (run,) = (run for run in runs if (run.ref.case_id, run.ref.variant_id) == (case_id, variant))
    return run


def _rows(change: _Change, *names: str) -> _Change:
    """Change the stored record as both receipts show it, or as the named ones do."""

    def alter(step: dict[str, Any]) -> None:
        for name in names or ("received", "settled"):
            row = json.loads(step["evidence"][name]["reloaded_json"])
            change(row)
            step["evidence"][name]["reloaded_json"] = json.dumps(row)

    return alter


def test_the_class_of_the_product_has_the_keys_that_are_written_out_here() -> None:
    assert tuple(sorted(binder._ALWAYS_KEPT)) == _KEYS
    assert set(binder._KEYS) - binder._ALWAYS_KEPT == binder._AUTHORITY | {binder._PROPOSAL}


def test_schema_defaults_match_their_canonical_record(runs: tuple[Run, ...], tool: binder._Tool) -> None:
    name = ToolId("get_plugin_schema")
    schema = binder._live_tool(tool.snapshot, sample_record(tool.snapshot, EntryDocument(name, ())))
    base = deepcopy(_one(runs, "read", "direct.audited"))
    run = replace(base, ref=replace(base.ref, tool=name))
    step = run.steps[0]
    data = {"knob_schema": {"fields": [{"default": 1.0}]}}
    evidence = dict(step.evidence)
    record = json.loads(evidence["settled"]["canonical"])
    rewritten(evidence, "settled", canonical_json({**record, "data": data}))
    _rows(lambda row: row.update(tool_name=name.value))({"evidence": evidence})
    for rule in ("recorded", "carried_unchanged"):
        claim = sample_claim(name, rule, (), ())
        step.actual["members"]["data"] = data
        assert binder._answers(schema, claim, binder.RULES[rule], (run,))
        step.actual["members"]["data"] = {"knob_schema": {"fields": [{"default": True}]}}
        with pytest.raises(ValueError, match="contradicts"):
            binder._answers(schema, claim, binder.RULES[rule], (run,))


@pytest.mark.parametrize("variant", _RECORDED)
@pytest.mark.parametrize("receipt", ["received", "settled"])
def test_each_key_of_a_stored_record_is_missed_when_it_is_gone(runs: tuple[Run, ...], variant: str, receipt: str) -> None:
    for key in _KEYS:

        def lose(row: dict[str, Any], key: str = key) -> None:
            del row[key]

        changed = altered(runs, "read", variant, _rows(lose, receipt))
        with pytest.raises(ValueError, match=rf"is not complete: .*read/{variant}: call 1: \['evidence/{receipt}/{key} is missing'\]"):
            binder._check_complete(_one(changed, "read", variant))


@pytest.mark.parametrize("key", ["another", "staged_proposal_id", "authority_arguments_hash"])
@pytest.mark.parametrize("variant", _RECORDED)
def test_a_key_that_is_not_due_is_an_error(runs: tuple[Run, ...], variant: str, key: str) -> None:
    changed = altered(runs, "read", variant, _rows(lambda row: row.update({key: None}), "settled"))
    with pytest.raises(ValueError, match=rf"read/{variant}: call 1: \['evidence/settled/{key} is unknown'\]"):
        binder._check_complete(_one(changed, "read", variant))


def test_the_record_of_a_change_that_waits_names_its_proposal(runs: tuple[Run, ...]) -> None:
    def waits(step: dict[str, Any]) -> None:
        step["actual"]["members"]["data"] = {"proposal_id": "p1"}

    def wrong(change: _Change) -> list[str]:
        def both(step: dict[str, Any]) -> None:
            waits(step)
            change(step)

        run = _one(altered(runs, "explicit", "staged.none", both), "explicit", "staged.none")
        return binder._wrong_keys(run, run.steps[0])

    missing = [f"evidence/{name}/staged_proposal_id is missing" for name in ("received", "settled")]
    assert wrong(lambda step: None) == missing
    assert wrong(_rows(lambda row: row.update(staged_proposal_id="p1"))) == []
    assert wrong(_rows(lambda row: row.update(staged_proposal_id="p2"), "settled")) == [missing[0], "evidence/settled/staged_proposal_id"]
    # Only a change that waits has one.
    run = _one(altered(runs, "read", "web.none", waits), "read", "web.none")
    assert run.surface.lifecycle is Lifecycle.CALL and binder._wrong_keys(run, run.steps[0]) == []


@pytest.mark.parametrize(
    ("variant", "keys", "wrong"),
    [
        ("web.none", ("authority_arguments_canonical", "authority_arguments_hash"), []),
        ("web.none", (), ["authority_arguments_canonical is missing", "authority_arguments_hash is missing"]),
        ("web.none", ("authority_arguments_hash",), ["authority_arguments_canonical is missing"]),
        ("mcp", (), []),
        ("mcp", ("authority_arguments_canonical",), ["authority_arguments_hash is missing"]),
    ],
)
def test_the_one_tool_with_ordered_arguments_keeps_both_of_their_keys(
    runs: tuple[Run, ...], variant: str, keys: tuple[str, ...], wrong: list[str]
) -> None:
    run = _one(runs, "read", variant)
    if keys:
        run = _one(altered(runs, "read", variant, _rows(lambda row: row.update(dict.fromkeys(keys, "x")))), "read", variant)
    run = replace(run, ref=replace(run.ref, tool=ToolId("set_pipeline")))
    assert binder._wrong_keys(run, run.steps[0]) == [f"evidence/{name}/{item}" for name in ("received", "settled") for item in wrong]


def test_a_refused_set_pipeline_call_can_have_neither_authority_key(runs: tuple[Run, ...]) -> None:
    """Both writers can refuse the arguments before they have a canonical form."""
    tool = ToolId("set_pipeline")
    arguments = {"extra": 2**53 + 1}
    for variant, actor in (("web.none", "composer-web:anonymous"), ("planner.none", "planner-user")):
        run = _one(runs, "extra", variant)
        (step,) = run.steps
        dispatch, error = begin_dispatch_or_arg_error(
            step.call_id,
            tool.value,
            CustodySafeArguments.of_call(tool.value, arguments),
            version_before=step.before["version"],
            actor=actor,
            wire_conformant=False,
        )
        assert isinstance(error, IntegerDomainError), variant
        code = "argument_canonicalization_failed"
        payload = argument_refusal_body(code=code, error="Tool 'set_pipeline' arguments are not canonical JSON (IntegerDomainError).")
        row = finish_arg_error(
            dispatch,
            error_class=type(error).__name__,
            error_message=type(error).__name__,
            error_category=ToolArgumentErrorCategory.CANONICALIZATION,
            error_payload=payload,
        )
        assert row.result_canonical is not None and row.result_hash is not None
        assert set(row.to_dict()) == set(_KEYS)
        received = Receipt(row.arguments_canonical, row.arguments_hash, row)
        settled = Receipt(row.result_canonical, row.result_hash, row)
        refusal = ToolArgumentError(
            argument="set_pipeline arguments",
            expected="numbers that JSON can represent exactly",
            actual_type=type(error).__name__,
            code=code,
        )
        wire = deepcopy(dict(step.wire))
        for block in wire["blocks"]:
            if block["call_id"] == step.call_id:
                block["text"] = json.dumps(payload)
        refused = replace(
            step,
            received=arguments,
            actual={**step.actual, **asdict(ToolArgumentErrorObservation(refusal))},
            wire=wire,
            evidence={
                "received": {"availability": "present", **asdict(received)},
                "settled": {"availability": "present", **asdict(settled)},
            },
        )
        call = replace(run, ref=replace(run.ref, tool=tool), steps=(refused,))
        assert not refused.executed and refused.admitted is None and refused.refusal == code, variant
        assert binder._wrong_keys(call, refused) == [], variant
        binder._check_complete(call)


# The notes on the wire form --------------------------------------------------------------------------------------------


def _notes(stamp: object, note: object) -> _Change:
    """The answer and the stored record say the same."""

    def alter(step: dict[str, Any]) -> None:
        if step["wire"]["availability"] == "present":
            step["wire"].update(strict_stamp=stamp, wire_conformant=note)
        _rows(lambda row: row.update(strict_sent=stamp, wire_conformant=note))(step)

    return alter


@pytest.mark.parametrize(
    ("case_id", "variant", "stamp", "note", "wrong"),
    [
        # Neither a plain audited call nor an MCP call is sent under a wire form.
        *[("read", variant, None, note, ["wire_conformant"]) for variant in ("direct.audited", "mcp") for note in (True, False, 0)],
        *[("read", variant, stamp, None, ["strict_stamp"]) for variant in ("direct.audited", "mcp") for stamp in (True, False, 0)],
        ("extra", "mcp", None, False, ["wire_conformant"]),
        ("read", "web.openai_strict", None, True, ["strict_stamp"]),
        ("read", "web.openai_strict", False, True, ["strict_stamp"]),
        ("read", "web.openai_strict", 1, True, ["strict_stamp"]),
        ("read", "web.none", False, True, ["strict_stamp"]),
        ("read", "web.none", None, None, ["wire_conformant"]),
        ("omitted", "planner.openai_strict", True, None, ["strict_stamp"]),
        ("omitted", "planner.openai_strict", None, False, ["wire_conformant"]),
    ],
)
def test_a_note_that_nobody_could_make_is_an_error(
    runs: tuple[Run, ...], case_id: str, variant: str, stamp: object, note: object, wrong: list[str]
) -> None:
    run = _one(altered(runs, case_id, variant, _notes(stamp, note)), case_id, variant)
    assert binder._wrong_notes(run, run.steps[0]) == wrong
    with pytest.raises(ValueError, match=rf"approved run is not complete: .*{case_id}/{variant}: call 1: .*{wrong[0]}"):
        binder._check_complete(run)


@pytest.mark.parametrize("place", ["answer", "record"])
@pytest.mark.parametrize("variant", ["web.openai_strict", "planner.none", "mcp"])
def test_the_answer_and_the_record_make_the_same_note(runs: tuple[Run, ...], variant: str, place: str) -> None:
    told = _one(runs, "read", variant).steps[0].wire["wire_conformant"]
    other = None if told is not None else False

    def alter(step: dict[str, Any]) -> None:
        if place == "answer":
            step["wire"]["wire_conformant"] = other
        else:
            _rows(lambda row: row.update(wire_conformant=other))(step)

    run = _one(altered(runs, "read", variant, alter), "read", variant)
    assert binder._wrong_notes(run, run.steps[0]) == ["wire_conformant"]


def test_opposite_boolean_notes_make_the_recording_incomplete(runs: tuple[Run, ...]) -> None:
    for variant in ("web.openai_strict", "planner.none"):
        original = _one(runs, "read", variant)
        for answer in (True, False):

            def disagree(step: dict[str, Any], answer: bool = answer) -> None:
                step["wire"]["wire_conformant"] = answer
                _rows(lambda row: row.update(wire_conformant=not answer))(step)

            (run,) = altered((original,), "read", variant, disagree)
            assert binder._wrong_notes(run, run.steps[0]) == ["wire_conformant"], (variant, answer)
            with pytest.raises(ValueError, match=rf"is not complete: .*read/{variant}: call 1: \['wire_conformant'\]"):
                binder._check_complete(run)


def test_a_strict_request_says_of_each_tool_whether_it_can_be_strict(runs: tuple[Run, ...]) -> None:
    """Some tools stay as they are on the strict wire. Their record says false, and neither true nor nothing."""
    for name, stamp in (("get_expression_grammar", True), ("set_metadata", True), ("set_source", False), ("upsert_node", False)):
        for told in (True, False, None):
            run = _one(runs, "read", "web.openai_strict")
            if told is not True:
                run = _one(altered(runs, "read", "web.openai_strict", _notes(told, True)), "read", "web.openai_strict")
            run = replace(run, ref=replace(run.ref, tool=ToolId(name)))
            assert binder._wrong_notes(run, run.steps[0]) == ([] if told is stamp else ["strict_stamp"]), (name, told)


def _refused_before_decoding(code: str, argument: str | None) -> _Change:
    def alter(step: dict[str, Any]) -> None:
        if argument is None:
            step["actual"] = {"kind": "refused-frame", "boundary": "web-reply", "code": code, "answer": "{}"}
        else:
            step["actual"].update(kind="raised", code=code, argument=argument)

    return alter


@pytest.mark.parametrize("variant", ["web.none", "web.openai_strict"])
@pytest.mark.parametrize(
    ("code", "argument", "empty"),
    [
        ("wire_json_bounds", None, True),
        ("wire_json_invalid", None, True),
        ("model_validation", "tool_calls", True),
        # A refusal of the tool's own arguments, and one of a call that is no object, come after somebody read the form.
        ("model_validation", "patch", False),
        ("schema_validation", "tool_calls", False),
        ("wire_not_object", None, False),
    ],
)
def test_the_web_leaves_the_note_empty_for_three_reasons_alone(
    runs: tuple[Run, ...], variant: str, code: str, argument: str | None, empty: bool
) -> None:
    stamp = True if variant.endswith("strict") else None
    for note in (None, True, False):

        def alter(step: dict[str, Any], note: object = note) -> None:
            _refused_before_decoding(code, argument)(step)
            _notes(stamp, note)(step)

        run = _one(altered(runs, "extra", variant, alter), "extra", variant)
        assert binder._wrong_notes(run, run.steps[0]) == ([] if (note is None) is empty else ["wire_conformant"]), note


def test_the_planner_has_no_such_reason(runs: tuple[Run, ...]) -> None:
    """It drops a reply that it cannot decode, so that no record of the call exists."""
    for code, argument in (("wire_json_bounds", None), ("model_validation", "tool_calls")):

        def alter(step: dict[str, Any], code: str = code, argument: str | None = argument) -> None:
            _refused_before_decoding(code, argument)(step)
            _notes(None, None)(step)

        run = _one(altered(runs, "extra", "planner.none", alter), "extra", "planner.none")
        assert binder._wrong_notes(run, run.steps[0]) == ["wire_conformant"]


@pytest.mark.parametrize(
    ("case_id", "variant"),
    [
        *[("explicit", variant) for variant in ("staged.none", "staged.openai_strict")],
        *[("read", variant) for variant in ("web.none", "web.openai_strict", "planner.none", "senior.openai_strict")],
        *[("extra", variant) for variant in ("web.none", "planner.openai_strict")],
        *[("array", variant) for variant in ("web.none", "web.openai_strict")],
    ],
)
def test_a_note_is_true_of_the_arguments_on_every_wire(runs: tuple[Run, ...], tool: binder._Tool, case_id: str, variant: str) -> None:
    """A session that approves each change has no obligation that would ask for it."""
    run = _one(runs, case_id, variant)
    binder._check_form_notes(tool, run)
    note, stamp = run.steps[0].wire["wire_conformant"], run.steps[0].wire["strict_stamp"]
    assert note is (case_id in ("read", "explicit"))
    changed = _one(altered(runs, case_id, variant, _notes(stamp, not note)), case_id, variant)
    # Nothing is missing from it. It is only not true.
    binder._check_complete(changed)
    with pytest.raises(ValueError, match=rf"is not true: .*{case_id}/{variant}: call 1: the record says {not note} of a call that breaks"):
        binder._check_form_notes(tool, changed)


def test_the_judge_asks_every_run_whether_its_note_is_true(runs: tuple[Run, ...]) -> None:
    from tests.unit.web.composer.tool_dictionary.claim_samples import assess_sample

    live = snapshot_live_registrars()
    changed = altered(deepcopy(runs), "explicit", "staged.none", _notes(None, False))
    assert _one(changed, "explicit", "staged.none").surface.member.path is EntryPath.WEB
    with pytest.raises(ValueError, match=r"is not true: .*explicit/staged\.none"):
        assess_sample(live, changed, EntryDocument(_TOOL, ()))
