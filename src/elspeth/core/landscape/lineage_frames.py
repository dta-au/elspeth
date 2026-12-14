"""Validate persisted token lineage before constructing domain frames."""

from typing import Any

from sqlalchemy.engine import Row

from elspeth.contracts.enums import FrameKind
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.identity import LineageFrame


def load_lineage_frame(row: Row[Any], *, run_id: str) -> tuple[int, LineageFrame]:
    """Return the stored depth and frame without coercing driver values."""
    depth, kind, group_id, member_key = row.depth, row.kind, row.group_id, row.member_key
    context = f"token_lineage_frames for token {row.token_id!r} (run {run_id!r})"
    if type(depth) is not int or depth < 0:
        raise AuditIntegrityError(f"{context} has invalid depth: expected a non-negative integer.")
    if type(group_id) is not str or not group_id:
        raise AuditIntegrityError(f"{context} has invalid group_id: expected non-empty text.")
    if type(member_key) is not str or not member_key:
        raise AuditIntegrityError(f"{context} has invalid member_key: expected non-empty text.")
    if type(kind) is not str:
        raise AuditIntegrityError(f"{context} has invalid kind: expected a FrameKind value.")
    try:
        frame_kind = FrameKind(kind)
    except ValueError as error:
        raise AuditIntegrityError(f"{context} has invalid kind: expected a FrameKind value.") from error
    return depth, LineageFrame(kind=frame_kind, group_id=group_id, member_key=member_key)
