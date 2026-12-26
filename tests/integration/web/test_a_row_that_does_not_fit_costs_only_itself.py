"""An uploaded row that does not fit the output is refused alone; the run page shows the others and the reason.

Real app, upload, execute route and run. The output declares ``colour`` as
text; the source promises nothing.
"""

from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID

import pytest

from elspeth.web.composer.state import CompositionState, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.sessions.protocol import CompositionStateData
from tests.integration.web.conftest import _save_composition_state_with_compose_authority
from tests.integration.web.test_a_promised_column_costs_only_its_rows import _session

_ROWS = [{"id": 1, "colour": "red"}, {"id": 2}, {"id": 3, "colour": None}, {"id": 4, "colour": "blue"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", [False, True], ids=["discard", "fallback"])
async def test_the_other_rows_are_written_and_the_run_page_names_the_reason(tmp_path: Path, fallback: bool) -> None:
    async with _session(tmp_path) as session:
        path = await session.upload("rows.jsonl", "".join(json.dumps(row) + "\n" for row in _ROWS).encode(), "application/x-ndjson")

        def output(name: str, schema: dict[str, object], on_write_failure: str) -> OutputSpec:
            options = {"path": f"outputs/{session.session_id}/{name}.jsonl", "format": "jsonl", "schema": schema}
            return OutputSpec(name=name, plugin="json", options=options, on_write_failure=on_write_failure)

        primary = output("primary", {"mode": "flexible", "fields": ["id: int", "colour: str"]}, "leftover" if fallback else "discard")
        state = CompositionState(
            source=SourceSpec(
                plugin="json",
                on_success="primary",
                options={"path": path, "format": "jsonl", "schema": {"mode": "observed"}},
                on_validation_failure="discard",
            ),
            nodes=(),
            edges=(),
            outputs=(primary, *([output("leftover", {"mode": "observed"}, "discard")] if fallback else [])),
            metadata=PipelineMetadata(name="Colours", description="One source and its outputs."),
            version=1,
        ).to_dict()
        await _save_composition_state_with_compose_authority(
            session.app.state.session_service,
            UUID(session.session_id),
            CompositionStateData(
                sources=state["sources"],
                nodes=state["nodes"],
                edges=state["edges"],
                outputs=state["outputs"],
                metadata_=state["metadata"],
                is_valid=False,
            ),
            provenance="session_seed",
        )

        run = await session.finished_run()

        assert run["status"] == ("completed" if fallback else "completed_with_failures"), run
        [written] = (tmp_path / "outputs").rglob("primary*.jsonl")
        assert [json.loads(line) for line in written.read_text().splitlines()] == [_ROWS[0], _ROWS[3]]
        status, diagnostics = await session.request("GET", f"/api/runs/{run['run_id']}/diagnostics")
        assert status == 200, diagnostics
        shown = json.dumps(diagnostics)
        assert "lacks the required field(s) colour" in shown
        assert "colour: [string_type]" in shown
        assert "schema bug" not in shown
        if fallback:
            [leftover] = (tmp_path / "outputs").rglob("leftover*.jsonl")
            assert [json.loads(line)["id"] for line in leftover.read_text().splitlines()] == [2, 3]
        else:
            summary = run["discard_summary"]
            assert summary["total"] == 2
            assert [stage["count"] for stage in summary["stages"]] == [2]
