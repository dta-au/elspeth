"""Focused lifecycle wiring tests for post-run audit export resources."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock, call, create_autospec, patch

import pytest

from elspeth.contracts.audit_export import AuditExportContentStoreResolver
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import RunMode
from elspeth.core.landscape.run_lifecycle_repository import RunLifecycleRepository
from elspeth.engine.orchestrator.core import Orchestrator
from elspeth.engine.orchestrator.run_lifecycle import ExecuteRun, InitializeDatabasePhase, RunLifecycleCoordinator
from tests.fixtures.landscape import make_landscape_db
from tests.fixtures.stores import MockPayloadStore


def test_execute_export_phase_forwards_explicit_payload_and_content_stores() -> None:
    payload_store = object()
    content_store = object()
    content_store_resolver = AuditExportContentStoreResolver()
    settings = SimpleNamespace(
        landscape=SimpleNamespace(export=SimpleNamespace(sink="archive", format="json")),
    )
    factory = SimpleNamespace(run_lifecycle=SimpleNamespace(set_export_status=lambda *_args, **_kwargs: None))
    binding = object()
    admission = object()
    coordinator = object.__new__(RunLifecycleCoordinator)
    coordinator._db = object()
    coordinator._events = SimpleNamespace(emit=lambda *_args, **_kwargs: None)
    coordinator._ceremony = SimpleNamespace(
        emit_telemetry=lambda *_args, **_kwargs: None,
        emit_phase_error=lambda *_args, **_kwargs: None,
    )

    with (
        patch(
            "elspeth.engine.orchestrator.run_lifecycle.prepare_audit_export_binding",
            return_value=(binding, admission),
        ),
        patch("elspeth.engine.orchestrator.run_lifecycle._validate_audit_export_binding_provenance"),
        patch("elspeth.engine.orchestrator.run_lifecycle.export_landscape") as export,
    ):
        coordinator.execute_export_phase(
            factory,
            "run-1",
            settings,
            lambda _name: binding,
            payload_store=payload_store,
            audit_export_content_store=content_store,
            audit_export_content_store_resolver=content_store_resolver,
            worker_id="worker:run-1:unique",
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker:run-1:unique", leader_epoch=1),
        )

    assert export.call_args.kwargs["payload_store"] is payload_store
    assert export.call_args.kwargs["audit_export_content_store"] is content_store
    assert export.call_args.kwargs["audit_export_content_store_resolver"] is content_store_resolver
    assert export.call_args.kwargs["worker_id"] == "worker:run-1:unique"


class _DatabasePhaseReached(Exception):
    """Sentinel: the DATABASE phase seam was invoked."""


def _export_enabled_settings() -> SimpleNamespace:
    return SimpleNamespace(run_mode=RunMode.LIVE, replay_from=None, landscape=SimpleNamespace(export=SimpleNamespace(enabled=True)))


_EXPORT_RESOURCES: dict[str, object] = {
    "sink_factory": lambda _name: object(),
    "audit_export_content_store": object(),
    "audit_export_content_store_resolver": AuditExportContentStoreResolver(),
}


@pytest.mark.parametrize(
    ("omitted", "match"),
    [
        ("sink_factory", "no sink_factory was provided"),
        ("audit_export_content_store", "no audit_export_content_store was provided"),
        ("audit_export_content_store_resolver", "no audit_export_content_store_resolver was provided"),
    ],
)
def test_run_validates_export_resources_before_any_irreversible_work(omitted: str, match: str) -> None:
    """elspeth-749e75a59b: export-enabled runs must fail fast on missing export
    resources BEFORE the run is bootstrapped, processed, finalized, its
    checkpoints deleted, or its leader seat released — not after."""
    initialize_database_phase = Mock(spec=InitializeDatabasePhase, side_effect=_DatabasePhaseReached)
    execute_run = Mock(spec=ExecuteRun, side_effect=AssertionError("run body must never start"))
    resources = dict(_EXPORT_RESOURCES)
    resources[omitted] = None

    with (
        make_landscape_db() as db,
        patch("elspeth.engine.orchestrator.run_lifecycle.prepare_for_run"),
        pytest.raises(ValueError, match=match),
    ):
        Orchestrator(db)._run_lifecycle.run(
            SimpleNamespace(config={}),
            SimpleNamespace(),
            _export_enabled_settings(),
            payload_store=MockPayloadStore(),
            openrouter_catalog_sha256="catalog-sha",
            openrouter_catalog_source="catalog-source",
            initialize_database_phase=initialize_database_phase,
            execute_run=execute_run,
            check_coordination_latch=None,
            stop_cause=None,
            **resources,  # type: ignore[arg-type]
        )

    initialize_database_phase.assert_not_called()
    execute_run.assert_not_called()


def test_run_with_export_disabled_does_not_require_export_resources() -> None:
    """Control: export-disabled runs keep working without export resources
    (validation stays scoped to export-enabled runs)."""
    initialize_database_phase = Mock(spec=InitializeDatabasePhase, side_effect=_DatabasePhaseReached)
    execute_run = Mock(spec=ExecuteRun, side_effect=AssertionError("run body must never start"))
    settings = SimpleNamespace(run_mode=RunMode.LIVE, replay_from=None, landscape=SimpleNamespace(export=SimpleNamespace(enabled=False)))

    with (
        make_landscape_db() as db,
        patch("elspeth.engine.orchestrator.run_lifecycle.prepare_for_run"),
        pytest.raises(_DatabasePhaseReached),
    ):
        Orchestrator(db)._run_lifecycle.run(
            SimpleNamespace(config={}),
            SimpleNamespace(),
            settings,
            payload_store=MockPayloadStore(),
            openrouter_catalog_sha256="catalog-sha",
            openrouter_catalog_source="catalog-source",
            initialize_database_phase=initialize_database_phase,
            execute_run=execute_run,
            check_coordination_latch=None,
            stop_cause=None,
        )

    initialize_database_phase.assert_called_once()


def test_run_creation_links_launch_and_worker_secret_occurrences() -> None:
    run_lifecycle = create_autospec(RunLifecycleRepository, instance=True)
    factory = SimpleNamespace(run_lifecycle=run_lifecycle)
    token = CoordinationToken(run_id="run-1", worker_id="worker:run-1:unique", leader_epoch=1)

    RunLifecycleCoordinator._link_secret_occurrence(
        factory,
        ("web-launch-access", "web-worker-access"),
        coordination_token=token,
    )

    assert run_lifecycle.link_secret_occurrence.call_args_list == [
        call("web-launch-access", coordination_token=token),
        call("web-worker-access", coordination_token=token),
    ]
