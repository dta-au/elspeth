"""Kill a real worker after each commit that publishes step results, then resume and verify."""

from __future__ import annotations

import json
import signal
import subprocess
import sys
from pathlib import Path

import pytest
import respx
from sqlalchemy import Pool, event

from tests.fixtures.generation import completion
from tests.integration.pipeline.test_replay_resumed_rows import (
    _NAMES,
    _answer,
    _asked,
    _end_the_leases_of,
    _kill,
    _pipeline,
    _resume,
)


def _workflow(path: Path, count_batch: bool):
    p = _pipeline(path, "llm", "")
    items = [5, 2, 1, 4, 3] if count_batch else [2, 1]
    (path / "input.json").write_text(json.dumps([{"n": 1, "url": "https://found.example/two", "items": items}]))
    fetch, _, _ = p.settings["transforms"]

    def transform(name, plugin, source, output, **opts):
        return {
            "name": name,
            "plugin": plugin,
            "input": source,
            "on_success": output,
            "on_error": "discard",
            "options": {"schema": {"mode": "observed"}, **opts},
        }

    p.settings.update(
        gates=[
            {
                "name": "choice",
                "input": "fetched",
                "condition": "row['llm_response'] == '7'",
                "on_error": "discard",
                "routes": {"true": "direct", "false": "ready"},
            },
            {
                "name": "second",
                "input": "direct",
                "condition": "True",
                "on_error": "discard",
                "routes": {"true": "ready", "false": "ready"},
            },
            {
                "name": "split",
                "input": "pages",
                "condition": "True",
                "on_error": "discard",
                "routes": {"true": "fork", "false": "fork"},
                "fork_to": ["a", "b"],
            },
        ],
        queues={"ready": {}},
        transforms=[
            fetch,
            transform("explode", "json_explode", "ready", "pages", array_field="items", output_field="item"),
            transform("left", "passthrough", "a", "ad"),
            transform("right", "passthrough", "b", "bd"),
            transform("done", "passthrough", "released", "output"),
        ],
        coalesce=[{"name": "merged", "branches": {"a": "ad", "b": "bd"}, "policy": "require_all", "merge": "union"}],
        collectors=[
            {
                "name": "stats",
                "plugin": "batch_stats",
                "input": "merged",
                "on_success": "released",
                "options": {"schema": {"mode": "observed"}, "value_field": "item"},
            }
        ],
        scopes=[{"name": "pages_scope", "opener": "explode", "closer": "stats", "policy": "require_all"}],
    )
    if count_batch:
        p.settings["gates"].pop()
        p.settings.pop("coalesce")
        p.settings.pop("scopes")
        (stats,) = p.settings.pop("collectors")
        p.settings["aggregations"].append(
            {**stats, "input": "pages", "on_error": "discard", "trigger": {"count": len(items)}, "output_mode": "transform"}
        )
        p.settings["transforms"] = [*p.settings["transforms"][:2], p.settings["transforms"][-1]]
    return p


def _run(path: Path, target: list[str] | None, count_batch: bool) -> list[list[str]]:
    p = _workflow(path, count_batch)
    seen = set()
    commits = []

    # The connection has been returned after commit. Atomic groups have only
    # one possible cut. Source ingestion itself precedes the resumable window.
    def observed(connection, record):
        if connection is None or not connection.execute("SELECT 1 FROM sqlite_master WHERE name='node_states'").fetchone():
            return
        # Two generations distinguish both expanded rows and the forks
        # within each one. A merge has two parents, so use its first edge.
        # The sink's config hash varies with the output directory.
        published = {
            state: f"{node.rsplit('_', 1)[0]}/{outer}/{inner}"
            for state, node, outer, inner in connection.execute(
                "SELECT s.state_id, s.node_id, min(pp.ordinal), min(p.ordinal) "
                "FROM node_states s JOIN nodes n ON s.node_id=n.node_id AND s.run_id=n.run_id "
                "LEFT JOIN token_parents p ON p.token_id=s.token_id "
                "LEFT JOIN token_parents pp ON pp.token_id=p.parent_token_id "
                "WHERE s.status='completed' AND n.node_type!='source' GROUP BY s.state_id"
            )
        }
        new = published.keys() - seen
        if new:
            commits.append(sorted(published[key] for key in new))
            seen.update(new)
            if commits[-1] == target:
                _kill()

    event.listen(Pool, "checkin", observed)
    try:
        with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
            router.route().mock(side_effect=_answer)
            p.live(_NAMES)
            assert p.live_exit_code == 0
    finally:
        event.remove(Pool, "checkin", observed)
    return commits


def _changed_answer(repeated: list[str]):
    def changed(request):
        if _asked(request) == "/two":
            repeated.append("/two")
            return completion("9")
        return _answer(request)

    return changed


@pytest.mark.parametrize("count_batch", [False, True], ids=["fork-collector", "split-count-batch"])
def test_resume_and_verify_at_every_step_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count_batch: bool) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "replay-test-key")
    control = tmp_path / "control"
    control.mkdir()
    commits = _run(control, None, count_batch)
    print(commits, flush=True)
    assert len(set(map(tuple, commits))) == len(commits)
    seen_repeated = set()
    branches = () if count_batch else ("split", "left", "right", "merged")
    for name in ("rank", "fetch", "choice", "second", "explode", *branches, "stats", "done", "output"):
        assert any(name in node for group in commits for node in group), (name, commits)
    for cut, group in enumerate(commits, 1):
        path = tmp_path / str(cut)
        path.mkdir()
        killed = subprocess.run(
            [sys.executable, "-c", f"from {__name__} import _run,Path; _run(Path({str(path)!r}),{group!r},{count_batch})"],
            capture_output=True,
            text=True,
        )
        assert killed.returncode == -signal.SIGKILL, (group, killed.stderr)
        p = _workflow(path, count_batch)
        run_id = p.last_run()
        _end_the_leases_of(p, run_id)
        repeated: list[str] = []
        with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
            router.route().mock(side_effect=_changed_answer(repeated))
            resumed = _resume(path, run_id)
            assert resumed.exit_code == 0, resumed.output
        seen_repeated.add(bool(repeated))
        p.settings["replay_from"] = run_id
        # Only a reclaimed call gets a new answer. A durable branch or
        # barrier may have kept the first answer without a second call.
        with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
            router.route().mock(side_effect=_changed_answer([]) if repeated else _answer)
            result = p.verify(_NAMES)
        print(cut, group, len(repeated), result.exit_code, flush=True)
        assert result.exit_code == 0, result.output
    assert seen_repeated == {False, True}
