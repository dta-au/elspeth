"""Reproducibility grade computation for completed pipeline runs.

This module computes and manages the reproducibility_grade field on the runs
table, which indicates how reliably a run can be reproduced or replayed.

Grades:
- FULL_REPRODUCIBLE: All nodes are deterministic or seeded. The run can be
  fully re-executed with identical results (given the same seed).
- REPLAY_REPRODUCIBLE: At least one node is nondeterministic (e.g., LLM calls).
  Results can only be replayed using recorded external call responses.
"""

from collections.abc import Sequence
from typing import TYPE_CHECKING

from sqlalchemy import select

from elspeth.contracts import Determinism, ReproducibilityGrade
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.landscape.schema import nodes_table, runs_table

__all__ = [
    "ReproducibilityGrade",
    "compute_grade",
]

if TYPE_CHECKING:
    from elspeth.core.landscape.database import LandscapeDB


_REPLAY_ONLY_DETERMINISM = (
    Determinism.EXTERNAL_CALL,
    Determinism.NON_DETERMINISTIC,
    Determinism.IO_READ,
    Determinism.IO_WRITE,
)


def _validate_node_determinism_values(raw_values: Sequence[object], *, run_id: str) -> list[Determinism]:
    """Validate raw node determinism values loaded from the audit database."""
    determinism_values: list[Determinism] = []
    for det_value in raw_values:
        if det_value is None:
            raise AuditIntegrityError(f"NULL determinism value in nodes table for run {run_id} — audit data corruption")
        if not isinstance(det_value, str):
            raise AuditIntegrityError(
                f"Invalid determinism value {det_value!r} in nodes table for run {run_id} — "
                f"expected one of {[d.value for d in Determinism]}"
            )
        try:
            determinism_values.append(Determinism(det_value))
        except ValueError as exc:
            raise AuditIntegrityError(
                f"Invalid determinism value '{det_value}' in nodes table for run {run_id} — "
                f"expected one of {[d.value for d in Determinism]}"
            ) from exc
    return determinism_values


def compute_grade(db: "LandscapeDB", run_id: str) -> ReproducibilityGrade:
    """Compute reproducibility grade from node determinism values.

    Logic:
    - If any node has non-reproducible determinism (EXTERNAL_CALL, NON_DETERMINISTIC,
      IO_READ, IO_WRITE), return REPLAY_REPRODUCIBLE
    - Otherwise return FULL_REPRODUCIBLE
    - Only DETERMINISTIC and SEEDED count as fully reproducible
    - Empty pipeline (no nodes) is trivially FULL_REPRODUCIBLE

    Args:
        db: LandscapeDB instance
        run_id: Run ID to compute grade for

    Returns:
        ReproducibilityGrade enum value

    Raises:
        AuditIntegrityError: If run does not exist or any node has invalid determinism value.
    """
    # Single connection for both queries — avoids TOCTOU window between
    # run existence check and node determinism fetch.
    with db.connection() as conn:
        # Verify run exists before computing grade — a nonexistent run_id
        # must not return FULL_REPRODUCIBLE (which is what "no nodes" implies).
        run_check = conn.execute(select(runs_table.c.run_id).where(runs_table.c.run_id == run_id))
        if run_check.fetchone() is None:
            raise AuditIntegrityError(f"Cannot compute reproducibility grade: run '{run_id}' does not exist")

        # Tier-1 audit data validation: Fetch ALL distinct determinism values
        # and validate each is a valid Determinism enum member.
        # Per docs/guides/data-trust-and-error-handling.md §The Three-Tier Trust
        # Model, bad data in the audit trail crashes immediately.
        query_all = select(nodes_table.c.determinism).where(nodes_table.c.run_id == run_id).distinct()
        result = conn.execute(query_all)
        raw_values = [row[0] for row in result.fetchall()]

    determinism_values = _validate_node_determinism_values(raw_values, run_id=run_id)

    # Check if any non-reproducible determinism values exist — both sides
    # are now Determinism enum members, no implicit StrEnum comparison.
    has_non_reproducible = any(det in _REPLAY_ONLY_DETERMINISM for det in determinism_values)

    if has_non_reproducible:
        return ReproducibilityGrade.REPLAY_REPRODUCIBLE
    else:
        return ReproducibilityGrade.FULL_REPRODUCIBLE
