"""Compare import admission with independent saves and reads of the same YAML."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import Dialect, select
from sqlalchemy.dialects import postgresql, sqlite
from tests.unit.web._sync_asgi_client import SyncASGITestClient
from tests.unit.web.sessions.test_routes import _close_app_session_engines as _close_app_session_engines
from tests.unit.web.sessions.test_routes import _make_app

from elspeth.web.composer.state import CompositionRestoreError, CompositionState, EdgeSpec
from elspeth.web.composer.yaml_importer import composition_state_from_runtime_yaml
from elspeth.web.sessions import converters
from elspeth.web.sessions.models import composition_states_table
from elspeth.web.sessions.routes.composer import state


def _yaml(note: str) -> str:
    return f"""sinks:
  main:
    plugin: json
    on_write_failure: discard
    options:
      path: outputs/out.json
      note: {note}
"""


_PAIR = r'"\ud83d\ude00"'
_HALVES = "\ud83d\ude00"
_TEXT = "a" * 100_000
_VALUES: dict[str, tuple[str, object]] = {
    "pair": (_PAIR, "😀"),
    "list": (f"[{_PAIR}]", ["😀"]),
    "object": (f'{{"x": {_PAIR}}}', {"x": "😀"}),
    "key": (f"{{{_PAIR}: 1}}", {"😀": 1}),
    "literal": ('"😀"', "😀"),
    "other planes": (r'"\U0001d11e\U00020000"', "𝄞𠀀"),
    "combining": (r'"e\u0301"', "e\u0301"),
    "empty text": ('""', ""),
    "empty list": ("[]", []),
    "empty object": ("{}", {}),
    "nested": ("[[[1]], []]", [[[1]], []]),
    "tuple": ("[1, 2]", [1, 2]),
    "zero": ("0", 0),
    "negative zero": ("-0.0", -0.0),
    "float and integer": ("[1.0, 1]", [1.0, 1]),
    "large float": ("1.0e+16", 1e16),
    "small float": ("1.0e-7", 1e-7),
    "last integer": (str(2**53 - 1), 2**53 - 1),
    "true": ("true", True),
    "false": ("false", False),
    "null": ("null", None),
    "numeric key": ('{"1": 1}', {"1": 1}),
    "boolean key": ('{"true": 1}', {"true": 1}),
    "dot": ('{"a.b": 1}', {"a.b": 1}),
    "space": ('{"a b": 1}', {"a b": 1}),
    "line break key": (r'{"a\nb": 1}', {"a\nb": 1}),
    "line break": (r'"a\nb"', "a\nb"),
    "tab": (r'"a\tb"', "a\tb"),
    "line separator": (r'"a\u2028b"', "a\u2028b"),
    "nul": (r'"a\u0000b"', "a\x00b"),
    "long": (_TEXT, _TEXT),
}


@pytest.mark.asyncio
async def test_import_agrees_with_opening_the_saved_value(tmp_path: Path) -> None:
    app, service = _make_app(tmp_path)
    client = SyncASGITestClient(app)
    session = await service.create_session("alice", "Stored values", "local")
    url = f"/api/sessions/{session.id}/state"
    for label, (written, expected) in _VALUES.items():
        body = {"yaml": _yaml(written)}
        if label == "tuple":
            assert isinstance(composition_state_from_runtime_yaml(body["yaml"]).outputs[0].options["note"], tuple)
        admitted = client.post(f"{url}/yaml", json=body)
        with patch.object(state, "require_draft_that_can_be_opened", autospec=True, side_effect=lambda draft, **_: draft) as skipped:
            saved = client.post(f"{url}/yaml", json=body)
            skipped.assert_called_once()
        opened = client.get(url)
        assert (admitted.status_code, saved.status_code, opened.status_code) == (200, 200, 200), (label, admitted.text, saved.text)
        assert opened.json()["id"] == saved.json()["id"] != admitted.json()["id"], label
        # Python equality alone would equate true with 1 and lose the sign of zero.
        for response in (admitted, opened):
            assert json.dumps(response.json()["outputs"][0]["options"]["note"]) == json.dumps(expected), label


@pytest.mark.asyncio
@pytest.mark.parametrize("written", [r'"\ud800"', r'{"\udc00": 1}', str(2**53), ".nan", ".inf", f'{{{_PAIR}: 1, "😀": 2}}'])
async def test_import_refuses_unrepresentable_values_before_saving(tmp_path: Path, written: str) -> None:
    app, service = _make_app(tmp_path)
    session = await service.create_session("alice", "Refused value", "local")
    response = SyncASGITestClient(app).post(f"/api/sessions/{session.id}/state/yaml", json={"yaml": _yaml(written)})
    assert response.status_code == 400, response.text
    with app.state.session_engine.connect() as conn:
        assert conn.execute(select(composition_states_table)).all() == []


@pytest.mark.asyncio
async def test_unreadable_import_gets_the_same_refusal_before_saving(tmp_path: Path) -> None:
    app, service = _make_app(tmp_path)
    session = await service.create_session("alice", "Restore refusal", "local")
    with patch.object(converters, "composition_payload_from_columns", autospec=True, side_effect=CompositionRestoreError("unreadable")):
        response = SyncASGITestClient(app).post(f"/api/sessions/{session.id}/state/yaml", json={"yaml": _yaml(_PAIR)})
    assert response.status_code == 400, response.text
    assert "Its content cannot be stored as it is written." in response.json()["detail"]
    assert await service.get_current_state(session.id) is None


@pytest.mark.parametrize("dialect", [sqlite.dialect(), postgresql.dialect()], ids=["sqlite", "postgresql"])
def test_import_returns_decoded_keys_and_refuses_collisions(dialect: Dialect) -> None:
    # The importer joins two halves itself. This check also takes drafts that do not come from a YAML text.
    plain = composition_state_from_runtime_yaml(_yaml("plain"))

    def noted(note: object) -> CompositionState:
        return replace(plain, outputs=(replace(plain.outputs[0], options={**plain.outputs[0].options, "note": note}),))

    checked = state.require_draft_that_can_be_opened(noted({_HALVES: 1, "other": 2}), dialect=dialect)
    assert list(checked.outputs[0].options["note"].items()) == [("😀", 1), ("other", 2)]
    with pytest.raises(HTTPException) as refused:
        state.require_draft_that_can_be_opened(noted({_HALVES: 1, "😀": 2}), dialect=dialect)
    assert refused.value.status_code == 400


@pytest.mark.parametrize("note", ["\ud800", {"\udc00": 1}])
def test_the_draft_check_itself_refuses_a_single_half(note: object) -> None:
    draft = composition_state_from_runtime_yaml(_yaml(_PAIR))
    output = replace(draft.outputs[0], options={"note": note})
    with pytest.raises(HTTPException) as refused:
        state.require_draft_that_can_be_opened(replace(draft, outputs=(output,)), dialect=sqlite.dialect())
    assert refused.value.status_code == 400
    assert "Its content cannot be stored as it is written." in refused.value.detail


def test_the_refusal_names_the_output_as_read_back() -> None:
    draft = composition_state_from_runtime_yaml(_yaml("1").replace("main:", r'"A\ud83d\ude00":'))
    with pytest.raises(HTTPException) as refused:
        state.require_draft_that_can_be_opened(draft, dialect=sqlite.dialect())
    assert refused.value.status_code == 400
    assert "Output name 'A😀' must be lowercase" in refused.value.detail


_CAPITALS = "Sources, outputs and queues take names in lower case, and two names may not differ only in capitals."


@pytest.mark.parametrize(
    ("old", "new", "capitals"),
    [
        ("  rows:", "  Rows:", True),
        ("  main:", "  MAIN:", True),
        ("sinks:", "queues:\n  Waiting: {}\nsinks:", True),
        ("  rows:", f"  {'r' * 200}:", False),
        ("  rows:", "  __rows:", False),
        ("name: step", f"name: Step{'p' * 200}", False),
        ("name: step", "name: __Step", False),
    ],
)
def test_the_rule_for_capitals_is_named_only_where_it_was_broken(old: str, new: str, capitals: bool) -> None:
    draft = composition_state_from_runtime_yaml(_PARTS.replace(old, new).replace("NOTE", "plain"))
    with pytest.raises(HTTPException) as refused:
        state.require_draft_that_can_be_opened(draft, dialect=sqlite.dialect())
    start, end = (
        "This pipeline was not imported, because it could not be opened afterwards. ",
        " Correct the YAML file and import it again.",
    )
    detail = refused.value.detail
    assert detail.startswith(start) and detail.endswith(end)
    assert (_CAPITALS in detail) is capitals
    reasons = detail.removeprefix(start).removesuffix(end)
    assert reasons.removesuffix(f" {_CAPITALS}").endswith(".") and ".." not in reasons


def test_steps_that_differ_only_in_capitals_are_imported() -> None:
    step = "  - {name: STEP, plugin: passthrough, input: more, on_success: main, on_error: discard, options: {schema: {mode: observed}}}"
    text = _PARTS.replace("NOTE", "plain").replace("sinks:", f"{step}\nsinks:")
    state.require_draft_that_can_be_opened(composition_state_from_runtime_yaml(text), dialect=sqlite.dialect())


_PARTS = """sources:
  rows:
    plugin: csv
    on_success: read
    options: {on_validation_failure: discard, note: NOTE, schema: {mode: observed}}
transforms:
  - name: step
    plugin: passthrough
    input: read
    on_success: main
    on_error: discard
    options: {note: NOTE, schema: {mode: observed}}
sinks:
  main:
    plugin: json
    on_write_failure: discard
    options: {path: outputs/out.json, note: NOTE}
"""


@pytest.mark.parametrize("part", ["sources", "nodes", "outputs", "edges", "metadata"])
def test_every_part_of_the_draft_is_judged_as_it_is_read_back(part: str) -> None:
    plain = composition_state_from_runtime_yaml(_PARTS.replace("NOTE", "plain"))
    halves = {
        "sources": {name: replace(source, options={**source.options, "note": _HALVES}) for name, source in plain.sources.items()},
        "nodes": tuple(replace(node, options={**node.options, "note": _HALVES}) for node in plain.nodes),
        "outputs": tuple(replace(output, options={**output.options, "note": _HALVES}) for output in plain.outputs),
        "edges": (EdgeSpec("edge", "step", "main", "on_success", _HALVES),),
        "metadata": replace(plain.metadata, name=_HALVES),
    }
    candidate = replace(plain, **{part: halves[part]})
    assert not state.qualify_editable_checkpoint(candidate).eligible
    state.require_draft_that_can_be_opened(candidate, dialect=sqlite.dialect())
