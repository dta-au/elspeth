"""Preview and retire eligible Landscape payload associations in an enrolled deployment.

A request names the deployment and retention period. The ledger selects work,
including any unfinished closures. A preview never confers authority to delete.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from threading import Event

from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import effects
from elspeth.core.payload_ledger.activation import ActivationTarget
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

    @contextmanager
    def _admit(self, target: ActivationTarget, retention_days: int) -> Iterator[tuple[PayloadBinding, str, datetime]]:
        if not isinstance(target, ActivationTarget) or type(retention_days) is not int or retention_days < 0:
            raise PayloadBindingError("Expected an enrolled deployment and a non-negative retention period")
        require_no_active_transaction(self._db.engine)
        with target.launch() as active:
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
            yield binding, active.activation_id, cutoff

    def preview(self, *, target: ActivationTarget, retention_days: int) -> PurgeProjection:
        """Return a bounded snapshot of eligible associations and pending work."""
        with self._admit(target, retention_days) as (binding, _, cutoff):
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
        with self._admit(target, retention_days) as (binding, activation_id, cutoff):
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
