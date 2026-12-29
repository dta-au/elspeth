# tests/unit/core/landscape/test_run_lifecycle_repository.py
"""Direct unit tests for RunLifecycleRepository.

These tests exercise RunLifecycleRepository directly to pin its contract
and verify Tier 1 crash paths.

Covers 3 untested branch clusters identified in review:
1. get_source_schema — non-string type rejection
2. get_source_field_resolution — corruption paths (bad JSON shape, missing key, non-dict mapping, non-string entries)
3. set_export_status — COMPLETED/PENDING/FAILED branching logic
"""

from __future__ import annotations

import json
from typing import Any, TypedDict

import pytest
from sqlalchemy import select, update
from sqlalchemy.engine import Connection

from elspeth.contracts import (
    CallStatus,
    CallType,
    Determinism,
    ExportStatus,
    NodeStateStatus,
    NodeType,
    ReproducibilityGrade,
    RunStatus,
    SecretResolutionInput,
    TerminalOutcome,
    TerminalPath,
)
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.call_data import RawCallPayload
from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, CoordinationToken, mint_worker_id
from elspeth.contracts.declaration_contracts import (
    DeclarationContract,
    DeclarationContractViolation,
    ExampleBundle,
    implements_dispatch_site,
)
from elspeth.contracts.enums import CallEffect
from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError, RunLeadershipLostError
from elspeth.contracts.plugin_policy_audit import WebPluginPolicyEvidence
from elspeth.contracts.preflight import CommencementGateResult, DependencyRunResult, PreflightResult
from elspeth.core.landscape._database_ops import DatabaseOps
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.model_loaders import RunLoader
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.run_lifecycle_repository import (
    RunLifecycleRepository,
    is_valid_sha256_hex,
)
from elspeth.core.landscape.schema import run_attributions_table, run_web_plugin_policy_table, runs_table
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import leader_token_for, make_factory, make_landscape_db, make_recorder_with_run, register_test_node


def _make_repo(*, run_id: str = "run-1") -> tuple[LandscapeDB, RunLifecycleRepository]:
    """Create in-memory DB + repository with a pre-existing run."""
    db = make_landscape_db()
    ops = DatabaseOps(db)
    repo = RunLifecycleRepository(db, ops, RunLoader())
    repo.begin_run(config={"key": "value"}, canonical_version="v1", run_id=run_id)
    return db, repo


def _resume(db: LandscapeDB, token: CoordinationToken) -> CoordinationToken:
    coordination = RunCoordinationRepository(db.engine)
    coordination.release_seat(token=token)
    acquired = coordination.acquire_run_leadership(
        run_id=token.run_id,
        worker_id=mint_worker_id(token.run_id),
        window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
        entry_point="resume",
    )
    assert acquired.leader_epoch == token.leader_epoch + 1
    return acquired


def _ghost_token(run_id: str = "ghost-run") -> CoordinationToken:
    """A token for a run that has NO seat.

    ADR-048: every mutation verb fences FIRST, so a run the Landscape never
    minted is refused by the seat CAS (``RunLeadershipLostError``) before any
    row lookup — the verbs' own "run not found" arms sit beneath the fence as
    integrity backstops. Constructing the token directly is the subject here.
    """
    return CoordinationToken(run_id=run_id, worker_id=f"worker:{run_id}:ghost", leader_epoch=1)


def _corrupt_column(db: LandscapeDB, run_id: str, **values: object) -> None:
    """Directly update a column in the runs table to simulate corruption."""
    with db.write_connection() as conn:
        conn.execute(update(runs_table).where(runs_table.c.run_id == run_id).values(**values))


def _web_policy_evidence() -> WebPluginPolicyEvidence:
    return WebPluginPolicyEvidence(
        schema_version=1,
        policy_hash="a" * 64,
        snapshot_hash="b" * 64,
        authorized_plugin_ids=("sink:json", "source:csv", "transform:llm"),
        available_plugin_ids=("sink:json", "source:csv", "transform:llm"),
        control_modes=(("content_safety", "recommend"), ("llm", "required")),
        selected_implementations=(("content_safety", None), ("llm", "transform:llm")),
        selected_profile_aliases=(("transform:llm", "tutorial"),),
        plugin_code_identities=(
            ("sink:json", "1.0.0", "sha256:1111111111111111"),
            ("source:csv", "1.0.0", "sha256:2222222222222222"),
            ("transform:llm", "1.0.0", "sha256:3333333333333333"),
        ),
        binding_generation_fingerprint="c" * 64,
        decision_codes=("policy_allowed",),
    )


# ---------------------------------------------------------------------------
# begin_run + get_run — direct repository construction
# ---------------------------------------------------------------------------


class TestBeginRunDirect:
    """Direct tests for begin_run via repository construction."""

    def test_begin_run_returns_run_with_correct_fields(self) -> None:
        """Verify begin_run stores and returns correct field values."""
        db = make_landscape_db()
        ops = DatabaseOps(db)
        repo = RunLifecycleRepository(db, ops, RunLoader())
        run = repo.begin_run(
            config={"pipeline": "test"},
            canonical_version="v2",
            run_id="explicit-id",
        )
        assert run.run_id == "explicit-id"
        assert run.status == RunStatus.RUNNING
        assert run.config_hash is not None
        assert run.settings_json is not None
        assert run.canonical_version == "v2"
        assert run.started_at is not None

    def test_begin_run_generates_id_when_not_provided(self) -> None:
        db = make_landscape_db()
        ops = DatabaseOps(db)
        repo = RunLifecycleRepository(db, ops, RunLoader())
        run = repo.begin_run(config={}, canonical_version="v1")
        assert run.run_id  # non-empty generated ID

    def test_begin_run_mints_leader_seat_atomically(self) -> None:
        """Epoch 21 (ADR-030 §B.4 closing line / uniformity rule).

        begin_run creates the run_coordination seat at epoch 1, registers the
        leader's run_workers row (with pid/hostname/entry_point forensics),
        and writes the worker_register + leader_acquire events — every N=1
        run, including every repository-level test fixture, exercises the
        substrate.
        """
        from sqlalchemy import select as sa_select

        from elspeth.core.landscape.schema import (
            run_coordination_events_table,
            run_coordination_table,
            run_workers_table,
        )

        db = make_landscape_db()
        ops = DatabaseOps(db)
        repo = RunLifecycleRepository(db, ops, RunLoader())
        explicit_worker = "worker:seat-mint-run:abc123"
        repo.begin_run(
            config={},
            canonical_version="v1",
            run_id="seat-mint-run",
            leader_worker_id=explicit_worker,
        )
        with db.connection() as conn:
            seat = conn.execute(sa_select(run_coordination_table).where(run_coordination_table.c.run_id == "seat-mint-run")).one()
            worker = conn.execute(sa_select(run_workers_table).where(run_workers_table.c.worker_id == explicit_worker)).one()
            event_types = (
                conn.execute(
                    sa_select(run_coordination_events_table.c.event_type)
                    .where(run_coordination_events_table.c.run_id == "seat-mint-run")
                    .order_by(run_coordination_events_table.c.seq)
                )
                .scalars()
                .all()
            )
        assert seat.leader_worker_id == explicit_worker
        assert seat.leader_epoch == 1
        assert seat.leader_heartbeat_expires_at is not None
        assert worker.role == "leader"
        assert worker.status == "active"
        assert worker.entry_point == "run"
        assert worker.pid is not None
        assert event_types == ["worker_register", "leader_acquire"]

    def test_begin_run_uses_public_leader_registration_composition_surface(self, monkeypatch: pytest.MonkeyPatch) -> None:
        db = make_landscape_db()
        ops = DatabaseOps(db)
        repo = RunLifecycleRepository(db, ops, RunLoader())
        observed_run_ids: list[str] = []
        original_register = RunCoordinationRepository.register_run_leader_on

        def spy_register_run_leader_on(
            self: RunCoordinationRepository,
            conn: Connection,
            *,
            run_id: str,
            worker_id: str,
            window_seconds: float,
            entry_point: str,
        ) -> CoordinationToken:
            observed_run_ids.append(run_id)
            return original_register(
                self,
                conn,
                run_id=run_id,
                worker_id=worker_id,
                window_seconds=window_seconds,
                entry_point=entry_point,
            )

        monkeypatch.setattr(
            RunCoordinationRepository,
            "register_run_leader_on",
            spy_register_run_leader_on,
        )

        repo.begin_run(
            config={},
            canonical_version="v1",
            run_id="public-composition-run",
            leader_worker_id="worker:public-composition-run:abc123",
        )

        assert observed_run_ids == ["public-composition-run"]
        assert leader_token_for(db, "public-composition-run") == CoordinationToken(
            run_id="public-composition-run",
            worker_id="worker:public-composition-run:abc123",
            leader_epoch=1,
        )

    def test_begin_run_self_mints_worker_identity_when_omitted(self) -> None:
        """Uniformity-for-free: callers that pass no identity still get a seat."""
        from sqlalchemy import select as sa_select

        from elspeth.core.landscape.schema import run_coordination_table

        db = make_landscape_db()
        ops = DatabaseOps(db)
        repo = RunLifecycleRepository(db, ops, RunLoader())
        run = repo.begin_run(config={}, canonical_version="v1")
        with db.connection() as conn:
            seat = conn.execute(sa_select(run_coordination_table).where(run_coordination_table.c.run_id == run.run_id)).one()
        assert isinstance(seat.leader_worker_id, str)
        assert seat.leader_worker_id.startswith(f"worker:{run.run_id}:")
        assert seat.leader_epoch == 1

    def test_get_run_roundtrip(self) -> None:
        """get_run returns the same run that begin_run created."""
        _, repo = _make_repo(run_id="roundtrip-run")
        run = repo.get_run("roundtrip-run")
        assert run is not None
        assert run.run_id == "roundtrip-run"
        assert run.status == RunStatus.RUNNING

    def test_get_run_returns_none_for_unknown(self) -> None:
        _, repo = _make_repo()
        assert repo.get_run("nonexistent") is None

    def test_begin_run_completed_status_rejected(self) -> None:
        """COMPLETED must go through complete_run() so completed_at is recorded."""
        db = make_landscape_db()
        ops = DatabaseOps(db)
        repo = RunLifecycleRepository(db, ops, RunLoader())
        with pytest.raises(AuditIntegrityError, match="complete_run"):
            repo.begin_run(
                config={"pipeline": "test"},
                canonical_version="v1",
                run_id="completed-at-begin",
                status=RunStatus.COMPLETED,
            )

    def test_begin_run_records_web_attribution_without_changing_config_hash(self) -> None:
        """User attribution is audit metadata, not part of the pipeline config hash."""
        db = make_landscape_db()
        ops = DatabaseOps(db)
        repo = RunLifecycleRepository(db, ops, RunLoader())
        config = {"pipeline": "test"}

        attributed = repo.begin_run(
            config=config,
            canonical_version="v1",
            run_id="attributed-run",
            initiated_by_user_id="alice",
            auth_provider_type="local",
        )
        unattributed = repo.begin_run(config=config, canonical_version="v1", run_id="unattributed-run")

        with db.read_only_connection() as conn:
            row = conn.execute(select(run_attributions_table).where(run_attributions_table.c.run_id == "attributed-run")).one()

        assert attributed.config_hash == unattributed.config_hash
        assert row.initiated_by_user_id == "alice"
        assert row.auth_provider_type == "local"

    def test_begin_run_records_optional_web_plugin_policy_evidence(self) -> None:
        db = make_landscape_db()
        repo = RunLifecycleRepository(db, DatabaseOps(db), RunLoader())

        repo.begin_run(
            config={"pipeline": "test"},
            canonical_version="v1",
            run_id="web-policy-run",
            web_plugin_policy_evidence=_web_policy_evidence(),
        )

        with db.read_only_connection() as conn:
            row = conn.execute(select(run_web_plugin_policy_table).where(run_web_plugin_policy_table.c.run_id == "web-policy-run")).one()
        assert row.policy_hash == "a" * 64
        assert row.authorized_plugin_ids_json == '["sink:json","source:csv","transform:llm"]'
        assert row.selected_profile_aliases_json == '[["transform:llm","tutorial"]]'

    def test_begin_run_cli_path_does_not_fabricate_web_policy_evidence(self) -> None:
        db = make_landscape_db()
        repo = RunLifecycleRepository(db, DatabaseOps(db), RunLoader())
        repo.begin_run(config={}, canonical_version="v1", run_id="cli-run")

        with db.read_only_connection() as conn:
            rows = conn.execute(select(run_web_plugin_policy_table)).all()
        assert rows == []

    def test_begin_run_rejects_unowned_policy_evidence_before_any_insert(self) -> None:
        from elspeth.core.landscape.schema import run_coordination_table

        db = make_landscape_db()
        repo = RunLifecycleRepository(db, DatabaseOps(db), RunLoader())
        with pytest.raises(AuditIntegrityError, match="must be a WebPluginPolicyEvidence"):
            repo.begin_run(
                config={},
                canonical_version="v1",
                run_id="invalid-policy-run",
                web_plugin_policy_evidence=object(),
            )

        with db.read_only_connection() as conn:
            for table in (runs_table, run_coordination_table, run_web_plugin_policy_table):
                assert conn.execute(select(table).where(table.c.run_id == "invalid-policy-run")).first() is None

    def test_web_policy_insert_rolls_back_run_attribution_and_leader_rows(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from sqlalchemy.exc import IntegrityError

        from elspeth.core.landscape.schema import run_coordination_table

        db = make_landscape_db()
        repo = RunLifecycleRepository(db, DatabaseOps(db), RunLoader())

        def reject_policy_insert(*_args: object, **_kwargs: object) -> None:
            raise IntegrityError("INSERT", {}, RuntimeError("policy audit unavailable"))

        monkeypatch.setattr(repo, "_insert_web_plugin_policy_evidence", reject_policy_insert)

        with pytest.raises(LandscapeRecordError, match="database rejected audit write"):
            repo.begin_run(
                config={},
                canonical_version="v1",
                run_id="rolled-back-web-run",
                initiated_by_user_id="alice",
                auth_provider_type="local",
                web_plugin_policy_evidence=_web_policy_evidence(),
            )

        with db.read_only_connection() as conn:
            assert conn.execute(select(runs_table).where(runs_table.c.run_id == "rolled-back-web-run")).first() is None
            assert (
                conn.execute(select(run_attributions_table).where(run_attributions_table.c.run_id == "rolled-back-web-run")).first() is None
            )
            assert (
                conn.execute(select(run_coordination_table).where(run_coordination_table.c.run_id == "rolled-back-web-run")).first() is None
            )
            assert (
                conn.execute(
                    select(run_web_plugin_policy_table).where(run_web_plugin_policy_table.c.run_id == "rolled-back-web-run")
                ).first()
                is None
            )

    def test_web_policy_evidence_foreign_key_rejects_orphan_run(self) -> None:
        from sqlalchemy.exc import IntegrityError

        db = make_landscape_db()
        repo = RunLifecycleRepository(db, DatabaseOps(db), RunLoader())

        with pytest.raises(IntegrityError), db.write_connection() as conn:
            repo._insert_web_plugin_policy_evidence(conn, run_id="missing-run", evidence=_web_policy_evidence())

    @pytest.mark.parametrize(
        ("corrupt_values", "message"),
        [
            ({"policy_hash": "A" * 64}, "corrupt"),
            ({"authorized_plugin_ids_json": '["source:csv","sink:json","transform:llm"]'}, "corrupt"),
        ],
    )
    def test_get_web_policy_evidence_rejects_hash_or_canonical_json_corruption(
        self,
        corrupt_values: dict[str, object],
        message: str,
    ) -> None:
        db = make_landscape_db()
        repo = RunLifecycleRepository(db, DatabaseOps(db), RunLoader())
        repo.begin_run(
            config={},
            canonical_version="v1",
            run_id="corrupt-policy-run",
            web_plugin_policy_evidence=_web_policy_evidence(),
        )
        # ``ck_run_web_plugin_policy_policy_hash_hex`` rejects a malformed digest
        # in a normal write; the read-side guard is defence-in-depth for
        # out-of-band tampering, so the corruption is planted with CHECKs off.
        with db.write_connection() as conn:
            conn.exec_driver_sql("PRAGMA ignore_check_constraints = ON")
            conn.execute(
                update(run_web_plugin_policy_table)
                .where(run_web_plugin_policy_table.c.run_id == "corrupt-policy-run")
                .values(**corrupt_values)
            )
            conn.exec_driver_sql("PRAGMA ignore_check_constraints = OFF")

        with pytest.raises(AuditIntegrityError, match=message):
            repo.get_web_plugin_policy_evidence("corrupt-policy-run")

    def test_begin_run_rejects_partial_web_attribution(self) -> None:
        db = make_landscape_db()
        ops = DatabaseOps(db)
        repo = RunLifecycleRepository(db, ops, RunLoader())

        with pytest.raises(AuditIntegrityError, match="initiated_by_user_id"):
            repo.begin_run(
                config={"pipeline": "test"},
                canonical_version="v1",
                run_id="partial-attribution",
                auth_provider_type="local",
            )


class _StaleHeaderProbePayload(TypedDict):
    marker: str


class _StaleHeaderProbeViolation(DeclarationContractViolation):
    payload_schema = _StaleHeaderProbePayload


class _StaleHeaderProbeContract(DeclarationContract):
    """Synthetic contract registered mid-process by the stale-header test.

    Registration-shape only: no pipeline ever dispatches it, so the site
    method is inert and the example classmethods are never invoked.
    """

    name = "stale_header_probe"
    payload_schema: type = _StaleHeaderProbePayload
    violation_class: type[_StaleHeaderProbeViolation] = _StaleHeaderProbeViolation

    def applies_to(self, plugin: Any) -> bool:
        return False

    @implements_dispatch_site("post_emission_check")
    def post_emission_check(self, inputs: Any, outputs: Any) -> None:
        return None

    @classmethod
    def negative_example(cls) -> ExampleBundle:
        raise NotImplementedError("stale-header probe contract is never dispatched")

    @classmethod
    def positive_example_does_not_apply(cls) -> ExampleBundle:
        raise NotImplementedError("stale-header probe contract is never dispatched")


class TestBeginRunRuntimeValManifest:
    """ADR-010 M3 (issue elspeth-1c8185dfec): runtime VAL manifest recorded at begin_run.

    The declaration-contract + Tier-1-error registries must be serialized
    into the runs row so an auditor can later answer "which VAL contracts
    were in force during run X?" and "are TIER_1_ERRORS the same across
    runs X and Y?".

    Tests explicitly set up the registry state they need via
    ``_snapshot_registry_for_tests`` / ``_restore_registry_snapshot_for_tests``
    rather than relying on module-import side-effects; at unit-test level
    ``pass_through.py`` is not automatically imported so the production
    registry population never runs.
    """

    @staticmethod
    def _fetch_manifest(db: LandscapeDB, run_id: str) -> dict[str, object]:
        from sqlalchemy import select

        with db.connection() as conn:
            row = conn.execute(select(runs_table.c.runtime_val_manifest_json).where(runs_table.c.run_id == run_id)).fetchone()
        assert row is not None, f"runs row for {run_id!r} missing"
        manifest_json = row[0]
        assert manifest_json is not None, "runtime_val_manifest_json is NULL"
        return json.loads(manifest_json)

    def test_manifest_records_declaration_contract_registry(self) -> None:
        """Registered DeclarationContract instances appear in the manifest."""
        # Force registration by importing pass_through — the production
        # bootstrap path reaches it through Orchestrator.run(); unit tests
        # skip that so we import explicitly.
        import elspeth.contracts.declaration_contracts as dc
        from elspeth.engine.executors import pass_through  # noqa: F401  (import side-effect)

        snapshot = dc._snapshot_registry_for_tests()
        try:
            db = make_landscape_db()
            ops = DatabaseOps(db)
            repo = RunLifecycleRepository(db, ops, RunLoader())
            repo.begin_run(config={}, canonical_version="v1", run_id="m3-declarations")
            manifest = self._fetch_manifest(db, "m3-declarations")
        finally:
            dc._restore_registry_snapshot_for_tests(snapshot)

        declaration_entries = manifest["declaration_contracts"]
        assert isinstance(declaration_entries, list)
        names = {entry["name"] for entry in declaration_entries}
        assert "passes_through_input" in names
        for entry in declaration_entries:
            # H2 per-site extension: entries carry dispatch_sites in addition
            # to the 2A keys.
            assert set(entry.keys()) == {"name", "class_name", "class_module", "dispatch_sites", "implementation_hash"}
            assert entry["class_module"].startswith("elspeth.")
            assert isinstance(entry["dispatch_sites"], list)
            assert len(entry["dispatch_sites"]) >= 1
            assert entry["implementation_hash"].startswith("sha256:")

    def test_manifest_records_expected_contract_sites(self) -> None:
        """The EXPECTED_CONTRACT_SITES per-site manifest (N1) is captured verbatim."""
        from elspeth.contracts.declaration_contracts import EXPECTED_CONTRACT_SITES

        db, _ = _make_repo(run_id="m3-manifest")
        manifest = self._fetch_manifest(db, "m3-manifest")
        expected = {name: sorted(sites) for name, sites in EXPECTED_CONTRACT_SITES.items()}
        assert manifest["expected_contract_sites"] == expected

    def test_manifest_records_tier_1_errors(self) -> None:
        """Every Tier-1 error class with its reason is in the manifest."""
        from elspeth.contracts.tier_registry import _TIER_1_ERRORS_VIEW, tier_1_reason

        db, _ = _make_repo(run_id="m3-tier-1")
        manifest = self._fetch_manifest(db, "m3-tier-1")

        tier_1_entries = manifest["tier_1_errors"]
        assert isinstance(tier_1_entries, list)
        assert len(tier_1_entries) > 0  # at least FrameworkBugError + AuditIntegrityError

        recorded_by_name = {(e["class_module"], e["class_name"]): e["reason"] for e in tier_1_entries}
        for entry in tier_1_entries:
            assert entry["implementation_hash"].startswith("sha256:")
        for cls in _TIER_1_ERRORS_VIEW:
            key = (cls.__module__, cls.__name__)
            assert key in recorded_by_name, f"Tier-1 class {key} missing from manifest"
            assert recorded_by_name[key] == tier_1_reason(cls)

    def test_manifest_includes_landscape_record_error(self) -> None:
        """Recorder-failure marker types must be registered and serialized."""
        from elspeth.contracts.tier_registry import _TIER_1_ERRORS_VIEW, tier_1_reason
        from elspeth.core.landscape.errors import LandscapeRecordError

        db, _ = _make_repo(run_id="m3-landscape-record-error")
        manifest = self._fetch_manifest(db, "m3-landscape-record-error")

        assert LandscapeRecordError in _TIER_1_ERRORS_VIEW

        recorded_by_name = {(e["class_module"], e["class_name"]): e["reason"] for e in manifest["tier_1_errors"]}
        key = (LandscapeRecordError.__module__, LandscapeRecordError.__name__)
        assert key in recorded_by_name
        assert recorded_by_name[key] == tier_1_reason(LandscapeRecordError)

    def test_begin_run_fails_when_declaration_registry_is_not_frozen(self) -> None:
        """begin_run must fail closed if the declaration registry is still mutable."""
        import elspeth.contracts.declaration_contracts as dc

        db = make_landscape_db()
        ops = DatabaseOps(db)
        repo = RunLifecycleRepository(db, ops, RunLoader())

        snapshot = dc._snapshot_registry_for_tests()
        try:
            dc._REGISTRY[:] = []  # type: ignore[attr-defined]  # test-only patch under pytest gate
            for site_list in dc._REGISTRY_BY_SITE.values():  # type: ignore[attr-defined]  # test-only patch under pytest gate
                site_list.clear()
            dc._FROZEN = False  # type: ignore[attr-defined]  # test-only patch under pytest gate

            with pytest.raises(FrameworkBugError, match="requires frozen runtime-VAL registries"):
                repo.begin_run(config={}, canonical_version="v1", run_id="m3-unfrozen")
        finally:
            dc._restore_registry_snapshot_for_tests(snapshot)

    def test_manifest_reflects_registry_changes_between_runs(self) -> None:
        """A run header must record the contract set in force at THAT run.

        Regression test for elspeth-68bc1e3d3a: the manifest JSON was
        ``@cache``'d process-wide at the first ``begin_run()`` and never
        invalidated, so a process whose registries legitimately changed
        afterwards wrote the FIRST run's contract set into every later run
        header. The resume drift check then refused honest resumes — but
        the defect was the header lying about the registry the run
        actually executed under.
        """
        import elspeth.contracts.declaration_contracts as dc
        from elspeth.contracts.runtime_val_manifest import build_runtime_val_manifest
        from elspeth.engine.executors import pass_through  # noqa: F401  (import side-effect)

        snapshot = dc._snapshot_registry_for_tests()
        try:
            db = make_landscape_db()
            ops = DatabaseOps(db)
            repo = RunLifecycleRepository(db, ops, RunLoader())

            repo.begin_run(config={}, canonical_version="v1", run_id="m3-before-registry-change")
            before = self._fetch_manifest(db, "m3-before-registry-change")
            before_names = {entry["name"] for entry in before["declaration_contracts"]}
            assert _StaleHeaderProbeContract.name not in before_names

            dc._FROZEN = False  # type: ignore[attr-defined]  # test-only patch under pytest gate
            dc.register_declaration_contract(_StaleHeaderProbeContract())

            # The autouse begin_run wrapper re-freezes the registries, so
            # this run executes under the extended contract set.
            repo.begin_run(config={}, canonical_version="v1", run_id="m3-after-registry-change")
            stored = self._fetch_manifest(db, "m3-after-registry-change")
            stored_names = {entry["name"] for entry in stored["declaration_contracts"]}
            assert _StaleHeaderProbeContract.name in stored_names
            # The audit property itself: the stored header equals a fresh
            # uncached rebuild against the registries the run ran under.
            assert stored == build_runtime_val_manifest()
        finally:
            dc._restore_registry_snapshot_for_tests(snapshot)


class TestFinalizeRunDirect:
    """Direct tests for finalize_run (grade computation + completion)."""

    def test_finalize_sets_status_and_grade(self) -> None:
        """finalize_run computes grade and completes the run.

        Empty pipeline (no nodes) is trivially FULL_REPRODUCIBLE.
        """
        db, repo = _make_repo(run_id="finalize-run")
        run = repo.finalize_run(RunStatus.COMPLETED, coordination_token=leader_token_for(db, "finalize-run"))
        assert run.status == RunStatus.COMPLETED
        assert run.completed_at is not None
        assert run.reproducibility_grade is not None


# ---------------------------------------------------------------------------
# get_source_schema — Tier 1 crash paths
# ---------------------------------------------------------------------------


class TestGetSourceSchema:
    """Direct tests for get_source_schema Tier 1 validation."""

    def test_returns_stored_schema(self) -> None:
        """Happy path: schema stored via begin_run is retrievable."""
        db = make_landscape_db()
        ops = DatabaseOps(db)
        repo = RunLifecycleRepository(db, ops, RunLoader())
        schema_json = '{"type": "object", "properties": {}}'
        repo.begin_run(
            config={"key": "value"},
            canonical_version="v1",
            run_id="run-1",
            source_schema_json=schema_json,
        )
        assert repo.get_source_schema("run-1") == schema_json

    def test_run_not_found_raises(self) -> None:
        _, repo = _make_repo()
        with pytest.raises(AuditIntegrityError, match="not found"):
            repo.get_source_schema("nonexistent-run")

    def test_null_schema_raises(self) -> None:
        _, repo = _make_repo()
        # Run created without source_schema_json → column is NULL
        with pytest.raises(AuditIntegrityError, match="no source schema stored"):
            repo.get_source_schema("run-1")

    @pytest.mark.skip(reason="SQLite type affinity coerces int→str in TEXT columns; branch unreachable with SQLite backend")
    def test_non_string_schema_raises(self) -> None:
        """Tier 1: non-string source_schema_json must crash.

        This branch is defense-in-depth for stricter backends (PostgreSQL)
        that preserve column types. SQLite silently coerces 42 to '42'.
        """
        db, repo = _make_repo()
        _corrupt_column(db, "run-1", source_schema_json=42)
        with pytest.raises(AuditIntegrityError, match="expected str"):
            repo.get_source_schema("run-1")


# ---------------------------------------------------------------------------
# get_source_field_resolution — Tier 1 corruption paths
# ---------------------------------------------------------------------------


class TestGetSourceFieldResolution:
    """Direct tests for get_source_field_resolution Tier 1 validation."""

    def test_roundtrip_happy_path(self) -> None:
        db, repo = _make_repo()
        mapping = {"Original Header": "original_header", "Amount (USD)": "amount_usd"}
        repo.record_source_field_resolution(mapping, "v1", coordination_token=leader_token_for(db, "run-1"))
        result = repo.get_source_field_resolution("run-1")
        assert result == mapping

    def test_returns_none_when_no_resolution_stored(self) -> None:
        _, repo = _make_repo()
        assert repo.get_source_field_resolution("run-1") is None

    def test_run_not_found_raises(self) -> None:
        _, repo = _make_repo()
        with pytest.raises(AuditIntegrityError, match="not found"):
            repo.get_source_field_resolution("nonexistent-run")

    def test_corrupt_non_dict_json_raises(self) -> None:
        """Tier 1: resolution JSON that isn't a dict must crash."""
        db, repo = _make_repo()
        _corrupt_column(db, "run-1", source_field_resolution_json='"just a string"')
        with pytest.raises(AuditIntegrityError, match="expected dict"):
            repo.get_source_field_resolution("run-1")

    def test_corrupt_array_json_raises(self) -> None:
        """Tier 1: resolution JSON that is an array must crash."""
        db, repo = _make_repo()
        _corrupt_column(db, "run-1", source_field_resolution_json="[1, 2, 3]")
        with pytest.raises(AuditIntegrityError, match="expected dict"):
            repo.get_source_field_resolution("run-1")

    def test_missing_resolution_mapping_key_raises(self) -> None:
        """Tier 1: dict without resolution_mapping key is corruption."""
        db, repo = _make_repo()
        _corrupt_column(db, "run-1", source_field_resolution_json='{"wrong_key": {}}')
        with pytest.raises(AuditIntegrityError, match="missing required key"):
            repo.get_source_field_resolution("run-1")

    def test_resolution_mapping_not_dict_raises(self) -> None:
        """Tier 1: resolution_mapping that isn't a dict must crash."""
        db, repo = _make_repo()
        bad_json = json.dumps({"resolution_mapping": "not a dict", "normalization_version": None})
        _corrupt_column(db, "run-1", source_field_resolution_json=bad_json)
        with pytest.raises(AuditIntegrityError, match="expected dict"):
            repo.get_source_field_resolution("run-1")

    def test_non_string_value_raises(self) -> None:
        """Tier 1: non-string values in resolution mapping must crash.

        Note: JSON keys are always strings after json.loads(), so the key-type
        check in production is defense-in-depth. This test exercises the value
        type check which IS reachable via corrupted JSON.
        """
        db, repo = _make_repo()
        bad_json = json.dumps({"resolution_mapping": {"header": 42}, "normalization_version": None})
        _corrupt_column(db, "run-1", source_field_resolution_json=bad_json)
        with pytest.raises(AuditIntegrityError, match="expected str->str"):
            repo.get_source_field_resolution("run-1")

    def test_non_string_null_value_raises(self) -> None:
        """Tier 1: null values in resolution mapping must crash."""
        db, repo = _make_repo()
        bad_json = json.dumps({"resolution_mapping": {"header": None}, "normalization_version": None})
        _corrupt_column(db, "run-1", source_field_resolution_json=bad_json)
        with pytest.raises(AuditIntegrityError, match="expected str->str"):
            repo.get_source_field_resolution("run-1")

    def test_corrupt_unparseable_json_raises(self) -> None:
        """Tier 1: syntactically broken JSON in resolution column must crash.

        This exercises the json.JSONDecodeError catch (Fix 2) — distinct from
        the structurally-wrong-JSON tests above which test post-parse validation.
        """
        db, repo = _make_repo()
        _corrupt_column(db, "run-1", source_field_resolution_json="{not valid json!!!")
        with pytest.raises(AuditIntegrityError, match="Corrupt field resolution JSON"):
            repo.get_source_field_resolution("run-1")

    def test_resume_resolution_uses_source_scoped_mapping_when_present(self) -> None:
        """Multi-source resume uses run_sources, not the overwritten run-level singleton."""
        setup = make_recorder_with_run(run_id="run-1", source_node_id="source_orders", source_plugin_name="csv")
        register_test_node(
            setup.data_flow,
            setup.run_id,
            "source_refunds",
            node_type=NodeType.SOURCE,
            plugin_name="csv",
        )
        shared_mapping = {"Order ID": "order_id", "Amount": "amount"}
        setup.run_lifecycle.record_source_field_resolution(
            {"Refund ID": "refund_id", "Amount": "amount"},
            "v1",
            coordination_token=setup.coordination_token,
        )
        for source_node_id, source_name in (
            ("source_orders", "orders"),
            ("source_refunds", "refunds"),
        ):
            setup.run_lifecycle.record_run_source(
                source_node_id=source_node_id,
                source_name=source_name,
                plugin_name="csv",
                config_hash=fake_sha256(source_name),
                lifecycle_state="exhausted",
                field_resolution_mapping=shared_mapping,
                normalization_version="v1",
                coordination_token=setup.coordination_token,
            )

        assert setup.run_lifecycle.get_resume_field_resolution(setup.run_id) == shared_mapping

    def test_resume_resolution_rejects_distinct_multi_source_mappings(self) -> None:
        """One sink-level mapping cannot safely represent two original header sets."""
        setup = make_recorder_with_run(run_id="run-1", source_node_id="source_orders", source_plugin_name="csv")
        register_test_node(
            setup.data_flow,
            setup.run_id,
            "source_refunds",
            node_type=NodeType.SOURCE,
            plugin_name="csv",
        )
        setup.run_lifecycle.record_source_field_resolution(
            {"Refund ID": "refund_id", "Amount": "amount"},
            "v1",
            coordination_token=setup.coordination_token,
        )
        setup.run_lifecycle.record_run_source(
            source_node_id="source_orders",
            source_name="orders",
            plugin_name="csv",
            config_hash=fake_sha256("orders"),
            lifecycle_state="exhausted",
            field_resolution_mapping={"Order ID": "order_id", "Amount": "amount"},
            normalization_version="v1",
            coordination_token=setup.coordination_token,
        )
        setup.run_lifecycle.record_run_source(
            source_node_id="source_refunds",
            source_name="refunds",
            plugin_name="csv",
            config_hash=fake_sha256("refunds"),
            lifecycle_state="exhausted",
            field_resolution_mapping={"Refund ID": "refund_id", "Amount": "amount"},
            normalization_version="v1",
            coordination_token=setup.coordination_token,
        )

        with pytest.raises(AuditIntegrityError, match="different original-header mappings"):
            setup.run_lifecycle.get_resume_field_resolution(setup.run_id)

    def test_resume_resolution_rejects_missing_multi_source_mapping(self) -> None:
        """Missing per-source mapping is ambiguous once multiple sources exist."""
        setup = make_recorder_with_run(run_id="run-1", source_node_id="source_orders", source_plugin_name="csv")
        register_test_node(
            setup.data_flow,
            setup.run_id,
            "source_refunds",
            node_type=NodeType.SOURCE,
            plugin_name="csv",
        )
        setup.run_lifecycle.record_run_source(
            source_node_id="source_orders",
            source_name="orders",
            plugin_name="csv",
            config_hash=fake_sha256("orders"),
            lifecycle_state="exhausted",
            field_resolution_mapping={"Order ID": "order_id"},
            normalization_version="v1",
            coordination_token=setup.coordination_token,
        )
        setup.run_lifecycle.record_run_source(
            source_node_id="source_refunds",
            source_name="refunds",
            plugin_name="csv",
            config_hash=fake_sha256("refunds"),
            lifecycle_state="exhausted",
            coordination_token=setup.coordination_token,
        )

        with pytest.raises(AuditIntegrityError, match="missing for source"):
            setup.run_lifecycle.get_resume_field_resolution(setup.run_id)


class TestRecordSourceFieldResolutionNonexistentRun:
    """record_source_field_resolution on a nonexistent run must crash."""

    def test_nonexistent_run_is_refused_by_the_fence(self) -> None:
        """A run the Landscape never minted has no seat: the fence refuses before any row lookup."""
        _, repo = _make_repo()
        with pytest.raises(RunLeadershipLostError):
            repo.record_source_field_resolution({"header": "field"}, "v1", coordination_token=_ghost_token())


# ---------------------------------------------------------------------------
# complete_run — terminal status validation
# ---------------------------------------------------------------------------


class TestCompleteRun:
    """Direct tests for complete_run terminal status enforcement."""

    def test_completed_status_accepted(self) -> None:
        db, repo = _make_repo()
        run = repo.complete_run(RunStatus.COMPLETED, coordination_token=leader_token_for(db, "run-1"))
        assert run.status == RunStatus.COMPLETED

    def test_failed_status_accepted(self) -> None:
        db, repo = _make_repo()
        run = repo.complete_run(RunStatus.FAILED, coordination_token=leader_token_for(db, "run-1"))
        assert run.status == RunStatus.FAILED

    def test_interrupted_status_accepted(self) -> None:
        db, repo = _make_repo()
        run = repo.complete_run(RunStatus.INTERRUPTED, coordination_token=leader_token_for(db, "run-1"))
        assert run.status == RunStatus.INTERRUPTED

    def test_running_status_rejected(self) -> None:
        """Non-terminal RUNNING status must be rejected."""
        db, repo = _make_repo()
        with pytest.raises(AuditIntegrityError, match="terminal status"):
            repo.complete_run(RunStatus.RUNNING, coordination_token=leader_token_for(db, "run-1"))

    # Phase 2.2 (elspeth-0de989c56d): four-value terminal taxonomy must
    # round-trip through Landscape — write the value, read it back,
    # confirm the persisted enum equals the input enum.

    def test_completed_with_failures_status_accepted_and_round_trips(self) -> None:
        db, repo = _make_repo(run_id="run-cwf")
        run = repo.complete_run(RunStatus.COMPLETED_WITH_FAILURES, coordination_token=leader_token_for(db, "run-cwf"))
        assert run.status == RunStatus.COMPLETED_WITH_FAILURES
        # Read back via get_run — confirm persistence preserves the value
        # verbatim through the SQL string round-trip.
        reread = repo.get_run("run-cwf")
        assert reread is not None
        assert reread.status == RunStatus.COMPLETED_WITH_FAILURES

    def test_empty_status_accepted_and_round_trips(self) -> None:
        db, repo = _make_repo(run_id="run-empty")
        run = repo.complete_run(RunStatus.EMPTY, coordination_token=leader_token_for(db, "run-empty"))
        assert run.status == RunStatus.EMPTY
        reread = repo.get_run("run-empty")
        assert reread is not None
        assert reread.status == RunStatus.EMPTY

    def test_new_terminal_statuses_block_re_completion(self) -> None:
        """COMPLETED_WITH_FAILURES and EMPTY are terminal — same immutability
        guarantee as the pre-existing terminal statuses."""
        db, repo = _make_repo(run_id="run-immut-cwf")
        repo.complete_run(RunStatus.COMPLETED_WITH_FAILURES, coordination_token=leader_token_for(db, "run-immut-cwf"))
        with pytest.raises(AuditIntegrityError, match="already terminal"):
            repo.complete_run(RunStatus.COMPLETED, coordination_token=leader_token_for(db, "run-immut-cwf"))

        db2, repo2 = _make_repo(run_id="run-immut-empty")
        repo2.complete_run(RunStatus.EMPTY, coordination_token=leader_token_for(db2, "run-immut-empty"))
        with pytest.raises(AuditIntegrityError, match="already terminal"):
            repo2.complete_run(RunStatus.FAILED, coordination_token=leader_token_for(db2, "run-immut-empty"))


# ---------------------------------------------------------------------------
# set_export_status — branching logic
# ---------------------------------------------------------------------------


class TestSetExportStatus:
    """Direct tests for set_export_status branching."""

    def test_completed_sets_exported_at(self) -> None:
        db, repo = _make_repo()
        repo.set_export_status(ExportStatus.COMPLETED, coordination_token=leader_token_for(db, "run-1"))
        run = repo.get_run("run-1")
        assert run is not None
        assert run.export_status == ExportStatus.COMPLETED
        assert run.exported_at is not None

    def test_completed_clears_stale_error(self) -> None:
        db, repo = _make_repo()
        # Set a FAILED status with error first
        repo.set_export_status(ExportStatus.FAILED, error="network timeout", coordination_token=leader_token_for(db, "run-1"))
        # Now complete — should clear the error
        repo.set_export_status(ExportStatus.COMPLETED, coordination_token=leader_token_for(db, "run-1"))
        run = repo.get_run("run-1")
        assert run is not None
        assert run.export_error is None

    def test_pending_clears_stale_error(self) -> None:
        db, repo = _make_repo()
        repo.set_export_status(ExportStatus.FAILED, error="disk full", coordination_token=leader_token_for(db, "run-1"))
        repo.set_export_status(ExportStatus.PENDING, coordination_token=leader_token_for(db, "run-1"))
        run = repo.get_run("run-1")
        assert run is not None
        assert run.export_error is None

    def test_pending_clears_exported_at(self) -> None:
        """COMPLETED -> PENDING must clear stale completion evidence."""
        db, repo = _make_repo()
        repo.set_export_status(ExportStatus.COMPLETED, coordination_token=leader_token_for(db, "run-1"))
        repo.set_export_status(ExportStatus.PENDING, coordination_token=leader_token_for(db, "run-1"))
        run = repo.get_run("run-1")
        assert run is not None
        assert run.export_status == ExportStatus.PENDING
        assert run.exported_at is None

    def test_failed_with_error(self) -> None:
        db, repo = _make_repo()
        repo.set_export_status(ExportStatus.FAILED, error="connection refused", coordination_token=leader_token_for(db, "run-1"))
        run = repo.get_run("run-1")
        assert run is not None
        assert run.export_status == ExportStatus.FAILED
        assert run.export_error == "connection refused"

    def test_failed_clears_exported_at(self) -> None:
        """COMPLETED -> FAILED must also clear stale completion evidence."""
        db, repo = _make_repo()
        repo.set_export_status(ExportStatus.COMPLETED, coordination_token=leader_token_for(db, "run-1"))
        repo.set_export_status(ExportStatus.FAILED, error="connection refused", coordination_token=leader_token_for(db, "run-1"))
        run = repo.get_run("run-1")
        assert run is not None
        assert run.export_status == ExportStatus.FAILED
        assert run.exported_at is None

    def test_export_format_and_sink_stored(self) -> None:
        db, repo = _make_repo()
        repo.set_export_status(
            ExportStatus.COMPLETED,
            export_format="csv",
            export_sink="output_sink",
            coordination_token=leader_token_for(db, "run-1"),
        )
        run = repo.get_run("run-1")
        assert run is not None
        assert run.export_format == "csv"
        assert run.export_sink == "output_sink"

    def test_completed_with_error_raises_integrity_error(self) -> None:
        """Tier 1: COMPLETED + error is contradictory audit state."""
        db, repo = _make_repo()
        with pytest.raises(AuditIntegrityError, match="only valid with FAILED"):
            repo.set_export_status(ExportStatus.COMPLETED, error="something", coordination_token=leader_token_for(db, "run-1"))

    def test_pending_with_error_raises_integrity_error(self) -> None:
        """Tier 1: PENDING + error is contradictory audit state."""
        db, repo = _make_repo()
        with pytest.raises(AuditIntegrityError, match="only valid with FAILED"):
            repo.set_export_status(ExportStatus.PENDING, error="something", coordination_token=leader_token_for(db, "run-1"))

    @pytest.mark.parametrize("status", (ExportStatus.COMPLETED, ExportStatus.FAILED))
    def test_nonexistent_run_is_refused_by_the_fence(self, status: ExportStatus) -> None:
        """A run with no seat is refused by the fence before the export-status UPDATE runs."""
        _, repo = _make_repo()
        with pytest.raises(RunLeadershipLostError):
            repo.set_export_status(status, error="oops" if status is ExportStatus.FAILED else None, coordination_token=_ghost_token())


class TestExportStatusCompletedWinnerCompareAndSet:
    """Resume status writes cannot regress durable peer completion."""

    def test_pending_records_resume_metadata_before_completion(self) -> None:
        db, repo = _make_repo()
        repo.set_export_status(ExportStatus.FAILED, error="retry me", coordination_token=leader_token_for(db, "run-1"))

        assert repo.set_export_pending_unless_completed(
            export_format="json",
            export_sink="output",
            coordination_token=leader_token_for(db, "run-1"),
        )

        run = repo.get_run("run-1")
        assert run is not None
        assert run.export_status is ExportStatus.PENDING
        assert run.exported_at is None
        assert run.export_error is None
        assert run.export_format == "json"
        assert run.export_sink == "output"

    def test_pending_preserves_concurrent_completion(self) -> None:
        db, repo = _make_repo()
        repo.set_export_status(ExportStatus.COMPLETED, coordination_token=leader_token_for(db, "run-1"))
        completed = repo.get_run("run-1")
        assert completed is not None and completed.exported_at is not None

        assert not repo.set_export_pending_unless_completed(
            export_format="csv",
            export_sink="changed",
            coordination_token=leader_token_for(db, "run-1"),
        )

        run = repo.get_run("run-1")
        assert run is not None
        assert run.export_status is ExportStatus.COMPLETED
        assert run.exported_at == completed.exported_at
        assert run.export_format is None
        assert run.export_sink is None

    def test_failed_records_error_before_completion(self) -> None:
        db, repo = _make_repo()

        assert repo.set_export_failed_unless_completed(error="lease timed out", coordination_token=leader_token_for(db, "run-1"))

        run = repo.get_run("run-1")
        assert run is not None
        assert run.export_status is ExportStatus.FAILED
        assert run.exported_at is None
        assert run.export_error == "lease timed out"

    def test_failed_preserves_empty_error_compatibility(self) -> None:
        db, repo = _make_repo()

        assert repo.set_export_failed_unless_completed(error="", coordination_token=leader_token_for(db, "run-1"))

        run = repo.get_run("run-1")
        assert run is not None
        assert run.export_status is ExportStatus.FAILED
        assert run.exported_at is None
        assert run.export_error == ""

    def test_failed_preserves_concurrent_completion(self) -> None:
        db, repo = _make_repo()
        repo.set_export_status(ExportStatus.COMPLETED, coordination_token=leader_token_for(db, "run-1"))
        completed = repo.get_run("run-1")
        assert completed is not None and completed.exported_at is not None

        assert not repo.set_export_failed_unless_completed(error="late timeout", coordination_token=leader_token_for(db, "run-1"))

        run = repo.get_run("run-1")
        assert run is not None
        assert run.export_status is ExportStatus.COMPLETED
        assert run.exported_at == completed.exported_at
        assert run.export_error is None

    @pytest.mark.parametrize("method", ("pending", "failed"))
    def test_missing_run_fails_closed(self, method: str) -> None:
        """A run with no seat is refused by the fence; the CAS never runs."""
        _, repo = _make_repo()
        if method == "pending":
            with pytest.raises(RunLeadershipLostError):
                repo.set_export_pending_unless_completed(coordination_token=_ghost_token())
        else:
            with pytest.raises(RunLeadershipLostError):
                repo.set_export_failed_unless_completed(error="oops", coordination_token=_ghost_token())


# ---------------------------------------------------------------------------
# record_secret_resolutions — atomicity
# ---------------------------------------------------------------------------


class TestRecordSecretResolutions:
    """Direct tests for record_secret_resolutions atomicity."""

    @staticmethod
    def _make_resolution(env_var: str = "API_KEY") -> SecretResolutionInput:
        return SecretResolutionInput(
            env_var_name=env_var,
            source="keyvault",
            vault_url="https://vault.example.com",
            secret_name=f"{env_var.lower()}-secret",
            timestamp=1709100000.0,
            resolution_latency_ms=42.5,
            fingerprint="a" * 64,  # Valid 64-char lowercase hex (HMAC-SHA256)
        )

    def test_all_resolutions_committed(self) -> None:
        """Normal path: all resolutions stored atomically."""
        db, repo = _make_repo()
        resolutions = [
            self._make_resolution("KEY_1"),
            self._make_resolution("KEY_2"),
            self._make_resolution("KEY_3"),
        ]
        repo.record_secret_resolutions(resolutions, coordination_token=leader_token_for(db, "run-1"))
        stored = repo.get_secret_resolutions_for_run("run-1")
        assert len(stored) == 3
        assert {r.env_var_name for r in stored} == {"KEY_1", "KEY_2", "KEY_3"}

    def test_empty_list_is_noop(self) -> None:
        """Empty resolutions list should not error."""
        db, repo = _make_repo()
        repo.record_secret_resolutions([], coordination_token=leader_token_for(db, "run-1"))
        stored = repo.get_secret_resolutions_for_run("run-1")
        assert len(stored) == 0

    def test_nonexistent_run_is_refused_by_the_fence(self) -> None:
        """A run with no seat is refused by the fence before the batch INSERT runs."""
        _, repo = _make_repo()
        with pytest.raises(RunLeadershipLostError):
            repo.record_secret_resolutions([self._make_resolution()], coordination_token=_ghost_token())

    def test_atomicity_on_failure(self) -> None:
        """If any insert fails, no resolutions should be persisted.

        We simulate failure by inserting a duplicate resolution_id mid-batch.
        Since record_secret_resolutions uses a single transaction, the entire
        batch should roll back.
        """
        from unittest.mock import patch

        from elspeth.core.landscape._helpers import generate_id as real_generate_id

        db, repo = _make_repo()
        resolutions = [
            self._make_resolution("KEY_1"),
            self._make_resolution("KEY_2"),
        ]

        # Make generate_id return the same ID twice to trigger a PK violation
        call_count = 0
        fixed_id = real_generate_id()

        def duplicate_id() -> str:
            nonlocal call_count
            call_count += 1
            if call_count <= 2:
                return fixed_id  # Same ID for both — second will violate PK
            return real_generate_id()

        with (
            patch("elspeth.core.landscape.run_lifecycle_repository.generate_id", side_effect=duplicate_id),
            pytest.raises(LandscapeRecordError, match=r"record_secret_resolutions failed \(run_id=run-1\)"),
        ):
            repo.record_secret_resolutions(resolutions, coordination_token=leader_token_for(db, "run-1"))

        # Verify atomicity: zero records should be stored
        stored = repo.get_secret_resolutions_for_run("run-1")
        assert len(stored) == 0


# ---------------------------------------------------------------------------
# complete_run — crash path coverage
# ---------------------------------------------------------------------------


class TestCompleteRunCrashPath:
    """Tests for complete_run edge cases and crash paths."""

    def test_nonexistent_run_is_refused_by_the_fence(self) -> None:
        """Completing a run with no seat is refused by the fence; the terminal UPDATE never runs."""
        _, repo = _make_repo()
        with pytest.raises(RunLeadershipLostError):
            repo.complete_run(RunStatus.COMPLETED, coordination_token=_ghost_token("nonexistent-run"))

    def test_complete_preserves_existing_grade_when_none_passed(self) -> None:
        """complete_run with reproducibility_grade=None preserves existing grade.

        Bug 318f74: previously, passing None would overwrite an existing grade
        with NULL. Now the grade column is only included in the UPDATE when
        explicitly provided.
        """
        db, repo = _make_repo()
        # Set a grade via direct column update (simulating begin_run with grade)
        _corrupt_column(db, "run-1", reproducibility_grade="full_reproducible")
        run = repo.complete_run(RunStatus.COMPLETED, coordination_token=leader_token_for(db, "run-1"))
        assert run.status == RunStatus.COMPLETED
        assert run.reproducibility_grade == ReproducibilityGrade.FULL_REPRODUCIBLE

    def test_completion_counts_both_llm_parent_types_and_excludes_other_calls_and_runs(self) -> None:
        db, repo = _make_repo(run_id="counted-run")
        factory = make_factory(db)
        repo.begin_run(config={}, canonical_version="v1", run_id="foreign-run")
        for run_id in ("counted-run", "foreign-run"):
            authority = leader_token_for(db, run_id)
            source_id = register_test_node(factory.data_flow, run_id, f"source-{run_id}", node_type=NodeType.SOURCE)
            transform_id = register_test_node(factory.data_flow, run_id, f"transform-{run_id}")
            row, token = factory.data_flow.create_row_with_token(
                source_id, 0, {"value": 1}, source_row_index=0, ingest_sequence=0, coordination_token=authority
            )
            item = factory.scheduler.enqueue_ready_claimed(
                member_token=authority.membership,
                token_id=token.token_id,
                row_id=row.row_id,
                node_id=transform_id,
                step_index=1,
                ingest_sequence=0,
                row_payload_json='{"value":1}',
                lease_owner=authority.worker_id,
                lease_seconds=300,
            )
            state = factory.execution.begin_node_state(token.token_id, transform_id, 1, {"value": 1}, member_token=authority.membership)
            state_calls = [(CallType.LLM, CallStatus.SUCCESS)]
            if run_id == "counted-run":
                state_calls.extend([(CallType.LLM, CallStatus.ERROR), (CallType.HTTP, CallStatus.SUCCESS)])
            for index, (call_type, call_status) in enumerate(state_calls):
                factory.execution.record_call(
                    state.state_id,
                    index,
                    call_type,
                    call_status,
                    RawCallPayload({"index": index}),
                    effect_class=CallEffect.PAID if call_type is CallType.LLM else CallEffect.READS,
                    member_token=authority.membership,
                    work_item=item,
                )
            factory.execution.complete_node_state(
                state.state_id, NodeStateStatus.COMPLETED, output_data={"value": 1}, duration_ms=1, member_token=authority.membership
            )
            # The row reaches its recorded outcome before its work item closes:
            # a success stamp never coexists with an outcomeless token (QR-4).
            factory.data_flow.record_token_outcome(
                TokenRef(token_id=token.token_id, run_id=run_id),
                TerminalOutcome.SUCCESS,
                TerminalPath.FILTER_DROPPED,
                member_token=authority.membership,
                work_item=item,
            )
            factory.scheduler.mark_terminal(
                member_token=authority.membership, work_item_id=item.work_item_id, expected_lease_owner=authority.worker_id
            )
            operation = factory.execution.begin_operation(source_id, "source_load", coordination_token=authority)
            operation_calls = [CallType.LLM, CallType.FILESYSTEM] if run_id == "counted-run" else [CallType.LLM]
            for call_type in operation_calls:
                factory.execution.record_operation_call(
                    operation.operation_id, call_type, CallStatus.SUCCESS, RawCallPayload({}), coordination_token=authority
                )
            factory.execution.complete_operation(operation.operation_id, "completed", duration_ms=1, coordination_token=authority)

        assert repo.get_run("counted-run").llm_call_count is None
        completed = repo.complete_run(RunStatus.COMPLETED, coordination_token=leader_token_for(db, "counted-run"))
        assert completed.llm_call_count == 3
        assert repo.get_run("foreign-run").llm_call_count is None
        with db.read_only_connection() as conn:
            assert conn.execute(select(runs_table.c.llm_call_count).where(runs_table.c.run_id == "counted-run")).scalar_one() == 3

    def test_double_completion_rejected(self) -> None:
        """Already-terminal run cannot be completed again.

        Bug 3c77199a70: complete_run() must enforce terminal immutability.
        Once a run reaches COMPLETED/FAILED/INTERRUPTED, the terminal status
        and completed_at timestamp are the legal record and must not be
        overwritten.
        """
        db, repo = _make_repo()
        repo.complete_run(RunStatus.COMPLETED, coordination_token=leader_token_for(db, "run-1"))
        with pytest.raises(AuditIntegrityError, match="already terminal"):
            repo.complete_run(RunStatus.FAILED, coordination_token=leader_token_for(db, "run-1"))

    def test_completed_to_completed_rejected(self) -> None:
        """Even same-status double completion is rejected (timestamp overwrite)."""
        db, repo = _make_repo()
        repo.complete_run(RunStatus.COMPLETED, coordination_token=leader_token_for(db, "run-1"))
        with pytest.raises(AuditIntegrityError, match="already terminal"):
            repo.complete_run(RunStatus.COMPLETED, coordination_token=leader_token_for(db, "run-1"))

    def test_failed_to_completed_rejected(self) -> None:
        """FAILED run cannot be re-completed as COMPLETED (outcome falsification)."""
        db, repo = _make_repo()
        repo.complete_run(RunStatus.FAILED, coordination_token=leader_token_for(db, "run-1"))
        with pytest.raises(AuditIntegrityError, match="already terminal"):
            repo.complete_run(RunStatus.COMPLETED, coordination_token=leader_token_for(db, "run-1"))

    def test_interrupted_then_resume_then_complete_allowed(self) -> None:
        """Resume path: INTERRUPTED → RUNNING (via takeover) → COMPLETED.

        The resume path transitions out of terminal state first, then
        complete_run sees RUNNING and succeeds.
        """
        db, repo = _make_repo()
        repo.complete_run(RunStatus.INTERRUPTED, coordination_token=leader_token_for(db, "run-1"))
        # Resume: transition back to RUNNING first
        resumed = _resume(db, leader_token_for(db, "run-1"))
        # Now complete_run should succeed
        run = repo.complete_run(RunStatus.COMPLETED, coordination_token=resumed)
        assert run.status == RunStatus.COMPLETED


# ---------------------------------------------------------------------------
# update_run_status — backward-transition guard
# ---------------------------------------------------------------------------


class TestUpdateRunStatus:
    """Direct tests for update_run_status transition guards."""

    @pytest.mark.parametrize("terminal_status", [RunStatus.FAILED, RunStatus.INTERRUPTED])
    def test_resuming_running_clears_the_previous_reproducibility_grade(self, terminal_status: RunStatus) -> None:
        db, repo = _make_repo()
        authority = leader_token_for(db, "run-1")
        completed = repo.complete_run(
            terminal_status,
            coordination_token=authority,
            reproducibility_grade=ReproducibilityGrade.FULL_REPRODUCIBLE,
        )
        assert completed.reproducibility_grade is ReproducibilityGrade.FULL_REPRODUCIBLE
        assert completed.completed_at is not None
        _resume(db, authority)
        resumed = repo.get_run("run-1")
        assert resumed.status is RunStatus.RUNNING
        assert resumed.reproducibility_grade is None
        assert resumed.completed_at is None
        with db.read_only_connection() as conn:
            assert conn.execute(select(runs_table.c.reproducibility_grade).where(runs_table.c.run_id == "run-1")).scalar_one() is None

    def test_running_to_running_requires_takeover(self) -> None:
        """Only the leadership transaction revives a run."""
        db, repo = _make_repo()
        original = leader_token_for(db, "run-1")
        with pytest.raises(AuditIntegrityError, match="leadership"):
            repo.update_run_status(RunStatus.RUNNING, coordination_token=original)
        _resume(db, original)
        run = repo.get_run("run-1")
        assert run is not None
        assert run.status == RunStatus.RUNNING

    def test_nonexistent_run_is_refused_by_the_fence(self) -> None:
        _, repo = _make_repo()
        with pytest.raises(RunLeadershipLostError):
            repo.update_run_status(RunStatus.FAILED, coordination_token=_ghost_token())

    def test_completed_to_running_rejected(self) -> None:
        """COMPLETED runs are immutable — cannot be transitioned."""
        db, repo = _make_repo()
        repo.complete_run(RunStatus.COMPLETED, coordination_token=leader_token_for(db, "run-1"))
        with pytest.raises(AuditIntegrityError, match="leadership"):
            repo.update_run_status(RunStatus.RUNNING, coordination_token=leader_token_for(db, "run-1"))
        with pytest.raises(AuditIntegrityError, match="COMPLETED"):
            repo.update_run_status(RunStatus.FAILED, coordination_token=leader_token_for(db, "run-1"))

    def test_completed_status_rejected(self) -> None:
        """COMPLETED must go through complete_run() so completed_at is recorded."""
        db, repo = _make_repo()
        with pytest.raises(AuditIntegrityError, match="complete_run"):
            repo.update_run_status(RunStatus.COMPLETED, coordination_token=leader_token_for(db, "run-1"))

    @pytest.mark.parametrize("status", [RunStatus.COMPLETED_WITH_FAILURES, RunStatus.EMPTY])
    def test_success_terminal_status_rejected(self, status: RunStatus) -> None:
        """Successful terminal statuses must go through complete_run()."""
        db, repo = _make_repo()
        with pytest.raises(AuditIntegrityError, match="complete_run"):
            repo.update_run_status(status, coordination_token=leader_token_for(db, "run-1"))

    @pytest.mark.parametrize("status", [RunStatus.COMPLETED_WITH_FAILURES, RunStatus.EMPTY])
    def test_success_terminal_to_running_rejected(self, status: RunStatus) -> None:
        """Successful terminal runs are immutable — cannot be reopened."""
        db, repo = _make_repo()
        repo.complete_run(status, coordination_token=leader_token_for(db, "run-1"))
        completed = repo.get_run("run-1")
        assert completed is not None
        assert completed.completed_at is not None

        with pytest.raises(AuditIntegrityError, match="leadership"):
            repo.update_run_status(RunStatus.RUNNING, coordination_token=leader_token_for(db, "run-1"))
        with pytest.raises(AuditIntegrityError, match=status.value):
            repo.update_run_status(RunStatus.FAILED, coordination_token=leader_token_for(db, "run-1"))

        reread = repo.get_run("run-1")
        assert reread is not None
        assert reread.status == status
        assert reread.completed_at == completed.completed_at

    def test_failed_to_running_allowed_for_resume(self) -> None:
        """FAILED→RUNNING is the resume path — must be allowed."""
        db, repo = _make_repo()
        repo.complete_run(RunStatus.FAILED, coordination_token=leader_token_for(db, "run-1"))
        # Resume path: set back to RUNNING
        _resume(db, leader_token_for(db, "run-1"))
        run = repo.get_run("run-1")
        assert run is not None
        assert run.status == RunStatus.RUNNING

    def test_interrupted_to_running_allowed_for_resume(self) -> None:
        """INTERRUPTED→RUNNING is the resume path — must be allowed."""
        db, repo = _make_repo()
        repo.complete_run(RunStatus.INTERRUPTED, coordination_token=leader_token_for(db, "run-1"))
        _resume(db, leader_token_for(db, "run-1"))
        run = repo.get_run("run-1")
        assert run is not None
        assert run.status == RunStatus.RUNNING

    def test_failed_to_running_clears_completed_at(self) -> None:
        """Regression: FAILED→RUNNING must clear completed_at atomically.

        elspeth-55696f7fa5: previously, update_run_status only set status,
        leaving completed_at set — creating an impossible state where a run
        is simultaneously RUNNING and has a completion timestamp.
        """
        db, repo = _make_repo()
        repo.complete_run(RunStatus.FAILED, coordination_token=leader_token_for(db, "run-1"))
        # Verify completed_at is set after failure
        run = repo.get_run("run-1")
        assert run is not None
        assert run.completed_at is not None

        # Resume: FAILED → RUNNING
        _resume(db, leader_token_for(db, "run-1"))
        run = repo.get_run("run-1")
        assert run is not None
        assert run.status == RunStatus.RUNNING
        assert run.completed_at is None  # Must be cleared

    def test_interrupted_to_running_clears_completed_at(self) -> None:
        """INTERRUPTED→RUNNING must also clear completed_at."""
        db, repo = _make_repo()
        repo.complete_run(RunStatus.INTERRUPTED, coordination_token=leader_token_for(db, "run-1"))
        run = repo.get_run("run-1")
        assert run is not None
        assert run.completed_at is not None

        _resume(db, leader_token_for(db, "run-1"))
        run = repo.get_run("run-1")
        assert run is not None
        assert run.status == RunStatus.RUNNING
        assert run.completed_at is None


# ---------------------------------------------------------------------------
# finalize_run — nondeterministic and failed edge cases
# ---------------------------------------------------------------------------


class TestFinalizeRunEdgeCases:
    """Tests for finalize_run with varied node configurations."""

    def test_finalize_failed_run(self) -> None:
        """finalize_run with FAILED status still computes grade and completes."""
        db, repo = _make_repo(run_id="fail-run")
        run = repo.finalize_run(RunStatus.FAILED, coordination_token=leader_token_for(db, "fail-run"))
        assert run.status == RunStatus.FAILED
        assert run.completed_at is not None
        assert run.reproducibility_grade is not None

    def test_finalize_nondeterministic_run(self) -> None:
        """finalize_run with nondeterministic nodes yields REPLAY_REPRODUCIBLE."""
        from elspeth.contracts import NodeType
        from elspeth.contracts.schema import SchemaConfig

        db = make_landscape_db()
        ops = DatabaseOps(db)
        repo = RunLifecycleRepository(db, ops, RunLoader())
        repo.begin_run(config={}, canonical_version="v1", run_id="nd-run")

        # Register a nondeterministic node via the factory (need DataFlowRepository)
        factory = make_factory(db)
        factory.data_flow.register_node(
            coordination_token=leader_token_for(db, "nd-run"),
            plugin_name="llm_transform",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0",
            config={},
            node_id="nd-node",
            schema_config=SchemaConfig.from_dict({"mode": "observed"}),
            determinism=Determinism.EXTERNAL_CALL,
        )

        run = repo.finalize_run(RunStatus.COMPLETED, coordination_token=leader_token_for(db, "nd-run"))
        assert run.status == RunStatus.COMPLETED
        assert run.reproducibility_grade == ReproducibilityGrade.REPLAY_REPRODUCIBLE


# ---------------------------------------------------------------------------
# list_runs — ordering guarantee
# ---------------------------------------------------------------------------


class TestListRuns:
    """Direct tests for list_runs ordering and filtering."""

    def test_returns_newest_first(self) -> None:
        """list_runs returns runs ordered by started_at descending."""
        db = make_landscape_db()
        ops = DatabaseOps(db)
        repo = RunLifecycleRepository(db, ops, RunLoader())
        repo.begin_run(config={}, canonical_version="v1", run_id="run-1")
        repo.begin_run(config={}, canonical_version="v1", run_id="run-2")
        repo.begin_run(config={}, canonical_version="v1", run_id="run-3")
        runs = repo.list_runs()
        assert len(runs) == 3
        # Newest first (last created = first returned)
        assert runs[0].run_id == "run-3"
        assert runs[1].run_id == "run-2"
        assert runs[2].run_id == "run-1"

    def test_filter_by_status(self) -> None:
        """list_runs with status filter only returns matching runs."""
        db = make_landscape_db()
        ops = DatabaseOps(db)
        repo = RunLifecycleRepository(db, ops, RunLoader())
        repo.begin_run(config={}, canonical_version="v1", run_id="r1")
        repo.begin_run(config={}, canonical_version="v1", run_id="r2")
        repo.complete_run(RunStatus.COMPLETED, coordination_token=leader_token_for(db, "r1"))
        running = repo.list_runs(status=RunStatus.RUNNING)
        assert len(running) == 1
        assert running[0].run_id == "r2"


# ---------------------------------------------------------------------------
# set_export_status — FAILED without error edge case
# ---------------------------------------------------------------------------


class TestSetExportStatusEdgeCases:
    """Edge case tests for set_export_status behavior."""

    def test_failed_without_error_does_not_set_error(self) -> None:
        """FAILED status without error kwarg leaves export_error as None."""
        db, repo = _make_repo()
        repo.set_export_status(ExportStatus.FAILED, coordination_token=leader_token_for(db, "run-1"))
        run = repo.get_run("run-1")
        assert run is not None
        assert run.export_status == ExportStatus.FAILED
        assert run.export_error is None

    def test_failed_replaces_previous_error(self) -> None:
        """FAILED with new error replaces previous error message."""
        db, repo = _make_repo()
        repo.set_export_status(ExportStatus.FAILED, error="first error", coordination_token=leader_token_for(db, "run-1"))
        repo.set_export_status(ExportStatus.FAILED, error="second error", coordination_token=leader_token_for(db, "run-1"))
        run = repo.get_run("run-1")
        assert run is not None
        assert run.export_error == "second error"


class TestPreflightAuditWriteErrors:
    """Regression tests for preflight/readiness audit write error normalization."""

    def test_record_preflight_results_missing_run_is_refused_by_the_fence(self) -> None:
        """A run with no seat is refused before the preflight INSERT runs."""
        _, repo = _make_repo()
        preflight = PreflightResult(
            dependency_runs=(DependencyRunResult(name="dep", run_id="dep-run", settings_hash="hash", duration_ms=1, indexed_at="now"),),
            gate_results=(CommencementGateResult(name="gate", condition="x", result=True, context_snapshot={}),),
        )
        with pytest.raises(RunLeadershipLostError):
            repo.record_preflight_results(preflight, coordination_token=_ghost_token())

    def test_record_readiness_check_missing_run_is_refused_by_the_fence(self) -> None:
        """A worker with no registration is refused before the readiness INSERT."""
        _, repo = _make_repo()
        with pytest.raises(AuditIntegrityError, match="unregistered worker"):
            repo.record_readiness_check(
                name="probe",
                collection="docs",
                reachable=True,
                count=1,
                message="ok",
                member_token=_ghost_token().membership,
            )

    def test_record_readiness_check_normalizes_a_rejected_write(self) -> None:
        """A database rejection under a valid fence surfaces as LandscapeRecordError, never a raw SQLAlchemy error."""
        from unittest.mock import patch

        db, repo = _make_repo()
        with (
            patch("elspeth.core.landscape.run_lifecycle_repository.generate_id", return_value=""),
            patch("elspeth.core.landscape.run_lifecycle_repository.canonical_json", side_effect=lambda _value: None),
            pytest.raises(LandscapeRecordError, match=r"record_readiness_check failed \(run_id=run-1\)"),
        ):
            repo.record_readiness_check(
                name="probe",
                collection="docs",
                reachable=True,
                count=1,
                message="ok",
                member_token=leader_token_for(db, "run-1").membership,
            )


class TestSha256HexValidator:
    """Pin the shape of the sha256-hex validator used by Tier-1 write guards."""

    def test_canonical_digest_is_accepted(self) -> None:
        """A real hashlib.sha256 hex digest passes validation."""
        import hashlib

        digest = hashlib.sha256(b"audit-anchor").hexdigest()
        assert is_valid_sha256_hex(digest)

    def test_all_zero_hex_is_accepted(self) -> None:
        """The conftest synthetic snapshot ('0' * 64) must pass — many tests rely on it."""
        assert is_valid_sha256_hex("0" * 64)

    def test_non_hex_string_is_rejected(self) -> None:
        """Non-hex characters fail even at the right length."""
        # 64 chars but with non-hex 'z' — rejected.
        assert not is_valid_sha256_hex("z" * 64)
        # The spec's example: a non-empty non-hex string that the old
        # ``.strip()`` guard would have admitted.
        assert not is_valid_sha256_hex("not-a-sha")

    def test_wrong_length_is_rejected(self) -> None:
        """60 chars of hex is still rejected — exact length required."""
        assert not is_valid_sha256_hex("a" * 60)
        assert not is_valid_sha256_hex("a" * 65)

    def test_uppercase_hex_is_rejected(self) -> None:
        """sha256 hexdigest is lowercase by contract; uppercase signals a bug."""
        assert not is_valid_sha256_hex("A" * 64)

    def test_empty_and_whitespace_rejected(self) -> None:
        assert not is_valid_sha256_hex("")
        assert not is_valid_sha256_hex(" " * 64)


class TestBeginRunOpenrouterCatalogSnapshotValidation:
    """Pin the write-side guard for ``openrouter_catalog_sha256``.

    The guard is the audit-trail integrity check: a non-empty but
    non-hex string must crash rather than corrupting the runs row.
    """

    def test_begin_run_rejects_non_hex_sha256(self) -> None:
        """A non-empty non-hex string passes ``.strip()`` but fails hex validation."""
        db = make_landscape_db()
        ops = DatabaseOps(db)
        repo = RunLifecycleRepository(db, ops, RunLoader())
        with pytest.raises(AuditIntegrityError, match="64 lowercase hex chars"):
            repo.begin_run(
                config={"pipeline": "test"},
                canonical_version="v1",
                run_id="bad-sha-run",
                openrouter_catalog_sha256="not-a-sha",
                openrouter_catalog_source="bundled",
            )

    def test_begin_run_rejects_none_sha256(self) -> None:
        """``None`` fails the ``type(...) is not str`` guard inside the validator."""
        db = make_landscape_db()
        ops = DatabaseOps(db)
        repo = RunLifecycleRepository(db, ops, RunLoader())
        with pytest.raises(AuditIntegrityError, match="64 lowercase hex chars"):
            repo.begin_run(
                config={"pipeline": "test"},
                canonical_version="v1",
                run_id="none-sha-run",
                openrouter_catalog_sha256=None,  # type: ignore[arg-type]
                openrouter_catalog_source="bundled",
            )


# ---------------------------------------------------------------------------
# Immutability backstop beneath the epoch fence + complete_run diagnosis order
# (ADR-030 §D / §H — slice 2 test campaign §4)
# ---------------------------------------------------------------------------


def _make_repo_with_token(*, run_id: str = "run-fenced") -> tuple[LandscapeDB, RunLifecycleRepository, CoordinationToken]:
    """Run + epoch-1 leader seat + the matching (CURRENT, VALID) token.

    ``begin_run`` mints the seat atomically with the runs row (uniformity
    rule); passing ``leader_worker_id`` lets the test construct the epoch-1
    token without a read-back — exactly what the engine does.
    """
    db = make_landscape_db()
    ops = DatabaseOps(db)
    repo = RunLifecycleRepository(db, ops, RunLoader())
    worker_id = f"worker:{run_id}:unit-fence"
    repo.begin_run(config={"key": "value"}, canonical_version="v1", run_id=run_id, leader_worker_id=worker_id)
    return db, repo, CoordinationToken(run_id=run_id, worker_id=worker_id, leader_epoch=1)


def _bump_seat_epoch(db: LandscapeDB, run_id: str) -> None:
    """The in-DB image of a takeover: depose the token holder by epoch bump."""
    from elspeth.core.landscape.schema import run_coordination_table

    with db.engine.begin() as conn:
        conn.execute(
            update(run_coordination_table)
            .where(run_coordination_table.c.run_id == run_id)
            .values(leader_epoch=run_coordination_table.c.leader_epoch + 1)
        )


class TestImmutabilityBackstopBeneathEpochFence:
    """ADR-030 §B.4 closing line: the epoch fence did NOT replace immutability.

    The durable backstop the design retains beneath the resume() entry guard
    (which now refuses terminal runs itself — the §H test-#1 flip): a
    perfectly-fenced caller holding a CURRENT, VALID token still cannot
    mutate a successful terminal run.
    """

    def test_update_run_status_from_completed_refused_even_with_current_epoch_token(self) -> None:
        _db, repo, token = _make_repo_with_token(run_id="run-immut-fenced")
        repo.complete_run(RunStatus.COMPLETED, coordination_token=token)

        # The token is still CURRENT (complete_run does not release the
        # seat), so the fence passes — the refusal below is the immutability
        # guard, not the fence.
        with pytest.raises(AuditIntegrityError, match=r"from COMPLETED .*immutable"):
            repo.update_run_status(RunStatus.FAILED, coordination_token=token)
        with pytest.raises(AuditIntegrityError, match="leadership"):
            repo.update_run_status(RunStatus.RUNNING, coordination_token=token)

        run = repo.get_run("run-immut-fenced")
        assert run is not None
        assert run.status == RunStatus.COMPLETED

    def test_update_run_status_immutable_success_target_still_refused_with_token(self) -> None:
        """Setting an immutable-success status via update_run_status stays refused
        (the :922-926 arm), token or no token — completed_at must be recorded
        via complete_run()."""
        _db, repo, token = _make_repo_with_token(run_id="run-immut-target")
        with pytest.raises(AuditIntegrityError, match="complete_run"):
            repo.update_run_status(RunStatus.COMPLETED, coordination_token=token)


class TestCompleteRunDiagnosisOrder:
    """§D rowcount-0 diagnosis order (design :316), pinned arm by arm:

    already-terminal ⇒ AuditIntegrityError (wins even over a stale fence);
    fence mismatch on a non-terminal run ⇒ RunLeadershipLostError;
    residual scheduler work ⇒ OrchestrationInvariantError.
    """

    def test_already_terminal_wins_over_fence_diagnosis(self) -> None:
        """A deposed leader finalizing an ALREADY-TERMINAL run gets the
        immutability diagnosis, not the coordination one — terminal
        diagnosis wins over fence diagnosis."""
        from elspeth.contracts.errors import RunLeadershipLostError

        db, repo, token = _make_repo_with_token(run_id="run-diag-terminal")
        repo.complete_run(RunStatus.COMPLETED, coordination_token=token)
        _bump_seat_epoch(db, "run-diag-terminal")  # token is now STALE

        with pytest.raises(AuditIntegrityError, match="already terminal") as exc_info:
            repo.complete_run(RunStatus.FAILED, coordination_token=token)
        assert not isinstance(exc_info.value, RunLeadershipLostError)

        run = repo.get_run("run-diag-terminal")
        assert run is not None
        assert run.status == RunStatus.COMPLETED, "the stale finalize mutated nothing"

    def test_fence_mismatch_on_non_terminal_run_is_leadership_lost(self) -> None:
        from elspeth.contracts.errors import RunLeadershipLostError

        db, repo, token = _make_repo_with_token(run_id="run-diag-fence")
        _bump_seat_epoch(db, "run-diag-fence")

        with pytest.raises(RunLeadershipLostError):
            repo.complete_run(RunStatus.COMPLETED, coordination_token=token)

        run = repo.get_run("run-diag-fence")
        assert run is not None
        assert run.status == RunStatus.RUNNING, "the refused finalize mutated nothing"

    def test_residual_work_with_valid_token_is_orchestration_invariant(self) -> None:
        """One READY journal row + a SUCCESS finalize under a VALID token ⇒
        the in-statement §D quiescence arm refuses (OrchestrationInvariantError)."""

        from elspeth.contracts.errors import OrchestrationInvariantError
        from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
        from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

        db, repo, token = _make_repo_with_token(run_id="run-diag-residual")
        factory = make_factory(db)
        source_node = register_test_node(factory.data_flow, "run-diag-residual", "src-1", node_type=NodeType.SOURCE)
        transform_node = register_test_node(factory.data_flow, "run-diag-residual", "t-1")
        row, journal_token = factory.data_flow.create_row_with_token(
            coordination_token=token,
            source_node_id=source_node,
            row_index=0,
            data={"id": 1},
            source_row_index=0,
            ingest_sequence=0,
        )
        TokenSchedulerRepository(db.engine).enqueue_ready(
            member_token=token.membership,
            token_id=journal_token.token_id,
            row_id=row.row_id,
            node_id=transform_node,
            step_index=1,
            ingest_sequence=0,
            row_payload_json=TokenSchedulerRepository.serialize_row_payload(
                PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True))
            ),
        )

        with pytest.raises(OrchestrationInvariantError, match="residual scheduler work"):
            repo.complete_run(RunStatus.COMPLETED, coordination_token=token)

        run = repo.get_run("run-diag-residual")
        assert run is not None
        assert run.status == RunStatus.RUNNING

    @pytest.mark.parametrize("success_status", [RunStatus.COMPLETED, RunStatus.COMPLETED_WITH_FAILURES, RunStatus.EMPTY])
    def test_token_without_outcome_or_work_refuses_every_success_stamp(self, success_status: RunStatus) -> None:
        """QR-4: a token with no completed outcome and NO scheduler work is invisible
        to journal quiescence; the undecided-token arm refuses the success stamp and
        names the token, while a FAILED stamp (resume's ceremony) still lands."""
        from datetime import UTC, datetime

        from elspeth.contracts.errors import OrchestrationInvariantError
        from elspeth.core.landscape.schema import token_outcomes_table

        run_id = f"run-qr4-{success_status.value}"
        db, repo, token = _make_repo_with_token(run_id=run_id)
        factory = make_factory(db)
        source_node = register_test_node(factory.data_flow, run_id, "src-1", node_type=NodeType.SOURCE)
        tokens = [
            factory.data_flow.create_row_with_token(
                coordination_token=token,
                source_node_id=source_node,
                row_index=index,
                data={"id": index},
                source_row_index=index,
                ingest_sequence=index,
            )[1]
            for index in range(2)
        ]
        decided, undecided = tokens
        with db.engine.begin() as conn:
            conn.execute(
                token_outcomes_table.insert().values(
                    outcome_id="outcome-qr4-decided",
                    run_id=run_id,
                    token_id=decided.token_id,
                    outcome="success",
                    path="default_flow",
                    completed=1,
                    recorded_at=datetime.now(UTC),
                )
            )

        with pytest.raises(OrchestrationInvariantError, match=r"1 token\(s\) have no completed terminal outcome") as refused:
            repo.complete_run(success_status, coordination_token=token)
        assert undecided.token_id in str(refused.value)
        assert decided.token_id not in str(refused.value)
        run = repo.get_run(run_id)
        assert run is not None
        assert run.status == RunStatus.RUNNING, "the refused stamp mutated nothing"

        assert repo.complete_run(RunStatus.FAILED, coordination_token=token).status is RunStatus.FAILED

    def test_every_token_decided_without_work_stamps_success(self) -> None:
        """QR-4 negative control: every token carries a completed outcome and no work
        remains — the undecided-token arm admits the success stamp."""
        from datetime import UTC, datetime

        from elspeth.core.landscape.schema import token_outcomes_table

        run_id = "run-qr4-all-decided"
        db, repo, token = _make_repo_with_token(run_id=run_id)
        factory = make_factory(db)
        source_node = register_test_node(factory.data_flow, run_id, "src-1", node_type=NodeType.SOURCE)
        _row, only = factory.data_flow.create_row_with_token(
            coordination_token=token,
            source_node_id=source_node,
            row_index=0,
            data={"id": 0},
            source_row_index=0,
            ingest_sequence=0,
        )
        with db.engine.begin() as conn:
            conn.execute(
                token_outcomes_table.insert().values(
                    outcome_id="outcome-qr4-only",
                    run_id=run_id,
                    token_id=only.token_id,
                    outcome="success",
                    path="default_flow",
                    completed=1,
                    recorded_at=datetime.now(UTC),
                )
            )

        assert repo.complete_run(RunStatus.COMPLETED, coordination_token=token).status is RunStatus.COMPLETED
