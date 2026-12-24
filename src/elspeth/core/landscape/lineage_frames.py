"""Validate persisted token lineage before constructing domain frames."""

from collections.abc import Iterable
from typing import Any

from sqlalchemy.engine import Row

from elspeth.contracts.enums import FrameKind
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.identity import LineageFrame


def require_member_key(value: object, *, context: str) -> str:
    """Return a stored member key unchanged, or refuse a value no writer produces."""
    if type(value) is not str or not value:
        raise AuditIntegrityError(f"{context} has invalid member_key: expected non-empty text.")
    return value


def load_member_keys(rows: Iterable[Row[Any]], *, run_id: str, group_id: str) -> frozenset[str]:
    """Return the distinct member keys of one group.

    Each key is checked before the set is built. Converting a stored value to
    text first could give two different stored keys the same spelling and
    shrink the roster.
    """
    context = f"token_lineage_frames for group {group_id!r} (run {run_id!r})"
    return frozenset(require_member_key(row.member_key, context=context) for row in rows)


def load_lineage_frame(row: Row[Any], *, run_id: str) -> tuple[int, LineageFrame]:
    """Return the stored depth and frame without coercing driver values."""
    depth, kind, group_id, member_key = row.depth, row.kind, row.group_id, row.member_key
    context = f"token_lineage_frames for token {row.token_id!r} (run {run_id!r})"
    if type(depth) is not int or depth < 0:
        raise AuditIntegrityError(f"{context} has invalid depth: expected a non-negative integer.")
    if type(group_id) is not str or not group_id:
        raise AuditIntegrityError(f"{context} has invalid group_id: expected non-empty text.")
    require_member_key(member_key, context=context)
    if type(kind) is not str:
        raise AuditIntegrityError(f"{context} has invalid kind: expected a FrameKind value.")
    try:
        frame_kind = FrameKind(kind)
    except ValueError as error:
        raise AuditIntegrityError(f"{context} has invalid kind: expected a FrameKind value.") from error
    return depth, LineageFrame(kind=frame_kind, group_id=group_id, member_key=member_key)
