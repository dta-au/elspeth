"""Authority proofs that live no longer than one fenced write transaction.

One scope is opened for a transaction whose fence statement has succeeded: by
the member fence verifier itself, by the leader's transaction context, and in
any other transaction of a leader by the first user that finds the leader
deadline this transaction issued. Code that has locked and checked the rows
behind an authority may keep that proof in the scope, and a later step of the
same transaction may reuse it. The leader's context keeps its own fence there
for the steps that compose into it. The scope belongs to that transaction
object alone, so a proof never reaches another transaction, and a statement
that could change a proven row
empties the scope, so a proof never outlives its facts. A transaction that no
fence verifier has checked has no scope, and nothing is kept for it.

Only SQLAlchemy Core statements are observed. Raw driver SQL must not write a
watched table inside a fenced transaction.
"""

from __future__ import annotations

from collections.abc import Hashable
from threading import Lock
from weakref import WeakKeyDictionary

from sqlalchemy import Table, event
from sqlalchemy.engine import Connection, RootTransaction
from sqlalchemy.sql.dml import UpdateBase
from sqlalchemy.sql.expression import ReleaseSavepointClause, SavepointClause
from sqlalchemy.sql.functions import FunctionElement
from sqlalchemy.sql.selectable import SelectBase

from elspeth.core.landscape.schema import (
    payload_namespaces_table,
    payload_store_identity_table,
    run_coordination_table,
    run_start_admissions_table,
    run_workers_table,
    runs_table,
    token_work_items_table,
)

# Every table an authority proof reads. A write to any of them ends the proof.
PROVEN_TABLES: frozenset[Table] = frozenset(
    {
        run_coordination_table,
        run_workers_table,
        runs_table,
        run_start_admissions_table,
        token_work_items_table,
        payload_namespaces_table,
        payload_store_identity_table,
    }
)


_SCOPES: WeakKeyDictionary[RootTransaction, dict[Hashable, object]] = WeakKeyDictionary()
_LOCK = Lock()


def _scope(conn: Connection) -> dict[Hashable, object] | None:
    transaction = conn.get_transaction()
    if transaction is None or not transaction.is_active:
        return None
    return _SCOPES[transaction] if transaction in _SCOPES else None


def _observe(conn: Connection, clauseelement: object, multiparams: object, params: object, execution_options: object) -> None:
    proofs = _scope(conn)
    if not proofs:
        return
    # Reads and savepoint bookkeeping change no row. A rollback to a savepoint
    # releases the row locks taken inside it, so it ends every proof as well.
    if isinstance(clauseelement, (SelectBase, FunctionElement, SavepointClause, ReleaseSavepointClause)):
        return
    if isinstance(clauseelement, UpdateBase):
        # A leader publishing its row and initial queue image does not
        # depend on an item lease. Keep only proofs with an explicit set
        # of dependencies that excludes the table being written.
        for key, tables in tuple(proofs.items()):
            watched = tables if isinstance(tables, frozenset) else PROVEN_TABLES
            if clauseelement.table in watched:
                del proofs[key]
        return
    proofs.clear()


def open_fenced_proofs(conn: Connection) -> dict[Hashable, object]:
    """Open the proof scope of this transaction. The caller has evidence that its fence statement succeeded."""
    transaction = conn.get_transaction()
    if transaction is None or not transaction.is_active:
        raise RuntimeError("A proof scope requires the fenced transaction")
    with _LOCK:
        if not event.contains(conn.engine, "before_execute", _observe):
            event.listen(conn.engine, "before_execute", _observe)
        if transaction not in _SCOPES:
            _SCOPES[transaction] = {}
        return _SCOPES[transaction]


def proofs_on(conn: Connection) -> dict[Hashable, object] | None:
    """The live scope of this exact transaction, or None when no fence verifier has opened one."""
    return _scope(conn)
