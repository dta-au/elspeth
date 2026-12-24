"""Checked payload digest writes and their decisions in a caller-owned transaction."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from uuid import uuid4

from sqlalchemy.engine import Connection

from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import PayloadAuditEventKind, PayloadDigestState, payload_audit_events_table, payload_digests_table
from elspeth.core.payload_ledger.binding import recheck_payload_binding


class PayloadTransitionError(PayloadLedgerError):
    """The transition inputs, digest write or decision did not meet the ledger contract."""


@dataclass(frozen=True, slots=True)
class DigestVersion:
    """The state and incarnation a writer expects to replace."""

    state: PayloadDigestState
    incarnation: int

    def __post_init__(self) -> None:
        if not isinstance(self.state, PayloadDigestState) or type(self.incarnation) is not int or self.incarnation < 1:
            raise PayloadTransitionError("invalid payload digest version")


def _validate_text(field: str, value: str, limit: int) -> None:
    if type(value) is not str or not 1 <= len(value) <= limit or "\x00" in value:
        raise PayloadTransitionError(f"invalid payload {field}")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise PayloadTransitionError(f"invalid payload {field}") from exc


def transition_digest(
    conn: Connection,
    binding: PayloadBinding,
    *,
    sha256: str,
    expected: DigestVersion | None,
    state: PayloadDigestState,
    byte_receipt: str | None,
    protection_hint: int,
    operation_id: str,
    actor_id: str,
) -> DigestVersion:
    """Apply one exact write and record its decision. An absent expectation requests an insert.

    The caller supplies authority and owns commit. A savepoint keeps the pair
    atomic even if the caller handles an audit failure inside the transaction.
    """
    if not isinstance(binding, PayloadBinding):
        raise PayloadTransitionError("expected a payload binding")
    if expected is not None and not isinstance(expected, DigestVersion):
        raise PayloadTransitionError("expected a payload digest version")
    if not isinstance(state, PayloadDigestState):
        raise PayloadTransitionError("expected a payload digest state")
    # SQL and JSON must record the same scalar values and types.
    if byte_receipt is not None:
        _validate_text("byte receipt", byte_receipt, 64)
    if type(protection_hint) is not int or protection_hint not in (0, 1):
        raise PayloadTransitionError("invalid payload protection hint")
    if type(sha256) is not str or re.fullmatch(r"[0-9a-f]{64}", sha256) is None:
        raise PayloadTransitionError("invalid payload digest")
    _validate_text("operation_id", operation_id, 128)
    _validate_text("actor_id", actor_id, 128)

    recheck_payload_binding(conn, binding)
    if state is PayloadDigestState.DELETING or (expected is not None and expected.state is PayloadDigestState.DELETING):
        raise PayloadTransitionError("payload reservation requires an epoch")
    if expected is None:
        if state is not PayloadDigestState.ACTIVE or byte_receipt is not None:
            raise PayloadTransitionError("a new payload digest must be ACTIVE with an empty receipt")
        version = DigestVersion(state, 1)
    elif expected.state is PayloadDigestState.DELETED and state is PayloadDigestState.ACTIVE:
        version = DigestVersion(state, expected.incarnation + 1)
    else:
        version = DigestVersion(state, expected.incarnation)

    with conn.begin_nested():
        if expected is None:
            # INSERT rowcount is driver-dependent. Count the returned keys instead.
            inserted = conn.execute(
                payload_digests_table.insert()
                .values(
                    namespace=binding.namespace,
                    sha256=sha256,
                    state=version.state,
                    incarnation=version.incarnation,
                    byte_receipt=byte_receipt,
                    protection_hint=protection_hint,
                )
                .returning(payload_digests_table.c.namespace, payload_digests_table.c.sha256)
            ).all()
            if len(inserted) != 1:
                raise PayloadTransitionError("payload transition requires exactly one matching digest")
        else:
            result = conn.execute(
                payload_digests_table.update()
                .where(
                    payload_digests_table.c.namespace == binding.namespace,
                    payload_digests_table.c.sha256 == sha256,
                    payload_digests_table.c.state == expected.state,
                    payload_digests_table.c.incarnation == expected.incarnation,
                )
                .values(
                    state=version.state,
                    incarnation=version.incarnation,
                    byte_receipt=byte_receipt,
                    protection_hint=protection_hint,
                )
            )
            if result.rowcount != 1:
                raise PayloadTransitionError("payload transition requires exactly one matching digest")
        evidence = json.dumps(
            {
                "prior_state": expected.state if expected is not None else None,
                "prior_incarnation": expected.incarnation if expected is not None else None,
                "state": version.state,
                "incarnation": version.incarnation,
                "byte_receipt": byte_receipt,
                "protection_hint": protection_hint,
            },
            sort_keys=True,
        )
        event_id = uuid4().hex
        decision = conn.execute(
            payload_audit_events_table.insert()
            .values(
                event_id=event_id,
                namespace=binding.namespace,
                sha256=sha256,
                event_kind=PayloadAuditEventKind.DECISION,
                operation_id=operation_id,
                actor_id=actor_id,
                recorded_at=read_landscape_decision_time(conn),
                evidence_json=evidence,
            )
            .returning(payload_audit_events_table.c.event_id)
        )
        decision_ids = decision.scalars().all()
        if len(decision_ids) != 1 or decision_ids[0] != event_id:
            raise PayloadTransitionError("payload transition requires exactly one decision")
    return version
