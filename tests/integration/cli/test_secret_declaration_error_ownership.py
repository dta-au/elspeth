"""Declaration discovery leaves invalid settings to the ordinary command loader."""

from __future__ import annotations

import threading
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from sqlalchemy import select

from elspeth.cli import app
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import rows_table
from tests.integration.cli.test_cli import _make_minimal_settings, _seed_joinable_completed_pipeline_run, runner


@pytest.mark.parametrize(
    "arguments",
    (
        ("validate", "--settings", "{settings}"),
        ("run", "--settings", "{settings}", "--execute"),
        ("resume", "missing-run", "--settings", "{settings}"),
        ("join", "missing-run", "--settings", "{settings}"),
        (
            "explain",
            "--database",
            "{database}",
            "--settings",
            "{settings}",
            "--run",
            "latest",
            "--no-tui",
            "--row",
            "missing-row",
        ),
    ),
    ids=("validate", "run", "resume", "join", "explain"),
)
def test_unreadable_transform_is_reported_by_each_ordinary_loader(
    tmp_path: Path,
    arguments: tuple[str, ...],
) -> None:
    settings = _make_minimal_settings(tmp_path)
    document = yaml.safe_load(settings.read_text(encoding="utf-8"))
    document["transforms"] = ["hello"]
    settings.write_text(yaml.safe_dump(document), encoding="utf-8")
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}"):
        pass
    rendered = [part.format(settings=settings, database=tmp_path / "landscape.db") for part in arguments]

    result = runner.invoke(app, rendered)

    assert result.exit_code == 1
    assert "transforms.0" in result.output
    assert "valid dictionary" in result.output
    assert "Plugin configuration sections" not in result.output


def test_empty_sink_keeps_its_owned_location_in_the_error(tmp_path: Path) -> None:
    settings = _make_minimal_settings(tmp_path)
    document = yaml.safe_load(settings.read_text(encoding="utf-8"))
    document["sinks"]["default"] = None
    settings.write_text(yaml.safe_dump(document), encoding="utf-8")

    result = runner.invoke(app, ["run", "--settings", str(settings), "--execute"])

    assert result.exit_code == 1
    assert "Sink 'default' must be a mapping/object" in result.output


@pytest.mark.parametrize("command", ["run", "join"])
def test_non_text_sink_key_is_an_owned_configuration_error(tmp_path: Path, command: str) -> None:
    settings = _make_minimal_settings(tmp_path)
    document = yaml.safe_load(settings.read_text(encoding="utf-8"))
    document["sinks"] = {2026: document["sinks"]["default"]}
    document["sources"]["primary"]["on_success"] = "2026"
    settings.write_text(yaml.safe_dump(document), encoding="utf-8")
    arguments = [command]
    if command == "join":
        arguments.append("missing-run")
    arguments.extend(["--settings", str(settings)])
    if command == "run":
        arguments.append("--execute")

    result = runner.invoke(app, arguments)

    assert result.exit_code == 1
    assert "AttributeError" not in result.output


def test_read_only_commands_keep_using_a_stored_run_when_plugin_is_unknown(
    tmp_path: Path,
) -> None:
    with patch(
        "elspeth.engine.orchestrator.shutdown.shutdown_handler_context",
        autospec=True,
        return_value=nullcontext((threading.Event(), None)),
    ):
        settings, run_id = _seed_joinable_completed_pipeline_run(tmp_path)
    url = f"sqlite:///{tmp_path / 'landscape.db'}"
    with LandscapeDB.from_url(url, create_tables=False) as db, db.read_only_connection() as connection:
        row_id = connection.execute(select(rows_table.c.row_id)).scalar_one()
    document = yaml.safe_load(settings.read_text(encoding="utf-8"))
    document["sources"]["primary"]["plugin"] = "not-installed"
    settings.write_text(yaml.safe_dump(document), encoding="utf-8")

    explain = runner.invoke(
        app,
        [
            "explain",
            "--database",
            str(tmp_path / "landscape.db"),
            "--settings",
            str(settings),
            "--run",
            run_id,
            "--no-tui",
            "--row",
            row_id,
        ],
    )
    abandon = runner.invoke(app, ["abandon", run_id, "--settings", str(settings)])
    export_resume = runner.invoke(app, ["export-resume", run_id, "--settings", str(settings)])

    assert explain.exit_code == 0, explain.output
    for result in (abandon, export_resume):
        assert "Unknown source plugin" not in result.output
        assert "Configuration error" not in result.output
