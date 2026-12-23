"""Public, database-directed retention over real RUN publications and local files."""

from __future__ import annotations

import errno
import os
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import FrozenInstanceError
from datetime import timedelta
from pathlib import Path
from time import monotonic
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import Connection, select
from sqlalchemy.exc import OperationalError

from elspeth.contracts import CallStatus, CallType, Determinism, NodeType, RoutingMode, RunStatus
from elspeth.contracts import ReproducibilityGrade as Grade
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.call_data import RawCallPayload
from elspeth.contracts.coordination import CoordinationToken, mint_worker_id
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.execution.operation_payloads import prepare_operation_payload
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.scheduler.payload_codec import serialize_row_payload
from elspeth.core.landscape.schema import (
    PayloadPermitState,
    aggregation_result_outputs_table,
    operations_table,
    payload_digests_table,
    payload_edges_table,
    payload_permits_table,
    payload_retirements_table,
    run_coordination_table,
    runs_table,
)
from elspeth.core.payload_ledger import inline, retirement
from elspeth.core.payload_ledger.discovery import PurgeCursor, dry_run_on
from elspeth.core.payload_ledger.executor import PurgePass, PurgeQualification
from elspeth.core.payload_ledger.files import MissingPayloadError
from elspeth.core.payload_ledger.liveness import LockMode
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_ledger.semantics import PayloadEvidenceError, iter_attributions_on, require_complete_on
from elspeth.core.retention.purge import PurgeManager
from elspeth.engine.orchestrator.run_finalization import RunFinalization
from tests.fixtures.landscape import register_test_node
from tests.fixtures.retention import RetentionLandscape, RetentionRun, enrolled_landscape


@pytest.fixture
def deployment(tmp_path: Path) -> Iterator[RetentionLandscape]:
    with enrolled_landscape(tmp_path) as landscape:
        yield landscape


def _expired(deployment: RetentionLandscape, days: int = 30) -> set[tuple[str, str]]:
    preview = deployment.preview(days)
    assert not preview.has_more
    keys = {(item.holder.holder_id, item.sha256) for item in preview.retirements}
    assert len(keys) == len(preview.retirements)
    return keys


def _retired(result: PurgePass) -> set[tuple[str, str]]:
    receipts = [receipt for batch in result.batches for receipt in batch.retirements]
    assert all(item.actor_id == "retention-test" for item in receipts)
    keys = {(item.candidate.holder.holder_id, item.candidate.sha256) for item in receipts}
    assert len(keys) == len(receipts)
    return keys


def _outcomes(result: PurgePass) -> dict[str, PayloadPermitState]:
    items = [item for batch in result.batches for item in batch.dispositions]
    states = {item.issuance.reservation.member.sha256: item.state for item in items}
    assert len(states) == len(items)
    return states


def _finish(deployment: RetentionLandscape, run: RetentionRun, *, status: RunStatus = RunStatus.COMPLETED, days: int = 40) -> None:
    run.finish(status)
    deployment.age(run.leader.run_id, timedelta(days=days))


def _source(run: RetentionRun, data: Mapping[str, object] | None, output: Mapping[str, object]) -> str:
    repo = run.factory.execution
    operation = repo.begin_operation("source", "source_load", coordination_token=run.leader, input_data=data)
    repo.complete_operation(operation.operation_id, "completed", coordination_token=run.leader, output_data=output, duration_ms=1)
    return operation.operation_id


@contextmanager
def _refuse_unlink(digest: str) -> Iterator[list[str]]:
    """A definitive permission failure for just one canonical name."""
    original = os.unlink
    attempts: list[str] = []

    def unlink(path: str, *, dir_fd: int) -> None:
        if path == digest:
            attempts.append(path)
            raise PermissionError(errno.EACCES, "permission denied")
        original(path, dir_fd=dir_fd)

    with patch.object(os, "unlink", side_effect=unlink):
        yield attempts


class TestSourceAdmission:
    """The writer must reject corrupt inputs before it can publish deletion dependencies."""

    @pytest.mark.parametrize(
        "content",
        [b'{"source_snapshot_ref":', b"\xff", b"[]", b'{"source_snapshot_version":2}', None],
        ids=["malformed-json", "invalid-utf8", "nonmapping", "missing-marker", "padded-metadata"],
    )
    def test_corrupt_metadata_cannot_be_published(self, deployment: RetentionLandscape, content: bytes | None) -> None:
        run = deployment.start("invalid-metadata")
        child = run.store.store(b"sealed source rows")
        op = run.factory.execution.begin_operation(
            "source", "source_load", coordination_token=run.leader, input_data={"snapshot_for_resume": True}
        )
        if content is None:
            content = canonical_json({"source_snapshot_ref": child, "source_snapshot_version": 2}).encode() + b" " * 2048
        with pytest.raises(AuditIntegrityError, match="snapshot metadata"):
            prepare_operation_payload(
                deployment.db,
                run.store,
                run.leader,
                operation_id=op.operation_id,
                node_id="source",
                operation_type="source_load",
                content=content,
                opened=op,
            )
        assert deployment.store.exists(child)
        with deployment.db.read_only_connection() as conn:
            assert conn.execute(select(operations_table.c.status, operations_table.c.output_data_ref)).one() == ("open", None)
            assert conn.scalar(select(payload_edges_table.c.publication_id)) is None

    @pytest.mark.parametrize(
        "version", [True, 2.0, "2", 1, 3, 2], ids=["bool", "float", "string", "legacy", "unsupported", "large-snapshot"]
    )
    def test_invalid_snapshot_shape_or_version_cannot_publish(self, deployment: RetentionLandscape, version: object) -> None:
        run = deployment.start("invalid-version")
        child = run.store.store(b"sealed source rows")
        output = {"source_snapshot_ref": child, "source_snapshot_version": version}
        if type(version) is int and version == 2:
            output["padding"] = "x" * 2048
        with pytest.raises(AuditIntegrityError, match="snapshot metadata"):
            _source(run, {"snapshot_for_resume": True}, output)
        assert deployment.store.exists(child)
        with deployment.db.read_only_connection() as conn:
            assert conn.execute(select(operations_table.c.status, operations_table.c.output_data_ref)).one() == ("open", None)
            assert conn.scalar(select(payload_edges_table.c.publication_id)) is None

    @pytest.mark.parametrize(
        "case",
        [
            "removed-marker-small",
            "removed-marker-large",
            "shared-output-snapshot-input",
            "large-shared-output-snapshot-input",
            "large-input",
            "invalid-input-flag",
            "malformed-input",
            "nonmapping-input",
            "mismatched-input-hash",
            "missing-input-ref",
            "missing-input",
        ],
    )
    def test_invalid_classification_cannot_publish_an_ordinary_output(self, deployment: RetentionLandscape, case: str) -> None:
        run = deployment.start("invalid-input")
        data: dict[str, object] = {"source_plugin": "json", "snapshot_for_resume": True}
        small = case in ("removed-marker-small", "shared-output-snapshot-input")
        output = {"other_output": "x" * (1 if small else 2048)}
        shared = case in ("shared-output-snapshot-input", "large-shared-output-snapshot-input")
        if shared:
            _source(run, {"source_plugin": "csv"}, output)
        if case == "large-input":
            data = {"padding": "x" * 2048}
        if case == "invalid-input-flag":
            data["snapshot_for_resume"] = "true"
        repo = run.factory.execution
        opened = repo.begin_operation("source", "source_load", coordination_token=run.leader, input_data=data)
        key = stable_hash(data)
        assert opened.input_data_ref == key
        if case in ("mismatched-input-hash", "missing-input-ref"):
            with deployment.db.write_connection() as conn:
                target = operations_table.update().where(operations_table.c.operation_id == opened.operation_id)
                if case == "mismatched-input-hash":
                    conn.execute(target.values(input_data_hash=stable_hash({"wrong": "hash"})))
                else:
                    conn.execute(target.values(input_data_ref=None))
        if case == "missing-input":
            (deployment.store.base_path / key[:2] / key).unlink()

        def complete() -> None:
            repo.complete_operation(opened.operation_id, "completed", output_data=output, coordination_token=run.leader, duration_ms=1)

        if case in ("malformed-input", "nonmapping-input"):
            bad = b"{" if case == "malformed-input" else b"[]"
            with (
                patch.object(RunPayloadStore, "retrieve_bounded", return_value=bad) as read,
                pytest.raises(AuditIntegrityError, match="snapshot input"),
            ):
                complete()
            read.assert_called_once_with(key, max_bytes=1024)
        elif case == "missing-input":
            with pytest.raises(MissingPayloadError):
                complete()
        else:
            with pytest.raises(AuditIntegrityError, match=r"snapshot input|open operation"):
                complete()
        with deployment.db.read_only_connection() as conn:
            assert conn.execute(
                select(operations_table.c.status, operations_table.c.output_data_ref).where(
                    operations_table.c.operation_id == opened.operation_id
                )
            ).one() == ("open", None)
        if shared:
            assert deployment.store.exists(stable_hash(output))


@pytest.mark.parametrize("failed_release", [False, True])
def test_corrupt_grade_aborts_before_effects_even_if_seat_release_fails(deployment: RetentionLandscape, failed_release: bool) -> None:
    run = deployment.start("corrupt-grade")
    ref = run.row(0, {"value": "retained"})
    _finish(deployment, run)
    with deployment.db.write_connection() as conn:
        conn.execute(runs_table.update().where(runs_table.c.run_id == run.leader.run_id).values(reproducibility_grade="invalid"))
    if failed_release:
        release_error = OperationalError("release", {}, RuntimeError("connection lost"))
        with (
            patch.object(RunCoordinationRepository, "release_seat", side_effect=release_error) as release,
            pytest.raises(AuditIntegrityError, match="grade") as raised,
        ):
            deployment.purge(30)
        release.assert_called_once()
        assert raised.value.__notes__ == ["Purge disposition needs verification after OperationalError"]
        assert raised.value.__context__ is release_error
        assert isinstance(raised.value.__cause__, ValueError)
    else:
        with pytest.raises(AuditIntegrityError, match="grade"):
            deployment.purge(30)
        assert run.factory.run_coordination.seat_holder(run_id=run.leader.run_id) is None
    assert deployment.store.exists(ref)
    with deployment.db.read_only_connection() as conn:
        assert conn.scalar(select(runs_table.c.payloads_purged_at)) is None
        assert conn.scalar(select(payload_retirements_table.c.retirement_id)) is None
        assert conn.scalar(select(payload_permits_table.c.issuance_id)) is None


@pytest.mark.parametrize("primary_type", [RuntimeError, AuditIntegrityError, KeyboardInterrupt])
def test_purge_preserves_seat_release_integrity_error(deployment: RetentionLandscape, primary_type: type[BaseException]) -> None:
    run = deployment.start("release-integrity")
    ref = run.row(0, {"value": "retained"})
    _finish(deployment, run)
    primary = primary_type("retirement failed")
    cleanup = AuditIntegrityError("contradictory seat membership")
    expected, secondary = (cleanup, primary) if primary_type is RuntimeError else (primary, cleanup)
    with (
        patch.object(retirement, "retire_on", autospec=True, side_effect=primary),
        patch.object(RunCoordinationRepository, "release_seat", autospec=True, side_effect=cleanup) as release,
        pytest.raises(type(expected)) as raised,
    ):
        deployment.purge(30)
    release.assert_called_once()
    assert raised.value is expected
    assert raised.value.__context__ is secondary
    assert raised.value.__cause__ is secondary
    assert deployment.store.exists(ref)


def test_first_batch_uses_the_available_preference(deployment: RetentionLandscape) -> None:
    # A mount probe must not take the only ticket and leave the actual work in cooldown.
    with patch.object(PurgeQualification, "qualify", autospec=True, side_effect=PurgeQualification.qualify) as qualify:
        result = deployment.purge(1)
    assert result.batches
    scopes = [call.args[1] for call in qualify.call_args_list]
    assert scopes[0].ticket is not None
    assert all(scope.lock_report.mode is LockMode.EXCLUSIVE for scope in scopes)


class TestPublicPurge:
    def test_empty_pass_has_no_effects_or_debts(self, deployment: RetentionLandscape) -> None:
        assert _expired(deployment) == set()
        result = deployment.purge(1)
        assert result.complete and result.exit_code == 0
        assert result.physical_removals == result.absent == result.logical_completions == result.removed_bytes == 0
        assert not result.unresolved and not result.pending_members
        assert not _retired(result) and not _outcomes(result)
        assert all(batch.epoch is None and batch.advisory_seconds >= 0 for batch in result.batches)

    @pytest.mark.parametrize("days", [-1, 0, True, 10**10])
    @pytest.mark.parametrize("execute", [False, True], ids=["preview", "execute"])
    def test_invalid_retention_refused_before_effects(self, deployment: RetentionLandscape, days: int, execute: bool) -> None:
        run = deployment.start("policy")
        ref = run.row(0, {"policy": 1})
        _finish(deployment, run)
        request = deployment.purge if execute else deployment.preview
        with pytest.raises(PayloadLedgerError, match=r"retention period|supported calendar"):
            request(days)
        assert deployment.store.retrieve(ref) == canonical_json({"policy": 1}).encode()
        with deployment.db.read_only_connection() as conn:
            assert conn.scalar(select(runs_table.c.payloads_purged_at)) is None
            assert conn.scalar(select(payload_retirements_table.c.retirement_id)) is None
            assert conn.scalar(select(payload_permits_table.c.issuance_id)) is None
        assert _expired(deployment) == {("policy", ref)}

    @pytest.mark.parametrize("actor_id", ["", "a" * 129, "a\x00b"])
    def test_invalid_actor_refused_before_effects(self, deployment: RetentionLandscape, actor_id: str) -> None:
        run = deployment.start("actor")
        ref = run.row(0, {"actor": 1})
        _finish(deployment, run)
        with pytest.raises(PayloadLedgerError, match="actor"):
            PurgeManager(deployment.db, deployment.store).purge_payloads(target=deployment.target, retention_days=1, actor_id=actor_id)
        assert deployment.store.exists(ref)
        assert _expired(deployment) == {("actor", ref)}

    def test_duplicate_publications_retire_once_and_repeat_is_empty(self, deployment: RetentionLandscape) -> None:
        run = deployment.start("duplicates")
        first = run.row(0, {"value": "shared"})
        second = run.row(1, {"value": "shared"})
        assert first == second
        _finish(deployment, run)
        assert _expired(deployment) == {("duplicates", first)}
        result = deployment.purge(30)
        assert result.complete
        assert _retired(result) == {("duplicates", first)}
        assert _outcomes(result) == {first: PayloadPermitState.REMOVED}
        assert result.physical_removals == 1
        assert isinstance(result.batches, tuple)
        with pytest.raises(FrozenInstanceError):
            result.__setattr__("batches", ())
        with pytest.raises(FrozenInstanceError):
            result.batches[0].retirements[0].candidate.__setattr__("sha256", "0" * 64)
        assert not deployment.store.exists(first)
        with deployment.db.read_only_connection() as conn:
            mark = conn.scalar(select(runs_table.c.payloads_purged_at))
            assert mark is not None
        repeat = deployment.purge(30)
        assert repeat.complete and not _retired(repeat) and not _outcomes(repeat)
        assert repeat.physical_removals == repeat.absent == 0
        with deployment.db.read_only_connection() as conn:
            assert conn.scalar(select(runs_table.c.payloads_purged_at)) == mark

    @pytest.mark.parametrize(
        ("status", "message"),
        [
            ("completed", "status='completed' but completed_at is NULL"),
            ("completed_with_failures", "status='completed_with_failures' but completed_at is NULL"),
            ("empty", "status='empty' but completed_at is NULL"),
            ("running", "status='running' but completed_at is set"),
            ("not-a-run-status", "Invalid run status 'not-a-run-status'"),
        ],
    )
    def test_corrupt_run_lifecycle_refuses_preview_and_effects(self, deployment: RetentionLandscape, status: str, message: str) -> None:
        run = deployment.start("corrupt")
        ref = run.row(0, {"corruption": 1})
        _finish(deployment, run)
        assert _expired(deployment) == {("corrupt", ref)}
        with deployment.db.write_connection() as conn:
            completed = read_landscape_decision_time(conn) if status == "running" else None
            conn.execute(runs_table.update().where(runs_table.c.run_id == "corrupt").values(status=status, completed_at=completed))
        for request in (deployment.preview, deployment.purge):
            with pytest.raises(AuditIntegrityError, match=message):
                request(30)
        assert deployment.store.exists(ref)
        with deployment.db.read_only_connection() as conn:
            assert conn.scalar(select(runs_table.c.payloads_purged_at)) is None
            assert conn.scalar(select(payload_permits_table.c.issuance_id)) is None

    @pytest.mark.parametrize("status", [RunStatus.FAILED, RunStatus.INTERRUPTED])
    def test_no_completion_time_never_expires_a_recoverable_run(self, deployment: RetentionLandscape, status: RunStatus) -> None:
        run = deployment.start("recoverable")
        ref = run.row(0, {"recoverable": 1})
        run.finish(status)
        with deployment.db.write_connection() as conn:
            started = read_landscape_decision_time(conn) - timedelta(days=2)
            conn.execute(runs_table.update().where(runs_table.c.run_id == "recoverable").values(started_at=started, completed_at=None))
        assert not _expired(deployment, 1)
        report = deployment.purge(1)
        assert report.complete and not _outcomes(report)
        assert deployment.store.exists(ref)

    def test_only_expired_terminal_owners_are_retired(self, deployment: RetentionLandscape) -> None:
        expected: set[tuple[str, str]] = set()
        protected: set[str] = set()
        for status in (RunStatus.COMPLETED, RunStatus.COMPLETED_WITH_FAILURES, RunStatus.EMPTY, RunStatus.FAILED, RunStatus.INTERRUPTED):
            run = deployment.start(status.value)
            data = {"status": status.value}
            if status is RunStatus.EMPTY:
                _source(run, None, data)
                ref = stable_hash(data)
            else:
                ref = run.row(0, data)
            _finish(deployment, run, status=status)
            if status is RunStatus.INTERRUPTED:
                protected.add(ref)
            else:
                expected.add((status.value, ref))
        recent = deployment.start("recent")
        protected.add(recent.row(0, {"value": "recent"}))
        _finish(deployment, recent, days=1)
        running = deployment.start("running")
        protected.add(running.row(0, {"value": "running"}))

        assert _expired(deployment) == expected
        assert all(deployment.store.exists(ref) for _, ref in expected)
        result = deployment.purge(30)
        assert result.complete and _retired(result) == expected
        assert _outcomes(result) == {ref: PayloadPermitState.REMOVED for _, ref in expected}
        assert all(deployment.store.exists(ref) for ref in protected)
        with deployment.db.read_only_connection() as conn:
            marked = conn.scalars(select(runs_table.c.run_id).where(runs_table.c.payloads_purged_at.is_not(None)))
            assert set(marked) == {run_id for run_id, _ in expected}

    @pytest.mark.parametrize("status", [RunStatus.RUNNING, RunStatus.INTERRUPTED, RunStatus.COMPLETED])
    def test_another_owner_protects_shared_bytes_even_after_retirement(self, deployment: RetentionLandscape, status: RunStatus) -> None:
        expired = deployment.start("expired")
        shared = expired.row(0, {"content": "shared"})
        private = expired.row(1, {"content": "expired"})
        _finish(deployment, expired)
        other = deployment.start("other")
        assert other.row(0, {"content": "shared"}) == shared
        if status is not RunStatus.RUNNING:
            _finish(deployment, other, status=status, days=60 if status is RunStatus.INTERRUPTED else 1)

        assert _expired(deployment) == {("expired", shared), ("expired", private)}
        result = deployment.purge(30)
        assert _retired(result) == {("expired", shared), ("expired", private)}
        assert _outcomes(result) == {private: PayloadPermitState.REMOVED}
        assert deployment.store.exists(shared)
        assert not deployment.store.exists(private)
        with deployment.db.read_only_connection() as conn:
            marks = dict(conn.execute(select(runs_table.c.run_id, runs_table.c.payloads_purged_at)).tuples().all())
            assert marks["expired"] is not None and marks["other"] is None
            live = iter_attributions_on(conn, other.store.binding, sha256=shared)
            assert [item.holder.holder_id for item in live] == ["other"]
            history = iter_attributions_on(conn, other.store.binding, sha256=shared, include_history=True)
            assert {item.holder.holder_id for item in history} == {"expired", "other"}


class TestSourceRetention:
    @pytest.mark.parametrize("field", ["input_data_ref", "output_data_ref"])
    def test_sibling_row_cannot_replace_the_published_source_reference(self, deployment: RetentionLandscape, field: str) -> None:
        run = deployment.start("mismatch")
        data, output = {"source_plugin": "json"}, {"other_output": "ordinary"}
        operation = _source(run, data, output)
        sibling = run.row(0, {"different": "payload"})
        _finish(deployment, run)
        expected = {stable_hash(data), stable_hash(output), sibling}
        assert _expired(deployment) == {("mismatch", key) for key in expected}
        with deployment.db.write_connection() as conn:
            target = operations_table.update().where(operations_table.c.operation_id == operation)
            updated = conn.execute(target.values({field: sibling, field.removesuffix("_ref") + "_hash": sibling}))
            assert updated.rowcount == 1
        for request in (deployment.preview, deployment.purge):
            with pytest.raises(PayloadEvidenceError, match=rf"Missing payload association for operations\.{field}"):
                request(30)
        assert all(deployment.store.exists(key) for key in expected)
        with deployment.db.read_only_connection() as conn:
            assert conn.scalar(select(runs_table.c.payloads_purged_at)) is None
            assert conn.scalar(select(payload_permits_table.c.issuance_id)) is None

    def test_literal_metadata_key_is_ordinary_current_json(self, deployment: RetentionLandscape) -> None:
        run = deployment.start("literal")
        output = {"__elspeth_canonical_type__": {"literal": True}}
        _source(run, None, output)
        _finish(deployment, run)
        key = stable_hash(output)
        assert deployment.store.retrieve(key) == canonical_json(output).encode()
        assert _expired(deployment) == {("literal", key)}
        assert _outcomes(deployment.purge(30)) == {key: PayloadPermitState.REMOVED}

    @pytest.mark.parametrize("data", [None, {"source_plugin": "json"}, {"snapshot_for_resume": False}])
    @pytest.mark.parametrize("size", [1, 2048])
    def test_ordinary_source_output_and_its_optional_input(
        self, deployment: RetentionLandscape, data: dict[str, object] | None, size: int
    ) -> None:
        run = deployment.start("ordinary")
        output = {"other_output": "x" * size}
        _source(run, data, output)
        _finish(deployment, run)
        expected = {stable_hash(output)}
        if data is not None:
            expected.add(stable_hash(data))
        expected_edges = [] if data is None else [(stable_hash(output), stable_hash(data))]
        with deployment.db.read_only_connection() as conn:
            edge = payload_edges_table.c
            assert conn.execute(select(edge.left_sha256, edge.right_sha256)).all() == expected_edges
        assert _expired(deployment) == {("ordinary", ref) for ref in expected}
        result = deployment.purge(30)
        assert result.complete and result.physical_removals == len(expected)
        assert _outcomes(result) == dict.fromkeys(expected, PayloadPermitState.REMOVED)
        assert all(not deployment.store.exists(key) for key in expected)

    @pytest.mark.parametrize("size", [1, 2048])
    @pytest.mark.parametrize("other_owner", ["row", "operation"])
    def test_retained_output_protects_its_classification_input(self, deployment: RetentionLandscape, size: int, other_owner: str) -> None:
        first = deployment.start("expired")
        first_input = {"source_plugin": "json"}
        output = {"other_output": "x" * size}
        _source(first, first_input, output)
        _finish(deployment, first)
        group = {stable_hash(first_input), stable_hash(output)}
        second = deployment.start("recent")
        if other_owner == "row":
            assert second.row(0, output) == stable_hash(output)
        else:
            second_input = {"source_plugin": "csv"}
            _source(second, second_input, output)
            group.add(stable_hash(second_input))
        _finish(deployment, second, days=1)
        assert _expired(deployment) == {("expired", stable_hash(first_input)), ("expired", stable_hash(output))}
        held = deployment.purge(30)
        assert not _outcomes(held)
        assert all(deployment.store.exists(ref) for ref in group)
        deployment.age("recent", timedelta(days=40))
        result = deployment.purge(30)
        assert result.complete
        assert _outcomes(result) == dict.fromkeys(group, PayloadPermitState.REMOVED)
        assert all(not deployment.store.exists(ref) for ref in group)

    @pytest.mark.parametrize("cycle", [False, True], ids=["chain", "cycle"])
    def test_transitive_classification_group_follows_last_protection(self, deployment: RetentionLandscape, cycle: bool) -> None:
        values = [{"source_plugin": name} for name in ("left", "middle", "right", "active")]
        first = deployment.start("expired")
        _source(first, values[0], values[1])
        _source(first, values[1], values[2])
        if cycle:
            _source(first, values[2], values[0])
        _finish(deployment, first)
        second = deployment.start("current")
        _source(second, values[2], values[3])
        _finish(deployment, second, days=1)
        refs = {stable_hash(value) for value in values}
        assert _expired(deployment) == {("expired", stable_hash(value)) for value in values[:3]}
        assert not _outcomes(deployment.purge(30))
        assert all(deployment.store.exists(ref) for ref in refs)
        deployment.age("current", timedelta(days=40))
        # Cycles are valid bidirectional groups. Each member is removed once.
        result = deployment.purge(30)
        assert result.complete and result.physical_removals == len(refs)
        assert _outcomes(result) == dict.fromkeys(refs, PayloadPermitState.REMOVED)

    def test_snapshot_child_held_by_a_row_protects_metadata(self, deployment: RetentionLandscape) -> None:
        data = {"source": "finite"}
        run = deployment.start("snapshot")
        child = run.store.store(canonical_json(data).encode())
        output = {"source_snapshot_ref": child, "source_snapshot_version": 2}
        metadata = stable_hash(output)
        _source(run, None, output)
        # Mutating the caller's dictionary cannot redirect the durable child edge.
        output["source_snapshot_ref"] = stable_hash({"different": "child"})
        _finish(deployment, run)
        shared = deployment.start("other")
        assert shared.row(0, data) == child
        _finish(deployment, shared, days=1)
        with patch.object(deployment.store, "retrieve", side_effect=AssertionError("unbounded read during retention")):
            assert _expired(deployment) == {("snapshot", metadata), ("snapshot", child)}
            held = deployment.purge(30)
            assert not _outcomes(held)
            assert deployment.store.exists(child) and deployment.store.exists(metadata)
            deployment.age("other", timedelta(days=40))
            result = deployment.purge(30)
        assert result.complete and _outcomes(result) == {metadata: PayloadPermitState.REMOVED, child: PayloadPermitState.REMOVED}
        assert not deployment.store.exists(metadata) and not deployment.store.exists(child)

    def test_missing_metadata_still_has_an_independent_snapshot_child_receipt(self, deployment: RetentionLandscape) -> None:
        run = deployment.start("missing-metadata")
        child = run.store.store(b"sealed source rows")
        output = {"source_snapshot_ref": child, "source_snapshot_version": 2}
        metadata = stable_hash(output)
        _source(run, None, output)
        _finish(deployment, run)
        (deployment.store.base_path / metadata[:2] / metadata).unlink()
        assert _expired(deployment) == {("missing-metadata", metadata), ("missing-metadata", child)}
        result = deployment.purge(30)
        assert result.complete
        assert _outcomes(result) == {metadata: PayloadPermitState.ABSENT, child: PayloadPermitState.REMOVED}
        assert result.absent == result.physical_removals == 1
        assert not deployment.store.exists(child)

    @pytest.mark.parametrize("case", ["snapshot-child", "ordinary-small", "ordinary-large"])
    def test_failed_member_retries_from_durable_work_even_after_related_files_are_gone(
        self, deployment: RetentionLandscape, case: str
    ) -> None:
        run = deployment.start("partial-source")
        data: dict[str, object] = {"source_plugin": "json"}
        output: dict[str, object]
        if case == "snapshot-child":
            data["snapshot_for_resume"] = True
            failed = run.store.store(b"sealed source rows")
            output = {"source_snapshot_ref": failed, "source_snapshot_version": 2}
        else:
            output = {"other_output": "x" * (1 if case == "ordinary-small" else 2048)}
            failed = stable_hash(output)
        _source(run, data, output)
        _finish(deployment, run)
        refs = {stable_hash(data), stable_hash(output), failed}
        with _refuse_unlink(failed) as attempted:
            partial = deployment.purge(30)
        assert attempted == [failed]
        assert not partial.complete and partial.exit_code == 1
        assert {item.sha256 for item in partial.pending_members} == {failed}
        assert _outcomes(partial) == {key: PayloadPermitState.FAILED if key == failed else PayloadPermitState.REMOVED for key in refs}
        assert {key for key in refs if deployment.store.exists(key)} == {failed}
        preview = deployment.preview(30)
        assert not preview.retirements and preview.recovery
        retry = deployment.purge(30)
        assert retry.complete
        assert _outcomes(retry) == {failed: PayloadPermitState.REMOVED}
        assert not _retired(retry)
        assert all(not deployment.store.exists(key) for key in refs)


def _attributions(run: RetentionRun, key: str) -> set[tuple[str, bool]]:
    with run.store.db.read_only_connection() as conn:
        return {(item.holder.holder_id, item.critical) for item in iter_attributions_on(conn, run.store.binding, sha256=key)}


def _source_graph() -> ExecutionGraph:
    graph = ExecutionGraph()
    graph.add_node("source", node_type=NodeType.SOURCE, plugin_name="loader")
    return graph


class TestPublishedReferences:
    def test_operation_and_state_calls_routing_and_rows_follow_exact_owners(self, deployment: RetentionLandscape) -> None:
        graph = _source_graph()
        graph.add_node("transform", node_type=NodeType.TRANSFORM, plugin_name="transform")
        graph.add_node("gate", node_type=NodeType.GATE, plugin_name="route")
        graph.add_node("sink", node_type=NodeType.SINK, plugin_name="json")
        graph.add_edge("source", "transform", label="continue")
        graph.add_edge("transform", "gate", label="continue")
        graph.add_edge("gate", "sink", label="left", mode=RoutingMode.COPY)
        run = deployment.start("expired", graph=graph)
        flow, execution, leader = run.factory.data_flow, run.factory.execution, run.leader
        flow.register_node(
            "transform",
            NodeType.TRANSFORM,
            "1",
            {},
            node_id="transform",
            determinism=Determinism.NON_DETERMINISTIC,
            coordination_token=leader,
            schema_config=SchemaConfig.from_dict({"mode": "observed"}),
        )
        for name, kind in (("gate", NodeType.GATE), ("sink", NodeType.SINK)):
            register_test_node(flow, leader.run_id, name, node_type=kind)
        edge = flow.register_edge("gate", "sink", "left", RoutingMode.COPY, coordination_token=leader)
        op_input, op_output = {"input": "shared"}, {"output": 2}
        op = execution.begin_operation("source", "runtime_preflight", input_data=op_input, coordination_token=leader)
        shared_response = {"answer": "operation"}
        call = execution.record_operation_call(
            op.operation_id,
            CallType.HTTP,
            CallStatus.SUCCESS,
            RawCallPayload({"ask": "operation"}),
            RawCallPayload(shared_response),
            coordination_token=leader,
        )
        execution.complete_operation(op.operation_id, "completed", coordination_token=leader, output_data=op_output, duration_ms=1)
        data = {"value": 100}
        row, token = flow.create_row_with_token("source", 0, data, source_row_index=0, ingest_sequence=0, coordination_token=leader)
        member = leader.membership
        work = run.factory.scheduler.enqueue_ready_claimed(
            member_token=member,
            token_id=token.token_id,
            row_id=row.row_id,
            node_id="transform",
            step_index=1,
            ingest_sequence=0,
            row_payload_json=serialize_row_payload(PipelineRow(data, SchemaContract(mode="OBSERVED", fields=(), locked=True))),
            lease_owner=member.worker_id,
            lease_seconds=300,
        )
        state = execution.begin_node_state(token.token_id, "transform", 1, data, member_token=member)
        state_call = execution.record_call(
            state.state_id,
            0,
            CallType.HTTP,
            CallStatus.SUCCESS,
            RawCallPayload({"ask": "state"}),
            RawCallPayload({"answer": "state"}),
            member_token=member,
            work_item=work,
        )
        gate = execution.begin_node_state(token.token_id, "gate", 2, data, member_token=member)
        route = execution.record_routing_event(
            gate.state_id, edge.edge_id, RoutingMode.COPY, {"condition": "x", "result": "true"}, member_token=member
        )
        run.finish(RunStatus.FAILED, grade=Grade.REPLAY_REPRODUCIBLE)
        deployment.age(leader.run_id, timedelta(days=40))
        recent = deployment.start("recent")
        assert recent.row(0, shared_response) == call.response_ref
        recent_op = recent.factory.execution.begin_operation(
            "source", "runtime_preflight", input_data=op_input, coordination_token=recent.leader
        )
        recent.factory.execution.complete_operation(recent_op.operation_id, "completed", coordination_token=recent.leader, duration_ms=1)
        _finish(deployment, recent, days=1)

        shared = {stable_hash(op_input), stable_hash(shared_response)}
        expired = {
            stable_hash(data),
            stable_hash(op_output),
            stable_hash({"ask": "operation"}),
            stable_hash({"ask": "state"}),
            stable_hash({"answer": "state"}),
            stable_hash({"condition": "x", "result": "true"}),
        }
        assert {
            row.source_data_ref,
            stable_hash(op_output),
            call.request_ref,
            state_call.request_ref,
            state_call.response_ref,
            route.reason_ref,
        } == expired
        assert _expired(deployment) == {("expired", key) for key in shared | expired}
        for key in expired:
            assert {owner for owner, _ in _attributions(run, key)} == {"expired"}
        for key in shared:
            assert {owner for owner, _ in _attributions(run, key)} == {"expired", "recent"}
        result = deployment.purge(30)
        assert _retired(result) == {("expired", key) for key in shared | expired}
        assert _outcomes(result) == dict.fromkeys(expired, PayloadPermitState.REMOVED)
        assert all(deployment.store.exists(ref) for ref in shared)
        assert all(not deployment.store.exists(ref) for ref in expired)
        critical = {receipt.candidate.sha256 for batch in result.batches for receipt in batch.retirements if receipt.critical}
        assert critical == {state_call.response_ref}
        with deployment.db.read_only_connection() as conn:
            grades = dict(conn.execute(select(runs_table.c.run_id, runs_table.c.reproducibility_grade)).tuples().all())
            assert grades == {"expired": Grade.ATTRIBUTABLE_ONLY, "recent": Grade.FULL_REPRODUCIBLE}

    def test_expanded_token_envelopes_follow_all_owners(self, deployment: RetentionLandscape) -> None:
        graph = _source_graph()
        graph.add_node("expand", node_type=NodeType.TRANSFORM, plugin_name="split")
        graph.add_edge("source", "expand", label="continue")

        def expand(run: RetentionRun, values: list[int]) -> list[str]:
            flow, leader = run.factory.data_flow, run.leader
            register_test_node(flow, leader.run_id, "expand", plugin_name="split")
            row, token = flow.create_row_with_token(
                "source", 0, {"input": leader.run_id}, source_row_index=0, ingest_sequence=0, coordination_token=leader
            )
            children, _ = flow.expand_token(
                TokenRef(token_id=token.token_id, run_id=leader.run_id),
                row.row_id,
                [{"n": i} for i in values],
                member_token=leader.membership,
                node_id="expand",
                output_contract=SchemaContract(mode="OBSERVED", fields=(), locked=True),
                step_in_pipeline=1,
            )
            refs = [child.token_data_ref for child in children if child.token_data_ref is not None]
            assert len(refs) == len(values)
            return refs

        old = deployment.start("old", graph=graph)
        first, shared = expand(old, [0, 1])
        _finish(deployment, old, status=RunStatus.FAILED)
        new = deployment.start("new", graph=graph)
        assert expand(new, [1]) == [shared]
        _finish(deployment, new, status=RunStatus.FAILED, days=1)
        assert _attributions(old, first) == {("old", False)}
        assert _attributions(old, shared) == {("old", False), ("new", False)}
        assert _expired(deployment) == {("old", key) for key in (first, shared, stable_hash({"input": "old"}))}
        result = deployment.purge(30)
        assert _outcomes(result) == dict.fromkeys((first, stable_hash({"input": "old"})), PayloadPermitState.REMOVED)
        assert not deployment.store.exists(first)
        assert deployment.store.exists(shared)
        assert _attributions(old, shared) == {("new", False)}

    def test_aggregation_outputs_keep_their_own_retirement_and_attribution(self, deployment: RetentionLandscape) -> None:
        from tests.unit.core.landscape.test_result_payloads import _Writer

        graph = _source_graph()
        graph.add_node("aggregate", node_type=NodeType.AGGREGATION, plugin_name="count_agg")
        graph.add_node("reader", node_type=NodeType.TRANSFORM, plugin_name="blob_text_expand", config={"blob_ref_field": "blob_ref"})
        graph.add_edge("source", "aggregate", label="continue")
        graph.add_edge("aggregate", "reader", label="continue")
        run = deployment.start("aggregate-run", graph=graph)
        leader, flow = run.leader, run.factory.data_flow
        register_test_node(flow, leader.run_id, "aggregate", node_type=NodeType.AGGREGATION, plugin_name="count_agg")
        register_test_node(flow, leader.run_id, "reader", plugin_name="blob_text_expand")
        source = run.store.store(b"source")
        for index in range(2):
            flow.create_row_with_token(
                "source",
                index,
                {"blob_ref": source, "source": index},
                token_id=f"tok-{index}",
                row_id=f"row-{index}",
                coordination_token=leader,
                ingest_sequence=index,
                source_row_index=index,
            )
        writer = _Writer(deployment.db, run.factory, run.store, leader)
        writer.start_batch()
        routed = run.store.store(b"routed")
        receipt = writer.complete(run.factory, routed)
        _finish(deployment, run, status=RunStatus.FAILED)
        with deployment.db.read_only_connection() as conn:
            refs = set(conn.scalars(select(aggregation_result_outputs_table.c.token_data_ref)))
        assert len(refs) == 2 and refs == set(receipt.output_refs)
        assert {(leader.run_id, ref) for ref in refs} <= _expired(deployment)
        for ref in refs:
            assert _attributions(run, ref) == {(leader.run_id, False)}
        assert _attributions(run, routed) == {(leader.run_id, True)}
        result = deployment.purge(30)
        assert result.complete
        outcomes = _outcomes(result)
        for ref in refs | {routed}:
            assert outcomes[ref] is PayloadPermitState.REMOVED
            assert not deployment.store.exists(ref)


class TestRetirementAuthority:
    @pytest.mark.parametrize("missing", [False, True])
    def test_retiring_a_replay_critical_response_clamps_grade_once(self, deployment: RetentionLandscape, missing: bool) -> None:
        run = deployment.start("replay", determinism=Determinism.IO_READ)
        repo, leader = run.factory.execution, run.leader
        op = repo.begin_operation("source", "source_load", coordination_token=leader)
        call = repo.record_operation_call(
            op.operation_id,
            CallType.HTTP,
            CallStatus.SUCCESS,
            RawCallPayload({"prompt": 1}),
            RawCallPayload({"answer": 42}),
            coordination_token=leader,
        )
        repo.complete_operation(op.operation_id, "completed", coordination_token=leader, duration_ms=1)
        request, response = call.request_ref, call.response_ref
        assert request is not None and response is not None
        run.finish(grade=Grade.REPLAY_REPRODUCIBLE)
        deployment.age(leader.run_id, timedelta(days=40))
        assert _attributions(run, request) == {("replay", False)}
        assert _attributions(run, response) == {("replay", True)}
        if missing:
            (deployment.store.base_path / response[:2] / response).unlink()
        with deployment.db.read_only_connection() as conn:
            completed = conn.scalar(select(runs_table.c.completed_at))
            assert completed is not None
        result = deployment.purge(30)
        assert result.complete
        assert _outcomes(result) == {
            request: PayloadPermitState.REMOVED,
            response: PayloadPermitState.ABSENT if missing else PayloadPermitState.REMOVED,
        }
        assert not deployment.store.exists(response)
        with deployment.db.read_only_connection() as conn:
            mark = conn.scalar(select(runs_table.c.payloads_purged_at))
            assert mark is not None
        for _ in range(2):
            with deployment.db.read_only_connection() as conn:
                r = runs_table.c
                assert conn.execute(select(r.completed_at, r.payloads_purged_at, r.reproducibility_grade)).one() == (
                    completed,
                    mark,
                    Grade.ATTRIBUTABLE_ONLY,
                )
                assert conn.scalar(select(run_coordination_table.c.leader_worker_id)) is None
            repeat = deployment.purge(30)
            assert repeat.complete and not _retired(repeat) and not _outcomes(repeat)

    def test_export_owner_defers_only_its_run_then_a_fresh_pass_succeeds(self, deployment: RetentionLandscape) -> None:
        expected: dict[str, str] = {}
        runs = {run_id: deployment.start(run_id, determinism=Determinism.IO_READ) for run_id in ("a", "b", "c")}
        for run_id, run in runs.items():
            expected[run_id] = run.row(0, {"row": run_id})
            run.finish(grade=Grade.REPLAY_REPRODUCIBLE)
            deployment.age(run_id, timedelta(days=40))
        coordination = RunCoordinationRepository(deployment.db.engine)
        seat = coordination.acquire_export_leadership(
            run_id="b", worker_id=mint_worker_id("b"), window_seconds=60, payload_binding=runs["b"].store.binding
        )
        try:
            partial = deployment.purge(30)
            assert not partial.complete and partial.exit_code == 1
            assert _retired(partial) == {(key, expected[key]) for key in ("a", "c")}
            assert _outcomes(partial) == {expected[key]: PayloadPermitState.REMOVED for key in ("a", "c")}
            assert [(item.holder.holder_id, item.sha256) for batch in partial.batches for item in batch.deferred] == [("b", expected["b"])]
            assert deployment.store.exists(expected["b"])
            owner = coordination.seat_holder(run_id="b")
            assert owner is not None and owner.leader_worker_id == seat.worker_id
            with deployment.db.read_only_connection() as conn:
                r = runs_table.c
                grades = dict(conn.execute(select(r.run_id, r.reproducibility_grade)).tuples().all())
                assert grades == {"a": Grade.ATTRIBUTABLE_ONLY, "b": Grade.REPLAY_REPRODUCIBLE, "c": Grade.ATTRIBUTABLE_ONLY}
                assert conn.scalar(select(r.payloads_purged_at).where(r.run_id == "b")) is None
        finally:
            coordination.release_seat(token=seat)
        retried = deployment.purge(30)
        assert retried.complete
        assert _outcomes(retried) == {expected["b"]: PayloadPermitState.REMOVED}
        assert coordination.seat_holder(run_id="b") is None

    def test_concurrent_resume_after_discovery_keeps_the_successor_and_bytes(self, deployment: RetentionLandscape) -> None:
        run = deployment.start("resuming")
        ref = run.row(0, {"resume": 1})
        _finish(deployment, run, status=RunStatus.FAILED)
        acquire = RunCoordinationRepository.acquire_reconciliation_leadership
        successors: list[CoordinationToken] = []

        def resume_first(coordination: RunCoordinationRepository, **kwargs: Any) -> CoordinationToken:
            assert kwargs["run_id"] == "resuming" and kwargs["expected_status"] is RunStatus.FAILED
            successors.append(
                coordination.acquire_run_leadership(
                    run_id="resuming", worker_id="successor", window_seconds=60, entry_point="resume", payload_binding=run.store.binding
                )
            )
            return acquire(coordination, **kwargs)

        with patch.object(RunCoordinationRepository, "acquire_reconciliation_leadership", resume_first):
            report = deployment.purge(30)
        (successor,) = successors
        assert not report.complete and not _retired(report) and not _outcomes(report)
        assert [item.sha256 for batch in report.batches for item in batch.deferred] == [ref]
        with deployment.db.read_only_connection() as conn:
            r = runs_table.c
            assert conn.execute(select(r.status, r.completed_at, r.payloads_purged_at, r.reproducibility_grade)).one() == (
                RunStatus.RUNNING,
                None,
                None,
                None,
            )
            assert conn.scalar(select(run_coordination_table.c.leader_worker_id)) == successor.worker_id
        assert deployment.store.exists(ref)
        run.factory.run_coordination.release_seat(token=successor)

    @pytest.mark.parametrize("failure", ["database", "integrity", "programming"])
    def test_uncommitted_grade_change_aborts_without_an_effect(self, deployment: RetentionLandscape, failure: str) -> None:
        run = deployment.start("abort", determinism=Determinism.IO_READ)
        ref = run.row(0, {"row": 1})
        run.finish(grade=Grade.REPLAY_REPRODUCIBLE)
        deployment.age(run.leader.run_id, timedelta(days=40))
        retire = retirement.retire_on
        errors = {
            "database": OperationalError("transient", {}, RuntimeError("connection lost")),
            "integrity": AuditIntegrityError("corrupt witness"),
            "programming": TypeError("programming defect"),
        }
        fault = errors[failure]

        def interrupt(conn: Connection, binding: PayloadBinding, candidate: retirement.RetirementCandidate, **kwargs: Any) -> None:
            receipt = retire(conn, binding, candidate, **kwargs)
            assert receipt.critical and receipt.candidate.sha256 == ref
            assert conn.scalar(select(runs_table.c.reproducibility_grade)) == Grade.ATTRIBUTABLE_ONLY
            assert conn.scalar(select(runs_table.c.payloads_purged_at)) is not None
            raise fault

        with patch.object(retirement, "retire_on", interrupt), pytest.raises(type(fault)) as caught:
            deployment.purge(30)
        assert caught.value is fault
        with deployment.db.read_only_connection() as conn:
            assert conn.scalar(select(runs_table.c.reproducibility_grade)) == Grade.REPLAY_REPRODUCIBLE
            assert conn.scalar(select(runs_table.c.payloads_purged_at)) is None
            assert conn.scalar(select(payload_retirements_table.c.retirement_id)) is None
            assert conn.scalar(select(payload_permits_table.c.issuance_id)) is None
            assert conn.scalar(select(run_coordination_table.c.leader_worker_id)) is None
        assert deployment.store.exists(ref)
        retried = deployment.purge(30)
        assert retried.complete and _outcomes(retried) == {ref: PayloadPermitState.REMOVED}
        with deployment.db.read_only_connection() as conn:
            assert conn.scalar(select(runs_table.c.reproducibility_grade)) == Grade.ATTRIBUTABLE_ONLY


def test_mixed_removals_absences_and_failure_account_for_each_digest(deployment: RetentionLandscape) -> None:
    run = deployment.start("mixed", determinism=Determinism.IO_READ)
    keys = [run.row(i, {"row": i}) for i in range(7)]
    run.finish(grade=Grade.REPLAY_REPRODUCIBLE)
    deployment.age("mixed", timedelta(days=40))
    removed = keys[:3]
    absent = keys[3:5]
    raced, failed = keys[5:]
    for ref in absent:
        (deployment.store.base_path / ref[:2] / ref).unlink()
    original = os.unlink
    attempts: list[str] = []

    def mixed(path: str, *, dir_fd: int) -> None:
        attempts.append(path)
        if path == failed:
            raise PermissionError(errno.EACCES, "permission denied")
        if path == raced:
            # Another actor removed the name after the size observation.
            original(path, dir_fd=dir_fd)
        original(path, dir_fd=dir_fd)

    with (
        patch.object(os, "unlink", side_effect=mixed),
        patch.object(deployment.store, "exists", side_effect=AssertionError("preflight cannot predict removal")),
    ):
        first = deployment.purge(30)
    assert sorted(attempts) == sorted(keys)
    assert not first.complete and first.exit_code == 1
    assert first.physical_removals == first.absent == 3
    assert first.logical_completions == 0
    assert _outcomes(first) == {
        **dict.fromkeys(removed, PayloadPermitState.REMOVED),
        **dict.fromkeys([*absent, raced], PayloadPermitState.ABSENT),
        failed: PayloadPermitState.FAILED,
    }
    assert _retired(first) == {("mixed", key) for key in keys}
    assert [item.sha256 for item in first.pending_members] == [failed]
    assert not first.unresolved
    assert {key for key in keys if deployment.store.exists(key)} == {failed}
    with deployment.db.read_only_connection() as conn:
        assert conn.scalar(select(runs_table.c.reproducibility_grade)) == Grade.ATTRIBUTABLE_ONLY
        assert conn.scalar(select(runs_table.c.payloads_purged_at)) is not None
        permits = payload_permits_table.c
        assert dict(conn.execute(select(permits.sha256, permits.state)).tuples().all()) == _outcomes(first)
    retry = deployment.purge(30)
    assert retry.complete and _outcomes(retry) == {failed: PayloadPermitState.REMOVED}
    assert not deployment.store.exists(failed)


def test_discovery_pages_more_than_999_exact_claims_under_the_sqlite_bind_limit(deployment: RetentionLandscape) -> None:
    run = deployment.start("many")
    keys = sorted(run.store.store(f"candidate-{i}".encode()) for i in range(1051))
    # A payload that nothing has published has no claim yet. Register each one, as its publication would.
    inline.settle_naming(run.store._ledger, keys, deadline=monotonic() + 120)
    _finish(deployment, run)
    first = deployment.preview(30)
    assert first.has_more
    assert [candidate.sha256 for candidate in first.retirements] == keys[:100]
    observed: list[str] = []
    with deployment.db.read_only_connection() as conn:
        sqlite = conn.connection.driver_connection
        assert isinstance(sqlite, sqlite3.Connection)
        original = sqlite.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
        try:
            assert sqlite.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) == 999
            with pytest.raises(OperationalError, match="too many SQL variables"):
                conn.exec_driver_sql("SELECT 1 WHERE 1 IN (" + ",".join(["?"] * 1000) + ")", (1,) * 1000)
            require_complete_on(conn, run.store.binding)
            cursor = PurgeCursor()
            cutoff = first.retirements[0].cutoff
            for offset in range(0, len(keys), 100):
                page = dry_run_on(conn, run.store.binding, cutoff=cutoff, cursor=cursor, limit=100)
                assert page.has_more == (offset + 100 < len(keys))
                observed.extend(item.sha256 for item in page.retirements)
                cursor = page.next_cursor
        finally:
            sqlite.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, original)
    assert observed == keys
    assert _attributions(run, keys[-1]) == {("many", False)}
    assert deployment.store.exists(keys[-1])


@pytest.mark.parametrize("failing", ["settle", "settle_and_finalize"])
def test_a_failure_to_register_staged_payloads_never_replaces_the_end_of_the_run(deployment: RetentionLandscape, failing: str) -> None:
    run = deployment.start("ends")
    key = run.store.store(b"never published")
    finalization = RunFinalization()
    with patch.object(
        RunPayloadStore, "settle_staged", autospec=True, side_effect=OperationalError("settle", None, Exception("down"))
    ) as settle:
        if failing == "settle":
            finalization.finalize(run.factory, RunStatus.COMPLETED, coordination_token=run.leader)
        else:
            # The error of the terminal write is the one the caller sees.
            with (
                patch.object(type(run.factory.run_lifecycle), "finalize_run", autospec=True, side_effect=LookupError("terminal write")),
                pytest.raises(LookupError, match="terminal write"),
            ):
                finalization.finalize(run.factory, RunStatus.FAILED, coordination_token=run.leader)
    assert settle.call_count == 1
    assert finalization.status is (RunStatus.COMPLETED if failing == "settle" else RunStatus.RUNNING)
    # Nothing was registered, so the file stays one that no row names.
    with deployment.db.read_only_connection() as conn:
        assert key not in set(conn.scalars(select(payload_digests_table.c.sha256)))
    assert deployment.store.exists(key)


def test_payloads_a_run_staged_and_never_published_are_registered_at_its_end_and_purged_after_it(deployment: RetentionLandscape) -> None:
    run, other = deployment.start("ends"), deployment.start("goes-on")
    published = run.row(0, {"value": "published"})
    # More than one bind page of payloads that no row, call or operation ever named.
    keys = sorted(run.store.store(f"never-published-{index}".encode()) for index in range(130))
    theirs = other.store.store(b"staged by a run that goes on")
    with deployment.db.read_only_connection() as conn:
        assert set(conn.scalars(select(payload_digests_table.c.sha256))) == {published}
    RunFinalization().finalize(run.factory, RunStatus.COMPLETED, coordination_token=run.leader)
    run.factory.run_coordination.release_seat(token=run.leader)
    deployment.age("ends", timedelta(days=40))
    with deployment.db.read_only_connection() as conn:
        # The other run in this process keeps what it staged for itself.
        assert set(conn.scalars(select(payload_digests_table.c.sha256))) == {published, *keys}
    first = deployment.preview(30)
    assert first.has_more and {item.sha256 for item in first.retirements} <= {published, *keys}
    removed = 0
    for _ in range(40):
        result = deployment.purge(30)
        removed += result.physical_removals
        if result.complete and not result.physical_removals:
            break
    assert removed == len(keys) + 1
    assert not any(deployment.store.exists(key) for key in keys)
    assert deployment.store.exists(theirs)
