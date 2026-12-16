"""Cancellation ordering at the boundary between source capture and its consumer."""

from collections.abc import Generator, Iterator
from itertools import islice
from pathlib import Path
from threading import Event
from typing import Any

import pytest

from elspeth.contracts.errors import OrchestrationInvariantError
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.results import SourceRow
from elspeth.contracts.schema_contract import FieldContract, SchemaContract
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.admission import WorkAdmissionRefused
from elspeth.engine.orchestrator.source_snapshot import capture_source_snapshot_rows, encode_source_snapshot
from tests.fixtures.landscape import make_recorder_with_run


def _row(value: str, index: int) -> SourceRow:
    contract = SchemaContract(
        mode="OBSERVED",
        fields=(FieldContract(normalized_name="query", original_name="query", python_type=str, required=False, source="inferred"),),
        locked=True,
    )
    return SourceRow.valid({"query": value}, contract=contract, source_row_index=index)


class _ObservedStop(Event):
    def __init__(self) -> None:
        super().__init__()
        self.events: list[str] = []

    def is_set(self) -> bool:
        self.events.append("check")
        return super().is_set()


# islice bounds over-emission only; a capture that never yields again after
# exhaustion would still spin, so the timeout turns that into a failure.
@pytest.mark.timeout(30)
@pytest.mark.parametrize("cancelled", [False, True])
def test_capture_checks_before_acquiring_an_iterator(cancelled: bool) -> None:
    stop = _ObservedStop()
    ctx = PluginContext(run_id="run", config={}, shutdown_event=stop)

    class Rows:
        def __iter__(self) -> Iterator[SourceRow]:
            # Iterator acquisition can open an input before its first advance.
            stop.events.append("acquire")
            return emit()

    def emit() -> Iterator[SourceRow]:
        yield _row("a", 0)
        stop.events.append("eof")

    if cancelled:
        stop.set()
        with pytest.raises(WorkAdmissionRefused):
            list(capture_source_snapshot_rows(Rows(), ctx))
        assert "acquire" not in stop.events
    else:
        # Bounded consumption: a capture that re-acquired the iterator on every
        # advance would emit forever, so it must fail here rather than hang.
        assert [row.row for row in islice(capture_source_snapshot_rows(Rows(), ctx), 3)] == [{"query": "a"}]
        assert stop.events.count("acquire") == 1
        assert stop.events.index("check") < stop.events.index("acquire")
        assert "check" in stop.events[stop.events.index("eof") + 1 :]


@pytest.mark.timeout(30)
def test_check_advance_runs_before_admission_at_every_check() -> None:
    # Each admission check (first acquire, each later advance, and exhaustion)
    # runs the caller's check_advance first, so its exception wins over a stop.
    stop = _ObservedStop()
    ctx = PluginContext(run_id="run", config={}, shutdown_event=stop)
    capture = capture_source_snapshot_rows([_row("a", 0)], ctx, check_advance=lambda: stop.events.append("callback"))
    assert [row.row for row in islice(capture, 3)] == [{"query": "a"}]
    assert stop.events == ["callback", "check"] * 3


class _AdvanceRefused(Exception):
    pass


# For a one-row source, call 1 is the first acquire and call 3 is exhaustion.
@pytest.mark.parametrize("raise_at_call", [1, 3], ids=["first-acquire", "exhaustion"])
def test_check_advance_exception_propagates_and_wins_over_a_stop(raise_at_call: int) -> None:
    stop = Event()
    ctx = PluginContext(run_id="run", config={}, shutdown_event=stop)
    refusal = _AdvanceRefused("caller refused the advance")
    calls = 0

    def check_advance() -> None:
        nonlocal calls
        calls += 1
        if calls == raise_at_call:
            stop.set()
            raise refusal

    with pytest.raises(_AdvanceRefused) as error:
        list(islice(capture_source_snapshot_rows([_row("a", 0)], ctx, check_advance=check_advance), 3))
    assert error.value is refusal
    assert calls == raise_at_call


@pytest.mark.parametrize("exit_kind", ["close", "throw"])
def test_consumer_exit_does_not_run_another_cancellation_check(exit_kind: str) -> None:
    stop = _ObservedStop()
    ctx = PluginContext(run_id="run", config={}, shutdown_event=stop)
    capture = capture_source_snapshot_rows([_row("a", 0)], ctx, check_advance=lambda: stop.events.append("callback"))
    assert isinstance(capture, Generator)
    assert next(capture).source_row_index == 0
    assert "check" in stop.events and "callback" in stop.events
    stop.events.clear()
    stop.set()
    if exit_kind == "close":
        capture.close()
    else:
        failure = ValueError("consumer failure")
        with pytest.raises(ValueError) as error:
            capture.throw(failure)
        assert error.value is failure
    assert stop.events == []


@pytest.mark.parametrize(
    ("kind", "error_type", "message"),
    [
        ("not-a-source-row", TypeError, "requires SourceRow values"),
        ("duplicate-index", ValueError, "duplicate source row indexes"),
        ("byte-cap", ValueError, "exceeds the configured byte cap"),
        ("missing-quarantine-id", OrchestrationInvariantError, "no recorded validation error"),
    ],
)
def test_emission_validation_wins_over_coincident_cancellation(kind: str, error_type: type[Exception], message: str) -> None:
    stop = Event()
    ctx = PluginContext(run_id="run", config={}, shutdown_event=stop)

    # Any: the "not-a-source-row" case deliberately emits a value of the wrong type.
    def source() -> Iterator[Any]:
        if kind == "duplicate-index":
            yield _row("first", 0)
        stop.set()
        if kind == "not-a-source-row":
            yield {"query": "a"}
        elif kind == "missing-quarantine-id":
            yield SourceRow.quarantined(123, "invalid object", "quarantine", source_row_index=0)
        else:
            yield _row("x" * 1000 if kind == "byte-cap" else "second", 0)

    with pytest.raises(error_type, match=message):
        encode_source_snapshot(
            capture_source_snapshot_rows(source(), ctx), source_name="primary", max_bytes=128 if kind == "byte-cap" else 4096
        )
    assert stop.is_set()


def test_quarantine_identities_bind_before_another_advance_and_before_stop(tmp_path: Path) -> None:
    stop = Event()
    setup = make_recorder_with_run(payload_store=FilesystemPayloadStore(tmp_path / "payloads"))
    try:
        ctx = PluginContext(
            run_id=setup.run_id,
            node_id=setup.source_node_id,
            config={},
            landscape=setup.factory.plugin_audit_writer(),
            coordination_token=setup.coordination_token,
            shutdown_event=stop,
        )
        recorded: list[str] = []
        captured: list[str | None] = []

        def source() -> Iterator[SourceRow]:
            for index in (0, 1):
                assert ctx.pop_pending_quarantine_validation_error_id(123) is None
                token = ctx.record_validation_error(123, "invalid object", "observed", "quarantine")
                assert token.error_id is not None
                recorded.append(token.error_id)
                if index == 1:
                    stop.set()
                yield SourceRow.quarantined(123, "invalid object", "quarantine", source_row_index=index)
            pytest.fail("capture advanced after the cancelled emission")

        def observed() -> Iterator[SourceRow]:
            for row in capture_source_snapshot_rows(source(), ctx):
                captured.append(row.validation_error_id)
                yield row

        with pytest.raises(WorkAdmissionRefused):
            encode_source_snapshot(observed(), source_name="primary", max_bytes=4096)
        assert captured == recorded
        assert len(set(recorded)) == 2
        assert ctx.pop_pending_quarantine_validation_error_id(123) is None
        assert {error.error_id for error in setup.data_flow.get_validation_errors_for_run(setup.run_id)} == set(recorded)
    finally:
        setup.db.close()


@pytest.mark.parametrize("error_type", [ValueError, InterruptedError])
def test_source_exception_identity_wins_over_coincident_cancellation(error_type: type[Exception]) -> None:
    stop = Event()
    ctx = PluginContext(run_id="run", config={}, shutdown_event=stop)
    failure = error_type("ordinary source failure")

    def source() -> Iterator[SourceRow]:
        yield _row("first", 0)
        stop.set()
        raise failure

    with pytest.raises(error_type) as error:
        encode_source_snapshot(capture_source_snapshot_rows(source(), ctx), source_name="primary", max_bytes=4096)
    assert error.value is failure
