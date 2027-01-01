"""Fresh Web runs check the selected local output before the engine starts."""

from pathlib import Path

import pytest

from elspeth.engine.orchestrator.run_modes import AppendTargetError
from elspeth.plugins.sinks.csv_sink import CSVSink
from elspeth.web.composer.state import OutputSpec, SourceSpec
from elspeth.web.execution.service import _sanitize_error_for_client
from elspeth.web.landscape_access import read_audit_run_status
from tests.helpers import recovered_run_app
from tests.integration.web.test_run_outcome_follows_the_audit_record import _released


def test_live_progress_names_the_output_but_not_its_path() -> None:
    message = _sanitize_error_for_client(AppendTargetError("primary", "Cannot append to /private/output.csv"))
    assert "Output 'primary' cannot append" in message and "/private" not in message


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cell,quarantine,refused",
    [(b"old", False, False), (b"old,extra", False, False), (b"old,extra", True, True), (b'"old', False, True)],
)
async def test_fresh_web_append(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cell: bytes, quarantine: bool, refused: bool) -> None:
    def source(**kwargs):
        return SourceSpec(**dict(kwargs, on_validation_failure="primary"))

    def append_output(*, options, **kwargs):
        options = dict(options, mode="append", collision_policy="append_or_create")
        if quarantine:
            options["schema"] = {"mode": "observed"}
        writer = CSVSink(options)
        record = writer._row_text({"value": "old"}, ("value",), ("value",)).encode()
        Path(options["path"]).write_bytes(record.replace(b"old", cell))
        return OutputSpec(options=options, **kwargs)

    if quarantine:
        monkeypatch.setattr(recovered_run_app, "SourceSpec", source)
    monkeypatch.setattr(recovered_run_app, "OutputSpec", append_output)
    app = recovered_run_app.recovery_app(tmp_path)
    async with app.router.lifespan_context(app):
        (run,) = await recovered_run_app.admit_runs(app, tmp_path, 1)
        await _released(app, run.id)
        finished = await app.state.session_service.get_run(run.id)
        target = tmp_path / "outputs" / str(run.session_id) / "output.csv"
        if refused:
            assert finished.status == "failed", finished
            assert "AppendTargetError" in finished.error
            assert read_audit_run_status(app.state.settings, str(run.id)) is None
            assert target.read_bytes() == b"value\r\n" + cell + b"\r\n"
        else:
            assert finished.status == "completed", finished
            assert target.read_bytes() == b"value\r\n" + cell + b"\r\nrow-of-run-0\r\n"
