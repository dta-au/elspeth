"""A row that names an unusable payload never ends the run.

The run records the refusal and publishes the row without that reference. A
step that reads it returns its own row error. A row that no reader reaches is
delivered with its data unchanged.
"""

from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
import respx
from click.testing import Result
from sqlalchemy import Connection, event, make_url

from elspeth.contracts import Determinism
from elspeth.contracts.contexts import LifecycleContext
from elspeth.contracts.payload_identity import PayloadUnregisteredError
from elspeth.contracts.payload_store import PayloadNotFoundError, PayloadStore
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.core import replay_payload_store
from elspeth.core.payload_ledger import rejections, row_references
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.batch_replicate import BatchReplicate
from elspeth.plugins.transforms.blob_text_expand import BlobTextExpand
from elspeth.plugins.transforms.pdf_rasterize import PDFRasterize
from tests.fixtures.pdf_documents import minimal_pdf
from tests.fixtures.plugins import _TestSchema
from tests.integration.pipeline.payload_reference_harness import OBSERVED, PayloadPipeline, SimulatedCrash, install_transform
from tests.integration.pipeline.test_replay_failed_rows import _IP, _dns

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
        {
            "name": "split",
            "input": "rows",
            "condition": "row['has_blob'] == 'yes'",
            "on_error": "discard",
            "routes": {"true": "blobs", "false": "plain"},
        }
    ]
    _expand(pipeline, "blobs")

    result = pipeline.run()
    assert result.exit_code == 0, (result.output, result.exception)
    assert pipeline.status() == "completed"
    assert pipeline.rows("plain") == rows
    refusals = pipeline.refusals()
    # The reader checks the type of its declared text field before any payload read.
    assert [item["evidence"]["failure"] for item in refusals] == ([failure, failure] if failure is not None else [])
    assert len({item["row_id"] for item in refusals}) == len(refusals)
    assert all([(ref["kind"], ref["field"]) for ref in item["evidence"]["references"]] == [("scalar", "blob_ref")] for item in refusals)
    assert reference in ("", 7) or all(str(reference) not in str(item["evidence"]) for item in refusals)
    assert _ABSENT not in {use[-1] for use in pipeline.uses()}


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
    assert present in {use[-1] for use in pipeline.uses()}


@pytest.mark.parametrize(("register_before_resume", "before_owner"), [(False, False), (True, False), (True, True)])
def test_refusal_stays_fixed_for_the_row_across_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, register_before_resume: bool, before_owner: bool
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
    if before_owner:
        from sqlalchemy import select

        from elspeth.core.landscape.schema import rows_table

        save = rejections._save_refusals

        def crash_after_decision(*args: Any, **kwargs: Any) -> None:
            save(*args, **kwargs)
            raise SimulatedCrash

        with monkeypatch.context() as fault:
            fault.setattr(rejections, "_save_refusals", crash_after_decision)
            run_id = stopped.crash_in(monkeypatch, BlobTextExpand, on_call=99)
        (decision,) = stopped.refusals()
        assert decision["digest"] == _ABSENT and decision["evidence"]["owner_table"] == "rows"
        with stopped.database() as db, db.read_only_connection() as conn:
            assert conn.scalar(select(rows_table.c.row_id).where(rows_table.c.row_id == decision["row_id"])) is None
    else:
        run_id = stopped.crash_in(monkeypatch, BlobTextExpand)
    if register_before_resume:
        assert stopped.register(_LATE) == _ABSENT
    _finished_with_row_errors(stopped, stopped.resume(run_id))
    for sink in ("out", "failed"):
        assert stopped.rows(sink) == whole.rows(sink)
    assert stopped.outcomes() == whole.outcomes()
    assert [error["reason"] for error in stopped.errors()] == ["blob_not_found"]
    assert len(stopped.refusals()) == 1
    if before_owner:
        assert stopped.refusals() == [decision]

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
    assert {item["evidence"]["failure"] for item in pipeline.refusals()} == {"unregistered_payload"}
    assert _ABSENT not in {use[-1] for use in pipeline.uses()}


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


@pytest.mark.parametrize("register_before_resume", [False, True])
def test_custom_step_returns_its_own_row_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, register_before_resume: bool) -> None:
    install_transform(monkeypatch, ReadReference)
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
        payloads = self._payloads
        assert payloads is not None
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
    install_transform(monkeypatch, ReadBatchReferences)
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
    exercise_replayed_refusals(PayloadPipeline.create(tmp_path, sinks=("out", "failed")), mode, registered_later=registered_later)


def exercise_replayed_refusals(pipeline: PayloadPipeline, mode: str, *, registered_later: bool) -> None:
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
    for _ in range(2 if registered_later else 1):
        original = pipeline.run_id()
        pipeline.config.update(run_mode=mode, replay_from=original, concurrency={"max_workers": 1})
        result = pipeline.run()
        assert pipeline.run_id() != original, (result.output, result.exception)
        _finished_with_row_errors(pipeline, result)
        assert (pipeline.outcomes(), pipeline.errors()) == recorded
        assert [r["digest"] for r in pipeline.refusals() if r["digest"] is not None] == [_ABSENT]
        assert _ABSENT not in {use[-1] for use in pipeline.uses() if use[-2]}


@pytest.mark.parametrize("mode", ["replay", "verify"])
def test_replay_keeps_each_rows_own_decision_about_one_reference(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    exercise_replayed_row_decisions(PayloadPipeline.create(tmp_path, sinks=("out", "failed")), monkeypatch, mode)


def exercise_replayed_row_decisions(pipeline: PayloadPipeline, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    """The bytes arrive between two rows that name them, so the run refuses the first row's reference only."""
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
def test_batch_refusal_preserves_an_earlier_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    exercise_batch_refusal(PayloadPipeline.create(tmp_path, sinks=("out", "failed")), monkeypatch, mode)


def _record_batch_refusal(pipeline: PayloadPipeline, monkeypatch: pytest.MonkeyPatch) -> str:
    shared, good = pipeline.register(_LATE), pipeline.register(b"ok\n")
    pipeline.source_rows(
        {"name": "a", "early_ref": shared, "blob_ref": shared},
        {"name": "b", "early_ref": good, "blob_ref": shared},
        {"name": "c", "early_ref": good, "blob_ref": good},
    )
    pipeline.config["concurrency"] = {"max_workers": 1}
    pipeline.transform(
        "first",
        "blob_text_expand",
        source="rows",
        on_success="lines",
        on_error="failed",
        include_index=False,
        blob_ref_field="early_ref",
        output_field="early_line",
    )
    pipeline.config["aggregations"] = [
        {
            "name": "gather",
            "plugin": "batch_replicate",
            "input": "lines",
            "on_success": "blobs",
            "on_error": "discard",
            "trigger": {"count": 3},
            "output_mode": "transform",
            "options": {**OBSERVED, "include_copy_index": False},
        }
    ]
    _expand(pipeline, "blobs", on_error="failed")
    _run_with_second_refusal(pipeline, monkeypatch, shared)
    assert sorted((row["name"], row["early_line"]) for row in pipeline.rows("failed")) == [("a", "registered later"), ("b", "ok")]
    assert [row["name"] for row in pipeline.rows()] == ["c"]
    return shared


def _run_with_second_refusal(pipeline: PayloadPipeline, monkeypatch: pytest.MonkeyPatch, shared: str) -> None:
    prepare = row_references.prepare_uses
    seen = 0

    def refuse_second(*args: Any, **kwargs: Any):
        nonlocal seen
        if any(field == "source_data_ref" for field, _ in kwargs.get("direct", ())) and shared in kwargs["manifest"].digests:
            seen += 1
            if seen == 2:
                raise PayloadUnregisteredError((shared,))
        return prepare(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(row_references, "prepare_uses", refuse_second)
        _finished_with_row_errors(pipeline, pipeline.run())
    assert sorted(item["evidence"]["owner_table"] for item in pipeline.refusals()) == ["aggregation_result_outputs", "rows"]


def test_batch_refusal_preserves_a_waiting_publication_on_the_other_branch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pipeline = PayloadPipeline.create(tmp_path, sinks=("out", "failed", "out2", "failed2"))
    shared, good = pipeline.register(_LATE), pipeline.register(b"ok\n")
    pipeline.source_rows(*({"name": name, "blob_ref": shared if name in "ab" else good} for name in "abcd"))
    pipeline.config["concurrency"] = {"max_workers": 1}
    pipeline.config["gates"] = [
        {
            "name": "split",
            "input": "rows",
            "condition": "True",
            "on_error": "discard",
            "routes": {"true": "fork", "false": "fork"},
            "fork_to": ["left", "right"],
        }
    ]
    pipeline.config["aggregations"] = [
        {
            "name": name,
            "plugin": "batch_replicate",
            "input": source,
            "on_success": output,
            "on_error": "discard",
            "trigger": {"count": count},
            "output_mode": "transform",
            "options": {**OBSERVED, "include_copy_index": False},
        }
        for name, source, output, count in (("two", "lx", "l2", 2), ("four", "rx", "r2", 4))
    ]
    pipeline.transform("pl", "passthrough", source="left", on_success="lx")
    pipeline.transform("pr", "passthrough", source="right", on_success="rx")
    _expand(pipeline, "l2", on_error="failed")
    pipeline.transform("other", "blob_text_expand", source="r2", on_success="out2", on_error="failed2", include_index=False)
    _run_with_second_refusal(pipeline, monkeypatch, shared)
    for suffix in ("", "2"):
        assert sorted(row["name"] for row in pipeline.rows(f"out{suffix}")) == ["c", "d"]
        assert sorted(row["name"] for row in pipeline.rows(f"failed{suffix}")) == ["a", "b"]


def exercise_batch_refusal(pipeline: PayloadPipeline, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    _record_batch_refusal(pipeline, monkeypatch)
    original, recorded = pipeline.run_id(), (pipeline.outcomes(), pipeline.errors())
    pipeline.config.update(run_mode=mode, replay_from=original)
    _finished_with_row_errors(pipeline, pipeline.run())
    assert pipeline.run_id() != original
    assert (pipeline.outcomes(), pipeline.errors()) == recorded


@pytest.mark.parametrize("mode", ["replay", "verify"])
@pytest.mark.parametrize("control", ["no_acceptance", "ordinary_row", "named_step"])
def test_earlier_reader_still_gets_an_applicable_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, control: str) -> None:
    """Vary one fact at source lookup. The recorded output still requires the early read to succeed."""
    pipeline = PayloadPipeline.create(tmp_path, sinks=("out", "failed"))
    shared = _record_batch_refusal(pipeline, monkeypatch)
    original = pipeline.run_id()
    pipeline.config.update(run_mode=mode, replay_from=original)
    read_fields = row_references.settled_page_on
    read_decisions = rejections.refused_references_on

    def without_earlier_acceptance(*args: Any, **kwargs: Any):
        accepted = read_fields(*args, **kwargs)
        return {
            prefix: replace(manifest, entries=tuple(e for e in manifest.entries if (e.sha256, e.field) != (shared, "early_ref")))
            for prefix, manifest in accepted.items()
        }

    def applicable_decision(conn: Connection, **kwargs: Any) -> dict[tuple[str, ...], rejections.RefusedReference]:
        decisions = read_decisions(conn, **kwargs)
        for key, decision in decisions.items():
            if decision.batch_output and len(key) == 2:
                if control == "ordinary_row":
                    decisions[key] = replace(decision, batch_output=False)
                else:
                    steps = tuple(ref[2] for ref in kwargs["references"] if len(ref) == 3 and ref[:2] == key)
                    decisions[key] = replace(decision, steps=decision.steps + steps)
        return decisions

    if control == "no_acceptance":
        monkeypatch.setattr(replay_payload_store, "settled_page_on", without_earlier_acceptance)
    else:
        monkeypatch.setattr(rejections, "refused_references_on", applicable_decision)
    result = pipeline.run()
    assert result.exit_code == (4 if mode == "replay" else 2), (result.output, result.exception)
    assert "sink output differs from the source run" in result.output
    assert pipeline.run_id() != original
    assert any(
        error["field"] == "early_ref" and error["reason"] == "blob_not_found" and error["blob_ref"] == shared for error in pipeline.errors()
    )


@pytest.mark.parametrize("mode", ["replay", "verify"])
def test_replay_stops_when_the_source_run_lost_its_recorded_decision(tmp_path: Path, mode: str) -> None:
    """A row without its association and without a refusal is damaged evidence, not a second refusal."""
    pipeline = PayloadPipeline.create(tmp_path, sinks=("out", "failed"))
    present = pipeline.register(b"usable text\n")
    pipeline.source_rows({"name": "absent", "blob_ref": _ABSENT}, {"name": "good", "blob_ref": present})
    _expand(pipeline, "rows", on_error="failed")
    _finished_with_row_errors(pipeline, pipeline.run())
    (refusal,) = pipeline.refusals()
    pipeline.lose_refusal(refusal["decision_key"])
    assert pipeline.register(_LATE) == _ABSENT
    pipeline.config.update(run_mode=mode, replay_from=pipeline.run_id(), concurrency={"max_workers": 1})
    result = pipeline.run()
    assert result.exit_code == 4, (result.output, result.exception)
    assert "Payload dependency lacks an accepted site or applicable refusal" in str(result.output) + str(result.exception)


@pytest.mark.parametrize("mode", ["replay", "verify"])
def test_fetch_fork_and_pdf_expansion_cross_worker_boundaries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    exercise_fetch_handoff(PayloadPipeline.create(tmp_path, sinks=("out", "raw")), monkeypatch, mode)


def exercise_fetch_handoff(pipeline: PayloadPipeline, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    pdf = minimal_pdf()
    digest = sha256(pdf).hexdigest()
    pipeline.source_rows(*({"url": f"https://found.example/{i}"} for i in range(3)))
    pipeline.config.update(concurrency={"max_workers": 1}, rate_limit={"enabled": False})
    pipeline.transform(
        "fetch",
        "blob_fetch",
        source="rows",
        on_success="fetched",
        url_field="url",
        allowed_content_types=["application/pdf"],
        http={"abuse_contact": "audit@example.org", "fetch_reason": "PDF test"},
    )
    pipeline.config["gates"] = [
        {
            "name": "split",
            "input": "fetched",
            "condition": "True",
            "on_error": "discard",
            "routes": {"true": "fork", "false": "fork"},
            "fork_to": ["documents", "originals"],
        }
    ]
    pipeline.transform("render", "pdf_rasterize", source="documents", on_success="out")
    pipeline.transform("keep", "passthrough", source="originals", on_success="raw")
    database_host = make_url(pipeline.config["landscape"]["url"]).host
    with respx.mock(assert_all_mocked=True) as server, _dns({"found.example": _IP}, database_host=database_host):
        server.get(url__regex=r".*").respond(200, content=pdf, headers={"content-type": "application/pdf"})
        original = pipeline.crash_in(monkeypatch, PDFRasterize)
        assert digest in {u[-1] for u in pipeline.uses() if u[-2]}
        result = pipeline.resume(original)
        assert result.exit_code == 0, (result.output, result.exception)
        assert [r["blob_ref"] for r in pipeline.rows("raw")] == [digest] * 3
        pages = pipeline.rows()
        assert len(pages) == 3 and all(r["page_number"] == 1 for r in pages)
        expected = {digest, *(r["page_blob_ref"] for r in pages)}
        assert expected <= {u[-1] for u in pipeline.uses() if u[-2]}
        recorded = pipeline.outcomes()
        pipeline.config.update(run_mode=mode, replay_from=original)
        monkeypatch.setattr(replay_payload_store, "SOURCE_PAGE", 2)
        from elspeth.contracts.hashing import stable_hash
        from elspeth.core.landscape.factory import RecorderFactory
        from elspeth.core.payload_ledger.uses import sites_on

        with pipeline.database() as db:
            factory = RecorderFactory.read_only(db)
            pdf_nodes = {node.node_id for node in factory.data_flow.get_nodes(original) if node.plugin_name == "pdf_rasterize"}
            pdf_states = {state.state_id for state in factory.query.get_all_node_states_for_run(original) if state.node_id in pdf_nodes}
            pdf_calls = {
                stable_hash((original, "calls", call.call_id))
                for call in factory.query.get_all_calls_for_run(original)
                if call.state_id in pdf_states
            }
        assert len(pdf_calls) == 3
        lookups: list[set[str]] = []

        def measured(conn, **kwargs):
            queries = []

            def observe(*args):
                queries.append(args[2])

            event.listen(conn, "before_cursor_execute", observe)
            try:
                result = sites_on(conn, **kwargs)
            finally:
                event.remove(conn, "before_cursor_execute", observe)
            if kwargs["run_id"] == original and kwargs["prefixes"]:
                lookups.append(set(kwargs["prefixes"]))
                assert len(queries) == 1
            return result

        from elspeth.core.payload_ledger import runtime
        from elspeth.engine.orchestrator import run_context_factory

        def collect(*args: Any, **kwargs: Any) -> replay_payload_store.SourcePayloadRefs:
            with monkeypatch.context() as probe:
                probe.setattr(runtime, "sites_on", measured)
                return replay_payload_store.collect_source_payload_refs(*args, **kwargs)

        monkeypatch.setattr(run_context_factory, "collect_source_payload_refs", collect)
        before = len(server.calls)
        result = pipeline.run()
        assert result.exit_code == 0, (result.output, result.exception)
        assert pipeline.run_id() != original and pipeline.outcomes() == recorded
        assert max(map(len, lookups)) == 2
        # The three render receipts must be checked in pages, including the short last page.
        render_pages = [page & pdf_calls for page in lookups if page & pdf_calls]
        assert set().union(*render_pages) == pdf_calls
        assert sorted(map(len, render_pages)) == [1, 2]
        assert len(server.calls) - before == (0 if mode == "replay" else 3)
        assert expected <= {u[-1] for u in pipeline.uses() if u[-2] == ""}
