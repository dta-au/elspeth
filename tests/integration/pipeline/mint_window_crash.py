"""Shared scenarios: a process death inside a mint window is resumed, not refused.

Fork, expand and collect commit their product tokens (and the producer's own
outcome) BEFORE the producing work completes; that completion, or the barrier
release, emits the products' work items in one transaction. A process that
dies between the two commits leaves products with no outcome and no item of
their own while their producer is still open work (LEASED, or BLOCKED at a
barrier). Re-driving the producer reconciles the committed products
(``_reconcile_*_replay``) and emits their items, so the run resumes to the
image a clean run leaves. Resume's coverage check counts such a product as
covered by its open producer; it refused them before (review QR r1, F1).

Every scenario is a REAL ``elspeth run --execute`` in a spawned child whose
process dies (``os._exit``, no ceremony) right after the named
``RowTokenRepository`` mint verb commits, then a real ``elspeth resume
--execute``. The dead run's leader seat and item leases are written into the
database's past through the ADR-047 fixtures instead of sleeping them out; no
token, outcome or work item is written by hand. Every mint runs after the
source is EXHAUSTED (an end-of-source aggregation feeds it): a death while the
source is still loading is refused by the source-lifecycle belt instead.

Module-level names only: the process-death child is spawned and re-imports
this module.
"""

from __future__ import annotations

import json
import multiprocessing
import os
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts import NodeStateStatus, PipelineRow, RunStatus
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.core.landscape.data_flow.tokens import RowTokenRepository
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.scheduler.leases import SchedulerLeaseRepository
from elspeth.core.landscape.schema import (
    node_states_table,
    nodes_table,
    runs_table,
    token_outcomes_table,
    token_parents_table,
    token_work_items_table,
    tokens_table,
)
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.json_explode import JSONExplode
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.fixtures.landscape import expire_leader_seat, expire_lease

_CSV = "id,category,amount\n1,a,10\n2,a,20\n3,b,5\n4,b,7\n"
_OPEN = (TokenWorkStatus.READY.value, TokenWorkStatus.LEASED.value, TokenWorkStatus.BLOCKED.value, TokenWorkStatus.PENDING_SINK.value)


def _aggregation(on_success: str) -> dict[str, Any]:
    """End-of-source batch_stats per category: the downstream mint runs after the source is EXHAUSTED."""
    return {
        "name": "totals",
        "plugin": "batch_stats",
        "input": "batch_in",
        "on_success": on_success,
        "on_error": "discard",
        "trigger": {"count": 100},
        "output_mode": "transform",
        "options": {"schema": {"mode": "observed"}, "value_field": "amount", "group_by": "category"},
    }


def _fork_pipeline() -> dict[str, Any]:
    return {
        "aggregations": [_aggregation("agg_out")],
        "gates": [
            {
                "name": "fork_gate",
                "input": "agg_out",
                "condition": "True",
                "on_error": "discard",
                "routes": {"true": "fork", "false": "out"},
                "fork_to": ["path_a", "path_b"],
            },
            {
                "name": "route_output",
                "input": "merge_results",
                "condition": "True",
                "on_error": "discard",
                "routes": {"true": "out", "false": "out"},
            },
        ],
        "coalesce": [{"name": "merge_results", "branches": ["path_a", "path_b"], "policy": "require_all", "merge": "nested"}],
    }


def _fork_after_transform_pipeline() -> dict[str, Any]:
    """The fork with a transform before its gate, so one claim runs both."""
    pipeline = _fork_pipeline()
    pipeline["gates"][0]["input"] = "marked"
    pipeline["transforms"] = [
        {
            "name": "mark",
            "plugin": "value_transform",
            "input": "agg_out",
            "on_success": "marked",
            "on_error": "discard",
            "options": {"schema": {"mode": "observed"}, "operations": [{"target": "sum", "expression": "row['sum'] + 0"}]},
        }
    ]
    return pipeline


def _scope_pipeline() -> dict[str, Any]:
    observed = {"mode": "observed"}
    return {
        "concurrency": {"max_workers": 1},
        "aggregations": [_aggregation("agg_out")],
        "transforms": [
            {
                "name": "make_pages",
                "plugin": "value_transform",
                "input": "agg_out",
                "on_success": "with_pages",
                "on_error": "discard",
                "options": {
                    "schema": observed,
                    "operations": [{"target": "pages", "expression": "[{'reading': row['sum']}, {'reading': row['count']}]"}],
                },
            },
            {
                "name": "explode_pages",
                "plugin": "json_explode",
                "input": "with_pages",
                "on_success": "page_in",
                "on_error": "discard",
                "options": {"array_field": "pages", "output_field": "page", "schema": observed},
            },
            {
                "name": "read_value",
                "plugin": "value_transform",
                "input": "page_in",
                "on_success": "pages",
                "on_error": "discard",
                "options": {"schema": observed, "operations": [{"target": "reading", "expression": "row['page']['reading'] + 0"}]},
            },
        ],
        "collectors": [
            {
                "name": "page_stitcher",
                "plugin": "batch_stats",
                "input": "pages",
                "on_success": "out",
                "options": {"value_field": "reading", "schema": observed},
            }
        ],
        "scopes": [{"name": "pages_scope", "opener": "explode_pages", "closer": "page_stitcher", "policy": "require_all"}],
    }


_FORK_ROWS = (
    {
        "path_a": {"batch_size": 2, "category": "a", "count": 2, "mean": 15, "sum": 30},
        "path_b": {"batch_size": 2, "category": "a", "count": 2, "mean": 15, "sum": 30},
    },
    {
        "path_a": {"batch_size": 2, "category": "b", "count": 2, "mean": 6, "sum": 12},
        "path_b": {"batch_size": 2, "category": "b", "count": 2, "mean": 6, "sum": 12},
    },
)
_SCOPE_ROWS = ({"batch_size": 2, "count": 2, "mean": 16, "sum": 32}, {"batch_size": 2, "count": 2, "mean": 7, "sum": 14})


@dataclass(frozen=True, slots=True)
class MintWindow:
    """One mint verb's window: which call dies, the crash image it must leave, the clean run's image."""

    verb: str
    pipeline: str
    call: int
    products: int
    producer_status: str
    clean_tokens: int
    clean_rows: tuple[dict[str, Any], ...]


# The call index aims each death at the named plugin's mint: the end-of-source
# aggregation flush is itself an expand (calls 1-2, one per category), so the
# json_explode expand is call 3. assert_crash_image checks the aim.
WINDOWS: dict[str, MintWindow] = {
    "fork": MintWindow("fork_token", "fork", 1, 2, TokenWorkStatus.LEASED.value, 12, _FORK_ROWS),
    "fork-after-transform": MintWindow("fork_token", "fork-after-transform", 1, 2, TokenWorkStatus.LEASED.value, 12, _FORK_ROWS),
    "expand": MintWindow("expand_token", "scope", 3, 2, TokenWorkStatus.LEASED.value, 12, _SCOPE_ROWS),
    "collect": MintWindow("collect_tokens", "scope", 1, 1, TokenWorkStatus.BLOCKED.value, 12, _SCOPE_ROWS),
}


_PIPELINES = {"fork": _fork_pipeline, "fork-after-transform": _fork_after_transform_pipeline, "scope": _scope_pipeline}


def write_settings(tmp_path: Path, pipeline: str, db_url: str) -> Path:
    (tmp_path / "in.csv").write_text(_CSV, encoding="utf-8")
    (tmp_path / "out").mkdir()
    (tmp_path / "payloads").mkdir(mode=0o700)
    config: dict[str, Any] = {
        "sources": {
            "primary": {
                "plugin": "csv",
                "on_success": "batch_in",
                "options": {
                    "path": str(tmp_path / "in.csv"),
                    "schema": {"mode": "fixed", "fields": ["id: int", "category: str", "amount: int"]},
                    "on_validation_failure": "discard",
                },
            }
        },
        **_PIPELINES[pipeline](),
        "sinks": {
            "out": {
                "plugin": "json",
                "on_write_failure": "discard",
                "options": {"path": str(tmp_path / "out" / "out.jsonl"), "format": "jsonl", "schema": {"mode": "observed"}},
            }
        },
        "landscape": {"url": db_url, "backend": "postgresql" if db_url.startswith("postgresql") else "sqlite"},
        "payload_store": {"backend": "filesystem", "base_path": str(tmp_path / "payloads")},
    }
    settings = tmp_path / "settings.yaml"
    settings.write_text(yaml.safe_dump(config), encoding="utf-8")
    return settings


_MINT_VERBS: dict[str, Any] = {
    "fork_token": RowTokenRepository.fork_token,
    "expand_token": RowTokenRepository.expand_token,
    "collect_tokens": RowTokenRepository.collect_tokens,
}


def _log_transform_calls(patch: pytest.MonkeyPatch, log: Path) -> None:
    """Append every transform call and its row to ``log``, so that a killed process leaves its calls behind."""
    for plugin in (ValueTransform, JSONExplode):

        def process(
            self: Any, row: PipelineRow, ctx: Any, *, name: str = plugin.name, original: Callable[..., Any] = plugin.process
        ) -> TransformResult:
            with log.open("a", encoding="utf-8") as calls:
                calls.write(f"{name} {json.dumps(row.to_dict(), sort_keys=True)}\n")
            return original(self, row, ctx)

        patch.setattr(plugin, "process", process)


def _die_after_mint_child(settings: str, verb: str, call: int, log: str | None = None) -> None:
    """Spawned child: a real run whose process dies (no ceremony) right after the ``call``-th ``verb`` commits."""
    original = _MINT_VERBS[verb]
    calls = [0]

    def mint_then_die(self: RowTokenRepository, *args: Any, **kwargs: Any) -> Any:
        committed = original(self, *args, **kwargs)
        calls[0] += 1
        if calls[0] == call:
            os._exit(137)
        return committed

    patch = pytest.MonkeyPatch()
    patch.setattr(RowTokenRepository, verb, mint_then_die)
    if log is not None:
        _log_transform_calls(patch, Path(log))
    app(["run", "-s", settings, "--execute"], standalone_mode=False)
    os._exit(0)


@dataclass(frozen=True, slots=True)
class CrashImage:
    run_id: str
    products: frozenset[str]


def _undecided_uncovered(conn: Any, run_id: str) -> frozenset[str]:
    decided = (
        select(token_outcomes_table.c.token_id).where(token_outcomes_table.c.run_id == run_id).where(token_outcomes_table.c.completed == 1)
    )
    owned = select(token_work_items_table.c.token_id).where(token_work_items_table.c.run_id == run_id)
    return frozenset(
        str(token_id)
        for token_id in conn.execute(
            select(tokens_table.c.token_id)
            .where(tokens_table.c.run_id == run_id)
            .where(tokens_table.c.token_id.not_in(decided))
            .where(tokens_table.c.token_id.not_in(owned))
        ).scalars()
    )


def assert_crash_image(db: LandscapeDB, window: MintWindow) -> CrashImage:
    """The death left the window's image: products with no outcome and no item, each under an open producer."""
    with db.connection() as conn:
        run_id = str(conn.execute(select(runs_table.c.run_id)).scalar_one())
        products = _undecided_uncovered(conn, run_id)
        assert len(products) == window.products, f"{window.verb}: expected {window.products} orphaned products, got {sorted(products)}"
        for product in products:
            parents = (
                conn.execute(
                    select(token_parents_table.c.parent_token_id)
                    .where(token_parents_table.c.run_id == run_id)
                    .where(token_parents_table.c.token_id == product)
                )
                .scalars()
                .all()
            )
            statuses = set(
                conn.execute(
                    select(token_work_items_table.c.status)
                    .where(token_work_items_table.c.run_id == run_id)
                    .where(token_work_items_table.c.token_id.in_(parents))
                ).scalars()
            )
            assert window.producer_status in statuses, f"{window.verb}: product {product} parents {parents} hold {statuses}"
    return CrashImage(run_id, products)


def _lapse_dead_run(db: LandscapeDB, run_id: str) -> None:
    """Write the dead leader's seat and every item lease it held into the database's past (ADR-047)."""
    expire_leader_seat(db, run_id)
    with db.connection() as conn:
        leased = [
            str(item)
            for item in conn.execute(
                select(token_work_items_table.c.work_item_id)
                .where(token_work_items_table.c.run_id == run_id)
                .where(token_work_items_table.c.status == TokenWorkStatus.LEASED.value)
            ).scalars()
        ]
    for work_item_id in leased:
        expire_lease(db.engine, work_item_id)


def _rows(path: Path) -> list[dict[str, Any]]:
    return sorted((json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()), key=json.dumps)


def _die_after_mint(tmp_path: Path, window: MintWindow, db_url: str, log: Path | None = None) -> Path:
    """Write the window's settings and run them in a child that dies right after the aimed mint commits."""
    settings = write_settings(tmp_path, window.pipeline, db_url)
    child = multiprocessing.get_context("spawn").Process(
        target=_die_after_mint_child, args=(str(settings), window.verb, window.call, None if log is None else str(log))
    )
    child.start()
    child.join(timeout=300)
    assert child.exitcode == 137, f"the run did not die after {window.verb} #{window.call}: exit {child.exitcode}"
    return settings


def _resume_to_the_clean_image(db: LandscapeDB, tmp_path: Path, settings: Path, window: MintWindow, image: CrashImage) -> None:
    """A real resume finishes the run exactly as a clean run of the same settings does."""
    result = CliRunner().invoke(app, ["resume", image.run_id, "-s", str(settings), "--execute"])
    assert result.exit_code == 0, result.output
    assert "Traceback" not in result.output, result.output
    with db.connection() as conn:
        status = conn.execute(select(runs_table.c.status).where(runs_table.c.run_id == image.run_id)).scalar_one()
        tokens = set(conn.execute(select(tokens_table.c.token_id).where(tokens_table.c.run_id == image.run_id)).scalars())
        completed = [
            str(token_id)
            for token_id in conn.execute(
                select(token_outcomes_table.c.token_id)
                .where(token_outcomes_table.c.run_id == image.run_id)
                .where(token_outcomes_table.c.completed == 1)
            ).scalars()
        ]
        open_items = conn.execute(
            select(token_work_items_table.c.work_item_id)
            .where(token_work_items_table.c.run_id == image.run_id)
            .where(token_work_items_table.c.status.in_(_OPEN))
        ).all()
    assert status == RunStatus.COMPLETED.value
    # Every token reaches exactly one recorded terminal outcome and no work is left open.
    assert sorted(completed) == sorted(tokens)
    assert open_items == []
    # The committed products were reconciled, not re-minted: each finished,
    # and the run holds exactly the tokens a clean run of these settings mints.
    assert image.products <= tokens
    assert len(tokens) == window.clean_tokens
    # One publication per result row, the rows a clean run writes.
    assert _rows(tmp_path / "out" / "out.jsonl") == sorted(window.clean_rows, key=json.dumps)


def scenario_mint_window_death_resumes_to_the_clean_image(
    tmp_path: Path, *, window_name: str, db_url: str, log: Path | None = None
) -> None:
    window = WINDOWS[window_name]
    settings = _die_after_mint(tmp_path, window, db_url, log)

    db = LandscapeDB.from_url(db_url, create_tables=False)
    try:
        image = assert_crash_image(db, window)
        _lapse_dead_run(db, image.run_id)
        _resume_to_the_clean_image(db, tmp_path, settings, window, image)
    finally:
        db.close()


def scenario_error_after_mint_resumes_to_the_clean_image(tmp_path: Path, *, window_name: str, db_url: str) -> None:
    """The run ends on an error in the same window: the live drain marks the claimed producer FAILED before it exits."""
    window = WINDOWS[window_name]
    settings = write_settings(tmp_path, window.pipeline, db_url)
    mint = _MINT_VERBS[window.verb]
    calls = [0]

    def mint_then_fail(self: RowTokenRepository, *args: Any, **kwargs: Any) -> Any:
        committed = mint(self, *args, **kwargs)
        calls[0] += 1
        if calls[0] == window.call:
            raise RuntimeError("injected error after the mint committed")
        return committed

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(RowTokenRepository, window.verb, mint_then_fail)
        ended = CliRunner().invoke(app, ["run", "-s", str(settings), "--execute"])
    assert ended.exit_code != 0 and "injected error after the mint committed" in ended.output, ended.output

    producer_status = window.producer_status
    if producer_status == TokenWorkStatus.LEASED.value:
        producer_status = TokenWorkStatus.FAILED.value
    db = LandscapeDB.from_url(db_url, create_tables=False)
    try:
        image = assert_crash_image(db, replace(window, producer_status=producer_status))
        _resume_to_the_clean_image(db, tmp_path, settings, window, image)
    finally:
        db.close()


def _die_after_lease_recovery_child(settings: str, run_id: str) -> None:
    """Spawned child: a real resume whose process dies right after its lease sweep returns expired LEASED work to READY."""
    original = SchedulerLeaseRepository.recover_expired_leases

    def recover_then_die(self: SchedulerLeaseRepository, *args: Any, **kwargs: Any) -> int:
        recovered = original(self, *args, **kwargs)
        if recovered > 0:
            os._exit(137)
        return recovered

    pytest.MonkeyPatch().setattr(SchedulerLeaseRepository, "recover_expired_leases", recover_then_die)
    app(["resume", run_id, "-s", settings, "--execute"], standalone_mode=False)
    os._exit(0)


def scenario_resume_death_after_lease_recovery_resumes_to_the_clean_image(tmp_path: Path, *, db_url: str) -> None:
    """A second crash leaves the products under a READY producer; the next resume still counts them covered.

    The run dies after ``fork_token`` commits (products with no item under a
    LEASED fork parent). The first resume's drain maintenance returns that
    expired lease to READY (``recover_expired_leases``) and the process dies
    before re-driving the parent. The products now sit under a READY producer
    only, which is the image the READY arm of the coverage check's open
    producer set exists for (review QR r2, F1): without it the second resume
    refuses a healthy run.
    """
    window = WINDOWS["fork"]
    settings = _die_after_mint(tmp_path, window, db_url)

    db = LandscapeDB.from_url(db_url, create_tables=False)
    try:
        first_image = assert_crash_image(db, window)
        _lapse_dead_run(db, first_image.run_id)

        resume = multiprocessing.get_context("spawn").Process(
            target=_die_after_lease_recovery_child, args=(str(settings), first_image.run_id)
        )
        resume.start()
        resume.join(timeout=300)
        assert resume.exitcode == 137, f"the first resume did not die after returning a lease to READY: exit {resume.exitcode}"

        # The same products, now under a producer whose only item is READY: no
        # LEASED or BLOCKED parent item is left to cover them by another arm.
        image = assert_crash_image(db, replace(window, producer_status=TokenWorkStatus.READY.value))
        assert image.products == first_image.products
        with db.connection() as conn:
            parent_statuses = set(
                conn.execute(
                    select(token_work_items_table.c.status)
                    .where(token_work_items_table.c.run_id == image.run_id)
                    .where(
                        token_work_items_table.c.token_id.in_(
                            select(token_parents_table.c.parent_token_id)
                            .where(token_parents_table.c.run_id == image.run_id)
                            .where(token_parents_table.c.token_id.in_(image.products))
                        )
                    )
                ).scalars()
            )
        assert parent_statuses == {TokenWorkStatus.READY.value}, parent_statuses

        _lapse_dead_run(db, image.run_id)
        _resume_to_the_clean_image(db, tmp_path, settings, window, image)
    finally:
        db.close()


def _final_record(db_url: str) -> tuple[Counter[tuple[str, ...]], Counter[tuple[str, ...]]]:
    """Every outcome and every node execution of the finished run, without its generated ids."""
    db = LandscapeDB.from_url(db_url, create_tables=False)
    try:
        with db.connection() as conn:
            outcomes = conn.execute(select(token_outcomes_table.c.outcome, token_outcomes_table.c.path, token_outcomes_table.c.completed))
            states = conn.execute(
                select(
                    nodes_table.c.plugin_name, node_states_table.c.step_index, node_states_table.c.status, node_states_table.c.attempt
                ).join(
                    nodes_table,
                    (nodes_table.c.run_id == node_states_table.c.run_id) & (nodes_table.c.node_id == node_states_table.c.node_id),
                )
            )
            return (
                Counter(tuple(str(value) for value in row) for row in outcomes),
                Counter(tuple(str(value) for value in row) for row in states),
            )
    finally:
        db.close()


def scenario_an_error_and_a_death_make_the_same_calls(tmp_path: Path, *, window_name: str, db_urls: Mapping[str, str]) -> None:
    """The two ways to lose a claim after its mint cost the same transform calls and leave the same record.

    ``db_urls`` names one database each for ``clean``, ``death`` and ``error``.
    """
    window = WINDOWS[window_name]
    logs = {kind: tmp_path / f"{kind}.log" for kind in db_urls}
    for kind in db_urls:
        (tmp_path / kind).mkdir()
    with pytest.MonkeyPatch.context() as patch:
        _log_transform_calls(patch, logs["clean"])
        settings = write_settings(tmp_path / "clean", window.pipeline, db_urls["clean"])
        clean = CliRunner().invoke(app, ["run", "-s", str(settings), "--execute"])
        assert clean.exit_code == 0, clean.output
    with pytest.MonkeyPatch.context() as patch:
        _log_transform_calls(patch, logs["death"])
        scenario_mint_window_death_resumes_to_the_clean_image(
            tmp_path / "death", window_name=window_name, db_url=db_urls["death"], log=logs["death"]
        )
    with pytest.MonkeyPatch.context() as patch:
        _log_transform_calls(patch, logs["error"])
        scenario_error_after_mint_resumes_to_the_clean_image(tmp_path / "error", window_name=window_name, db_url=db_urls["error"])

    calls = {kind: Counter(log.read_text(encoding="utf-8").splitlines()) if log.exists() else Counter() for kind, log in logs.items()}
    records = {kind: _final_record(url) for kind, url in db_urls.items()}
    assert calls["error"] == calls["death"]
    assert records["error"][0] == records["death"][0]
    # The interrupted attempt of the forking gate is the one difference: an error records it as
    # failed, and a dead process leaves it open. The expansion's transform had already completed.
    interrupted = {kind: records[kind][1] - records[other][1] for kind, other in (("error", "death"), ("death", "error"))}
    if window.verb == "fork_token":
        [(plugin, step, status, attempt)] = interrupted["error"].elements()
        assert (plugin, status, attempt) == ("config_gate:fork_gate", NodeStateStatus.FAILED.value, "0")
        assert list(interrupted["death"].elements()) == [(plugin, step, NodeStateStatus.OPEN.value, attempt)]
    else:
        assert interrupted == {"error": Counter(), "death": Counter()}
    assert records["error"][0] == records["clean"][0]
    # Only a transform that ran before the fork in the same claim is called again, and only for that row.
    repeated = calls["error"] - calls["clean"]
    assert repeated.total() == (1 if window_name == "fork-after-transform" else 0), repeated
    assert calls["clean"] - calls["error"] == Counter()
