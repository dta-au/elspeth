"""A run bound to an upload starts only from the version that the upload's row records."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from elspeth.web.execution import service as execution_service
from tests.integration.web.test_execute_refuses_file_reference_paths import INPUT_CSV, _drive

_OTHER = INPUT_CSV.replace(b"grace", b"greta")


def _bound(damage: str | None, outside: Path) -> Any:
    def edit(state: dict[str, Any], _marker: dict[str, str], _session_id: str) -> None:
        options = state["sources"]["source"]["options"]
        storage = Path(options["path"])
        options["blob_ref"] = storage.name.partition("_")[0]
        if damage is None:
            return
        if damage == "missing bytes":
            storage.unlink()
            return
        if damage == "other bytes":
            storage.write_bytes(_OTHER)
            return
        kept = storage.parent if damage.startswith("linked session") else storage
        kept.rename(outside)
        kept.symlink_to(outside, target_is_directory=outside.is_dir())
        if damage.endswith("other bytes"):
            storage.write_bytes(_OTHER)

    return edit


@pytest.mark.asyncio
async def test_a_bound_upload_runs(tmp_path: Path) -> None:
    status, body, _before, _after, outputs = await _drive(tmp_path, _bound(None, tmp_path / "outside"))
    assert status == 202, body
    (output,) = outputs
    assert (tmp_path / output).read_text() == "ada\ngrace\n"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage",
    [
        "missing bytes",
        "other bytes",
        "linked session, stored bytes",
        "linked session, other bytes",
        "linked file, stored bytes",
        "linked file, other bytes",
    ],
)
async def test_a_damaged_upload_starts_no_run(tmp_path: Path, damage: str) -> None:
    status, body, before, after, outputs = await _drive(tmp_path, _bound(damage, tmp_path / "outside"))
    assert status >= 400, body
    assert outputs == []
    assert after["runs"] == before["runs"] == 0
    retained = tmp_path / "retained-run-inputs"
    assert not retained.exists() or list(retained.iterdir()) == []


@pytest.mark.asyncio
async def test_an_upload_that_changes_during_admission_starts_no_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The checks before a run read the upload first; the copy that the run reads is compared on its own."""
    retain = execution_service.retain_execution_inputs
    changed: list[Path] = []

    def change_then_retain(*args: Any, **kwargs: Any) -> Any:
        (storage,) = (tmp_path / "blobs").glob("*/*_input.csv")
        storage.write_bytes(_OTHER)
        changed.append(storage)
        return retain(*args, **kwargs)

    monkeypatch.setattr(execution_service, "retain_execution_inputs", change_then_retain)
    status, body, before, after, outputs = await _drive(tmp_path, _bound(None, tmp_path / "outside"))
    assert len(changed) == 1
    assert status >= 400, body
    assert outputs == []
    assert after["runs"] == before["runs"] == 0
    assert list((tmp_path / "retained-run-inputs").iterdir()) == []
