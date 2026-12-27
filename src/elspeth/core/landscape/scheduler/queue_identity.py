"""Identity of the scheduler image whose uses and transition must agree."""

from hashlib import sha256

from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.core.landscape.scheduler.work_items import work_item_id


def queue_image_identity(
    *,
    run_id: str,
    token_id: str,
    row_id: str,
    node_id: str | None,
    step_index: int,
    row_payload_json: str,
    attempt: int,
    on_success_sink: str | None,
    pending_sink_name: str | None,
    held_queue: str | None,
    held_barrier: str | None,
) -> str:
    """Leasing preserves the image. Parking, blocking and rotation change it even with no files."""
    item_id = work_item_id(run_id, token_id, node_id, attempt)
    if pending_sink_name is not None:
        phase = TokenWorkStatus.PENDING_SINK
    elif held_queue is not None or held_barrier is not None:
        phase = TokenWorkStatus.BLOCKED
    else:
        phase = TokenWorkStatus.READY
    return stable_hash(
        (
            f"token_work_items:{item_id}:{phase.value}",
            run_id,
            token_id,
            row_id,
            node_id,
            step_index,
            attempt,
            on_success_sink,
            pending_sink_name,
            held_queue,
            held_barrier,
            sha256(row_payload_json.encode("utf-8")).hexdigest(),
        )
    )
