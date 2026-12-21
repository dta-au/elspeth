"""Real staged and activated payloads for run tests."""

from dataclasses import replace
from pathlib import Path

from elspeth.contracts.hashing import CANONICAL_VERSION
from elspeth.contracts.payload_admission import RunPayloadAdmission
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.runtime import RunPayloadContext, RunPayloadStore
from tests.fixtures.landscape import leader_token_for, make_factory


def reserve_run_payload(db: LandscapeDB, root: Path, run_id: str, *, cancellation_id: str | None = None) -> RunPayloadAdmission:
    """Stage one empty run manifest. Reuse the returned request for an exact retry."""
    admission = RunPayloadContext.stage(db, root=root, run_id=run_id).admission
    if cancellation_id is None:
        return admission
    return replace(admission, mode=PayloadRunMode.CANCELLED, cancellation_id=cancellation_id)


def active_run_payload(
    db: LandscapeDB,
    root: Path,
    run_id: str,
    *,
    leader_worker_id: str | None = None,
    dependencies: PayloadDependencyPlan | None = None,
) -> RunPayloadStore:
    """Admit one run and return its current leader's payload store."""
    stage = RunPayloadContext.stage(db, root=root, run_id=run_id)
    make_factory(db, payload_store=stage.store).run_lifecycle.begin_run(
        {},
        CANONICAL_VERSION,
        run_id=run_id,
        leader_worker_id=leader_worker_id,
        payload_admission=stage.admission,
        openrouter_catalog_sha256="0" * 64,
        openrouter_catalog_source="bundled",
    )
    return stage.activate(token=leader_token_for(db, run_id), dependencies=dependencies)
