"""Checked payload digest writes and their decisions in a caller-owned transaction."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from uuid import uuid4

from sqlalchemy.engine import Connection

from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import PayloadAuditEventKind, PayloadDigestState, payload_audit_events_table, payload_digests_table
from elspeth.core.payload_ledger.binding import PayloadBinding, PayloadLedgerError, recheck_payload_binding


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
    # SQL and JSON must record the same scalar values and types.
    if byte_receipt is not None and (type(byte_receipt) is not str or not 1 <= len(byte_receipt) <= 64 or "\x00" in byte_receipt):
        raise PayloadTransitionError("invalid payload byte receipt")
    if type(protection_hint) is not int or protection_hint not in (0, 1):
        raise PayloadTransitionError("invalid payload protection hint")
    if type(sha256) is not str or re.fullmatch(r"[0-9a-f]{64}", sha256) is None:
        raise PayloadTransitionError("invalid payload digest")
    for field, value in (("operation_id", operation_id), ("actor_id", actor_id)):
        if type(value) is not str or not 1 <= len(value) <= 128 or "\x00" in value:
            raise PayloadTransitionError(f"invalid payload {field}")

    recheck_payload_binding(conn, binding)
    if expected is not None and not isinstance(expected, DigestVersion):
        raise PayloadTransitionError("expected a payload digest version")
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
            result = conn.execute(
                payload_digests_table.insert().values(
                    namespace=binding.namespace,
                    sha256=sha256,
                    state=version.state,
                    incarnation=version.incarnation,
                    byte_receipt=byte_receipt,
                    protection_hint=protection_hint,
                )
            )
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
        decision = conn.execute(
            payload_audit_events_table.insert().values(
                event_id=uuid4().hex,
                namespace=binding.namespace,
                sha256=sha256,
                event_kind=PayloadAuditEventKind.DECISION,
                operation_id=operation_id,
                actor_id=actor_id,
                recorded_at=read_landscape_decision_time(conn),
                evidence_json=evidence,
            )
        )
        if decision.rowcount != 1:
            raise PayloadTransitionError("payload transition requires exactly one decision")
    return version
