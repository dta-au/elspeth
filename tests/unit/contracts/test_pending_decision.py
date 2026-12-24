"""Producer references are typed and bound to the complete parked failure."""

from typing import Any

import pytest

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.pending_decision import (
    PendingDecisionKind,
    PendingDecisionRef,
    pending_decision_columns,
    pending_decision_context,
    read_pending_decision,
)


@pytest.mark.parametrize("kind", list(PendingDecisionKind))
def test_decision_columns_preserve_the_producer(kind: PendingDecisionKind) -> None:
    state = "attempt" if kind in (PendingDecisionKind.TRANSFORM_ERROR, PendingDecisionKind.TRANSFORM_EXCEPTION) else None
    decision = PendingDecisionRef(kind, "record", state)
    assert pending_decision_columns(decision) == {
        "pending_decision_kind": kind.value,
        "pending_decision_ref": "record",
        "pending_decision_state_id": state,
    }
    assert read_pending_decision(kind.value, "record", state) == decision


def test_success_has_no_decision_or_event_extension() -> None:
    assert read_pending_decision(None, None, None) is None
    assert set(pending_decision_columns(None).values()) == {None}
    assert (
        pending_decision_context(
            None, pending_decision=None, sink_name="sink", outcome="success", path="default_flow", error_hash=None, error_message=None
        )
        is None
    )


@pytest.mark.parametrize("path", ["on_error_routed", "quarantined_at_source", "not_a_path", None])
def test_success_refuses_an_incompatible_path(path: str | None) -> None:
    with pytest.raises(AuditIntegrityError, match="outcome/path"):
        pending_decision_context(
            None, pending_decision=None, sink_name="sink", outcome="success", path=path, error_hash=None, error_message=None
        )


@pytest.mark.parametrize(
    ("kind", "reference", "state"),
    [
        (None, "unclaimed", None),
        (None, None, "state"),
        ("unknown", "ref", None),
        ("batch", None, None),
        ("batch", " ", None),
        ("gate_divert", "ref", "state"),
        ("source_quarantine", 3, None),
        ("transform_error", "ref", None),
        ("transform_exception", "ref", None),
        ("transform_error", "ref", ""),
        ("transform_error", "ref", 1),
    ],
)
def test_partial_or_unowned_stored_decisions_are_refused(kind: Any, reference: Any, state: Any) -> None:
    with pytest.raises(AuditIntegrityError):
        read_pending_decision(kind, reference, state)


def test_live_decision_requires_owned_kind() -> None:
    with pytest.raises(AuditIntegrityError):
        PendingDecisionRef("batch", "id")


def test_park_context_binds_the_original_without_copying_prose() -> None:
    base = {"barrier_key": "g"}
    args: dict[str, Any] = {
        "pending_decision": PendingDecisionRef(PendingDecisionKind.TRANSFORM_ERROR, "err", "attempt"),
        "sink_name": "review",
        "outcome": "failure",
        "path": "on_error_routed",
        "error_hash": "b" * 16,
        "error_message": "private row detail",
    }
    observed = pending_decision_context(base, **args)
    assert observed is not None
    assert observed == pending_decision_context(base, **args)
    assert observed["barrier_key"] == "g" and base == {"barrier_key": "g"}
    assert "private row detail" not in str(observed)
    for change in (
        {"sink_name": "elsewhere"},
        {"pending_decision": PendingDecisionRef(PendingDecisionKind.BATCH, "err")},
        {"pending_decision": PendingDecisionRef(PendingDecisionKind.TRANSFORM_ERROR, "err", "other")},
        {"pending_decision": PendingDecisionRef(PendingDecisionKind.TRANSFORM_ERROR, "another", "attempt")},
        {"error_hash": "a" * 16},
        {"error_message": "changed"},
    ):
        assert observed != pending_decision_context(base, **(args | change))
    with pytest.raises(AuditIntegrityError):
        pending_decision_context(observed, **args)
