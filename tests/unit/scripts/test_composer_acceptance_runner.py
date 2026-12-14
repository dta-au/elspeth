"""Exercise battery pause/resume over the real offline scenario oracles."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import sqlite3
import stat
import subprocess
import sys
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
from scripts.composer_acceptance import runner, serve
from scripts.composer_acceptance.runner import ApiClient, _preview_seen, compose, run_case
from scripts.composer_acceptance.runner import assert_frozen as measured_assert_frozen
from scripts.composer_acceptance.runner import runtime_evidence as measured_runtime_evidence
from scripts.composer_acceptance.serve import ACCEPTANCE_PLUGIN_ALLOWLIST, check_fixture_availability, validate_resume

from tests.unit.scripts.test_composer_convergence_checks import CASES, _evidence, _positive


class ScenarioApi(ApiClient):
    def __init__(self, case: dict, review_kind: str | None = None):
        super().__init__("http://127.0.0.1:18473")
        self.case = case
        self.review_kind = review_kind if review_kind is not None else case["review_policy"]["allowed_types"][0]
        self.state, self.run, self.outputs = _positive(case)
        self.state.update(session_id="session-test", version=1, edges=[])
        self.sent: list[tuple[str, dict | None]] = []
        self.pending = False
        self.approved = False
        self.turns = 0
        self.operations: dict[str, dict] = {}

    def json(self, path: str, body: dict | None = None):
        self.sent.append((path, body))
        if path == "/api/sessions":
            return {"id": "session-test"}
        if path.endswith("/blobs/inline"):
            return {"id": "blob-test"}
        if path.endswith("/interpretations?status=pending"):
            return {
                "events": [
                    {
                        "id": "review-test",
                        "kind": self.review_kind,
                        "llm_draft": "Review the synthetic fixture",
                    }
                ]
                if self.pending
                else []
            }
        if path.endswith("/interpretations/review-test/prompt"):
            assert body is None
            return {"anchor": "b" * 64}
        if path.endswith("/interpretations/review-test/resolve"):
            expected = {"choice": "accepted_as_drafted"}
            if self.review_kind == "llm_prompt_template":
                expected["reviewed_anchor"] = "b" * 64
            assert body == expected
            self.pending = False
            self.approved = True
            return {"resolved": True}
        if path.endswith("/messages") and body is not None:
            self.turns += 1
            if not self.approved:
                self.pending = True
            operation_id = body["operation_id"]
            assert body["state_id"] == self.state["id"]
            result = {"message": {"content": "Fixture proposal"}}
            self.operations[operation_id] = {"status": "completed", "operation_id": operation_id, "result": result}
            return {"operation_id": operation_id, "status": "queued", "poll_path": "/api/sessions/session-test/operations/" + operation_id}
        if "/operations/" in path:
            return self.operations[path.rsplit("/", 1)[-1]]
        if path.endswith("/messages?include_raw_content=true"):
            return [
                {
                    "composition_state_id": self.state["id"],
                    "tool_calls": [{"function": {"name": "preview_pipeline"}, "outcome": "completed", "wire_conformant": True}],
                }
            ]
        if path.endswith("/state"):
            return self.state
        if "/state/versions?" in path:
            return [self.state]
        if path.endswith("/validate"):
            return {"is_valid": True, "errors": []}
        if path.endswith("/execute"):
            return {"run_id": "run-test"}
        if path == "/api/runs/run-test":
            return self.run
        if path.endswith("/outputs"):
            return {"artifacts": [{"path_or_uri": name, "artifact_id": str(i)} for i, name in enumerate(self.outputs)]}
        raise AssertionError(path)

    def raw(self, path: str, body: dict | None = None) -> bytes:
        assert path.endswith("/content")
        index = int(path.split("/")[-2])
        return list(self.outputs.values())[index]


@pytest.fixture(autouse=True)
def isolated_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner, "assert_frozen", lambda output: "frozen-test-source")
    monkeypatch.setattr(
        runner, "runtime_evidence", lambda output, out, case, state, run: {**_evidence(case, state, run), "sink_effects": []}
    )


def _session_store(tmp_path: Path, provider_calls: dict[str, int] | None = None) -> None:
    """A sessions store holding the given number of provider-call audit records per session (one for the fakes' session)."""
    (tmp_path / "data").mkdir()
    with sqlite3.connect(tmp_path / "data" / "sessions.db") as db:
        db.execute("CREATE TABLE chat_messages(session_id TEXT, tool_calls TEXT, sequence_no INTEGER)")
        for session_id, count in ({"session-test": 1} if provider_calls is None else provider_calls).items():
            for sequence in range(count):
                record = [{"_kind": "llm_call_audit", "call": {"sequence": sequence}}]
                db.execute("INSERT INTO chat_messages VALUES (?, ?, ?)", (session_id, json.dumps(record), sequence))


def test_review_requires_exact_explicit_acceptance_and_resume_preserves_turns(tmp_path: Path) -> None:
    case = next(case for case in CASES if case["id"] == "01_cleanup_edit")
    api = ScenarioApi(case)
    _session_store(tmp_path)
    first = run_case(api, case, tmp_path, set())
    assert first["status"] == "needs_review"
    assert api.turns == 1
    assert not api.approved
    still_waiting = run_case(api, case, tmp_path, {"a-different-event"})
    assert still_waiting["status"] == "needs_review"
    assert api.turns == 1
    final = run_case(api, case, tmp_path, {"review-test"})
    assert final["status"] == "passed"
    assert api.approved
    assert api.turns == len(case["turns"])
    assert final["repair_turns"] == 0
    assert all("/state" not in path or body is None for path, body in api.sent)
    checkpoint = json.loads((tmp_path / "cases" / case["id"] / "checkpoint.json").read_text())
    assert checkpoint["status"] == "passed"


def test_prompt_review_is_resolved_with_the_anchor_of_its_snapshot(tmp_path: Path) -> None:
    case = next(case for case in CASES if case["id"] == "01_cleanup_edit")
    api = ScenarioApi(case, review_kind="llm_prompt_template")
    _session_store(tmp_path)
    assert run_case(api, case, tmp_path, set())["status"] == "needs_review"
    final = run_case(api, case, tmp_path, {"review-test"})
    assert final["status"] == "passed"
    assert api.approved
    sent_paths = [path for path, _body in api.sent]
    prompt_read = sent_paths.index("/api/sessions/session-test/interpretations/review-test/prompt")
    assert prompt_read < sent_paths.index("/api/sessions/session-test/interpretations/review-test/resolve")


@pytest.mark.parametrize(
    "state_id,outcome,conformant,expected",
    [
        ("current", "completed", True, True),
        ("old", "completed", True, False),
        ("current", "ARG_ERROR", True, False),
        ("current", "completed", False, False),
    ],
)
def test_preview_requires_bound_state_success(state_id: str, outcome: str, conformant: bool, expected: bool) -> None:
    messages = [
        {
            "composition_state_id": state_id,
            "tool_calls": [{"function": {"name": "preview_pipeline"}, "outcome": outcome, "wire_conformant": conformant}],
        }
    ]
    state = _preview_state("current", 1)
    assert _preview_seen(messages, state, [state]) is expected


def _preview_state(state_id: str, version: int) -> dict:
    return {
        "id": state_id,
        "version": version,
        "session_id": "session-test",
        "sources": {"input": {"plugin": "csv", "options": {"blob_ref": "source-blob"}}},
        "nodes": [{"id": "trim", "node_type": "transform", "plugin": "truncate", "options": {"fields": {"note": 3}}}],
        "edges": [],
        "outputs": [{"name": "cleaned", "plugin": "csv", "options": {"path": "cleaned.csv"}}],
        "metadata": {"name": "cleanup"},
    }


def test_preview_before_mutation_in_same_message_is_stale() -> None:
    preview = {"function": {"name": "preview_pipeline"}, "outcome": "completed", "wire_conformant": True}
    edit = {"function": {"name": "patch_node_options"}, "outcome": "applied", "applied_state_version": 2}
    old = _preview_state("old", 1)
    state = _preview_state("current", 2)
    old["nodes"][0]["options"]["fields"]["note"] = 5
    versions = [old, state]
    assert not _preview_seen([{"composition_state_id": "old", "tool_calls": [preview, edit]}], state, versions)
    assert _preview_seen([{"composition_state_id": "old", "tool_calls": [edit, preview]}], state, versions)
    assert not _preview_seen(
        [{"composition_state_id": "old", "tool_calls": [{**edit, "applied_state_version": None}, preview]}], state, versions
    )


def test_preview_survives_post_compose_and_metadata_only_saves() -> None:
    # Captured live ordering: preview(v4), post_compose(v5), metadata(v6),
    # post_compose(v7). The executable pipeline did not change after preview.
    messages = [
        {
            "composition_state_id": "v4",
            "tool_calls": [{"function": {"name": "preview_pipeline"}, "outcome": "completed", "wire_conformant": True}],
        },
        {
            "composition_state_id": "v5",
            "tool_calls": [{"function": {"name": "set_metadata"}, "outcome": "applied", "applied_state_version": 6}],
        },
    ]
    versions = [_preview_state(f"v{i}", i) for i in range(4, 8)]
    versions[2]["metadata"]["description"] = "Three characters"
    versions[3]["metadata"] = versions[2]["metadata"]
    assert _preview_seen(messages, versions[-1], versions)


@pytest.mark.parametrize("changed", ["nodes", "sources", "edges", "outputs", "source_order", "branch_order"])
def test_preview_cannot_cover_changed_executable_content(changed: str) -> None:
    before = _preview_state("previewed", 1)
    before["sources"]["second"] = {"plugin": "csv", "options": {"blob_ref": "second-blob"}}
    before["nodes"].append({"id": "join", "node_type": "coalesce", "branches": {"left": "left_done", "right": "right_done"}})
    final = deepcopy(before)
    final.update(id="final", version=2)
    if changed == "nodes":
        final["nodes"][0]["options"]["fields"]["note"] = 4
    elif changed == "sources":
        final["sources"]["input"]["options"]["blob_ref"] = "different-blob"
    elif changed == "edges":
        final["edges"] = [{"from_node": "trim", "to_node": "cleaned", "edge_type": "on_error"}]
    elif changed == "outputs":
        final["outputs"][0]["options"]["path"] = "other.csv"
    elif changed == "source_order":
        final["sources"] = dict(reversed(list(final["sources"].items())))
    else:
        final["nodes"][1]["branches"] = {"right": "right_done", "left": "left_done"}
    messages = [
        {
            "composition_state_id": "previewed",
            "tool_calls": [{"function": {"name": "preview_pipeline"}, "outcome": "completed", "wire_conformant": True}],
        }
    ]
    assert not _preview_seen(messages, final, [before, final])


def test_preview_rejects_missing_or_foreign_history() -> None:
    state = _preview_state("current", 1)
    messages = [
        {
            "composition_state_id": "current",
            "tool_calls": [{"function": {"name": "preview_pipeline"}, "outcome": "completed", "wire_conformant": True}],
        }
    ]
    assert not _preview_seen(messages, state, [])
    with pytest.raises(ValueError, match="another session"):
        _preview_seen(messages, state, [{**state, "session_id": "other"}])
    with pytest.raises(ValueError, match="duplicate identities"):
        _preview_seen(messages, state, [state, state])


def test_preview_option_dictionary_key_order_is_not_executable_order() -> None:
    before = _preview_state("old", 1)
    before["nodes"][0]["options"]["suffix"] = ""
    final = deepcopy(before)
    final.update(id="final", version=2)
    final["nodes"][0]["options"] = dict(reversed(list(final["nodes"][0]["options"].items())))
    messages = [
        {
            "composition_state_id": "old",
            "tool_calls": [{"function": {"name": "preview_pipeline"}, "outcome": "completed", "wire_conformant": True}],
        }
    ]
    assert _preview_seen(messages, final, [before, final])


class HistoryApi(ApiClient):
    def __init__(self) -> None:
        super().__init__("http://127.0.0.1:18473")
        self.paths: list[str] = []

    def json(self, path: str, body: dict | None = None):
        self.paths.append(path)
        assert body is None
        if path.endswith("offset=0"):
            return [_preview_state(f"v{i}", i) for i in range(200)]
        assert path.endswith("offset=200")
        return [_preview_state("last", 200)]


def test_preview_history_fetches_all_version_pages() -> None:
    api = HistoryApi()
    versions = runner._state_versions(api, "/api/sessions/session-test")
    assert len(versions) == 201
    assert versions[-1]["id"] == "last"
    assert len(api.paths) == 2


class TimeoutApi(ApiClient):
    def json(self, path: str, body: dict | None = None):
        raise TimeoutError("HTTP worker failed")


@pytest.mark.timeout(5)
def test_worker_timeout_propagates_instead_of_polling_forever(tmp_path: Path) -> None:
    with pytest.raises(TimeoutError, match="HTTP worker failed"):
        compose(TimeoutApi("http://127.0.0.1:18473"), "/api/sessions/test", "test", tmp_path, 1)


class InterruptedApi(ScenarioApi):
    interrupted = False

    def json(self, path: str, body: dict | None = None):
        if path == "/api/runs/run-test" and not self.interrupted:
            self.interrupted = True
            raise KeyboardInterrupt
        return super().json(path, body)


@pytest.mark.parametrize("receipt_only", [False, True])
def test_runtime_resume_does_not_execute_again(tmp_path: Path, receipt_only: bool) -> None:
    case = CASES[0]
    api = InterruptedApi(case)
    api.approved = True
    _session_store(tmp_path)
    with pytest.raises(KeyboardInterrupt):
        run_case(api, case, tmp_path, set())
    path = tmp_path / "cases" / case["id"] / "checkpoint.json"
    if receipt_only:
        checkpoint = json.loads(path.read_text())
        checkpoint["status"] = "execute_requested"
        del checkpoint["run_id"]
        runner.save(path, checkpoint)
    result = run_case(api, case, tmp_path, set())
    assert result["status"] == "passed"
    assert result["run_id"] == "run-test"
    assert sum(path.endswith("/execute") for path, _ in api.sent) == 1


def test_scenario_mutation_cannot_relabel_previous_result(tmp_path: Path) -> None:
    case = CASES[0]
    api = ScenarioApi(case)
    _session_store(tmp_path)
    run_case(api, case, tmp_path, set())
    with pytest.raises(ValueError, match="Scenario changed"):
        run_case(api, {**case, "title": "changed"}, tmp_path, set())


def test_frozen_check_rejects_mutation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner.save(tmp_path / "source-before.json", {"content_sha256": "original"})
    monkeypatch.setattr(runner, "fingerprint", lambda root: {"content_sha256": "original"})
    assert measured_assert_frozen(tmp_path) == "original"
    monkeypatch.setattr(runner, "fingerprint", lambda root: {"content_sha256": "changed"})
    with pytest.raises(ValueError, match="source changed"):
        measured_assert_frozen(tmp_path)


def test_resume_cannot_change_service_model(tmp_path: Path) -> None:
    config = {"planner": "original", "runtime_model": "runtime", "max_provider_calls": 200}
    source = {"content_sha256": "same"}
    runner.save(tmp_path / "service-config.json", config)
    runner.save(tmp_path / "source-before.json", source)
    validate_resume(tmp_path, config, source)
    with pytest.raises(ValueError, match="configuration changed"):
        validate_resume(tmp_path, {**config, "planner": "other"}, source)


def test_fixture_policy_requires_every_requested_plugin() -> None:
    from pydantic import SecretBytes

    from elspeth.web.config import WebSettings

    scenarios = Path(__file__).resolve().parents[2] / "fixtures/composer_convergence"
    settings = WebSettings(
        plugin_allowlist=ACCEPTANCE_PLUGIN_ALLOWLIST,
        composer_max_composition_turns=12,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=6,
        composer_timeout_seconds=900,
        composer_transport_idle_ceiling_seconds=960,
        composer_rate_limit_per_minute=100,
        shareable_link_signing_key=SecretBytes(secrets.token_bytes(32)),
        secret_key=secrets.token_urlsafe(48),
    )
    check_fixture_availability(settings, scenarios)
    without_truncation = settings.model_copy(
        update={"plugin_allowlist": tuple(p for p in ACCEPTANCE_PLUGIN_ALLOWLIST if p != "transform:truncate")}
    )
    with pytest.raises(ValueError, match="transform:truncate"):
        check_fixture_availability(without_truncation, scenarios)
    with pytest.raises(ValueError, match="disabled"):
        check_fixture_availability(settings.model_copy(update={"plugin_allowlist": ()}), scenarios)


def test_custom_fixture_mutation_during_execution_cannot_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    case = CASES[0]
    api = ScenarioApi(case)
    api.approved = True
    _session_store(tmp_path)
    fixture = tmp_path / "custom.json"
    runner.save(fixture, case)

    def changed_fixture_evidence(output, out, scenario, state, run):
        runner.save(fixture, {**case, "title": "changed while running"})
        return {**_evidence(scenario, state, run), "sink_effects": []}

    monkeypatch.setattr(runner, "runtime_evidence", changed_fixture_evidence)
    result = run_case(api, case, tmp_path, set(), fixture)
    assert result["status"] == "harness_error"
    assert "fixture changed" in result["failures"][0]


def test_unrecorded_execution_receipt_never_repeats_request(tmp_path: Path) -> None:
    case = CASES[0]
    api = ScenarioApi(case)
    _session_store(tmp_path)
    run_case(api, case, tmp_path, set())
    path = tmp_path / "cases" / case["id"] / "checkpoint.json"
    checkpoint = json.loads(path.read_text())
    checkpoint["status"] = "execute_requested"
    runner.save(path, checkpoint)
    result = run_case(api, case, tmp_path, set())
    assert result["status"] == "harness_error"
    assert not any(path.endswith("/execute") for path, _ in api.sent)


def test_collector_reads_only_run_bound_runtime_calls_and_physical_blobs(tmp_path: Path) -> None:
    from elspeth.core.payload_store import FilesystemPayloadStore

    _session_store(tmp_path)
    data = tmp_path / "data"
    (data / "runs").mkdir()
    (data / "blobs").mkdir()
    content = "id\n1\n"
    blob_path = data / "blobs" / "input.csv"
    blob_path.write_text(content)
    digest = hashlib.sha256(content.encode()).hexdigest()
    out = tmp_path / "case"
    out.mkdir()
    runner.save(out / "input-0.json", {"id": "blob"})
    runner.save(tmp_path / "service-config.json", {"runtime_model": "actual-model"})
    state = {"id": "state", "session_id": "session", "sources": {"source": {"options": {"blob_ref": "blob"}}}}
    runner.save(out / "turn-1.state.json", state)
    with sqlite3.connect(data / "sessions.db") as db:
        db.execute("CREATE TABLE runs(id TEXT, session_id TEXT, state_id TEXT, landscape_run_id TEXT)")
        db.execute("INSERT INTO runs VALUES ('run','session','executed-state','landscape')")
        db.execute("CREATE TABLE blobs(id TEXT, filename TEXT, content_hash TEXT, storage_path TEXT, status TEXT)")
        db.execute("INSERT INTO blobs VALUES (?, ?, ?, ?, ?)", ("blob", "input.csv", digest, str(blob_path), "available"))
    store = FilesystemPayloadStore(data / "payloads")
    request_ref = store.store(json.dumps({"model": "actual-model", "messages": ["not copied into capture"]}).encode())
    with sqlite3.connect(data / "runs" / "audit.db") as db:
        db.executescript("""
            CREATE TABLE sink_effects(effect_id TEXT,artifact_id TEXT,sink_node_id TEXT,stream_id TEXT,stream_sequence INTEGER,predecessor_effect_id TEXT,state TEXT,run_id TEXT);
            INSERT INTO sink_effects VALUES ('effect','artifact','sink','stream',0,NULL,'finalized','landscape');
            INSERT INTO sink_effects VALUES ('foreign-effect','foreign-artifact','sink','stream',1,'effect','finalized','foreign');
            CREATE TABLE rows(row_id TEXT,row_index INTEGER,run_id TEXT);
            CREATE TABLE tokens(token_id TEXT,row_id TEXT,run_id TEXT,join_group_id TEXT);
            CREATE TABLE token_parents(token_id TEXT,parent_token_id TEXT,run_id TEXT,ordinal INTEGER);
            CREATE TABLE token_outcomes(token_id TEXT,outcome TEXT,path TEXT,completed INTEGER,sink_name TEXT,run_id TEXT);
            CREATE TABLE token_lineage_frames(token_id TEXT,depth INTEGER,kind TEXT,group_id TEXT,member_key TEXT,run_id TEXT);
            CREATE TABLE nodes(node_id TEXT,plugin_name TEXT,node_type TEXT,run_id TEXT);
            CREATE TABLE node_states(state_id TEXT,token_id TEXT,run_id TEXT,node_id TEXT);
            CREATE TABLE calls(call_id TEXT,state_id TEXT,call_type TEXT,status TEXT,prompt_tokens INTEGER,completion_tokens INTEGER,request_ref TEXT);
            INSERT INTO rows VALUES ('row',0,'landscape');
            INSERT INTO tokens VALUES ('token','row','landscape',NULL);
            INSERT INTO nodes VALUES ('node','llm','transform','landscape');
            INSERT INTO node_states VALUES ('node-state','token','landscape','node');
            INSERT INTO node_states VALUES ('foreign-state','token','foreign','node');
        """)
        for call_id, state_id in [("runtime", "node-state"), ("preflight", None), ("foreign", "foreign-state")]:
            db.execute("INSERT INTO calls VALUES (?,?,'llm','success',10,2,?)", (call_id, state_id, request_ref))
    scenario = {"inputs": [{"filename": "input.csv", "content": content}]}
    run = {"run_id": "run", "landscape_run_id": "landscape", "session_id": "session"}
    evidence = measured_runtime_evidence(tmp_path, out, scenario, state, run)
    assert [effect["effect_id"] for effect in evidence["sink_effects"]] == ["effect"]
    assert [call["call_id"] for call in evidence["runtime_calls"]] == ["runtime"]
    assert evidence["composition_state_id"] == "executed-state"
    assert evidence["composition_state_id"] != state["id"]
    assert evidence["runtime_calls"][0]["model"] == "actual-model"
    assert "request_ref" not in evidence["runtime_calls"][0]
    assert evidence["source_rows"] == [{"row_id": "row", "row_index": 0}]
    assert evidence["input_blobs"][0]["physical_after_hash"] == digest
    blob_path.write_text("changed")
    changed = measured_runtime_evidence(tmp_path, out, scenario, state, run)
    assert changed["input_blobs"][0]["physical_after_hash"] != digest


@pytest.mark.parametrize("committed", [False, True])
def test_ambiguous_admission_recovers_only_exact_operation_and_body(tmp_path: Path, committed: bool) -> None:
    class AmbiguousApi(ScenarioApi):
        def __init__(self):
            super().__init__(CASES[0])
            self.submissions: list[dict] = []

        def json(self, path: str, body: dict | None = None):
            if path.endswith("/messages") and body is not None:
                self.submissions.append(dict(body))
                if len(self.submissions) == 1:
                    if committed:
                        super().json(path, body)
                    raise TimeoutError("Admission acknowledgement was lost")
            if "/operations/" in path and path.rsplit("/", 1)[-1] not in self.operations:
                raise runner.ApiError(404, json.dumps({"detail": "Operation not found"}))
            return super().json(path, body)

    api = AmbiguousApi()
    result = compose(api, "/api/sessions/session-test", "One immutable request", tmp_path, 1)
    assert result["message"]["content"] == "Fixture proposal"
    assert api.turns == 1
    assert len(api.submissions) == (1 if committed else 2)
    assert all(body == api.submissions[0] for body in api.submissions)
    saved = json.loads((tmp_path / "turn-1.request.json").read_text())
    assert saved == api.submissions[0]
    assert not any(path.endswith("composer-progress") for path, _ in api.sent)


def test_resume_reconciles_retained_composer_job_before_any_next_prompt(tmp_path: Path) -> None:
    class InterruptedComposerApi(ScenarioApi):
        interrupted = False

        def json(self, path: str, body: dict | None = None):
            if "/operations/" in path and not self.interrupted:
                self.interrupted = True
                raise KeyboardInterrupt
            return super().json(path, body)

    case = next(case for case in CASES if case["id"] == "01_cleanup_edit")
    api = InterruptedComposerApi(case)
    _session_store(tmp_path)
    with pytest.raises(KeyboardInterrupt):
        run_case(api, case, tmp_path, set())
    out = tmp_path / "cases" / case["id"]
    retained_bytes = (out / "turn-1.request.json").read_bytes()
    checkpoint = json.loads((out / "checkpoint.json").read_text())
    assert checkpoint["pending_turn"] == {"index": 1, "prompt": case["turns"][0]}
    assert api.turns == 1
    result = run_case(api, case, tmp_path, set())
    assert result["status"] == "needs_review"
    assert "pending_turn" not in result
    assert result["user_turns"] == 1 and api.turns == 1
    assert (out / "turn-1.request.json").read_bytes() == retained_bytes
    assert (out / "turn-1.response.json").is_file()


def test_case_with_no_provider_call_fails_and_is_saved_failed(tmp_path: Path) -> None:
    case = CASES[0]
    api = ScenarioApi(case)
    api.approved = True
    # A provider call in another session must not count for this case.
    _session_store(tmp_path, {"session-other": 1})
    result = run_case(api, case, tmp_path, set())
    assert result["status"] == "failed"
    assert result["provider_calls"] == 0
    assert runner.NO_PROVIDER_CALL in result["failures"]
    checkpoint = json.loads((tmp_path / "cases" / case["id"] / "checkpoint.json").read_text())
    assert checkpoint["status"] == "failed"
    assert checkpoint["provider_calls"] == 0
    assert runner.NO_PROVIDER_CALL in checkpoint["failures"]
    assert not any(path.endswith("/execute") for path, _ in api.sent)
    assert run_case(api, case, tmp_path, set())["status"] == "failed"


def test_case_with_no_provider_call_that_stops_for_review_is_saved_failed(tmp_path: Path) -> None:
    case = next(case for case in CASES if case["id"] == "01_cleanup_edit")
    api = ScenarioApi(case)
    _session_store(tmp_path, {"session-other": 1})
    result = run_case(api, case, tmp_path, set())
    # The case reached review (a pending event, one turn sent), yet with no provider call it is failed, not needs_review.
    assert api.turns == 1
    assert result["pending_event_ids"] == ["review-test"]
    assert result["status"] == "failed"
    assert runner.NO_PROVIDER_CALL in result["failures"]
    checkpoint = json.loads((tmp_path / "cases" / case["id"] / "checkpoint.json").read_text())
    assert checkpoint["status"] == "failed"
    assert runner.NO_PROVIDER_CALL in checkpoint["failures"]


def test_case_with_a_provider_call_passes_and_records_the_count(tmp_path: Path) -> None:
    case = CASES[0]
    api = ScenarioApi(case)
    api.approved = True
    _session_store(tmp_path, {"session-test": 1, "session-other": 2})
    result = run_case(api, case, tmp_path, set())
    assert result["status"] == "passed"
    assert result["provider_calls"] == 1
    checkpoint = json.loads((tmp_path / "cases" / case["id"] / "checkpoint.json").read_text())
    assert checkpoint["status"] == "passed"
    assert checkpoint["provider_calls"] == 1


def _refusal(status: int, path: str) -> runner.ApiError:
    exc = runner.ApiError(status, json.dumps({"detail": "Not authorized"}))
    exc.path = path
    return exc


@pytest.mark.parametrize(
    "refused_path,status",
    [("/api/sessions", 403), ("/api/sessions/session-test/blobs/inline", 401)],
)
def test_auth_refused_before_the_first_provider_call_fails_the_case(tmp_path: Path, refused_path: str, status: int) -> None:
    class RefusingApi(ScenarioApi):
        def json(self, path: str, body: dict | None = None):
            if path == refused_path:
                self.sent.append((path, body))
                raise _refusal(status, path)
            return super().json(path, body)

    case = CASES[0]
    assert case["inputs"]
    _session_store(tmp_path)
    result = run_case(RefusingApi(case), case, tmp_path, set())
    expected = [f"auth refused before the first provider call: HTTP {status} at {refused_path}"]
    assert result["status"] == "failed"
    assert result["provider_calls"] == 0
    assert result["failures"] == expected
    checkpoint = json.loads((tmp_path / "cases" / case["id"] / "checkpoint.json").read_text())
    assert checkpoint == {"status": "failed", "provider_calls": 0, "failures": expected}


def test_main_records_every_selected_case_failed_when_auth_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    selected = [CASES[0]["id"], CASES[1]["id"]]
    runner.save(tmp_path / "service-config.json", {"base_url": "http://127.0.0.1:18473", "data_dir": str(tmp_path / "data")})

    def refused(*args: object) -> None:
        raise _refusal(403, "/api/auth/login")

    monkeypatch.setattr(runner, "authenticate", refused)
    argv = ["runner", "--execute", "--output", str(tmp_path)]
    for case_id in selected:
        argv += ["--case", case_id]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as raised:
        runner.main()
    assert raised.value.code == 1
    results = json.loads((tmp_path / "results.json").read_text())
    assert sorted(results) == sorted(selected)
    expected = {
        "status": "failed",
        "provider_calls": 0,
        "failures": ["auth refused before the first provider call: HTTP 403 at /api/auth/login"],
    }
    assert all(result == expected for result in results.values())


class AuthApi(ApiClient):
    """Open registration: register and login return a token whose bearer /me resolves to that account."""

    def __init__(self, calls: list[tuple]) -> None:
        super().__init__("http://127.0.0.1:18473")
        self.calls = calls
        self.identities: dict[str, str] = {}

    def _token(self, kind: str, username: str) -> dict[str, str]:
        token = f"{kind}-{username}"
        self.identities[token] = "identity-" + username
        return {"access_token": token, "token_type": "bearer"}

    def json(self, path: str, body: dict | None = None):
        if path == "/api/auth/register":
            self.calls.append(("register", body["username"]))
            return self._token("registered", body["username"])
        if path == "/api/auth/login":
            self.calls.append(("login", body["username"]))
            return self._token("login", body["username"])
        if path == "/api/auth/me":
            self.calls.append(("me", self.token))
            return {"user_id": self.identities[self.token], "username": self.token}
        if path == "/api/auth/admin/roles":
            self.calls.append(("grant", self.token, body))
            return {"id": "role-1", **body}
        raise AssertionError(path)


def _stub_bootstrap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, returncode: int, calls: list[tuple]) -> dict:
    """Replace the bootstrap-admin subprocess with one that records its call and exits ``returncode``."""

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        calls.append(("cli", argv, kwargs["env"]))
        return subprocess.CompletedProcess(argv, returncode, "", "" if returncode == 0 else "an administrator already exists")

    monkeypatch.setattr(runner, "subprocess", SimpleNamespace(run=run), raising=False)
    monkeypatch.setenv("ELSPETH_WEB__SESSION_DB_URL", "sqlite:///" + str(tmp_path / "elsewhere.db"))
    return {"data_dir": str(tmp_path / "data")}


def _authenticate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, returncode: int) -> tuple[AuthApi, list[tuple], dict]:
    calls: list[tuple] = []
    config = _stub_bootstrap(tmp_path, monkeypatch, returncode, calls)
    api = AuthApi(calls)
    if returncode == 0:
        runner.authenticate(api, tmp_path, config)
    else:
        with pytest.raises(RuntimeError, match="fresh output directory"):
            runner.authenticate(api, tmp_path, config)
    return api, calls, config


def test_authenticate_grants_the_battery_its_workload_role_through_a_separate_admin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api, calls, config = _authenticate(tmp_path, monkeypatch, 0)
    battery, admin = calls[0][1], calls[1][1]
    assert [call[0] for call in calls] == ["register", "register", "cli", "login", "me", "grant", "login"]
    assert battery.startswith("battery_") and admin.startswith("battery_admin_") and battery != admin
    argv, env = calls[2][1], calls[2][2]
    assert argv == [
        sys.executable,
        "-m",
        "elspeth.cli",
        "--no-dotenv",
        "composer",
        "users",
        "bootstrap-admin",
        "local",
        admin,
        "--note",
        "Composer acceptance battery: isolated store",
        "--data-dir",
        config["data_dir"],
    ]
    assert "ELSPETH_WEB__SESSION_DB_URL" not in env
    assert calls[3] == ("login", admin)
    assert calls[4] == ("me", f"registered-{battery}")
    assert calls[5] == (
        "grant",
        f"login-{admin}",
        {"identity_id": f"identity-{battery}", "role": "user", "note": "Composer acceptance battery"},
    )
    assert calls[6] == ("login", battery)
    assert api.token == f"login-{battery}"
    saved = {name: json.loads((tmp_path / name).read_text()) for name in ("local-account.json", "local-admin.json")}
    assert saved["local-account.json"]["username"] == battery
    assert saved["local-admin.json"]["username"] == admin
    for name in saved:
        assert stat.S_IMODE((tmp_path / name).stat().st_mode) == 0o600


def test_authenticate_saves_nothing_when_the_admin_bootstrap_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _api, calls, _config = _authenticate(tmp_path, monkeypatch, 1)
    assert [call[0] for call in calls] == ["register", "register", "cli"]
    assert not (tmp_path / "local-account.json").exists()
    assert not (tmp_path / "local-admin.json").exists()


def test_authenticate_saves_nothing_when_the_role_grant_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class GrantFailsApi(AuthApi):
        def json(self, path: str, body: dict | None = None):
            if path == "/api/auth/admin/roles":
                self.calls.append(("grant", self.token, body))
                raise runner.ApiError(500, json.dumps({"detail": "Internal Server Error"}), path)
            return super().json(path, body)

    calls: list[tuple] = []
    config = _stub_bootstrap(tmp_path, monkeypatch, 0, calls)
    with pytest.raises(runner.ApiError) as raised:
        runner.authenticate(GrantFailsApi(calls), tmp_path, config)
    assert raised.value.status == 500
    assert [call[0] for call in calls] == ["register", "register", "cli", "login", "me", "grant"]
    assert not (tmp_path / "local-account.json").exists()
    assert not (tmp_path / "local-admin.json").exists()


def test_bootstrap_command_reaches_the_data_dir_store_despite_a_dotenv(tmp_path: Path) -> None:
    """The real CLI, run as the battery runs it, from a directory whose .env names another store."""
    import elspeth

    data_dir = tmp_path / "data"
    elsewhere = tmp_path / "elsewhere"
    cwd = tmp_path / "cwd"
    for directory in (data_dir, elsewhere, cwd):
        directory.mkdir()
    (cwd / ".env").write_text(f"ELSPETH_WEB__SESSION_DB_URL=sqlite:///{elsewhere / 'sessions.db'}\n")
    env = {name: value for name, value in os.environ.items() if name not in runner.STORE_URL_VARIABLES}
    # The tree under test, as the runner's own interpreter imports it.
    env["PYTHONPATH"] = str(Path(elspeth.__file__).resolve().parents[1])
    result = subprocess.run(
        runner.bootstrap_command("battery_admin_" + secrets.token_hex(6), str(data_dir)),
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (data_dir / "sessions.db").is_file()
    assert sorted(elsewhere.iterdir()) == []


def test_serve_runs_the_isolated_service_in_the_local_prompt_guard_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["serve", "--output", str(tmp_path / "out")])
    serve.main()
    config = json.loads(capsys.readouterr().out.splitlines()[0])
    assert config.get("composer_prompt_guard_mode") == "debug-when-unconfigured"
    secret = tmp_path / "secret.txt"
    secret.write_text(secrets.token_urlsafe(48))
    args = argparse.Namespace(
        port=18473,
        planner="openrouter/deepseek/deepseek-v4.1-flash",
        advisor="openrouter/z-ai/glm-5.3",
        runtime_model="anthropic/claude-sonnet-4.6",
        max_known_cost=10.0,
    )
    settings = serve.build_settings(args, config, tmp_path / "out", secret)
    assert settings.composer_prompt_guard_mode == "debug-when-unconfigured"
