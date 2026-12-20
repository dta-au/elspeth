"""Preview and retire eligible Landscape payload associations in an enrolled deployment.

A request names the deployment and a positive whole number of retention days. The ledger selects work,
including any unfinished closures. A preview never confers authority to delete.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from threading import Event

from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import effects
from elspeth.core.payload_ledger.activation import ActivationTarget, ActiveDeployment
from elspeth.core.payload_ledger.arbitration import arbitrate
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.discovery import PurgeCursor, PurgeProjection, preview_purge
from elspeth.core.payload_ledger.executor import PurgePass, PurgePolicy, PurgeQualification, execute_purge_pass
from elspeth.core.payload_ledger.liveness import LockMode
from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
from elspeth.core.payload_ledger.supervision import LocalSupervisor
from elspeth.core.payload_store import FilesystemPayloadStore

_LOCAL = RunPayloadPolicy.for_storage(shared=False)
_POLICY = PurgePolicy(
    arbitration=_LOCAL.limits,
    page_size=100,
    max_pages=80,
    batch_seconds=_LOCAL.operation_seconds,
    disposition_seconds=_LOCAL.operation_seconds,
    disposition_attempts=3,
)


class PurgeManager:
    """One already opened deployment. Keep the operator launch lease through DB close."""

    def __init__(self, db: LandscapeDB, payload_store: FilesystemPayloadStore) -> None:
        if not isinstance(db, LandscapeDB) or not isinstance(payload_store, FilesystemPayloadStore):
            raise PayloadBindingError("Expected a Landscape and a local filesystem store")
        self._db = db
        self._root = payload_store.base_path

    def _admit(self, active: ActiveDeployment, retention_days: int) -> tuple[PayloadBinding, datetime]:
        if not isinstance(active, ActiveDeployment) or type(retention_days) is not int or retention_days < 1:
            raise PayloadBindingError("Expected an enrolled deployment and a positive retention period in whole days")
        require_no_active_transaction(self._db.engine)
        active.require_payload_root(self._root)
        active.require_open_database(self._db)
        binding = require_ready_payload_root(self._db, self._root)
        active.require_binding(binding)
        with self._db.read_only_connection() as conn:
            now = read_landscape_decision_time(conn)
        try:
            cutoff = now - timedelta(days=retention_days)
        except OverflowError as exc:
            raise PayloadLedgerError("Retention period is outside the supported calendar") from exc
        return binding, cutoff

    def preview(self, *, active: ActiveDeployment, retention_days: int) -> PurgeProjection:
        """Keep target.launch(inspect_only=True) open through the inspection DB close."""
        if type(active) is not ActiveDeployment:
            raise PayloadBindingError("Expected an enrolled deployment for inspection")
        active.require_inspection()
        binding, cutoff = self._admit(active, retention_days)
        return preview_purge(self._db, binding, cutoff=cutoff, cursor=PurgeCursor(), limit=_POLICY.page_size)

    def purge_payloads(
        self,
        *,
        target: ActivationTarget,
        retention_days: int,
        actor_id: str,
        stop: Event | None = None,
        supervisor: LocalSupervisor | None = None,
    ) -> PurgePass:
        """Retire from one fixed DB cutoff. Only confirmed receipts count toward completion."""
        if type(actor_id) is not str or not 1 <= len(actor_id) <= 128 or "\x00" in actor_id:
            raise PayloadLedgerError("Expected a purge actor")
        if not isinstance(target, ActivationTarget):
            raise PayloadBindingError("Expected an enrolled deployment")
        with target.launch() as active:
            binding, cutoff = self._admit(active, retention_days)
            activation_id = active.activation_id
            with arbitrate(
                self._db, binding, LockMode.EXCLUSIVE, limits=_POLICY.arbitration, deadline=_LOCAL.deadline(), owner_id=actor_id
            ) as scope:
                mount = effects.observe_mount(scope)
            if supervisor is not None and (
                type(supervisor) is not LocalSupervisor or not supervisor.matches(binding=binding, activation_id=activation_id, mount=mount)
            ):
                raise PayloadBindingError("The supervisor does not match this activated store")
            qualification = PurgeQualification(
                db=self._db,
                binding=binding,
                storage=effects.StorageProfile.LOCAL,
                mount=mount,
                activation_id=activation_id,
                supervisor=supervisor,
            )
            return execute_purge_pass(
                self._db, binding, cutoff=cutoff, actor_id=actor_id, policy=_POLICY, qualification=qualification, max_batches=10, stop=stop
            )
