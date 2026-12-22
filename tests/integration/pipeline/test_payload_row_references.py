"""A row that names an unusable payload never ends the run.

The run records the refusal and publishes the row without that reference. A
step that reads it returns its own row error. A row that no reader reaches is
delivered with its data unchanged.
"""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from click.testing import Result

from elspeth.contracts import Determinism
from elspeth.contracts.contexts import LifecycleContext
from elspeth.contracts.payload_store import PayloadNotFoundError, PayloadStore
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.discovery import create_dynamic_hookimpl
from elspeth.plugins.infrastructure.manager import PluginManager
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.batch_replicate import BatchReplicate
from elspeth.plugins.transforms.blob_text_expand import BlobTextExpand
from tests.fixtures.plugins import _TestSchema
from tests.integration.pipeline.payload_reference_harness import OBSERVED, PayloadPipeline

_LATE = b"registered later\n"
_ABSENT = sha256(_LATE).hexdigest()


def _finished_with_row_errors(pipeline: PayloadPipeline, result: Result) -> None:
    """Exit code 1 reports a finished run in which some rows succeeded and some failed."""
    assert result.exit_code == 1 and isinstance(result.exception, SystemExit), (result.output, result.exception)
    assert pipeline.status() == "completed_with_failures"


def _expand(pipeline: PayloadPipeline, source: str, *, on_success: str = "out", on_error: str = "discard") -> None:
    pipeline.transform("expand", "blob_text_expand", source=source, on_success=on_success, on_error=on_error, include_index=False)


@pytest.mark.parametrize(
    ("reference", "failure"),
    [("", "invalid_blob_ref"), ("n/a", "invalid_blob_ref"), (7, None), (_ABSENT, "unregistered_payload")],
    ids=["empty", "text", "number", "unregistered"],
)
def test_row_that_no_reader_reaches_is_delivered_unchanged(tmp_path: Path, reference: Any, failure: str | None) -> None:
    pipeline = PayloadPipeline.create(tmp_path, sinks=("out", "plain"))
    rows = [{"name": "a", "has_blob": "no", "blob_ref": reference}, {"name": "b", "has_blob": "no", "blob_ref": reference}]
    pipeline.source_rows(*rows)
    pipeline.config["gates"] = [
        {"name": "split", "input": "rows", "condition": "row['has_blob'] == 'yes'", "routes": {"true": "blobs", "false": "plain"}}
    ]
    _expand(pipeline, "blobs")

    result = pipeline.run()
    assert result.exit_code == 0, (result.output, result.exception)
    assert pipeline.status() == "completed"
    assert pipeline.rows("plain") == rows
    refusals = pipeline.refusals()
    # The reader checks the type of its declared text field before any payload read.
    assert [item["failure"] for item in refusals] == ([failure, failure] if failure is not None else [])
    assert len({item["row_id"] for item in refusals}) == len(refusals)
    assert all([(ref["kind"], ref["field"]) for ref in item["references"]] == [("scalar", "blob_ref")] for item in refusals)
    assert reference in ("", 7) or all(str(reference) not in str(item) for item in refusals)
    assert pipeline.associated(_ABSENT) == 0


@pytest.mark.parametrize("reference", ["", "n/a", _ABSENT], ids=["empty", "text", "unregistered"])
def test_only_the_row_with_the_unusable_reference_fails_in_its_reader(tmp_path: Path, reference: Any) -> None:
    pipeline = PayloadPipeline.create(tmp_path, sinks=("out", "failed"))
    present = pipeline.register(b"usable text\n")
    pipeline.source_rows({"name": "bad", "blob_ref": reference}, {"name": "good", "blob_ref": present})
    _expand(pipeline, "rows", on_error="failed")

    result = pipeline.run()
    _finished_with_row_errors(pipeline, result)
    assert [(row["name"], row["line"]) for row in pipeline.rows()] == [("good", "usable text")]
    assert pipeline.rows("failed") == [{"name": "bad", "blob_ref": reference}]
    assert len(pipeline.errors()) == 1
    assert pipeline.associated(present) > 0


@pytest.mark.parametrize("register_before_resume", [False, True])
def test_refusal_stays_fixed_for_the_row_across_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, register_before_resume: bool
) -> None:
    def build(root: Path) -> PayloadPipeline:
        pipeline = PayloadPipeline.create(root, sinks=("out", "failed"))
        present = pipeline.register(b"usable text\n")
        pipeline.source_rows({"name": "bad", "blob_ref": _ABSENT}, {"name": "good", "blob_ref": present})
        _expand(pipeline, "rows", on_error="failed")
        return pipeline

    whole = build(tmp_path / "whole")
    _finished_with_row_errors(whole, whole.run())
    assert [error["reason"] for error in whole.errors()] == ["blob_not_found"]

    stopped = build(tmp_path / "stopped")
    run_id = stopped.crash_in(monkeypatch, BlobTextExpand)
    if register_before_resume:
        assert stopped.register(_LATE) == _ABSENT
    _finished_with_row_errors(stopped, stopped.resume(run_id))
    for sink in ("out", "failed"):
        assert stopped.rows(sink) == whole.rows(sink)
    assert stopped.outcomes() == whole.outcomes()
    assert [error["reason"] for error in stopped.errors()] == ["blob_not_found"]
    assert len(stopped.refusals()) == 1

    if register_before_resume:
        for sink in ("out", "failed"):
            (stopped.root / f"{sink}.jsonl").unlink()
        fresh = stopped.run()
        assert fresh.exit_code == 0, (fresh.output, fresh.exception)
        assert [row["line"] for row in stopped.rows()] == ["registered later", "usable text"]
        assert stopped.refusals() == []


def _grouped(root: Path, shape: str) -> PayloadPipeline:
    """Three references, the second unregistered, reach the reader through a group of rows."""
    pipeline = PayloadPipeline.create(root, sinks=("out", "failed"))
    first, last = pipeline.register(b"text a\n"), pipeline.register(b"text c\n")
    references = [first, _ABSENT, last]
    keep_all = {"schema": {"mode": "observed"}, "include_copy_index": False}
    if shape in ("expansion", "collector"):
        pipeline.source_rows({"refs": references})
        pipeline.transform("explode", "json_explode", source="rows", on_success="items", array_field="refs", output_field="blob_ref")
    else:
        pipeline.source_rows(*({"blob_ref": ref, "score": score} for score, ref in enumerate(references)))
    if shape == "collector":
        pipeline.config["collectors"] = [
            {"name": "gather", "plugin": "batch_replicate", "input": "items", "on_success": "blobs", "options": keep_all}
        ]
        pipeline.config["scopes"] = [{"name": "group", "opener": "explode", "closer": "gather", "policy": "require_all"}]
    elif shape in ("transform", "passthrough"):
        plugin, options = (
            ("batch_replicate", keep_all)
            if shape == "transform"
            else ("batch_rank", {"schema": {"mode": "observed"}, "value_field": "score", "output_prefix": "score"})
        )
        pipeline.config["aggregations"] = [
            {
                "name": "gather",
                "plugin": plugin,
                "input": "rows",
                "on_success": "blobs",
                "on_error": "discard",
                "trigger": {"count": 3},
                "output_mode": shape,
                "options": options,
            }
        ]
    _expand(pipeline, "items" if shape == "expansion" else "blobs", on_error="failed")
    return pipeline


@pytest.mark.parametrize("shape", ["expansion", "transform", "passthrough", "collector"])
def test_group_delivers_every_row_but_the_affected_one(tmp_path: Path, shape: str) -> None:
    pipeline = _grouped(tmp_path, shape)
    _finished_with_row_errors(pipeline, pipeline.run())
    assert sorted(row["line"] for row in pipeline.rows()) == ["text a", "text c"]
    assert [row["blob_ref"] for row in pipeline.rows("failed")] == [_ABSENT]
    assert {item["failure"] for item in pipeline.refusals()} == {"unregistered_payload"}
    assert pipeline.associated(_ABSENT) == 0


@pytest.mark.parametrize(
    ("shape", "stop_in"),
    [("expansion", BlobTextExpand), ("transform", BatchReplicate), ("transform", BlobTextExpand), ("collector", BatchReplicate)],
)
def test_resumed_group_keeps_its_refusal_after_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str, stop_in: type
) -> None:
    whole = _grouped(tmp_path / "whole", shape)
    _finished_with_row_errors(whole, whole.run())
    stopped = _grouped(tmp_path / "stopped", shape)
    run_id = stopped.crash_in(monkeypatch, stop_in)
    assert stopped.register(_LATE) == _ABSENT
    _finished_with_row_errors(stopped, stopped.resume(run_id))
    assert sorted(row["line"] for row in stopped.rows()) == ["text a", "text c"]
    assert [row["blob_ref"] for row in stopped.rows("failed")] == [_ABSENT]
    assert stopped.outcomes() == whole.outcomes()


class ReadReference(BaseTransform):
    """A step written against the public plugin API only."""

    name = "read_reference"
    determinism = Determinism.IO_READ
    plugin_version = "1.0.0"
    input_schema = _TestSchema
    output_schema = _TestSchema

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__({"schema": config["schema"]})
        self._payloads: PayloadStore | None = None

    def on_start(self, ctx: LifecycleContext) -> None:
        super().on_start(ctx)
        self._payloads = ctx.payload_store

    def process(self, row: Any, ctx: Any) -> TransformResult:
        assert self._payloads is not None
        found = self._payloads.exists(row["blob_ref"])
        try:
            self._payloads.retrieve(row["blob_ref"])
        except PayloadNotFoundError:
            assert not found
            return TransformResult.error({"reason": "blob_not_found", "field": "blob_ref"})
        assert found
        return TransformResult.success(row, success_reason={"action": "read"})


def _install(monkeypatch: pytest.MonkeyPatch, plugin: type[BaseTransform]) -> None:
    manager = PluginManager()
    manager.register_builtin_plugins()
    manager.register(create_dynamic_hookimpl([plugin], "elspeth_get_transforms"))
    monkeypatch.setattr("elspeth.plugins.infrastructure.manager.get_shared_plugin_manager", lambda: manager)


@pytest.mark.parametrize("register_before_resume", [False, True])
def test_custom_step_returns_its_own_row_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, register_before_resume: bool) -> None:
    _install(monkeypatch, ReadReference)
    pipeline = PayloadPipeline.create(tmp_path, sinks=("out", "failed"))
    present = pipeline.register(b"usable text\n")
    pipeline.source_rows(
        {"name": "absent", "blob_ref": _ABSENT}, {"name": "text", "blob_ref": "n/a"}, {"name": "good", "blob_ref": present}
    )
    pipeline.transform("read", "read_reference", source="rows", on_success="checked", on_error="failed")
    _expand(pipeline, "checked", on_error="failed")
    run_id = pipeline.crash_in(monkeypatch, ReadReference)
    if register_before_resume:
        pipeline.register(_LATE)
    result = pipeline.resume(run_id)
    _finished_with_row_errors(pipeline, result)
    assert [(row["name"], row["line"]) for row in pipeline.rows()] == [("good", "usable text")]
    assert sorted(row["name"] for row in pipeline.rows("failed")) == ["absent", "text"]
    assert [error["reason"] for error in pipeline.errors()] == ["blob_not_found", "blob_not_found"]


class ReadBatchReferences(ReadReference):
    """A batch step that reads each member's reference and reports what it found."""

    name = "read_batch_references"
    determinism = Determinism.IO_READ
    plugin_version = "1.0.0"
    input_schema = _TestSchema
    output_schema = _TestSchema
    is_batch_aware = True

    def process(self, rows: Any, ctx: Any) -> TransformResult:
        # A run starts its transforms, but not a collector's plugin.
        payloads = self._payloads if self._payloads is not None else ctx.payload_store
        found = []
        for row in rows:
            try:
                state = payloads.retrieve(row["blob_ref"]).decode().strip()
            except PayloadNotFoundError:
                state = "missing"
            found.append(PipelineRow({**row.to_dict(), "state": state}, rows[0].contract))
        return TransformResult.success_multi(found, success_reason={"action": "read"})


@pytest.mark.parametrize("register_before_resume", [False, True])
@pytest.mark.parametrize("shape", ["aggregation", "collector"])
def test_custom_batch_step_finds_the_same_references_after_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str, register_before_resume: bool
) -> None:
    _install(monkeypatch, ReadBatchReferences)
    pipeline = PayloadPipeline.create(tmp_path, sinks=("out", "failed"))
    references = [pipeline.register(b"text a\n"), _ABSENT, pipeline.register(b"text c\n")]
    if shape == "aggregation":
        pipeline.source_rows(*({"blob_ref": ref, "state": "unread"} for ref in references))
        pipeline.config["aggregations"] = [
            {
                "name": "read",
                "plugin": "read_batch_references",
                "input": "rows",
                "on_success": "checked",
                "on_error": "discard",
                "trigger": {"count": 3},
                "output_mode": "transform",
                "options": OBSERVED,
            }
        ]
    else:
        pipeline.source_rows({"refs": references, "state": "unread"})
        pipeline.transform("explode", "json_explode", source="rows", on_success="items", array_field="refs", output_field="blob_ref")
        pipeline.config["collectors"] = [
            {"name": "read", "plugin": "read_batch_references", "input": "items", "on_success": "checked", "options": OBSERVED}
        ]
        pipeline.config["scopes"] = [{"name": "group", "opener": "explode", "closer": "read", "policy": "require_all"}]
    _expand(pipeline, "checked", on_error="failed")
    run_id = pipeline.crash_in(monkeypatch, ReadBatchReferences)
    if register_before_resume:
        assert pipeline.register(_LATE) == _ABSENT
    _finished_with_row_errors(pipeline, pipeline.resume(run_id))
    assert sorted((row["state"], row["line"]) for row in pipeline.rows()) == [("text a", "text a"), ("text c", "text c")]
    assert [(row["blob_ref"], row["state"]) for row in pipeline.rows("failed")] == [(_ABSENT, "missing")]


@pytest.mark.parametrize("damage", ["corrupt", "missing"])
def test_registered_payload_with_damaged_bytes_still_ends_the_run(tmp_path: Path, damage: str) -> None:
    pipeline = PayloadPipeline.create(tmp_path, sinks=("out", "failed"))
    content = b"usable text\n"
    digest = pipeline.register(content)
    (path,) = [path for path in (tmp_path / "payloads").rglob("*") if path.is_file() and path.name == digest]
    path.chmod(0o600)
    if damage == "corrupt":
        path.write_bytes(b"X" * len(content))
    else:
        path.unlink()
    pipeline.source_rows({"name": "good", "blob_ref": digest})
    _expand(pipeline, "rows", on_error="failed")
    result = pipeline.run()
    assert result.exit_code != 0
    assert pipeline.status() == "failed"
    assert pipeline.rows("failed") == pipeline.errors() == pipeline.refusals() == []


@pytest.mark.parametrize("registered_later", [False, True])
@pytest.mark.parametrize("mode", ["replay", "verify"])
def test_replay_gives_the_refused_row_its_recorded_error(tmp_path: Path, mode: str, registered_later: bool) -> None:
    pipeline = PayloadPipeline.create(tmp_path, sinks=("out", "failed"))
    present = pipeline.register(b"usable text\n")
    pipeline.source_rows(
        {"name": "absent", "blob_ref": _ABSENT}, {"name": "text", "blob_ref": "n/a"}, {"name": "good", "blob_ref": present}
    )
    _expand(pipeline, "rows", on_error="failed")
    _finished_with_row_errors(pipeline, pipeline.run())
    recorded = pipeline.outcomes(), pipeline.errors()
    assert [error["reason"] for error in recorded[1]] == ["blob_not_found", "invalid_input"]
    if registered_later:
        assert pipeline.register(_LATE) == _ABSENT
    original = pipeline.run_id()
    pipeline.config.update(run_mode=mode, replay_from=original, concurrency={"max_workers": 1})
    result = pipeline.run()
    assert pipeline.run_id() != original, (result.output, result.exception)
    _finished_with_row_errors(pipeline, result)
    assert (pipeline.outcomes(), pipeline.errors()) == recorded


@pytest.mark.parametrize("mode", ["replay", "verify"])
def test_replay_keeps_each_rows_own_decision_about_one_reference(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    """The bytes arrive between two rows that name them, so the run refuses the first row's reference only."""
    pipeline = PayloadPipeline.create(tmp_path, sinks=("out", "failed"))
    pipeline.source_rows({"name": "early", "blob_ref": _ABSENT}, {"name": "late", "blob_ref": _ABSENT})
    _expand(pipeline, "rows", on_error="failed")
    pipeline.config["concurrency"] = {"max_workers": 1}
    process = BlobTextExpand.process

    def register_after_first_read(self: BlobTextExpand, row: PipelineRow, ctx: Any) -> TransformResult:
        result = process(self, row, ctx)
        if row["name"] == "early":
            pipeline.register(_LATE)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(BlobTextExpand, "process", register_after_first_read)
        _finished_with_row_errors(pipeline, pipeline.run())
    assert [row["name"] for row in pipeline.rows()] == ["late"]
    assert [row["name"] for row in pipeline.rows("failed")] == ["early"]
    original, recorded = pipeline.run_id(), (pipeline.outcomes(), pipeline.errors())
    pipeline.config.update(run_mode=mode, replay_from=original)
    result = pipeline.run()
    assert pipeline.run_id() != original, (result.output, result.exception)
    _finished_with_row_errors(pipeline, result)
    assert (pipeline.outcomes(), pipeline.errors()) == recorded


@pytest.mark.parametrize("mode", ["replay", "verify"])
def test_replay_stops_when_the_source_run_lost_its_recorded_decision(tmp_path: Path, mode: str) -> None:
    """A row without its association and without a refusal is damaged evidence, not a second refusal."""
    pipeline = PayloadPipeline.create(tmp_path, sinks=("out", "failed"))
    present = pipeline.register(b"usable text\n")
    pipeline.source_rows({"name": "absent", "blob_ref": _ABSENT}, {"name": "good", "blob_ref": present})
    _expand(pipeline, "rows", on_error="failed")
    _finished_with_row_errors(pipeline, pipeline.run())
    assert pipeline.lose_refusals() == 1
    pipeline.config.update(run_mode=mode, replay_from=pipeline.run_id(), concurrency={"max_workers": 1})
    result = pipeline.run()
    assert result.exit_code == 4, (result.output, result.exception)
    assert "Source payload dependencies disagree with rows publication" in str(result.output) + str(result.exception)
