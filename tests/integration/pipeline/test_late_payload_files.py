"""A payload file that shared storage does not show yet costs one row, never the run."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from elspeth.contracts.payload_dependencies import DependencyFailure, DependencyKind, DependencyRejection
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.plugin_access import PluginPayloadStore
from elspeth.core.payload_ledger.rejections import record_refused_references
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.blob_text_expand import BlobTextExpand
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.integration.pipeline.payload_reference_harness import PayloadPipeline, SimulatedCrash
from tests.integration.pipeline.test_payload_row_references import _LATE as LATE_IN_GROUP
from tests.integration.pipeline.test_payload_row_references import _grouped


def _pipeline(root: Path, *, shared: bool = True) -> tuple[PayloadPipeline, str, str]:
    pipeline = PayloadPipeline.create(root, sinks=("out", "failed"))
    pipeline.config["payload_store"]["shared"] = shared
    late, present = pipeline.register(b"late text\n"), pipeline.register(b"usable text\n")
    pipeline.source_rows({"name": "late", "blob_ref": late}, {"name": "good", "blob_ref": present})
    pipeline.transform("expand", "blob_text_expand", source="rows", on_success="out", on_error="failed", include_index=False)
    return pipeline, late, present


def _file(pipeline: PayloadPipeline, digest: str) -> Path:
    return pipeline.root / "payloads" / digest[:2] / digest


# One look for a late file waits eight times, and no test here needs a second one. This many waits mean a search without an end.
_ENDLESS = 100


@pytest.fixture(autouse=True)
def _no_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    waits: list[float] = []

    def wait(seconds: float) -> None:
        waits.append(seconds)
        assert len(waits) < _ENDLESS, "The engine looks for the late file without an end"

    monkeypatch.setattr(files, "sleep", wait)


def test_a_file_that_is_late_from_the_start_is_one_row_error(tmp_path: Path) -> None:
    pipeline, late, _ = _pipeline(tmp_path)
    _file(pipeline, late).rename(tmp_path / "held-back")
    result = pipeline.run()
    assert (result.exit_code, pipeline.status()) == (1, "completed_with_failures"), (result.output, result.exception)
    assert [(row["name"], row["line"]) for row in pipeline.rows()] == [("good", "usable text")]
    assert pipeline.rows("failed") == [{"name": "late", "blob_ref": late}]
    # One error, counted once, that names the field and the file.
    (error,) = pipeline.errors()
    assert error["reason"] == "permanent_error"
    assert "has not shown this file yet" in error["error"] and "Field: blob_ref." in error["error"] and late in error["error"]
    assert [outcome for outcome, *_ in pipeline.outcomes()].count("failure") == 1, pipeline.outcomes()
    assert [(item["evidence"]["failure"], [ref["field"] for ref in item["evidence"]["references"]]) for item in pipeline.refusals()] == [
        ("not_yet_visible", ["blob_ref"])
    ]
    assert late not in {use[-1] for use in pipeline.uses()}


def test_a_late_reference_that_no_step_reads_is_delivered_unchanged(tmp_path: Path) -> None:
    pipeline = PayloadPipeline.create(tmp_path, sinks=("out", "plain"))
    pipeline.config["payload_store"]["shared"] = True
    late = pipeline.register(b"late text\n")
    row = {"name": "late", "has_blob": "no", "blob_ref": late}
    pipeline.source_rows(row)
    pipeline.config["gates"] = [
        {
            "name": "split",
            "input": "rows",
            "condition": "row['has_blob'] == 'yes'",
            "on_error": "discard",
            "routes": {"true": "blobs", "false": "plain"},
        }
    ]
    pipeline.transform("expand", "blob_text_expand", source="blobs", on_success="out", include_index=False)
    _file(pipeline, late).rename(tmp_path / "held-back")
    result = pipeline.run()
    assert (result.exit_code, pipeline.status()) == (0, "completed"), (result.output, result.exception)
    assert pipeline.rows("plain") == [row]
    assert [item["evidence"]["failure"] for item in pipeline.refusals()] == ["not_yet_visible"]
    # This run's publications do not protect the file. Its owner's registration does.
    assert late not in {use[-1] for use in pipeline.uses()}


@pytest.mark.parametrize("shown_before_resume", [False, True])
def test_the_decision_about_a_late_file_stays_with_its_row_after_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shown_before_resume: bool
) -> None:
    pipeline, late, _ = _pipeline(tmp_path)
    _file(pipeline, late).rename(tmp_path / "held-back")
    run_id = pipeline.crash_in(monkeypatch, BlobTextExpand)
    if shown_before_resume:
        (tmp_path / "held-back").rename(_file(pipeline, late))
    result = pipeline.resume(run_id)
    assert (result.exit_code, pipeline.status()) == (1, "completed_with_failures"), (result.output, result.exception)
    assert [row["name"] for row in pipeline.rows()] == ["good"]
    assert [error["reason"] for error in pipeline.errors()] == ["permanent_error"]
    assert len(pipeline.refusals()) == 1
    if shown_before_resume:
        # A new run finds the file, and the late moment left nothing behind.
        for sink in ("out", "failed"):
            (pipeline.root / f"{sink}.jsonl").unlink()
        assert pipeline.run().exit_code == 0
        assert [row["name"] for row in pipeline.rows()] == ["late", "good"]
        assert pipeline.refusals() == []


@pytest.mark.parametrize("refused_step", ["the same step", "a later step"])
def test_an_envelope_that_was_published_with_the_file_keeps_it_after_a_later_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refused_step: str
) -> None:
    """A later envelope of the row can find the file late. The earlier publications of that row still hold."""
    pipeline, late, _ = _pipeline(tmp_path)
    process = BlobTextExpand.process

    def refuse(self: BlobTextExpand, row: PipelineRow, ctx: Any) -> TransformResult:
        port = self._payload_store
        assert isinstance(port, PluginPayloadStore)
        if row["blob_ref"] == late:
            (row_id,) = port._row_ids
            assert port._node_id is not None
            step = port._node_id if refused_step == "the same step" else "later"
            record_refused_references(
                port.run._ledger,
                row_id=row_id,
                unreadable={late: (DependencyRejection(step, "blob_ref", DependencyKind.SCALAR, DependencyFailure.NOT_YET_VISIBLE),)},
                owner_table="token_work_items",
                owner_key="a-later-envelope",
                envelope_sha256=late,
            )
            raise SimulatedCrash
        return process(self, row, ctx)

    monkeypatch.setattr(BlobTextExpand, "process", refuse)
    run_id = pipeline.crash_in(monkeypatch, BlobTextExpand, on_call=99)
    monkeypatch.setattr(BlobTextExpand, "process", process)
    before = {use for use in pipeline.uses() if use[-1] == late}
    assert before
    result = pipeline.resume(run_id)
    if refused_step == "the same step":
        assert (result.exit_code, pipeline.status()) == (1, "completed_with_failures"), (result.output, result.exception)
        assert [row["name"] for row in pipeline.rows()] == ["good"]
        assert "has not shown this file yet" in pipeline.errors()[0]["error"]
    else:
        assert (result.exit_code, pipeline.status()) == (0, "completed"), (result.output, result.exception)
        assert [row["name"] for row in pipeline.rows()] == ["late", "good"]
    assert before <= pipeline.uses()


def _replays_as_recorded(pipeline: PayloadPipeline, mode: str) -> None:
    """Run the latest run again from its record, and compare every outcome and error."""
    recorded, original = (pipeline.outcomes(), pipeline.errors()), pipeline.run_id()
    for sink in ("out", "failed"):
        (pipeline.root / f"{sink}.jsonl").unlink(missing_ok=True)
    pipeline.config.update(run_mode=mode, replay_from=original, concurrency={"max_workers": 1})
    result = pipeline.run()
    assert pipeline.run_id() != original, (result.output, result.exception)
    assert (result.exit_code, pipeline.status()) == (1, "completed_with_failures"), (result.output, result.exception)
    assert (pipeline.outcomes(), pipeline.errors()) == recorded


def test_a_resume_that_finds_the_file_of_a_recorded_row_late_stops_and_refuses_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pipeline, late, _ = _pipeline(tmp_path)
    run_id = pipeline.crash_in(monkeypatch, BlobTextExpand)
    _file(pipeline, late).rename(tmp_path / "held-back")
    assert pipeline.resume(run_id).exit_code != 0
    assert pipeline.refusals() == pipeline.errors() == []
    (tmp_path / "held-back").rename(_file(pipeline, late))
    result = pipeline.resume(run_id)
    assert (result.exit_code, pipeline.status()) == (0, "completed"), (result.output, result.exception)
    assert [row["name"] for row in pipeline.rows()] == ["late", "good"]


@pytest.mark.parametrize("mode", ["replay", "verify"])
def test_replay_gives_the_row_its_recorded_error_after_the_file_appeared(tmp_path: Path, mode: str) -> None:
    pipeline, late, _ = _pipeline(tmp_path)
    _file(pipeline, late).rename(tmp_path / "held-back")
    assert pipeline.run().exit_code == 1
    recorded, original = (pipeline.outcomes(), pipeline.errors()), pipeline.run_id()
    (tmp_path / "held-back").rename(_file(pipeline, late))
    pipeline.config.update(run_mode=mode, replay_from=original, concurrency={"max_workers": 1})
    result = pipeline.run()
    assert pipeline.run_id() != original, (result.output, result.exception)
    assert (result.exit_code, pipeline.status()) == (1, "completed_with_failures"), (result.output, result.exception)
    assert (pipeline.outcomes(), pipeline.errors()) == recorded


@pytest.mark.parametrize("shape", ["expansion", "transform", "passthrough", "collector"])
def test_a_group_delivers_every_row_but_the_one_with_the_late_file(tmp_path: Path, shape: str) -> None:
    pipeline = _grouped(tmp_path, shape)
    pipeline.config["payload_store"]["shared"] = True
    late = pipeline.register(LATE_IN_GROUP)
    _file(pipeline, late).rename(tmp_path / "held-back")
    result = pipeline.run()
    assert (result.exit_code, pipeline.status()) == (1, "completed_with_failures"), (result.output, result.exception)
    assert sorted(row["line"] for row in pipeline.rows()) == ["text a", "text c"]
    assert [row["blob_ref"] for row in pipeline.rows("failed")] == [late]
    assert {item["evidence"]["failure"] for item in pipeline.refusals()} == {"not_yet_visible"}


@pytest.mark.parametrize("mode", ["replay", "verify"])
def test_a_file_that_goes_out_of_sight_before_the_step_reads_it_is_one_row_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    pipeline, late, _ = _pipeline(tmp_path)
    read: Callable[..., bytes | None] = RunPayloadStore.read_registered

    def hide(store: RunPayloadStore, content_hash: str, **kwargs: Any) -> bytes | None:
        if content_hash == late and _file(pipeline, late).exists():
            _file(pipeline, late).rename(tmp_path / "held-back")
        return read(store, content_hash, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(RunPayloadStore, "read_registered", hide)
        result = pipeline.run()
    assert (result.exit_code, pipeline.status()) == (1, "completed_with_failures"), (result.output, result.exception)
    assert [(row["name"], row["line"]) for row in pipeline.rows()] == [("good", "usable text")]
    assert [error["reason"] for error in pipeline.errors()] == ["permanent_error"]
    assert "has not shown" in pipeline.errors()[0]["error"] and "Field: blob_ref." in pipeline.errors()[0]["error"]
    # The step's late read is on record, so the replay gives the step the same error.
    assert [(item["evidence"]["owner_table"], item["evidence"]["failure"]) for item in pipeline.refusals()] == [
        ("node_states", "not_yet_visible")
    ]
    (tmp_path / "held-back").rename(_file(pipeline, late))
    _replays_as_recorded(pipeline, mode)


def test_a_file_that_appears_during_the_look_again_is_adopted_normally(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pipeline, late, _ = _pipeline(tmp_path)
    held_back = tmp_path / "held-back"
    _file(pipeline, late).rename(held_back)

    def appear(_: float) -> None:
        if held_back.exists():
            held_back.rename(_file(pipeline, late))

    monkeypatch.setattr(files, "sleep", appear)
    result = pipeline.run()
    assert (result.exit_code, pipeline.status()) == (0, "completed"), (result.output, result.exception)
    assert [(row["name"], row["line"]) for row in pipeline.rows()] == [("late", "late text"), ("good", "usable text")]
    assert pipeline.refusals() == [] and not held_back.exists()


def test_a_file_that_is_gone_from_local_storage_still_ends_the_run(tmp_path: Path) -> None:
    pipeline, late, _ = _pipeline(tmp_path, shared=False)
    _file(pipeline, late).rename(tmp_path / "gone")
    assert pipeline.run().exit_code != 0
    assert pipeline.status() == "failed"
    assert pipeline.errors() == pipeline.refusals() == []


def test_a_file_with_other_bytes_still_ends_the_run_on_shared_storage(tmp_path: Path) -> None:
    pipeline, late, _ = _pipeline(tmp_path)
    path = _file(pipeline, late)
    path.chmod(0o600)
    path.write_bytes(b"X" * len(b"late text\n"))
    assert pipeline.run().exit_code != 0
    assert pipeline.status() == "failed"
    assert pipeline.errors() == pipeline.refusals() == []


def _read_twice(root: Path, between: str) -> tuple[PayloadPipeline, str]:
    """One step reads the file. Its rows then name the same file for a second reader, in a field that a step between them sets."""
    pipeline = PayloadPipeline.create(root, sinks=("out", "failed"))
    pipeline.config["payload_store"]["shared"] = True
    late, present = pipeline.register(b"late text\n"), pipeline.register(b"usable text\n")
    rows = [
        {"name": name, "blob_ref": ref, "again": ref, "score": score}
        for score, (name, ref) in enumerate([("late", late), ("good", present)])
    ]
    pipeline.source_rows(*rows)
    pipeline.transform("first", "blob_text_expand", source="rows", on_success="lines", on_error="failed", include_index=False)
    copy = [{"target": "second_ref", "expression": "row['again']"}]
    pipeline.transform("copy", "value_transform", source="lines", on_success="copied", operations=copy)
    readers = {"batch": ("ranked",), "fork": ("left", "right")}[between]
    if between == "batch":
        pipeline.config["aggregations"] = [
            {
                "name": "rank",
                "plugin": "batch_rank",
                "input": "copied",
                "on_success": "ranked",
                "on_error": "discard",
                "trigger": {"count": 2},
                "output_mode": "passthrough",
                "options": {"schema": {"mode": "observed"}, "value_field": "score", "output_prefix": "score"},
            }
        ]
    else:
        pipeline.config["gates"] = [
            {
                "name": "both",
                "input": "copied",
                "condition": "True",
                "on_error": "discard",
                "routes": {"true": "fork", "false": "fork"},
                "fork_to": list(readers),
            }
        ]
    for source in readers:
        pipeline.transform(
            f"second_{source}",
            "blob_text_expand",
            source=source,
            on_success="out",
            on_error="failed",
            include_index=False,
            blob_ref_field="second_ref",
            output_field="second_line",
        )
    return pipeline, late


@pytest.mark.parametrize("mode", ["replay", "verify"])
@pytest.mark.parametrize("between", ["batch", "fork"])
def test_replay_gives_the_file_to_the_step_that_read_it_before_a_resume_found_it_late(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, between: str, mode: str
) -> None:
    pipeline, late = _read_twice(tmp_path, between)
    run_id = pipeline.crash_in(monkeypatch, ValueTransform)
    # The first reader is done. The worker that resumes has no hold on the file yet.
    _file(pipeline, late).rename(tmp_path / "held-back")
    result = pipeline.resume(run_id)
    assert (result.exit_code, pipeline.status()) == (1, "completed_with_failures"), (result.output, result.exception)
    readers = 1 if between == "batch" else 2
    assert [(row["name"], row["line"], row["second_line"]) for row in pipeline.rows()] == [("good", "usable text", "usable text")] * readers
    assert [(row["name"], row["line"]) for row in pipeline.rows("failed")] == [("late", "late text")] * readers
    assert [error["error"].count("Field: second_ref.") for error in pipeline.errors()] == [1] * readers
    # Every step that got the refusal is on record, and the first reader is not.
    refused = [reference["node_id"] for item in pipeline.refusals() for reference in item["evidence"]["references"]]
    assert len(refused) == len(set(refused)) == readers and all("second" in node for node in refused), refused
    (tmp_path / "held-back").rename(_file(pipeline, late))
    _replays_as_recorded(pipeline, mode)


def test_a_second_branch_keeps_the_refusal_of_its_row_when_the_file_shows_in_between(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both branches were recorded without the file. The first reader of either branch brings it into sight."""
    pipeline, late = _read_twice(tmp_path, "fork")
    run_id = pipeline.crash_in(monkeypatch, ValueTransform)
    held_back = tmp_path / "held-back"
    _file(pipeline, late).rename(held_back)
    process = BlobTextExpand.process

    def show(self: BlobTextExpand, row: PipelineRow, ctx: Any) -> TransformResult:
        if held_back.exists():
            held_back.rename(_file(pipeline, late))
        return process(self, row, ctx)

    with monkeypatch.context() as patched:
        patched.setattr(BlobTextExpand, "process", show)
        result = pipeline.resume(run_id)
    assert (result.exit_code, pipeline.status()) == (1, "completed_with_failures"), (result.output, result.exception)
    assert not held_back.exists()
    assert [row["name"] for row in pipeline.rows("failed")] == ["late", "late"]
    assert [row["name"] for row in pipeline.rows()] == ["good", "good"]
    _replays_as_recorded(pipeline, "replay")
