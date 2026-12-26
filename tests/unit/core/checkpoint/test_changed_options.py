"""What a refused resume says about the steps and options that differ from the start of the run."""

from __future__ import annotations

import json
from typing import Any

import pytest

from elspeth.contracts.enums import NodeType
from elspeth.core.canonical import canonical_json
from elspeth.core.checkpoint.changed_options import describe_changes
from elspeth.core.config import node_identity_config, sanitize_node_config_for_audit
from elspeth.core.dag import ExecutionGraph
from elspeth.core.security import secret_fingerprint

_Steps = dict[tuple[NodeType, str, str], dict[str, Any]]
_ONE = "key-of-the-start"
_OTHER = "another-key"
_EITHER = "ELSPETH_FINGERPRINT_KEY or a credential in these options is not the one that the run started with."
_REMOVED = "The run started with ELSPETH_FINGERPRINT_KEY, and now it is not set. Set the old key again, and the run can be resumed."
_ADDED = "The run started without ELSPETH_FINGERPRINT_KEY, and now it is set. Remove it again, and the run can be resumed."
_PUT_BACK = "Put the old steps and options back to resume the run."
_TOLD = (_EITHER, _REMOVED, _ADDED, _PUT_BACK)

_NESTED = (NodeType.SINK, "out", "dataverse")
_DATABASE = (NodeType.SINK, "table", "database")
_ADDRESS = (NodeType.TRANSFORM, "read_pages", "web_scrape")
_BATCH = (NodeType.AGGREGATION, "batch", "blob_fetch")


def _dsn(password: str) -> str:
    return f"postgresql+psycopg://writer:{password}@records.example.org/results"  # secret-scan: allow-this-line


_NO_KEY_AND_NO_DEVELOPER_MODE = ""


def _use_key(monkeypatch: pytest.MonkeyPatch, key: str | None) -> None:
    if not key:
        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)
        monkeypatch.setenv("ELSPETH_ALLOW_RAW_SECRETS", "true" if key is None else "false")
    else:
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", key)
        monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)


def _graph(steps: _Steps) -> ExecutionGraph:
    graph = ExecutionGraph()
    for (kind, name, plugin), config in steps.items():
        prefix = "config_gate" if kind is NodeType.GATE else kind.value
        digest = secret_fingerprint(canonical_json(node_identity_config(config, plugin_name=plugin)), key=b"id")[:12]
        graph.add_node(f"{prefix}_{name}_{digest}", node_type=kind, plugin_name=plugin, config=config)
    return graph


def _told(monkeypatch: pytest.MonkeyPatch, start: tuple[str | None, _Steps], resume: tuple[str | None, _Steps]) -> str:
    _use_key(monkeypatch, start[0])
    graph = _graph(start[1])
    recorded = {}
    for node_id in graph.get_nx_graph().nodes():
        info = graph.get_node_info(node_id)
        recorded[node_id] = json.loads(canonical_json(sanitize_node_config_for_audit(info.config, plugin_name=info.plugin_name)))
    _use_key(monkeypatch, resume[0])
    return describe_changes(recorded, _graph(resume[1]))


@pytest.mark.parametrize(
    ("step", "shown", "config"),
    [
        (_NESTED, "sink 'out' (auth.client_secret)", lambda secret: {"auth": {"client_id": "app", "client_secret": secret}}),
        (_DATABASE, "sink 'table' (url)", lambda secret: {"url": _dsn(secret), "table": "results"}),
        (_ADDRESS, "transform 'read_pages' (url)", lambda secret: {"url": f"https://pages.example.org/a?api_key={secret}&page=2"}),
        (_BATCH, "aggregation 'batch' (url)", lambda secret: {"trigger": 5, "options": {"url": f"https://a.example/b?sig={secret}"}}),
    ],
    ids=["nested", "database_url", "web_address", "one_level_down"],
)
@pytest.mark.parametrize(
    ("at_the_start", "at_the_resume", "expected"),
    [
        ((_ONE, "first-Qz5"), (_OTHER, "first-Qz5"), _EITHER),
        ((_ONE, "first-Qz5"), (_ONE, "second-Xw8"), _EITHER),
        ((_ONE, "first-Qz5"), (None, "first-Qz5"), _REMOVED),
        ((_ONE, "first-Qz5"), (_NO_KEY_AND_NO_DEVELOPER_MODE, "first-Qz5"), _REMOVED),
        ((None, "first-Qz5"), (_ONE, "first-Qz5"), _ADDED),
    ],
    ids=["other_key", "other_credential", "key_removed", "key_removed_strict", "key_added"],
)
def test_the_text_names_the_option_and_what_to_put_back(
    monkeypatch: pytest.MonkeyPatch, step: Any, shown: str, config: Any, at_the_start: Any, at_the_resume: Any, expected: str
) -> None:
    (key, secret), (other_key, other_secret) = at_the_start, at_the_resume
    text = _told(monkeypatch, (key, {step: config(secret)}), (other_key, {step: config(other_secret)}))

    assert f"Changed since the start: {shown}. " in text
    assert [sentence for sentence in _TOLD if sentence in text] == [expected]
    values = [_ONE, _OTHER, "first-Qz5", "second-Xw8"]
    values += [secret_fingerprint(value, key=used.encode()) for value in values for used in (_ONE, _OTHER)]
    assert not [value for value in values if value in text]


def test_a_credential_that_kept_its_fingerprint_rules_out_another_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Also when it belongs to a step that did not change."""
    before: _Steps = {_NESTED: {"api_key": "kept"}, _DATABASE: {"url": _dsn("first"), "table": "results"}}
    after: _Steps = before | {_DATABASE: {"url": _dsn("second"), "table": "results"}}

    text = _told(monkeypatch, (_ONE, before), (_ONE, after))

    assert "Changed since the start: sink 'table' (url). " in text
    assert [sentence for sentence in _TOLD if sentence in text] == [_PUT_BACK]


def test_the_same_credential_at_another_step_proves_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    other_place = (NodeType.SINK, "other", "dataverse")
    text = _told(
        monkeypatch,
        (_ONE, {_NESTED: {"api_key": "one"}, other_place: {"api_key": "two"}}),
        (_ONE, {_NESTED: {"api_key": "two"}, other_place: {"api_key": "one"}}),
    )
    assert [sentence for sentence in _TOLD if sentence in text] == [_EITHER]


def test_the_same_credential_at_another_option_proves_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    text = _told(
        monkeypatch,
        (_ONE, {_NESTED: {"api_key": "one", "client_secret": "two"}}),
        (_ONE, {_NESTED: {"api_key": "two", "client_secret": "one"}}),
    )
    assert "Changed since the start: sink 'out' (api_key, client_secret). " in text
    assert [sentence for sentence in _TOLD if sentence in text] == [_EITHER]


@pytest.mark.parametrize("key", [_ONE, None], ids=["key", "no_key"])
def test_other_options_and_steps_are_named(monkeypatch: pytest.MonkeyPatch, key: str | None) -> None:
    gone = (NodeType.GATE, "sort", "config_gate")
    added = (NodeType.ROW_UNION, "join", "row_union")
    options = {"api_key": "kept", "mode": {"kind": "old"}, "lines": 1}
    text = _told(
        monkeypatch,
        (key, {_NESTED: options, gone: {"condition": "True"}}),
        (key, {_NESTED: {"api_key": "kept", "mode": {"kind": "new"}, "rows": 1}, added: {"branches": ["a", "b"]}}),
    )
    assert text == (
        "New since the start: row union 'join'. Missing since the start: gate 'sort'. "
        f"Changed since the start: sink 'out' (lines, mode, rows). {_PUT_BACK} "
    )


def test_another_key_and_another_option_are_both_told(monkeypatch: pytest.MonkeyPatch) -> None:
    text = _told(monkeypatch, (_ONE, {_NESTED: {"api_key": "kept", "lines": 1}}), (_OTHER, {_NESTED: {"api_key": "kept", "lines": 2}}))
    assert "sink 'out' (api_key, lines). " in text
    assert [sentence for sentence in _TOLD if sentence in text] == [_EITHER, _PUT_BACK]


def test_developer_mode_names_a_changed_raw_credential_option(monkeypatch: pytest.MonkeyPatch) -> None:
    before: _Steps = {_NESTED: {"headers": {"customer_key": "Title One"}}}
    after: _Steps = {_NESTED: {"headers": {"customer_key": "Title Two"}}}

    text = _told(monkeypatch, (None, before), (None, after))

    assert text == "Changed since the start: sink 'out' (headers.customer_key). Put the old steps and options back to resume the run. "
