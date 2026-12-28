"""Register a preparer's inputs for a later, independent CLI run."""

from elspeth.contracts.coordination import CoordinationToken, mint_worker_id
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.hashing import CANONICAL_VERSION
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.payload_ledger.runtime import RunPayloadContext
from elspeth.engine.orchestrator import prepare_for_run
from elspeth.plugins.llm.model_catalog import read_openrouter_catalog_snapshot_id


def register_inputs(stage: RunPayloadContext, *, example: str) -> None:
    """Commit the verified input roles at admission. Preparation processes no rows."""
    prepare_for_run()
    catalog, source = read_openrouter_catalog_snapshot_id()
    factory = RecorderFactory(stage.db, payload_store=stage.store)
    worker = mint_worker_id(stage.run_id)
    factory.run_lifecycle.begin_run(
        config={"prepare_inputs": example},
        canonical_version=CANONICAL_VERSION,
        run_id=stage.run_id,
        leader_worker_id=worker,
        payload_admission=stage.admission,
        payload_policy=stage.store.policy,
        openrouter_catalog_sha256=catalog,
        openrouter_catalog_source=source,
    )
    leader = CoordinationToken(run_id=stage.run_id, worker_id=worker, leader_epoch=1)
    factory.run_lifecycle.complete_run(RunStatus.EMPTY, coordination_token=leader)
    factory.run_coordination.release_seat(token=leader)
