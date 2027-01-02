"""Direct unit tests for DataFlowRepository.

Tests exercise the repository directly (not through RecorderFactory delegation)
to verify audit integrity checks, edge cases, and crash paths that the delegation
tests don't cover.

The _make_repo() helper returns (LandscapeDB, DataFlowRepository, RecorderFactory)
— the factory is used for graph setup only (begin_run, register_node),
while the repo is tested directly.

Covers all 3 former mixin domains:
- Token recording: create_row, create_token, record_token_outcome, fork/coalesce/expand
- Graph recording: register_node, get_node (composite PK), get_edge_map
- Error recording: record_validation_error, record_transform_error
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from sqlalchemy import Insert, select
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from elspeth.contracts import (
    NodeType,
    RoutingMode,
)
from elspeth.contracts.audit import (
    _TERMINAL_PAIR_FIELD_CONSTRAINTS,
    DISCARD_SINK_NAME,
    TokenRef,
)
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.enums import BatchStatus, NodeStateStatus, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError, TransformErrorReason
from elspeth.contracts.hashing import repr_hash
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import SchemaContract
from elspeth.core.canonical import stable_hash
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape._database_ops import DatabaseOps
from elspeth.core.landscape.data_flow.errors import insert_batch_transform_errors_on
from elspeth.core.landscape.data_flow_repository import DataFlowRepository
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.model_loaders import (
    EdgeLoader,
    NodeLoader,
    TokenOutcomeLoader,
    TransformErrorLoader,
    ValidationErrorLoader,
)
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction
from elspeth.core.landscape.schema import (
    node_states_table,
    rows_table,
    token_outcomes_table,
    token_parents_table,
    tokens_table,
    transform_errors_table,
)
from elspeth.testing import make_pipeline_row
from tests.fixtures import landscape
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import leader_token_for, make_factory, make_landscape_db, recorded_read_ordinal, register_test_node
from tests.fixtures.stores import MockPayloadStore

_DYNAMIC_SCHEMA = SchemaConfig.from_dict({"mode": "observed"})
_ERROR_HASH = "a" * 16

# Minimal contract for tests that only care about token lifecycle, not contract content.
_MINIMAL_CONTRACT = SchemaContract(mode="OBSERVED", fields=(), locked=True)


@dataclass(frozen=True, slots=True)
class _RowcountResult:
    rowcount: int


class _RecordingPayloadStore(MockPayloadStore):
    def __init__(self, payload_ref: str) -> None:
        super().__init__()
        self._payload_ref = payload_ref
        self.stored_payloads: list[bytes] = []

    def store(self, payload: bytes) -> str:
        self.stored_payloads.append(payload)
        return self._payload_ref


def _make_repo(
    *,
    run_id: str = "run-1",
    payload_store: Any = None,
) -> tuple[LandscapeDB, DataFlowRepository, RecorderFactory]:
    """Create a DataFlowRepository with supporting infrastructure.

    Returns (db, repo, factory) — factory is for graph setup only.
    """
    # Default to MockPayloadStore so expand_token / coalesce_tokens can persist payloads.
    if payload_store is None:
        payload_store = MockPayloadStore()
    db = make_landscape_db()
    ops = DatabaseOps(db)
    repo = DataFlowRepository(
        db,
        ops,
        token_outcome_loader=TokenOutcomeLoader(),
        node_loader=NodeLoader(),
        edge_loader=EdgeLoader(),
        validation_error_loader=ValidationErrorLoader(),
        transform_error_loader=TransformErrorLoader(),
        payload_store=payload_store,
    )
    factory = make_factory(db)
    factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id=run_id)
    factory.data_flow.register_node(
        plugin_name="csv",
        node_type=NodeType.SOURCE,
        plugin_version="1.0",
        config={},
        node_id="source-0",
        schema_config=_DYNAMIC_SCHEMA,
        coordination_token=_test_leader(factory.data_flow, run_id),
    )
    factory.data_flow.register_node(
        plugin_name="transform",
        node_type=NodeType.TRANSFORM,
        plugin_version="1.0",
        config={},
        node_id="transform-1",
        schema_config=_DYNAMIC_SCHEMA,
        coordination_token=_test_leader(factory.data_flow, run_id),
    )
    factory.data_flow.register_node(
        plugin_name="csv_sink",
        node_type=NodeType.SINK,
        plugin_version="1.0",
        config={},
        node_id="sink-0",
        schema_config=_DYNAMIC_SCHEMA,
        coordination_token=_test_leader(factory.data_flow, run_id),
    )
    return db, repo, factory


def _create_test_row(
    repo: DataFlowRepository,
    run_id: str,
    source_node_id: str,
    row_index: int,
    data: dict[str, object],
    **kwargs: Any,
):
    """Create a row for tests that deliberately use same source/run indexes."""
    kwargs.setdefault("source_row_index", row_index)
    kwargs.setdefault("ingest_sequence", row_index)
    row, _token = repo.create_row_with_token(source_node_id, row_index, data, coordination_token=_test_leader(repo, run_id), **kwargs)
    return row


def _test_db(repo: DataFlowRepository) -> LandscapeDB:
    assert isinstance(repo._db, LandscapeDB)
    return repo._db


def _test_leader(repo: DataFlowRepository, run_id: str) -> CoordinationToken:
    return leader_token_for(_test_db(repo), run_id)


def _test_claim(repo: DataFlowRepository, ref: TokenRef) -> TokenWorkItem:
    row_id, run_id = repo._resolve_token_ownership(ref.token_id)
    factory = make_factory(_test_db(repo))
    return factory.scheduler.enqueue_ready_claimed(
        member_token=_test_leader(repo, run_id).membership,
        token_id=ref.token_id,
        row_id=row_id,
        node_id="transform-1",
        step_index=0,
        ingest_sequence=repo.resolve_row_ingest_sequence(row_id),
        row_payload_json="{}",
        lease_owner=_test_leader(repo, run_id).worker_id,
        lease_seconds=60,
    )


def _state_member(factory: RecorderFactory, state_id: str) -> WorkerMembershipToken:
    db = _test_db(factory.data_flow)
    with db.read_only_connection() as conn:
        run_id = conn.execute(select(node_states_table.c.run_id).where(node_states_table.c.state_id == state_id)).scalar_one()
    return leader_token_for(db, run_id).membership


def _link_error_on(repo: DataFlowRepository, *, run_id: str, error_id: str, row_id: str) -> None:
    """Exercise the live quarantine linkage relay on a leader-owned connection."""
    with fenced_leader_transaction(_test_db(repo).engine, token=_test_leader(repo, run_id), window_seconds=60, verb="test_link") as conn:
        repo.errors.link_validation_error_to_row_on(conn, run_id=run_id, error_id=error_id, row_id=row_id)


def _register_artifact_on(factory: RecorderFactory, **kwargs: Any):
    """Build outcome witnesses through the live sink artifact repository."""
    token = _test_leader(factory.data_flow, kwargs["run_id"])
    with fenced_leader_transaction(_test_db(factory.data_flow).engine, token=token, window_seconds=60, verb="test_artifact") as conn:
        return factory.execution.artifacts.register_artifact(conn=conn, **kwargs)


def _intercept_insert(monkeypatch: pytest.MonkeyPatch, table_name: str, *, zero_rowcount: bool) -> list[str]:
    """Inject at the named payload INSERT, leaving both authority fences intact."""
    original_execute = Connection.execute
    intercepted: list[str] = []

    def execute(conn: Connection, stmt: Any, *args: Any, **kwargs: Any):
        result = original_execute(conn, stmt, *args, **kwargs)
        if isinstance(stmt, Insert) and stmt.table.name == table_name:
            intercepted.append(table_name)
            if zero_rowcount:
                return _RowcountResult(rowcount=0)
            raise RuntimeError("Injected failure after payload INSERT")
        return result

    monkeypatch.setattr(Connection, "execute", execute)
    return intercepted


def _make_repo_with_token(
    *,
    run_id: str = "run-1",
    payload_store: Any = None,
) -> tuple[LandscapeDB, DataFlowRepository, RecorderFactory, str, str]:
    """Create repo with a row and token ready for processing.

    Returns (db, repo, factory, row_id, token_id).
    """
    db, repo, factory = _make_repo(run_id=run_id, payload_store=payload_store)
    row = _create_test_row(repo, run_id, "source-0", 0, {"name": "test"}, row_id="row-1")
    token = repo.create_token("row-1", token_id="tok-1", coordination_token=_test_leader(repo, repo._resolve_run_id_for_row("row-1")))
    factory.execution.create_batch(
        aggregation_node_id="transform-1", batch_id="batch-1", coordination_token=_test_leader(factory.data_flow, run_id)
    )
    return db, repo, factory, row.row_id, token.token_id


def _record_completed_sink_state_with_artifact(
    factory: RecorderFactory,
    *,
    run_id: str,
    token_id: str,
    sink_node_id: str = "sink-0",
) -> str:
    """Create the I1c node-state and artifact witnesses for direct repo tests."""
    state = factory.execution.begin_node_state(
        token_id=token_id,
        node_id=sink_node_id,
        step_index=0,
        input_data={},
        member_token=_test_leader(factory.data_flow, run_id).membership,
    )
    factory.execution.complete_node_state(
        state_id=state.state_id,
        status=NodeStateStatus.COMPLETED,
        output_data={"written": True},
        duration_ms=1.0,
        member_token=_state_member(factory, state.state_id),
    )
    artifact = _register_artifact_on(
        factory,
        run_id=run_id,
        state_id=state.state_id,
        sink_node_id=sink_node_id,
        artifact_type="test",
        path=f"memory://unit/{token_id}",
        content_hash="deadbeef" * 8,
        size_bytes=0,
    )
    return artifact.artifact_id


def _valid_constraint_fields(pair: tuple[TerminalOutcome | None, TerminalPath]) -> dict[str, str]:
    """Return discriminator kwargs satisfying one ADR-019 constraint row."""
    constraints = _TERMINAL_PAIR_FIELD_CONSTRAINTS[pair]
    field_values = {
        "sink_name": "sink-0",
        "batch_id": "batch-1",
        "error_hash": _ERROR_HASH,
    }
    fields: dict[str, str] = {}
    for field_name in constraints.required:
        exact_value = constraints.exact.get(field_name)
        fields[field_name] = str(exact_value if exact_value is not None else field_values[field_name])
    for field_name, exact_value in constraints.exact.items():
        fields[field_name] = str(exact_value)
    return fields


def _invalid_constraint_fields(pair: tuple[TerminalOutcome | None, TerminalPath]) -> dict[str, str | None]:
    """Return discriminator kwargs violating one requirement for a constraint row."""
    constraints = _TERMINAL_PAIR_FIELD_CONSTRAINTS[pair]
    fields: dict[str, str | None] = dict(_valid_constraint_fields(pair))
    if constraints.required:
        fields[constraints.required[0]] = None
    elif constraints.exact:
        field_name = next(iter(constraints.exact))
        fields[field_name] = "wrong-exact-value"
    else:
        fields[constraints.forbidden[0]] = "forbidden-extra"
    return fields


# ===========================================================================
# H1: Token recording domain — direct repo tests
# ===========================================================================


class TestCreateRow:
    """Source-row guarantees exercised through the live atomic row/token writer."""

    def test_creates_row_with_canonical_hash(self) -> None:
        """create_row hashes data using stable_hash (canonical)."""
        _db, repo, _fac = _make_repo()
        data = {"name": "Alice", "value": 42}
        row = _create_test_row(repo, "run-1", "source-0", 0, data, source_row_index=0, ingest_sequence=0)
        assert row.source_data_hash == stable_hash(data)

    def test_row_id_is_auto_generated_when_not_supplied(self) -> None:
        _db, repo, _fac = _make_repo()
        row = _create_test_row(repo, "run-1", "source-0", 0, {"x": 1}, source_row_index=0, ingest_sequence=0)
        assert row.row_id is not None
        assert len(row.row_id) > 0

    def test_row_id_is_used_when_supplied(self) -> None:
        _db, repo, _fac = _make_repo()
        row = _create_test_row(repo, "run-1", "source-0", 0, {"x": 1}, source_row_index=0, ingest_sequence=0, row_id="custom-id")
        assert row.row_id == "custom-id"

    def test_row_index_is_stored(self) -> None:
        _db, repo, _fac = _make_repo()
        row = _create_test_row(repo, "run-1", "source-0", 5, {"x": 1}, source_row_index=7, ingest_sequence=11)
        assert row.row_index == 5

    def test_create_row_requires_source_scoped_and_ingest_identity(self) -> None:
        """Caller must provide real row identity instead of relying on row_index fabrication."""
        _db, repo, _fac = _make_repo()

        with pytest.raises(
            AuditIntegrityError,
            match=r"run_id='run-1'.*row_id='row-explicit'.*source_node_id='source-0'.*source_row_index.*ingest_sequence",
        ):
            repo.create_row_with_token("source-0", 5, {"x": 1}, row_id="row-explicit", coordination_token=_test_leader(repo, "run-1"))

    @pytest.mark.parametrize("damage", ["missing", "negative"])
    def test_read_ordinal_is_required_and_nonnegative(self, damage: str) -> None:
        db, repo, _ = _make_repo()
        with db:
            row, _ = repo.create_row_with_token(
                "source-0", 0, {"x": 1}, source_row_index=0, ingest_sequence=0, coordination_token=_test_leader(repo, "run-1")
            )
            assert row.source_read_ordinal == 0
            values = repo._row_insert_values(row)
            values.update(row_id="another", source_row_index=1, ingest_sequence=1)
            if damage == "missing":
                del values["source_read_ordinal"]
            else:
                values["source_read_ordinal"] = -1
            with pytest.raises(IntegrityError), db.engine.begin() as conn:
                conn.execute(rows_table.insert().values(**values))

    def test_rows_table_insert_with_only_legacy_row_index_raises(self) -> None:
        """The schema must not copy row_index into source_row_index/ingest_sequence."""
        db, _repo, _fac = _make_repo()
        now = datetime.now(UTC)

        with pytest.raises(IntegrityError), db.engine.begin() as conn:
            conn.execute(
                rows_table.insert().values(
                    row_id="row-legacy-only",
                    run_id="run-1",
                    source_node_id="source-0",
                    row_index=5,
                    source_read_ordinal=recorded_read_ordinal(),
                    source_data_hash=fake_sha256("hash"),
                    created_at=now,
                )
            )

    def test_rows_table_insert_without_any_row_position_raises(self) -> None:
        """Missing all row identity fields is database-level corruption."""
        db, _repo, _fac = _make_repo()
        now = datetime.now(UTC)

        with pytest.raises(IntegrityError), db.engine.begin() as conn:
            conn.execute(
                rows_table.insert().values(
                    row_id="row-no-position",
                    run_id="run-1",
                    source_node_id="source-0",
                    source_read_ordinal=recorded_read_ordinal(),
                    source_data_hash=fake_sha256("hash"),
                    created_at=now,
                )
            )


class TestCreateToken:
    """Tests for DataFlowRepository.create_token — initial token creation."""

    def test_create_row_with_token_preserves_source_identity(self) -> None:
        db, repo, _fac = _make_repo()

        row, token = repo.create_row_with_token(
            "source-0",
            5,
            {"x": 1},
            source_row_index=7,
            ingest_sequence=11,
            row_id="row-fast",
            token_id="tok-fast",
            coordination_token=_test_leader(repo, "run-1"),
        )

        assert row.row_id == "row-fast"
        assert row.source_row_index == 7
        assert row.ingest_sequence == 11
        assert token.token_id == "tok-fast"
        assert token.row_id == "row-fast"
        assert token.run_id == "run-1"

        with db.read_only_connection() as conn:
            stored = (
                conn.execute(
                    select(
                        rows_table.c.source_node_id,
                        rows_table.c.source_row_index,
                        rows_table.c.ingest_sequence,
                        tokens_table.c.run_id,
                    )
                    .select_from(rows_table.join(tokens_table, rows_table.c.row_id == tokens_table.c.row_id))
                    .where(rows_table.c.row_id == "row-fast")
                )
                .mappings()
                .one()
            )
        assert dict(stored) == {
            "source_node_id": "source-0",
            "source_row_index": 7,
            "ingest_sequence": 11,
            "run_id": "run-1",
        }

    def test_create_row_with_token_requires_source_identity(self) -> None:
        _db, repo, _fac = _make_repo()

        with pytest.raises(
            AuditIntegrityError,
            match=r"run_id='run-1'.*row_id='row-explicit'.*source_node_id='source-0'.*source_row_index.*ingest_sequence",
        ):
            repo.create_row_with_token("source-0", 5, {"x": 1}, row_id="row-explicit", coordination_token=_test_leader(repo, "run-1"))

    def test_create_row_with_token_rolls_back_row_when_token_insert_fails(self) -> None:
        db, repo, _fac = _make_repo()
        repo.create_row_with_token(
            "source-0",
            0,
            {"x": 1},
            source_row_index=0,
            ingest_sequence=0,
            row_id="row-ok",
            token_id="tok-dup",
            coordination_token=_test_leader(repo, "run-1"),
        )

        with pytest.raises(IntegrityError):
            repo.create_row_with_token(
                "source-0",
                1,
                {"x": 2},
                source_row_index=1,
                ingest_sequence=1,
                row_id="row-rolled-back",
                token_id="tok-dup",
                coordination_token=_test_leader(repo, "run-1"),
            )

        with db.read_only_connection() as conn:
            rolled_back = conn.execute(select(rows_table.c.row_id).where(rows_table.c.row_id == "row-rolled-back")).one_or_none()
        assert rolled_back is None

    def test_creates_token_linked_to_row(self) -> None:
        _db, repo, _fac = _make_repo()
        row = _create_test_row(repo, "run-1", "source-0", 0, {"x": 1}, row_id="row-1")
        token = repo.create_token("row-1", coordination_token=_test_leader(repo, repo._resolve_run_id_for_row("row-1")))
        assert token.row_id == row.row_id
        assert token.token_id is not None

    def test_token_id_is_used_when_supplied(self) -> None:
        _db, repo, _fac = _make_repo()
        _create_test_row(repo, "run-1", "source-0", 0, {"x": 1}, row_id="row-1")
        token = repo.create_token(
            "row-1", token_id="custom-tok", coordination_token=_test_leader(repo, repo._resolve_run_id_for_row("row-1"))
        )
        assert token.token_id == "custom-tok"


class TestRecordTokenOutcomeTwoAxis:
    """Tests for DataFlowRepository.record_token_outcome via direct repo."""

    def test_facords_completed_outcome(self) -> None:
        _db, repo, _fac, _row, tok = _make_repo_with_token()
        outcome_id = repo.record_token_outcome_leader(
            ref=TokenRef(token_id=tok, run_id="run-1"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name="sink-0",
            coordination_token=_test_leader(repo, TokenRef(token_id=tok, run_id="run-1").run_id),
        )
        assert outcome_id.startswith("out_")

    def test_roundtrip_via_get_token_outcome(self) -> None:
        _db, repo, _fac, _row, tok = _make_repo_with_token()
        repo.record_token_outcome_leader(
            ref=TokenRef(token_id=tok, run_id="run-1"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name="sink-0",
            coordination_token=_test_leader(repo, TokenRef(token_id=tok, run_id="run-1").run_id),
        )
        fetched = repo.get_token_outcome(tok)
        assert fetched is not None
        assert fetched.outcome == TerminalOutcome.SUCCESS
        assert fetched.path == TerminalPath.DEFAULT_FLOW
        assert fetched.completed is True
        assert fetched.sink_name == "sink-0"

    def test_record_buffered(self) -> None:
        _db, repo, _fac, _row, tok = _make_repo_with_token()
        repo.record_token_outcome_leader(
            ref=TokenRef(token_id=tok, run_id="run-1"),
            outcome=None,
            path=TerminalPath.BUFFERED,
            batch_id="batch-1",
            coordination_token=_test_leader(repo, TokenRef(token_id=tok, run_id="run-1").run_id),
        )

        fetched = repo.get_token_outcome(tok)

        assert fetched is not None
        assert fetched.outcome is None
        assert fetched.path == TerminalPath.BUFFERED
        assert fetched.completed is False

    def test_record_illegal_pair_crashes(self) -> None:
        _db, repo, _fac, _row, tok = _make_repo_with_token()
        with pytest.raises(ValueError, match=r"Unhandled \(outcome, path\) pair"):
            repo.record_token_outcome_leader(
                ref=TokenRef(token_id=tok, run_id="run-1"),
                outcome=TerminalOutcome.SUCCESS,
                path=TerminalPath.UNROUTED,
                sink_name="sink-0",
                coordination_token=_test_leader(repo, TokenRef(token_id=tok, run_id="run-1").run_id),
            )

    def test_record_default_flow_requires_sink_name(self) -> None:
        _db, repo, _fac, _row, tok = _make_repo_with_token()
        with pytest.raises(ValueError, match="sink_name"):
            repo.record_token_outcome_leader(
                ref=TokenRef(token_id=tok, run_id="run-1"),
                outcome=TerminalOutcome.SUCCESS,
                path=TerminalPath.DEFAULT_FLOW,
                coordination_token=_test_leader(repo, TokenRef(token_id=tok, run_id="run-1").run_id),
            )

    def test_record_filter_dropped_requires_no_extra_fields(self) -> None:
        _db, repo, _fac, _row, tok = _make_repo_with_token()
        with pytest.raises(ValueError, match="forbids sink_name"):
            repo.record_token_outcome_leader(
                ref=TokenRef(token_id=tok, run_id="run-1"),
                outcome=TerminalOutcome.SUCCESS,
                path=TerminalPath.FILTER_DROPPED,
                sink_name="sink-0",
                coordination_token=_test_leader(repo, TokenRef(token_id=tok, run_id="run-1").run_id),
            )

    # test_record_expand_parent_requires_expand_group_id retired (D2 flip):
    # expand_group_id is no longer a token_outcomes field to require —
    # (TRANSIENT, EXPAND_PARENT) now forbids every discriminator field, and
    # the roster of record lives in group_records + the children's own
    # lineage_path frames. See test_record_accepts_every_constraint_pair
    # below, which already exercises this pair with zero extra fields.

    def test_record_sink_discarded_requires_exact_discard_sink_name(self) -> None:
        _db, repo, _fac, _row, tok = _make_repo_with_token()
        with pytest.raises(ValueError, match=DISCARD_SINK_NAME):
            repo.record_token_outcome_leader(
                ref=TokenRef(token_id=tok, run_id="run-1"),
                outcome=TerminalOutcome.FAILURE,
                path=TerminalPath.SINK_DISCARDED,
                sink_name="not-discard",
                error_hash=_ERROR_HASH,
                coordination_token=_test_leader(repo, TokenRef(token_id=tok, run_id="run-1").run_id),
            )

    def test_record_default_flow_rejects_error_hash(self) -> None:
        _db, repo, _fac, _row, tok = _make_repo_with_token()
        with pytest.raises(ValueError, match="forbids error_hash"):
            repo.record_token_outcome_leader(
                ref=TokenRef(token_id=tok, run_id="run-1"),
                outcome=TerminalOutcome.SUCCESS,
                path=TerminalPath.DEFAULT_FLOW,
                sink_name="sink-0",
                error_hash=_ERROR_HASH,
                coordination_token=_test_leader(repo, TokenRef(token_id=tok, run_id="run-1").run_id),
            )

    def test_record_buffered_rejects_sink_name(self) -> None:
        _db, repo, _fac, _row, tok = _make_repo_with_token()
        with pytest.raises(ValueError, match="forbids sink_name"):
            repo.record_token_outcome_leader(
                ref=TokenRef(token_id=tok, run_id="run-1"),
                outcome=None,
                path=TerminalPath.BUFFERED,
                batch_id="batch-1",
                sink_name="sink-0",
                coordination_token=_test_leader(repo, TokenRef(token_id=tok, run_id="run-1").run_id),
            )

    @pytest.mark.parametrize("pair", tuple(_TERMINAL_PAIR_FIELD_CONSTRAINTS))
    def test_record_accepts_every_constraint_pair(
        self,
        pair: tuple[TerminalOutcome | None, TerminalPath],
    ) -> None:
        _db, repo, fac, _row, tok = _make_repo_with_token()
        outcome, path = pair
        fields = _valid_constraint_fields(pair)
        if pair == (TerminalOutcome.TRANSIENT, TerminalPath.SINK_FALLBACK_TO_FAILSINK):
            fields["sink_node_id"] = "sink-0"
            fields["artifact_id"] = _record_completed_sink_state_with_artifact(
                fac,
                run_id="run-1",
                token_id=tok,
            )

        outcome_id = repo.record_token_outcome_leader(
            ref=TokenRef(token_id=tok, run_id="run-1"),
            outcome=outcome,
            path=path,
            **fields,
            coordination_token=_test_leader(repo, TokenRef(token_id=tok, run_id="run-1").run_id),
        )

        assert outcome_id.startswith("out_")

    def test_record_failsink_fallback_requires_node_witness(self) -> None:
        _db, repo, _fac, _row, tok = _make_repo_with_token()

        with pytest.raises(AuditIntegrityError, match=r"I1c.*node_id"):
            repo.record_token_outcome_leader(
                ref=TokenRef(token_id=tok, run_id="run-1"),
                outcome=TerminalOutcome.TRANSIENT,
                path=TerminalPath.SINK_FALLBACK_TO_FAILSINK,
                sink_name="sink-0",
                error_hash=_ERROR_HASH,
                coordination_token=_test_leader(repo, TokenRef(token_id=tok, run_id="run-1").run_id),
            )

    def test_record_failsink_fallback_rejects_missing_artifact_witness(self) -> None:
        _db, repo, fac, _row, tok = _make_repo_with_token()
        state = fac.execution.begin_node_state(
            token_id=tok, node_id="sink-0", step_index=0, input_data={}, member_token=_test_leader(fac.data_flow, "run-1").membership
        )
        fac.execution.complete_node_state(
            state_id=state.state_id,
            status=NodeStateStatus.COMPLETED,
            output_data={"written": True},
            duration_ms=1.0,
            member_token=_state_member(fac, state.state_id),
        )

        with pytest.raises(AuditIntegrityError, match=r"I1c.*artifact"):
            repo.record_token_outcome_leader(
                ref=TokenRef(token_id=tok, run_id="run-1"),
                outcome=TerminalOutcome.TRANSIENT,
                path=TerminalPath.SINK_FALLBACK_TO_FAILSINK,
                sink_name="sink-0",
                sink_node_id="sink-0",
                artifact_id="missing-artifact",
                error_hash=_ERROR_HASH,
                coordination_token=_test_leader(repo, TokenRef(token_id=tok, run_id="run-1").run_id),
            )

    def test_record_failsink_fallback_accepts_shared_batch_artifact_witness(self) -> None:
        _db, repo, fac, _row, first_tok = _make_repo_with_token()
        second_row = _create_test_row(repo, "run-1", "source-0", 1, {"name": "second"}, row_id="row-2")
        second_tok = repo.create_token(
            second_row.row_id, token_id="tok-2", coordination_token=_test_leader(repo, repo._resolve_run_id_for_row(second_row.row_id))
        )

        first_state = fac.execution.begin_node_state(
            token_id=first_tok, node_id="sink-0", step_index=0, input_data={}, member_token=_test_leader(fac.data_flow, "run-1").membership
        )
        fac.execution.complete_node_state(
            state_id=first_state.state_id,
            status=NodeStateStatus.COMPLETED,
            output_data={"written": True},
            duration_ms=1.0,
            member_token=_state_member(fac, first_state.state_id),
        )
        second_state = fac.execution.begin_node_state(
            token_id=second_tok.token_id,
            node_id="sink-0",
            step_index=0,
            input_data={},
            member_token=_test_leader(fac.data_flow, "run-1").membership,
        )
        fac.execution.complete_node_state(
            state_id=second_state.state_id,
            status=NodeStateStatus.COMPLETED,
            output_data={"written": True},
            duration_ms=1.0,
            member_token=_state_member(fac, second_state.state_id),
        )
        shared_artifact = _register_artifact_on(
            fac,
            run_id="run-1",
            state_id=first_state.state_id,
            sink_node_id="sink-0",
            artifact_type="test",
            path="memory://unit/failsink-batch",
            content_hash="deadbeef" * 8,
            size_bytes=0,
        )

        outcome_id = repo.record_token_outcome_leader(
            ref=TokenRef(token_id=second_tok.token_id, run_id="run-1"),
            outcome=TerminalOutcome.TRANSIENT,
            path=TerminalPath.SINK_FALLBACK_TO_FAILSINK,
            sink_name="sink-0",
            sink_node_id="sink-0",
            artifact_id=shared_artifact.artifact_id,
            error_hash=_ERROR_HASH,
            coordination_token=_test_leader(repo, TokenRef(token_id=second_tok.token_id, run_id="run-1").run_id),
        )

        assert outcome_id.startswith("out_")

    def test_record_discard_rejects_completed_sink_state(self) -> None:
        _db, repo, fac, _row, tok = _make_repo_with_token()
        _record_completed_sink_state_with_artifact(fac, run_id="run-1", token_id=tok)

        with pytest.raises(AuditIntegrityError, match=r"I3.*discard"):
            repo.record_token_outcome_leader(
                ref=TokenRef(token_id=tok, run_id="run-1"),
                outcome=TerminalOutcome.FAILURE,
                path=TerminalPath.SINK_DISCARDED,
                sink_name=DISCARD_SINK_NAME,
                error_hash=_ERROR_HASH,
                coordination_token=_test_leader(repo, TokenRef(token_id=tok, run_id="run-1").run_id),
            )

    @pytest.mark.parametrize("pair", tuple(_TERMINAL_PAIR_FIELD_CONSTRAINTS))
    def test_record_rejects_each_constraint_row_violation(
        self,
        pair: tuple[TerminalOutcome | None, TerminalPath],
    ) -> None:
        _db, repo, _fac, _row, tok = _make_repo_with_token()
        fields = _invalid_constraint_fields(pair)

        with pytest.raises(ValueError, match="Contract violation"):
            repo.record_token_outcome_leader(
                ref=TokenRef(token_id=tok, run_id="run-1"),
                outcome=pair[0],
                path=pair[1],
                **fields,
                coordination_token=_test_leader(repo, TokenRef(token_id=tok, run_id="run-1").run_id),
            )

    def test_cross_run_contamination_raises(self) -> None:
        """record_token_outcome rejects token from a different run."""
        _db, repo, fac, _row, tok = _make_repo_with_token(run_id="run-1")
        # Create a second run
        fac.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-2")
        with pytest.raises(AuditIntegrityError, match="Cross-run contamination"):
            repo.record_token_outcome_leader(
                ref=TokenRef(token_id=tok, run_id="run-2"),
                outcome=TerminalOutcome.SUCCESS,
                path=TerminalPath.DEFAULT_FLOW,
                sink_name="sink-0",
                coordination_token=_test_leader(repo, TokenRef(token_id=tok, run_id="run-2").run_id),
            )


# ===========================================================================
# H1: Graph recording domain — direct repo tests
# ===========================================================================


class TestRegisterNodeDirect:
    """Tests for DataFlowRepository.register_node via direct repo."""

    def test_registers_node_and_retrieves_by_composite_key(self) -> None:
        """register_node stores (node_id, run_id) composite key correctly."""
        _db, repo, _fac = _make_repo()
        # The _make_repo already registered nodes. Register one more for test.
        node = repo.register_node(
            plugin_name="passthrough",
            node_type=NodeType.TRANSFORM,
            plugin_version="2.0",
            config={"key": "val"},
            node_id="transform-2",
            schema_config=_DYNAMIC_SCHEMA,
            coordination_token=_test_leader(repo, "run-1"),
        )
        assert node.node_id == "transform-2"
        assert node.plugin_name == "passthrough"

        # Retrieve via composite key
        fetched = repo.get_node("transform-2", "run-1")
        assert fetched is not None
        assert fetched.node_id == "transform-2"
        assert fetched.plugin_name == "passthrough"

    def test_same_node_id_in_different_runs(self) -> None:
        """Composite PK allows same node_id in different runs."""
        _db, repo, fac = _make_repo(run_id="run-1")
        fac.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-2")
        repo.register_node(
            plugin_name="csv",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            node_id="source-0",
            schema_config=_DYNAMIC_SCHEMA,
            coordination_token=_test_leader(repo, "run-2"),
        )
        node_r1 = repo.get_node("source-0", "run-1")
        node_r2 = repo.get_node("source-0", "run-2")
        assert node_r1 is not None
        assert node_r2 is not None
        # Both exist — composite PK working

    def test_fingerprints_secret_fields_before_persisting_node_config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """register_node must not persist raw secrets into nodes.config_json."""
        from elspeth.contracts.security import secret_fingerprint

        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-key")

        _db, repo, _fac = _make_repo()
        node = repo.register_node(
            plugin_name="azure_blob",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={
                "account_name": "audit-safe",
                "api_key": "top-secret-key",
                "nested": {"client_secret": "nested-secret", "connection_string": "postgresql://example.test/db?credential=redacted"},
            },
            node_id="source-secret",
            schema_config=_DYNAMIC_SCHEMA,
            coordination_token=_test_leader(repo, "run-1"),
        )

        parsed = json.loads(node.config_json)
        assert parsed["account_name"] == "audit-safe"
        assert "api_key" not in parsed
        assert parsed["api_key_fingerprint"] == secret_fingerprint("top-secret-key", key=b"test-fingerprint-key")
        assert "client_secret" not in parsed["nested"]
        assert parsed["nested"]["client_secret_fingerprint"] == secret_fingerprint(
            "nested-secret",
            key=b"test-fingerprint-key",
        )
        assert "connection_string" not in parsed["nested"]
        assert parsed["nested"]["connection_string_fingerprint"] == secret_fingerprint(
            "postgresql://example.test/db?credential=redacted",
            key=b"test-fingerprint-key",
        )

    def test_from_plugin_instances_configs_are_fingerprinted_before_node_persistence(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Graph-built node configs still hit the audit scrubber before persistence."""
        from elspeth.contracts.security import secret_fingerprint
        from elspeth.core.config import SourceSettings
        from elspeth.core.dag import ExecutionGraph
        from tests.fixtures.plugins import CollectSink, ListSource

        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-fingerprint-key")

        _db, repo, _fac = _make_repo(run_id="run-graph")
        source = ListSource([], name="list_source", on_success="output")
        source.config = {
            "schema": {"mode": "observed"},
            "api_key": "source-secret",
        }
        sink = CollectSink("output")
        sink.config = {
            "schema": {"mode": "observed"},
            "headers": {
                "authorization_token": "sink-secret",
            },
        }
        graph = ExecutionGraph.from_plugin_instances(
            sources={"primary": source},
            source_settings_map={
                "primary": SourceSettings(
                    plugin=source.name,
                    on_success="output",
                    options={},
                ),
            },
            transforms=[],
            sinks={"output": sink},
            aggregations={},
            gates=[],
        )

        plugin_by_name = {
            source.name: source,
            sink.name: sink,
        }
        for node_info in graph.get_nodes():
            schema_config = node_info.output_schema_config
            assert schema_config is not None
            plugin = plugin_by_name[node_info.plugin_name]
            repo.register_node(
                node_id=node_info.node_id,
                plugin_name=node_info.plugin_name,
                node_type=node_info.node_type,
                plugin_version=plugin.plugin_version,
                config=node_info.config,
                determinism=plugin.determinism,
                schema_config=schema_config,
                coordination_token=_test_leader(repo, "run-graph"),
            )

        source_node_id = next(node.node_id for node in graph.get_nodes() if node.node_type == NodeType.SOURCE)
        sink_node_id = next(node.node_id for node in graph.get_nodes() if node.node_type == NodeType.SINK)
        source_node = repo.get_node(source_node_id, "run-graph")
        sink_node = repo.get_node(sink_node_id, "run-graph")
        assert source_node is not None
        assert sink_node is not None

        parsed_source = json.loads(source_node.config_json)
        parsed_sink = json.loads(sink_node.config_json)

        assert "api_key" not in parsed_source
        assert parsed_source["api_key_fingerprint"] == secret_fingerprint("source-secret", key=b"test-fingerprint-key")
        assert "authorization_token" not in parsed_sink["headers"]
        assert parsed_sink["headers"]["authorization_token_fingerprint"] == secret_fingerprint(
            "sink-secret",
            key=b"test-fingerprint-key",
        )


class TestRegisterEdgeAndEdgeMapDirect:
    """Tests for DataFlowRepository edge registration and edge map via direct repo."""

    def test_register_edge_and_get_edge_map(self) -> None:
        _db, repo, _fac = _make_repo()
        edge = repo.register_edge(
            from_node_id="transform-1",
            to_node_id="sink-0",
            label="continue",
            mode=RoutingMode.MOVE,
            coordination_token=_test_leader(repo, "run-1"),
        )
        assert edge.edge_id is not None
        edge_map = repo.get_edge_map("run-1")
        assert edge_map[("transform-1", "continue")] == edge.edge_id

    def test_get_edge_map_run_isolation(self) -> None:
        """get_edge_map only returns edges from the specified run."""
        _db, repo, fac = _make_repo(run_id="run-1")
        fac.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-2")
        fac.data_flow.register_node(
            plugin_name="csv",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            node_id="source-0",
            schema_config=_DYNAMIC_SCHEMA,
            coordination_token=_test_leader(fac.data_flow, "run-2"),
        )
        fac.data_flow.register_node(
            plugin_name="sink",
            node_type=NodeType.SINK,
            plugin_version="1.0",
            config={},
            node_id="sink-0",
            schema_config=_DYNAMIC_SCHEMA,
            coordination_token=_test_leader(fac.data_flow, "run-2"),
        )

        repo.register_edge(
            from_node_id="transform-1",
            to_node_id="sink-0",
            label="continue",
            mode=RoutingMode.MOVE,
            coordination_token=_test_leader(repo, "run-1"),
        )
        repo.register_edge(
            from_node_id="source-0",
            to_node_id="sink-0",
            label="default",
            mode=RoutingMode.MOVE,
            coordination_token=_test_leader(repo, "run-2"),
        )

        map_r1 = repo.get_edge_map("run-1")
        assert ("transform-1", "continue") in map_r1
        assert ("source-0", "default") not in map_r1

    def test_get_edge_map_raises_on_empty(self) -> None:
        """get_edge_map raises AuditIntegrityError when run has no edges."""
        _db, repo, _fac = _make_repo()
        with pytest.raises(AuditIntegrityError, match="no edges registered"):
            repo.get_edge_map("run-1")


# ===========================================================================
# H1: Error recording domain — direct repo tests
# ===========================================================================


class TestRecordValidationErrorDirect:
    """Tests for DataFlowRepository.record_validation_error via direct repo."""

    def test_returns_verr_prefixed_id(self) -> None:
        _db, repo, _fac = _make_repo()
        error_id = landscape.SourceErrors(repo).record(
            node_id="source-0",
            row_data={"name": "alice"},
            error="Field missing",
            schema_mode="strict",
            destination="quarantine",
            coordination_token=_test_leader(repo, "run-1"),
        )
        assert error_id.startswith("verr_")

    def test_roundtrip_via_get_validation_errors_for_run(self) -> None:
        _db, repo, _fac = _make_repo()
        landscape.SourceErrors(repo).record(
            node_id="source-0",
            row_data={"x": 1},
            error="bad field",
            schema_mode="observed",
            destination="quarantine",
            coordination_token=_test_leader(repo, "run-1"),
        )
        errors = repo.get_validation_errors_for_run("run-1")
        assert len(errors) == 1
        assert errors[0].error == "bad field"


class TestLinkValidationErrorToRow:
    """Tests for DataFlowRepository.link_validation_error_to_row.

    Audit U-CORE-1 (2026-05-06) found this method had zero tests in
    either unit or integration suites. Six distinct branches are
    individually exercised here:

    1. Cross-run contamination via row_id (line 1550-1555 of
       data_flow_repository.py): caller-supplied run_id mismatches the
       row's actual run.
    2. Non-existent error_id (line 1563-1564): error_id is fictional.
    3. Cross-run contamination via error_id (line 1565-1569): error
       belongs to a different run than caller-supplied run_id.
    4. Relink-to-different-row (line 1570-1574): error already linked
       to row A, caller supplies row B.
    5. Idempotent same-row relink (line 1575): error already linked
       to row A, caller supplies row A — early-return without UPDATE.
    6. Happy-path UPDATE (line 1577-1585): error has row_id NULL,
       caller supplies a valid row_id.

    Per docs/guides/data-trust-and-error-handling.md §The Three-Tier Trust
    Model, this method is the quarantine-lineage-exactness
    guarantee — if linkage is wrong the audit trail confidently
    misattributes which row failed which validation. Cross-run, cross-row,
    and silent-relink corruption all fail Tier 1 trust.
    """

    def test_happy_path_links_row_to_unbound_error(self) -> None:
        """row_id NULL + valid linkage → UPDATE persists row_id."""
        _db, repo, _fac, row_id, _tok = _make_repo_with_token()
        error_id = landscape.SourceErrors(repo).record(
            node_id="source-0",
            row_data={"name": "alice"},
            error="bad field",
            schema_mode="observed",
            destination="quarantine",
            coordination_token=_test_leader(repo, "run-1"),
        )

        _link_error_on(repo, run_id="run-1", error_id=error_id, row_id=row_id)

        errors = repo.get_validation_errors_for_run("run-1")
        assert len(errors) == 1
        assert errors[0].error_id == error_id
        assert errors[0].row_id == row_id

    def test_idempotent_relink_to_same_row_is_noop(self) -> None:
        """Linking the same (error_id, row_id) twice is an early-return no-op."""
        _db, repo, _fac, row_id, _tok = _make_repo_with_token()
        error_id = landscape.SourceErrors(repo).record(
            node_id="source-0",
            row_data={"name": "alice"},
            error="bad field",
            schema_mode="observed",
            destination="quarantine",
            coordination_token=_test_leader(repo, "run-1"),
        )
        _link_error_on(repo, run_id="run-1", error_id=error_id, row_id=row_id)
        # Second call must not raise and must not relink.
        _link_error_on(repo, run_id="run-1", error_id=error_id, row_id=row_id)

        errors = repo.get_validation_errors_for_run("run-1")
        assert len(errors) == 1
        assert errors[0].row_id == row_id

    def test_relink_to_different_row_crashes(self) -> None:
        """Once linked, attempting to relink to a different row is a Tier-1 crash."""
        _db, repo, _fac, row_id, _tok = _make_repo_with_token()
        other_row = _create_test_row(repo, "run-1", "source-0", 1, {"name": "bob"}, row_id="row-2")
        error_id = landscape.SourceErrors(repo).record(
            node_id="source-0",
            row_data={"name": "alice"},
            error="bad field",
            schema_mode="observed",
            destination="quarantine",
            coordination_token=_test_leader(repo, "run-1"),
        )
        _link_error_on(repo, run_id="run-1", error_id=error_id, row_id=row_id)

        with pytest.raises(AuditIntegrityError, match=r"already linked to row .* refusing to relink"):
            _link_error_on(repo, run_id="run-1", error_id=error_id, row_id=other_row.row_id)

    def test_non_existent_error_id_crashes(self) -> None:
        """A fictional error_id is Tier-1 data corruption, not a soft miss."""
        _db, repo, _fac, row_id, _tok = _make_repo_with_token()

        with pytest.raises(AuditIntegrityError, match=r"does not exist in validation_errors\. This is Tier 1 data corruption"):
            _link_error_on(repo, run_id="run-1", error_id="verr_does_not_exist", row_id=row_id)

    def test_cross_run_via_row_id_crashes(self) -> None:
        """Row from run B + caller-supplied run_id A → crash before any DB lookup of the error."""
        _db, repo, factory, row_id, _tok = _make_repo_with_token(run_id="run-A")
        # Set up run-B with its own row
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-B")
        factory.data_flow.register_node(
            plugin_name="csv",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            node_id="source-B",
            schema_config=_DYNAMIC_SCHEMA,
            coordination_token=_test_leader(factory.data_flow, "run-B"),
        )
        row_b = _create_test_row(repo, "run-B", "source-B", 0, {"name": "bob"}, row_id="row-B-1")
        error_id = landscape.SourceErrors(repo).record(
            node_id="source-0",
            row_data={"name": "alice"},
            error="bad field",
            schema_mode="observed",
            destination="quarantine",
            coordination_token=_test_leader(repo, "run-A"),
        )

        # Caller claims run-A but supplies a row from run-B → guard fires before error lookup.
        with pytest.raises(AuditIntegrityError, match=r"prevented cross-run contamination: row .* belongs to run 'run-B'"):
            _link_error_on(repo, run_id="run-A", error_id=error_id, row_id=row_b.row_id)
        # Sanity: the unrelated error in run-A is still present and unbound.
        assert row_id  # row-A is bound to run-A; not part of the assertion but documents fixture intent

    def test_cross_run_via_error_id_crashes(self) -> None:
        """Error from run B + caller-supplied run_id A (with row from run A) → crash on error-row check."""
        _db, repo, factory, row_id, _tok = _make_repo_with_token(run_id="run-A")
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-B")
        # Record the validation error against run-B with no row binding.
        register_test_node(repo, "run-B", "source-B", node_type=NodeType.SOURCE)
        error_id_b = landscape.SourceErrors(repo).record(
            node_id="source-B",
            row_data={"name": "stranger"},
            error="bad field",
            schema_mode="observed",
            destination="quarantine",
            coordination_token=_test_leader(repo, "run-B"),
        )

        # row_id is in run-A so the row-side guard passes; the error-side guard must catch it.
        with pytest.raises(AuditIntegrityError, match=r"prevented cross-run contamination: error .* belongs to run 'run-B'"):
            _link_error_on(repo, run_id="run-A", error_id=error_id_b, row_id=row_id)


class TestRecordTransformErrorDirect:
    """Tests for DataFlowRepository.record_transform_error via direct repo."""

    def test_returns_terr_prefixed_id(self) -> None:
        _db, repo, _fac, _row, tok = _make_repo_with_token()
        error_id = repo.record_transform_error(
            ref=TokenRef(token_id=tok, run_id="run-1"),
            transform_id="transform-1",
            row_data={"name": "test"},
            error_details={"reason": "test_error", "field": "amount", "error": "ZeroDivisionError"},
            destination="quarantine",
            member_token=_test_leader(repo, TokenRef(token_id=tok, run_id="run-1").run_id).membership,
            work_item=_test_claim(repo, TokenRef(token_id=tok, run_id="run-1")),
        )
        assert error_id.startswith("terr_")

    def test_invalid_error_reason_crashes_at_tier1_boundary(self) -> None:
        """Invalid TransformErrorCategory crashes — Tier 1 write guard.

        TypedDict has zero runtime enforcement. If a plugin passes
        {"reason": "banana"}, the Literal type annotation does nothing.
        The Tier 1 write boundary must validate before persisting.
        """
        _db, repo, _fac, _row, tok = _make_repo_with_token()
        with pytest.raises(AuditIntegrityError, match="Invalid TransformErrorCategory"):
            repo.record_transform_error(
                ref=TokenRef(token_id=tok, run_id="run-1"),
                transform_id="transform-1",
                row_data={"name": "test"},
                error_details={"reason": "banana_error", "error": "this is not a real category"},
                destination="quarantine",
                member_token=_test_leader(repo, TokenRef(token_id=tok, run_id="run-1").run_id).membership,
                work_item=_test_claim(repo, TokenRef(token_id=tok, run_id="run-1")),
            )

    def test_valid_error_reason_passes_tier1_validation(self) -> None:
        """Valid TransformErrorCategory is accepted at the Tier 1 boundary."""
        _db, repo, _fac, _row, tok = _make_repo_with_token()
        error_id = repo.record_transform_error(
            ref=TokenRef(token_id=tok, run_id="run-1"),
            transform_id="transform-1",
            row_data={"name": "test"},
            error_details={"reason": "api_error", "error": "timeout"},
            destination="quarantine",
            member_token=_test_leader(repo, TokenRef(token_id=tok, run_id="run-1").run_id).membership,
            work_item=_test_claim(repo, TokenRef(token_id=tok, run_id="run-1")),
        )
        assert error_id.startswith("terr_")

    def test_cross_run_contamination_raises(self) -> None:
        """record_transform_error rejects token from a different run."""
        _db, repo, fac, _row, tok = _make_repo_with_token(run_id="run-1")
        fac.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-2")
        fac.data_flow.register_node(
            plugin_name="transform",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0",
            config={},
            node_id="transform-1",
            schema_config=_DYNAMIC_SCHEMA,
            coordination_token=_test_leader(fac.data_flow, "run-2"),
        )

        with pytest.raises(AuditIntegrityError, match="Cross-run contamination"):
            repo.record_transform_error(
                ref=TokenRef(token_id=tok, run_id="run-2"),
                transform_id="transform-1",
                row_data={"name": "test"},
                error_details={"reason": "test_error", "field": "f", "error": "E"},
                destination="quarantine",
                member_token=_test_leader(repo, TokenRef(token_id=tok, run_id="run-2").run_id).membership,
                work_item=_test_claim(repo, TokenRef(token_id=tok, run_id="run-2")),
            )


class TestInsertBatchTransformErrorsOn:
    """The batch twin of record_transform_error: one row per member of a FAILED batch.

    A connection-level helper: ``ExecutionRepository.complete_aggregation_failure``
    calls it inside the verdict's one transaction. Its three Tier-1 write guards
    each need a test of their own: a regression that dropped one would
    otherwise let an unknown category, a foreign run's reference or an empty
    batch reach ``transform_errors`` (which has no CHECK constraint for the
    category) with nothing going red.
    """

    @staticmethod
    def _transform_error_rows(db: LandscapeDB) -> list[Any]:
        with db.read_only_connection() as conn:
            return list(conn.execute(select(transform_errors_table)).all())

    def test_writes_one_row_per_member_in_order(self) -> None:
        db, repo, _fac, _row, tok = _make_repo_with_token()
        second = repo.create_token("row-1", token_id="tok-2", coordination_token=_test_leader(repo, "run-1"))
        reason: TransformErrorReason = {"reason": "batch_failed", "error": "flush failed"}

        with db.write_connection() as conn:
            error_ids = insert_batch_transform_errors_on(
                conn,
                run_id="run-1",
                members=[
                    (TokenRef(token_id=tok, run_id="run-1"), make_pipeline_row({"name": "a"})),
                    (TokenRef(token_id=second.token_id, run_id="run-1"), make_pipeline_row({"name": "b"})),
                ],
                transform_id="transform-1",
                error_details=reason,
                destination="quarantine",
            )

        rows = {row.error_id: row for row in self._transform_error_rows(db)}
        assert [rows[error_id].token_id for error_id in error_ids] == [tok, second.token_id]
        assert {json.loads(rows[error_id].error_details_json)["reason"] for error_id in error_ids} == {"batch_failed"}
        assert {rows[error_id].destination for error_id in error_ids} == {"quarantine"}

    def test_invalid_error_reason_crashes_at_tier1_boundary(self) -> None:
        db, _repo, _fac, _row, tok = _make_repo_with_token()
        with pytest.raises(AuditIntegrityError, match="Invalid TransformErrorCategory 'banana_error'"), db.write_connection() as conn:
            insert_batch_transform_errors_on(
                conn,
                run_id="run-1",
                members=[(TokenRef(token_id=tok, run_id="run-1"), make_pipeline_row({"name": "test"}))],
                transform_id="transform-1",
                error_details=cast(TransformErrorReason, {"reason": "banana_error", "error": "not a real category"}),
                destination="quarantine",
            )
        assert self._transform_error_rows(db) == []

    def test_a_reference_outside_the_authority_run_is_refused(self) -> None:
        """Checked against the verdict's run before anything is written.

        The reference names run-2 while the writing authority is run-1's.
        """
        db, _repo, fac, _row, tok = _make_repo_with_token(run_id="run-1")
        fac.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-2")
        with pytest.raises(AuditIntegrityError, match="does not belong to the authority's run"), db.write_connection() as conn:
            insert_batch_transform_errors_on(
                conn,
                run_id="run-1",
                members=[(TokenRef(token_id=tok, run_id="run-2"), make_pipeline_row({"name": "test"}))],
                transform_id="transform-1",
                error_details={"reason": "batch_failed", "error": "flush failed"},
                destination="quarantine",
            )
        assert self._transform_error_rows(db) == []

    def test_an_empty_member_set_is_refused(self) -> None:
        db, _repo, _fac, _row, _tok = _make_repo_with_token()
        with pytest.raises(AuditIntegrityError, match="a failed batch has at least one member"), db.write_connection() as conn:
            insert_batch_transform_errors_on(
                conn,
                run_id="run-1",
                members=[],
                transform_id="transform-1",
                error_details={"reason": "batch_failed", "error": "flush failed"},
                destination="quarantine",
            )
        assert self._transform_error_rows(db) == []


# ===========================================================================
# H1: _validate_outcome_fields exhaustive guard test
# ===========================================================================


class TestValidateOutcomeFieldsExhaustive:
    """Test the M1 exhaustive else clause on _validate_outcome_fields."""

    def test_rejects_unknown_outcome_string(self) -> None:
        """Unknown outcome variants raise ValueError (M1 exhaustive guard)."""
        _db, repo, _fac = _make_repo()
        with pytest.raises(ValueError, match=r"Unhandled \(outcome, path\) pair"):
            repo._validate_outcome_fields(
                cast(TerminalOutcome, "IMAGINARY_OUTCOME"),
                TerminalPath.DEFAULT_FLOW,
                sink_name=None,
                batch_id=None,
                error_hash=None,
            )


# ===========================================================================
# H2: Atomic transaction rollback tests
# ===========================================================================


def _count_tokens(db: LandscapeDB) -> int:
    """Count total tokens in the database."""
    with db.engine.connect() as conn:
        return conn.execute(select(tokens_table)).rowcount or len(conn.execute(select(tokens_table)).fetchall())


def _count_token_outcomes(db: LandscapeDB) -> int:
    """Count total token outcomes in the database."""
    with db.engine.connect() as conn:
        return len(conn.execute(select(token_outcomes_table)).fetchall())


def _count_token_parents(db: LandscapeDB) -> int:
    """Count total token_parents records in the database."""
    with db.engine.connect() as conn:
        return len(conn.execute(select(token_parents_table)).fetchall())


class TestForkTokenAtomicity:
    """fork_token must be all-or-nothing: children + parent outcome together."""

    def test_fork_rollback_on_failure_leaves_zero_partial_state(self, monkeypatch: pytest.MonkeyPatch) -> None:
        db, repo, _fac, row_id, tok_id = _make_repo_with_token()
        ref = TokenRef(token_id=tok_id, run_id="run-1")
        leader = _test_leader(repo, "run-1")
        item = _test_claim(repo, ref)
        before = (_count_tokens(db), _count_token_outcomes(db), _count_token_parents(db))
        intercepted = _intercept_insert(monkeypatch, "token_outcomes", zero_rowcount=False)
        with pytest.raises(RuntimeError, match="Injected failure"):
            repo.fork_token(ref, row_id, ["a", "b"], member_token=leader.membership, work_item=item)
        assert intercepted == ["token_outcomes"]
        assert (_count_tokens(db), _count_token_outcomes(db), _count_token_parents(db)) == before


class TestCoalesceTokensAtomicity:
    """coalesce_tokens must be all-or-nothing: merged token + parent links together."""

    def test_coalesce_rollback_on_failure_leaves_zero_partial_state(self, monkeypatch: pytest.MonkeyPatch) -> None:
        db, repo, _fac, row_id, tok_id = _make_repo_with_token()
        ref = TokenRef(token_id=tok_id, run_id="run-1")
        leader = _test_leader(repo, "run-1")
        item = _test_claim(repo, ref)
        children, _group = repo.fork_token(ref, row_id, ["a", "b"], member_token=leader.membership, work_item=item)
        refs = [TokenRef(child.token_id, "run-1") for child in children]
        before = (_count_tokens(db), _count_token_outcomes(db), _count_token_parents(db))
        intercepted = _intercept_insert(monkeypatch, "token_parents", zero_rowcount=False)
        with pytest.raises(RuntimeError, match="Injected failure"):
            repo.coalesce_tokens(
                refs,
                row_id,
                {"merged": True},
                coalesce_node_id="merge",
                step_in_pipeline=1,
                merged_contract=_MINIMAL_CONTRACT,
                coordination_token=leader,
            )
        assert intercepted == ["token_parents"]
        assert (_count_tokens(db), _count_token_outcomes(db), _count_token_parents(db)) == before


class TestExpandTokenAtomicity:
    """expand_token must be all-or-nothing: children + parent outcome together."""

    def test_expand_rollback_on_failure_leaves_zero_partial_state(self, monkeypatch: pytest.MonkeyPatch) -> None:
        db, repo, _fac, row_id, tok_id = _make_repo_with_token()
        ref = TokenRef(token_id=tok_id, run_id="run-1")
        leader = _test_leader(repo, "run-1")
        before = (_count_tokens(db), _count_token_outcomes(db), _count_token_parents(db))
        intercepted = _intercept_insert(monkeypatch, "token_outcomes", zero_rowcount=False)
        with pytest.raises(RuntimeError, match="Injected failure"):
            repo.expand_token(
                ref, row_id, [{"item": i} for i in range(3)], output_contract=_MINIMAL_CONTRACT, member_token=leader.membership
            )
        assert intercepted == ["token_outcomes"]
        assert (_count_tokens(db), _count_token_outcomes(db), _count_token_parents(db)) == before


class TestForkTokenRowcountValidation:
    """fork_token must validate rowcount on every insert — phantom tokens are audit corruption."""

    def test_fork_raises_on_zero_rowcount_token_insert(self) -> None:
        db, repo, _fac, row_id, tok_id = _make_repo_with_token()
        ref = TokenRef(token_id=tok_id, run_id="run-1")
        leader = _test_leader(repo, "run-1")
        item = _test_claim(repo, ref)
        before = (_count_tokens(db), _count_token_outcomes(db), _count_token_parents(db))
        with db.engine.begin() as conn:
            conn.exec_driver_sql("CREATE TRIGGER omit_child_tokens BEFORE INSERT ON tokens BEGIN SELECT RAISE(IGNORE); END")
        with pytest.raises(AuditIntegrityError, match="zero rows"):
            repo.fork_token(ref, row_id, ["a", "b"], member_token=leader.membership, work_item=item)
        assert (_count_tokens(db), _count_token_outcomes(db), _count_token_parents(db)) == before


class TestCoalesceTokensRowcountValidation:
    """coalesce_tokens must validate rowcount on every insert."""

    def test_coalesce_raises_on_zero_rowcount_token_insert(self, monkeypatch: pytest.MonkeyPatch) -> None:
        db, repo, _fac, row_id, tok_id = _make_repo_with_token()
        ref = TokenRef(token_id=tok_id, run_id="run-1")
        leader = _test_leader(repo, "run-1")
        item = _test_claim(repo, ref)
        children, _group = repo.fork_token(ref, row_id, ["a", "b"], member_token=leader.membership, work_item=item)
        refs = [TokenRef(child.token_id, "run-1") for child in children]
        before = (_count_tokens(db), _count_token_outcomes(db), _count_token_parents(db))
        intercepted = _intercept_insert(monkeypatch, "tokens", zero_rowcount=True)
        with pytest.raises(AuditIntegrityError, match="zero rows"):
            repo.coalesce_tokens(
                refs,
                row_id,
                {"merged": True},
                coalesce_node_id="merge",
                step_in_pipeline=1,
                merged_contract=_MINIMAL_CONTRACT,
                coordination_token=leader,
            )
        assert intercepted == ["tokens"]
        assert (_count_tokens(db), _count_token_outcomes(db), _count_token_parents(db)) == before


class TestExpandTokenRowcountValidation:
    """expand_token must validate rowcount on every insert."""

    def test_expand_raises_on_zero_rowcount_token_insert(self) -> None:
        db, repo, _fac, row_id, tok_id = _make_repo_with_token()
        ref = TokenRef(token_id=tok_id, run_id="run-1")
        leader = _test_leader(repo, "run-1")
        before = (_count_tokens(db), _count_token_outcomes(db), _count_token_parents(db))
        with db.engine.begin() as conn:
            conn.exec_driver_sql("CREATE TRIGGER omit_child_tokens BEFORE INSERT ON tokens BEGIN SELECT RAISE(IGNORE); END")
        with pytest.raises(AuditIntegrityError, match="zero rows"):
            repo.expand_token(
                ref, row_id, [{"item": i} for i in range(3)], output_contract=_MINIMAL_CONTRACT, member_token=leader.membership
            )
        assert (_count_tokens(db), _count_token_outcomes(db), _count_token_parents(db)) == before


# ===========================================================================
# H3: create_row quarantine fallback tests
# ===========================================================================


class TestCreateRowQuarantined:
    """Tests for create_row quarantine fallback paths (Tier 3 boundary)."""

    def test_quarantined_with_nan_uses_repr_hash(self) -> None:
        """create_row(quarantined=True) uses repr_hash when data contains NaN."""
        _db, repo, _fac = _make_repo()
        data = {"v": float("nan")}
        row = _create_test_row(repo, "run-1", "source-0", 0, data, quarantined=True)
        assert row.source_data_hash == repr_hash(data)

    def test_quarantined_with_infinity_uses_repr_hash(self) -> None:
        """create_row(quarantined=True) uses repr_hash when data contains Infinity."""
        _db, repo, _fac = _make_repo()
        data = {"v": float("inf")}
        row = _create_test_row(repo, "run-1", "source-0", 0, data, quarantined=True)
        assert row.source_data_hash == repr_hash(data)

    def test_quarantined_normal_data_still_uses_canonical_hash(self) -> None:
        """create_row(quarantined=True) with normal data uses stable_hash (not repr)."""
        _db, repo, _fac = _make_repo()
        data = {"v": 42}
        row = _create_test_row(repo, "run-1", "source-0", 0, data, quarantined=True)
        assert row.source_data_hash == stable_hash(data)

    def test_non_quarantined_with_nan_crashes(self) -> None:
        """create_row(quarantined=False) with NaN crashes — Tier 2 guarantee."""
        _db, repo, _fac = _make_repo()
        with pytest.raises(ValueError):
            _create_test_row(repo, "run-1", "source-0", 0, {"v": float("nan")})

    def test_quarantined_nan_payload_uses_repr_fallback(self) -> None:
        """create_row(quarantined=True) with payload_store falls back to repr payload for NaN data."""
        payload_store = _RecordingPayloadStore("payload-ref-123")
        _db, repo, _fac = _make_repo(payload_store=payload_store)

        data = {"v": float("nan")}
        row = _create_test_row(repo, "run-1", "source-0", 0, data, quarantined=True)

        # Verify payload_store.store() was called with repr fallback bytes
        assert len(payload_store.stored_payloads) == 1
        stored_bytes = payload_store.stored_payloads[0]
        parsed = json.loads(stored_bytes.decode("utf-8"))
        assert parsed == ["_repr", repr(data)]
        assert row.source_data_ref == "payload-ref-123"

    def test_quarantined_normal_data_payload_uses_canonical(self) -> None:
        """create_row(quarantined=True) with payload_store uses canonical JSON for normal data."""
        payload_store = _RecordingPayloadStore("payload-ref-456")
        _db, repo, _fac = _make_repo(payload_store=payload_store)

        data = {"v": 42}
        _create_test_row(repo, "run-1", "source-0", 0, data, quarantined=True)

        assert len(payload_store.stored_payloads) == 1
        stored_bytes = payload_store.stored_payloads[0]
        parsed = json.loads(stored_bytes.decode("utf-8"))
        assert parsed == {"v": 42}
        assert "_repr" not in parsed


# ===========================================================================
# H1: TokenRef validation — _validate_token_run_ownership with bundled refs
# ===========================================================================


class TestValidateTokenRunOwnership:
    """Tests for _validate_token_run_ownership accepting TokenRef.

    These test the validation at the point where TokenRef is first verified
    against the audit database. They ensure the cross-run contamination
    check works correctly with the bundled type.
    """

    def test_valid_ref_passes(self) -> None:
        """A TokenRef where token belongs to the specified run should pass."""
        _db, repo, _fac, _row, tok = _make_repo_with_token(run_id="run-1")
        ref = TokenRef(token_id=tok, run_id="run-1")
        # Should not raise
        repo._validate_token_run_ownership(ref)

    def test_mismatched_run_raises_audit_integrity_error(self) -> None:
        """A TokenRef with wrong run_id should raise AuditIntegrityError."""
        _db, repo, _fac, _row, tok = _make_repo_with_token(run_id="run-1")
        ref = TokenRef(token_id=tok, run_id="wrong-run-id")
        with pytest.raises(AuditIntegrityError, match="Cross-run contamination"):
            repo._validate_token_run_ownership(ref)

    def test_nonexistent_token_raises(self) -> None:
        """A TokenRef with a token_id not in the DB should raise."""
        _db, repo, _fac = _make_repo()
        ref = TokenRef(token_id="nonexistent-token", run_id="run-1")
        with pytest.raises(AuditIntegrityError):
            repo._validate_token_run_ownership(ref)


class TestValidateTokenRowOwnership:
    """Tests for `_validate_token_row_ownership` direct invocation.

    Audit U-CORE-1 (2026-05-06) found that this method is called from
    `fork_token`, `coalesce_tokens`, and `expand_token` but is never
    directly invoked in any unit test — those callers construct correct
    inputs by definition (the row_id is sourced from internal state),
    so the validation branch is never exercised against incorrect
    inputs through the public API.

    Direct testing of a private method is justified here because the
    public surface cannot reach the cross-row failure mode through
    normal use — the public callers always derive `row_id` from the
    same token's internal state, making a mismatch structurally
    impossible at the call site. The guard exists for the case where
    a future caller (or refactor) constructs the row_id from a
    different source. Without direct tests, a regression that breaks
    the comparison would go undetected because the integration tests
    cannot construct the bad input.

    Per docs/guides/data-trust-and-error-handling.md §The Three-Tier Trust
    Model, this method is a Tier-1 audit-integrity guard:
    cross-row lineage corruption produces a valid-looking audit trail
    attributing the wrong source data to a terminal decision —
    `explain()` would return a confidently-wrong answer about which
    source row drove which outcome.
    """

    def test_matched_token_row_passes_silently(self) -> None:
        """Token bound to row_id, called with the same row_id → no exception."""
        _db, repo, _fac, row_id, tok = _make_repo_with_token()
        repo._validate_token_row_ownership(token_id=tok, row_id=row_id)  # must not raise

    def test_mismatched_row_id_crashes_with_lineage_message(self) -> None:
        """Token bound to row-A, called with row-B → AuditIntegrityError."""
        _db, repo, _fac, row_id, tok = _make_repo_with_token()
        other_row = _create_test_row(repo, "run-1", "source-0", 1, {"name": "bob"}, row_id="row-2")
        assert other_row.row_id != row_id  # documents the test premise

        with pytest.raises(
            AuditIntegrityError, match=r"Cross-row lineage corruption prevented: token .* belongs to row .*caller supplied row_id="
        ):
            repo._validate_token_row_ownership(token_id=tok, row_id=other_row.row_id)

    def test_non_existent_token_id_crashes(self) -> None:
        """A fictional token_id propagates `_resolve_token_ownership`'s Tier-1 crash.

        The token-lookup runs before the row comparison, so non-existent
        tokens fail with the resolver's "Token does not exist" message
        — a structural Tier-1 invariant, not a row-mismatch outcome.
        """
        _db, repo, _fac = _make_repo()

        with pytest.raises(AuditIntegrityError, match=r"does not exist in the tokens table\. This is Tier 1 data corruption"):
            repo._validate_token_row_ownership(token_id="tok_does_not_exist", row_id="row-1")

    def test_non_existent_row_id_crashes_as_lineage_mismatch(self) -> None:
        """Token bound to row-A, called with fictional row_id → row-mismatch crash.

        The method does not separately verify row_id exists in the rows
        table; it only compares against the token's bound row_id.
        A fictional row_id therefore surfaces through the lineage-mismatch
        branch — auditors see "expected row-A, supplied row-X" rather
        than a separate "row-X does not exist" message. This is correct
        Tier-1 behaviour: the guard's contract is "the supplied row_id
        is the one bound to the token", not "the supplied row_id is
        valid in the rows table". Both forms of corruption are caught
        by the same guard.
        """
        _db, repo, _fac, _row, tok = _make_repo_with_token()

        with pytest.raises(AuditIntegrityError, match=r"Cross-row lineage corruption prevented"):
            repo._validate_token_row_ownership(token_id=tok, row_id="row_does_not_exist")

    def test_cross_run_token_row_combination_crashes(self) -> None:
        """Token from run-A bound to row-A, called with a real row from run-B → crash.

        Although `_validate_token_row_ownership` is not the cross-run
        guard (`_validate_token_run_ownership` covers that surface),
        the row-mismatch comparison still catches cross-run row mixing
        as a side effect: row IDs are unique per run, so a row from
        run-B will never equal a row from run-A. This documents the
        compositional defence — even if a caller bypassed the
        cross-run check, the row-ownership check would still catch
        the corruption.
        """
        _db, repo, factory, row_a, tok_a = _make_repo_with_token(run_id="run-A")
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-B")
        factory.data_flow.register_node(
            plugin_name="csv",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            node_id="source-B",
            schema_config=_DYNAMIC_SCHEMA,
            coordination_token=_test_leader(factory.data_flow, "run-B"),
        )
        row_b = _create_test_row(repo, "run-B", "source-B", 0, {"name": "stranger"}, row_id="row-B-1")
        assert row_b.row_id != row_a  # premise: rows from different runs never collide

        with pytest.raises(AuditIntegrityError, match=r"Cross-row lineage corruption prevented"):
            repo._validate_token_row_ownership(token_id=tok_a, row_id=row_b.row_id)


class TestAdr019DeferredInvariantSweep:
    """Direct unit coverage for ADR-019 I1a/I1b run-end invariant enforcement.

    Audit U-CORE-1 (2026-05-06) found that
    `find_orphaned_transient_parents`, `find_orphaned_batch_consumptions`,
    and `sweep_deferred_invariants_or_crash` had **zero** unit tests.
    Coverage existed only via integration tests in
    `tests/integration/test_adr_019_*.py` that exercise the methods
    through the deep orchestration stack.

    The risk the audit flagged: a SQL regression in any of these queries
    (wrong join, missing `run_id` filter, wrong `path` value comparison,
    wrong outcome enum) would produce a silent false-negative —
    orphaned parents pass the sweep, the run is marked "complete," and
    a corrupt audit trail reaches storage. Integration tests cover the
    sweep with real orchestrator-constructed orphan shapes; if a SQL
    regression breaks for a shape integration tests don't construct,
    the integration suite cannot catch it. Unit tests pin the SQL
    semantics against direct probes.

    Each test plants the orphan shape via the public factory API
    (matching the integration-test idiom in
    `_plant_orphan_fork_parent`/`_plant_orphan_batch_consumed`) so the
    constructed state matches what the orchestrator actually produces.
    The test surface stays tight and bypasses the orchestrator stack
    that integration tests already cover.
    """

    @staticmethod
    def _plant_orphan_fork_parent(
        repo: DataFlowRepository,
        *,
        run_id: str,
        row_id: str,
        token_id: str,
    ) -> None:
        """Record an orphan FORK_PARENT outcome with no child witness.

        D2 flip: fork_group_id is retired from token_outcomes — (TRANSIENT,
        FORK_PARENT) now forbids every discriminator field. The roster of
        record moved to group_records + the children's own lineage_path
        frames, which is exactly what makes this outcome "orphan": no child
        token carries an innermost FORK frame minted by this parent.
        """
        repo.record_token_outcome_leader(
            ref=TokenRef(token_id=token_id, run_id=run_id),
            outcome=TerminalOutcome.TRANSIENT,
            path=TerminalPath.FORK_PARENT,
            coordination_token=_test_leader(repo, TokenRef(token_id=token_id, run_id=run_id).run_id),
        )

    @staticmethod
    def _plant_orphan_batch_consumed(
        repo: DataFlowRepository,
        factory: RecorderFactory,
        *,
        run_id: str,
        token_id: str,
        batch_id: str,
        complete_batch: bool = False,
    ) -> None:
        """Create a batch and record a BATCH_CONSUMED outcome on token_id.

        If ``complete_batch`` is True, mark the batch COMPLETED so the
        sweep treats it as fulfilled (non-orphan).
        """
        factory.execution.create_batch(
            aggregation_node_id="transform-1", batch_id=batch_id, coordination_token=_test_leader(factory.data_flow, run_id)
        )
        repo.record_token_outcome_leader(
            ref=TokenRef(token_id=token_id, run_id=run_id),
            outcome=TerminalOutcome.TRANSIENT,
            path=TerminalPath.BATCH_CONSUMED,
            batch_id=batch_id,
            coordination_token=_test_leader(repo, TokenRef(token_id=token_id, run_id=run_id).run_id),
        )
        if complete_batch:
            factory.execution.complete_batch(
                batch_id=batch_id, status=BatchStatus.COMPLETED, coordination_token=_test_leader(factory.data_flow, run_id)
            )

    # -- find_orphaned_transient_parents ------------------------------

    def test_find_orphaned_transient_parents_returns_orphan(self) -> None:
        """A FORK_PARENT TRANSIENT outcome with no child witness is returned."""
        _db, repo, _fac, _row, tok = _make_repo_with_token()
        self._plant_orphan_fork_parent(repo, run_id="run-1", row_id="row-1", token_id=tok)

        orphans = repo.find_orphaned_transient_parents("run-1")

        assert len(orphans) == 1
        assert orphans[0].token_id == tok
        assert orphans[0].path == TerminalPath.FORK_PARENT.value

    def test_find_orphaned_transient_parents_excludes_parent_with_child_witness(self) -> None:
        """A FORK_PARENT with a child token_outcome via token_parents is NOT orphan."""
        _db, repo, _fac, row_id, tok = _make_repo_with_token()
        # Use the public fork_token API: it inserts the FORK_PARENT outcome
        # AND creates child tokens linked via token_parents_table.
        children, _fg = repo.fork_token(
            parent_ref=TokenRef(token_id=tok, run_id="run-1"),
            row_id=row_id,
            branches=["a"],
            member_token=_test_leader(repo, TokenRef(token_id=tok, run_id="run-1").run_id).membership,
            work_item=_test_claim(repo, TokenRef(token_id=tok, run_id="run-1")),
        )
        # Record a terminal outcome on the child so the EXISTS subquery finds it.
        repo.record_token_outcome_leader(
            ref=TokenRef(token_id=children[0].token_id, run_id="run-1"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name="sink-0",
            coordination_token=_test_leader(repo, TokenRef(token_id=children[0].token_id, run_id="run-1").run_id),
        )

        orphans = repo.find_orphaned_transient_parents("run-1")

        assert orphans == []

    def test_find_orphaned_transient_parents_returns_empty_for_clean_run(self) -> None:
        """Empty run with no token_outcomes returns []."""
        _db, repo, _fac = _make_repo()

        assert repo.find_orphaned_transient_parents("run-1") == []

    def test_find_orphaned_transient_parents_isolates_runs(self) -> None:
        """An orphan in run-A is invisible to a sweep on run-B."""
        _db, repo, factory, _row_a, tok_a = _make_repo_with_token(run_id="run-A")
        self._plant_orphan_fork_parent(repo, run_id="run-A", row_id="row-1", token_id=tok_a)
        # Open run-B with no orphans.
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-B")

        assert repo.find_orphaned_transient_parents("run-B") == []
        assert len(repo.find_orphaned_transient_parents("run-A")) == 1

    # -- find_orphaned_batch_consumptions -----------------------------

    def test_find_orphaned_batch_consumptions_returns_incomplete_batch(self) -> None:
        """BATCH_CONSUMED outcome on a batch that never reached COMPLETED is returned."""
        _db, repo, factory, _row, tok = _make_repo_with_token()
        self._plant_orphan_batch_consumed(repo, factory, run_id="run-1", token_id=tok, batch_id="batch-orphan")

        orphans = repo.find_orphaned_batch_consumptions("run-1")

        assert orphans == ["batch-orphan"]

    def test_find_orphaned_batch_consumptions_excludes_completed_batch(self) -> None:
        """A batch in COMPLETED state is NOT reported as orphan."""
        _db, repo, factory, _row, tok = _make_repo_with_token()
        self._plant_orphan_batch_consumed(
            repo,
            factory,
            run_id="run-1",
            token_id=tok,
            batch_id="batch-fulfilled",
            complete_batch=True,
        )

        assert repo.find_orphaned_batch_consumptions("run-1") == []

    def test_find_orphaned_batch_consumptions_returns_empty_for_clean_run(self) -> None:
        _db, repo, _fac = _make_repo()

        assert repo.find_orphaned_batch_consumptions("run-1") == []

    # -- sweep_deferred_invariants_or_crash ---------------------------

    def test_sweep_no_orphans_returns_silently(self) -> None:
        """A clean run produces no exception."""
        _db, repo, _fac = _make_repo()

        repo.sweep_deferred_invariants_or_crash("run-1")  # must not raise

    def test_sweep_raises_i1a_on_orphan_fork_parent(self) -> None:
        """Orphan FORK_PARENT triggers the I1a violation message."""
        _db, repo, _fac, _row, tok = _make_repo_with_token()
        self._plant_orphan_fork_parent(repo, run_id="run-1", row_id="row-1", token_id=tok)

        with pytest.raises(
            AuditIntegrityError, match=r"ADR-019 I1a violation: 1 fork/expand parent token\(s\) have no child token_outcomes"
        ):
            repo.sweep_deferred_invariants_or_crash("run-1")

    def test_sweep_raises_i1b_on_incomplete_batch(self) -> None:
        """BATCH_CONSUMED with no COMPLETED batch triggers I1b violation."""
        _db, repo, factory, _row, tok = _make_repo_with_token()
        self._plant_orphan_batch_consumed(repo, factory, run_id="run-1", token_id=tok, batch_id="batch-orphan")

        with pytest.raises(
            AuditIntegrityError, match=r"ADR-019 I1b violation:.*BATCH_CONSUMED tokens but the batch never reached BatchStatus\.COMPLETED"
        ):
            repo.sweep_deferred_invariants_or_crash("run-1")

    def test_sweep_checks_i1a_before_i1b(self) -> None:
        """When both invariants are violated, I1a fires first (order documents the contract)."""
        _db, repo, factory, _row, tok = _make_repo_with_token()
        # Plant both an orphan FORK_PARENT (I1a) and an orphan BATCH_CONSUMED (I1b)
        # on the SAME token by creating a sibling for the batch case.
        self._plant_orphan_fork_parent(repo, run_id="run-1", row_id="row-1", token_id=tok)
        sibling = repo.create_token("row-1", token_id="tok-2", coordination_token=_test_leader(repo, repo._resolve_run_id_for_row("row-1")))
        self._plant_orphan_batch_consumed(repo, factory, run_id="run-1", token_id=sibling.token_id, batch_id="batch-orphan")

        # I1a is checked first, so we must see its message — not I1b's.
        with pytest.raises(AuditIntegrityError, match=r"ADR-019 I1a violation"):
            repo.sweep_deferred_invariants_or_crash("run-1")

    def test_sweep_isolates_runs(self) -> None:
        """Orphans in run-A do not crash a sweep on run-B."""
        _db, repo, factory, _row_a, tok_a = _make_repo_with_token(run_id="run-A")
        self._plant_orphan_fork_parent(repo, run_id="run-A", row_id="row-1", token_id=tok_a)
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-B")

        repo.sweep_deferred_invariants_or_crash("run-B")  # must not raise

        # Sanity: run-A still crashes.
        with pytest.raises(AuditIntegrityError, match=r"ADR-019 I1a violation"):
            repo.sweep_deferred_invariants_or_crash("run-A")
