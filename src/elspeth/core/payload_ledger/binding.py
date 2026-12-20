"""The payload store binding value and its recheck.

A :class:`PayloadBinding` names the exact READY registration a payload root was
verified against: the Landscape store ID, the namespace, the root ID recorded in
the root's identity record, and the resolved path the root was verified at.

A binding value is never authority on its own. It is a claim that was true
when provisioning returned it. Every ledger transaction that relies on it
calls :func:`recheck_payload_binding` inside its own write transaction, which
reads the store identity and namespace row from the database under namespace
arbitration and refuses unless they still match. No code path may accept a
binding value as authority without that recheck.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.engine import Connection
from sqlalchemy.exc import MultipleResultsFound

from elspeth.core.landscape.database import WRITE_INTENT_OPTION
from elspeth.core.landscape.schema import (
    SQLITE_SCHEMA_EPOCH,
    PayloadProvisioningState,
    payload_namespaces_table,
    payload_store_identity_table,
)

_SUPPORTED_DIALECTS = frozenset({"sqlite", "postgresql"})


class PayloadLedgerError(Exception):
    """Base class for payload ledger refusals."""


class PayloadBindingError(PayloadLedgerError):
    """The payload root and the Landscape registration do not bind exactly."""


class PayloadIdentityCorruptError(PayloadLedgerError):
    """An identity record or its registration is outside the stored format."""


def _read_store_id(conn: Connection) -> str | None:
    try:
        store = conn.execute(select(payload_store_identity_table.c.singleton_id, payload_store_identity_table.c.store_id)).one_or_none()
    except MultipleResultsFound as exc:
        raise PayloadIdentityCorruptError("the Landscape has multiple payload store identity rows") from exc
    if store is None:
        return None
    store_id = store.store_id
    if store.singleton_id != 1 or not isinstance(store_id, str) or re.fullmatch(r"[0-9a-f]{32}", store_id) is None:
        raise PayloadIdentityCorruptError("the Landscape payload store identity row is invalid")
    return store_id


@dataclass(frozen=True, slots=True)
class PayloadBinding:
    """An exact READY binding of one payload root. Grants nothing by itself."""

    store_id: str
    namespace: str
    root_id: str
    root: Path


def recheck_payload_binding(conn: Connection, binding: PayloadBinding) -> None:
    """Refuse unless ``binding`` is the exact READY registration, read under arbitration.

    Call inside the caller's write transaction, before any ledger mutation. The
    connection must carry the write intent that :func:`begin_write` sets and be
    inside its transaction: on SQLite that transaction began with ``BEGIN
    IMMEDIATE`` and holds the database write lock, which is namespace
    arbitration there. On PostgreSQL the namespace row is locked with
    ``SELECT ... FOR UPDATE`` for the rest of the caller's transaction.
    """
    if not isinstance(binding, PayloadBinding):
        raise PayloadBindingError("expected a payload binding")
    if conn.dialect.name not in _SUPPORTED_DIALECTS:
        raise PayloadBindingError(f"payload binding recheck is unsupported for backend {conn.dialect.name!r}")
    options = conn.get_execution_options()
    if WRITE_INTENT_OPTION not in options or options[WRITE_INTENT_OPTION] is not True or not conn.in_transaction():
        raise PayloadBindingError("payload binding recheck requires the caller's write transaction")
    try:
        namespace = conn.execute(
            select(
                payload_namespaces_table.c.store_id,
                payload_namespaces_table.c.root_id,
                payload_namespaces_table.c.state,
                payload_namespaces_table.c.schema_epoch,
            )
            .where(payload_namespaces_table.c.namespace == binding.namespace)
            .with_for_update()
        ).one_or_none()
    except MultipleResultsFound as exc:
        raise PayloadBindingError("the Landscape has multiple rows for the payload binding namespace") from exc
    store_id = _read_store_id(conn)
    if (
        namespace is None
        or namespace.state != PayloadProvisioningState.READY
        or namespace.schema_epoch != SQLITE_SCHEMA_EPOCH
        or namespace.store_id != binding.store_id
        or namespace.root_id != binding.root_id
        or store_id != binding.store_id
    ):
        raise PayloadBindingError(f"payload namespace {binding.namespace!r} is not bound READY to this store and root")
