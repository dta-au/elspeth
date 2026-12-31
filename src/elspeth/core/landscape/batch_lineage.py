"""Durable retry lineage for aggregation batches.

A crash-interrupted or FAILED flush is retried on a NEW batch linked to the
dead original through ``batches.retry_of_batch_id`` (one-to-one, same-run,
same-node; see ``BatchRepository.retry_batch``). The members' live BUFFERED
``token_outcomes`` rows deliberately keep the ORIGINAL acceptance batch_id —
audit history is immutable, and a second live BUFFERED acceptance in the
same aggregation is corruption — so any consumer proving "this member is
buffered into this batch" must accept the whole durable retry chain, not only
the completing batch id. A token that a passthrough aggregation released can
carry a further acceptance row in a later aggregation; that row belongs to
the later node's lineage, never to this one.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sqlalchemy import and_, exists, select
from sqlalchemy.engine import Connection, Row
from sqlalchemy.sql import ColumnElement, Executable

from elspeth.contracts import BatchStatus
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.index_use import checked_only
from elspeth.core.landscape.schema import batch_members_table, batches_table, transform_errors_table


def batch_retry_lineage_ids_on(
    conn: Connection,
    *,
    batch_id: str,
    run_id: str,
    aggregation_node_id: str,
    retry_of_batch_id: str | None,
) -> tuple[str, ...]:
    """Read the validated retry chain on the receipt writer's fenced connection."""
    lineage = [batch_id]
    ancestor_id = retry_of_batch_id
    while ancestor_id is not None:
        if ancestor_id in lineage:
            raise AuditIntegrityError(
                f"aggregation batch {batch_id!r} has a cyclic retry lineage at ancestor {ancestor_id!r} — audit corruption"
            )
        ancestor = conn.execute(
            select(
                batches_table.c.run_id,
                batches_table.c.aggregation_node_id,
                batches_table.c.retry_of_batch_id,
            ).where(batches_table.c.batch_id == ancestor_id)
        ).one_or_none()
        if ancestor is None or ancestor.run_id != run_id or ancestor.aggregation_node_id != aggregation_node_id:
            raise AuditIntegrityError(
                f"aggregation batch {batch_id!r} has a missing, foreign, or wrong-node retry ancestor {ancestor_id!r}"
            )
        lineage.append(ancestor_id)
        ancestor_id = ancestor.retry_of_batch_id
    return tuple(lineage)


def batch_retry_lineage_ids(
    execute_fetchone: Callable[[Executable], Row[Any] | None],
    *,
    batch_id: str,
    run_id: str,
    aggregation_node_id: str,
    retry_of_batch_id: str | None,
) -> tuple[str, ...]:
    """Return ``batch_id`` plus every retried ancestor, newest first.

    Every ancestor must exist, belong to the same run, and belong to the same
    aggregation node — a lineage that crosses runs or nodes is audit
    corruption, as is a cycle.

    Args:
        execute_fetchone: Executes one SELECT on the caller's connection (the
            receipt writer passes its locked transaction; restore readers pass
            their read-only ops seam).
        batch_id: The completing/receipt batch.
        run_id: The batch's run.
        aggregation_node_id: The batch's aggregation node.
        retry_of_batch_id: The completing batch's direct retry parent
            (``None`` for a first-attempt batch).

    Raises:
        AuditIntegrityError: On a missing, foreign, wrong-node, or cyclic
            ancestor.
    """
    lineage = [batch_id]
    ancestor_id = retry_of_batch_id
    while ancestor_id is not None:
        if ancestor_id in lineage:
            raise AuditIntegrityError(
                f"aggregation batch {batch_id!r} has a cyclic retry lineage at ancestor {ancestor_id!r} — audit corruption"
            )
        ancestor = execute_fetchone(
            select(
                batches_table.c.run_id,
                batches_table.c.aggregation_node_id,
                batches_table.c.retry_of_batch_id,
            ).where(batches_table.c.batch_id == ancestor_id)
        )
        if ancestor is None or ancestor.run_id != run_id or ancestor.aggregation_node_id != aggregation_node_id:
            raise AuditIntegrityError(
                f"aggregation batch {batch_id!r} has a missing, foreign, or wrong-node retry ancestor {ancestor_id!r}"
            )
        lineage.append(ancestor_id)
        ancestor_id = ancestor.retry_of_batch_id
    return tuple(lineage)


def recorded_failure_verdict_condition() -> ColumnElement[bool]:
    """The ONE predicate for "this batch's FAILED verdict is recorded and final".

    Correlated against the enclosing query's ``batches`` row. A batch
    transform that returned ``TransformResult.error`` records its verdict
    atomically (``ExecutionRepository.complete_aggregation_failure``): the
    batch FAILED plus one ``transform_errors`` row per member at the batch's
    aggregation node. That verdict is final — resume completes its disposition
    and never re-invokes the plugin — so such a batch is never retried.

    A batch is FAILED without a verdict only when its flush died before the
    verdict committed (the plugin raised, or resume found it EXECUTING): no
    ``transform_errors`` row exists for its members at the node, and resume
    retries it. A retried batch copies its members into the retry, so once a
    retry of such a batch records the verdict, the dead ancestor shares the
    members' rows; "has no retry" keeps the ancestor out — the verdict belongs
    to the end of the chain only.

    Consumers: ``BatchRepository.get_incomplete_batches`` excludes these
    batches (nothing to retry), and
    ``BarrierRestoreReadModel.list_recorded_aggregation_failures`` selects
    them (their still-BLOCKED members to disposition).
    """
    retry = batches_table.alias("verdict_retry")
    return and_(
        batches_table.c.status == BatchStatus.FAILED.value,
        ~exists().where(
            retry.c.run_id == batches_table.c.run_id,
            retry.c.retry_of_batch_id == batches_table.c.batch_id,
        ),
        exists().where(
            batch_members_table.c.batch_id == batches_table.c.batch_id,
            batch_members_table.c.run_id == batches_table.c.run_id,
            checked_only(transform_errors_table.c.run_id == batch_members_table.c.run_id),
            transform_errors_table.c.token_id == batch_members_table.c.token_id,
            checked_only(transform_errors_table.c.transform_id == batches_table.c.aggregation_node_id),
        ),
    )
