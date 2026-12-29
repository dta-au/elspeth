"""A failed query of the disk is no answer that a file is not there."""

from __future__ import annotations

import errno
import os
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.core.file_queries import stat_if_present
from elspeth.plugins.infrastructure.output_paths import resolve_output_collision_path
from elspeth.plugins.sinks._local_file_effects import _snapshot
from elspeth.plugins.sinks.csv_sink import CSVSink
from elspeth.plugins.sinks.json_sink import JSONSink
from elspeth.plugins.sinks.text_sink import TextSink
from elspeth.plugins.sources.json_source import JSONSource
from tests.integration.cli.test_resume_output_content import _EARLIER, _SUFFIX, _start_directory

_SINKS: dict[str, type[Any]] = {"csv": CSVSink, "text": TextSink, "jsonl": JSONSink}


class _OneFailedQuery:
    """The first ``os.stat`` of ``target`` while ``armed`` fails, or the first after ``answered``; every other one is answered."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, target: Path, *, answered: int = 0) -> None:
        self.armed = False
        self.answered = answered
        self.failed = False
        answer = os.stat

        def stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
            if self.armed and not self.failed and not isinstance(path, int) and os.fspath(path) == str(target):
                if self.answered:
                    self.answered -= 1
                    return answer(path, *args, **kwargs)
                self.failed = True
                raise OSError(errno.EIO, os.strerror(errno.EIO), str(target))
            return answer(path, *args, **kwargs)

        monkeypatch.setattr(os, "stat", stat)


@pytest.mark.parametrize("fmt", ["csv", "text", "jsonl"])
def test_an_appending_run_keeps_the_rows_of_a_file_it_could_not_query(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fmt: str) -> None:
    root = tmp_path / "run"
    settings = _start_directory(root, fmt, "append", "append_or_create", _EARLIER[fmt])
    target = root / f"out.{_SUFFIX[fmt]}"
    query = _OneFailedQuery(monkeypatch, target)
    # The CSV output asks about its file once, when it inspects the target. The other two ask again when they prepare.
    asks: Any = {"csv": CSVSink.inspect_effect, "text": TextSink.prepare_effect, "jsonl": JSONSink.prepare_effect}[fmt]

    def asked(self: Any, *args: Any, **kwargs: Any) -> Any:
        query.armed = True
        try:
            return asks(self, *args, **kwargs)
        finally:
            query.armed = False

    monkeypatch.setattr(_SINKS[fmt], asks.__name__, asked)

    result = CliRunner().invoke(app, ["run", "--settings", str(settings), "--execute"])

    assert query.failed
    assert result.exit_code != 0
    assert target.read_text() == _EARLIER[fmt]
    assert os.strerror(errno.EIO) in result.output


@pytest.mark.parametrize("policy", ["fail_if_exists", "auto_increment"])
@pytest.mark.parametrize("taken", [["out.csv"], ["out.csv", "out-1.csv"]], ids=["first", "second"])
def test_a_name_that_cannot_be_queried_is_not_free(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy: Any, taken: list[str]) -> None:
    for name in taken:
        (tmp_path / name).write_text("kept")
    last = tmp_path / (taken[-1] if policy == "auto_increment" else "out.csv")
    query = _OneFailedQuery(monkeypatch, last)
    query.armed = True

    with pytest.raises(OSError) as refused:
        resolve_output_collision_path(tmp_path / "out.csv", policy)

    assert refused.value.errno == errno.EIO


@pytest.mark.parametrize("fmt", ["csv", "text", "jsonl"])
def test_a_target_that_cannot_be_queried_is_not_called_fine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fmt: str) -> None:
    target = tmp_path / f"out.{_SUFFIX[fmt]}"
    target.write_text(_EARLIER[fmt])
    options: dict[str, Any] = {"path": str(target), "mode": "append", "schema": {"mode": "observed"}}
    options |= {"csv": {}, "text": {"field": "name"}, "jsonl": {"format": "jsonl"}}[fmt]
    sink = _SINKS[fmt](options)
    query = _OneFailedQuery(monkeypatch, target)
    query.armed = True

    with pytest.raises(OSError) as refused:
        sink.validate_output_target()

    assert refused.value.errno == errno.EIO


def test_an_inspected_file_is_not_called_irregular_when_a_query_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "out.csv"
    target.write_text("kept")
    query = _OneFailedQuery(monkeypatch, target, answered=1)
    query.armed = True

    with pytest.raises(OSError) as refused:
        _snapshot(target)

    assert refused.value.errno == errno.EIO


def test_a_source_file_that_cannot_be_queried_is_not_called_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "run"
    settings = _start_directory(root, "jsonl", "write", None, None)
    source = root / "in.jsonl"
    source.write_text('{"id": 1, "name": "one"}\n')
    config = yaml.safe_load(settings.read_text())
    options = {"path": str(source), "format": "jsonl", "schema": {"mode": "observed"}, "on_validation_failure": "discard"}
    config["sources"]["rows"] |= {"plugin": "json", "options": options}
    settings.write_text(yaml.safe_dump(config))
    query = _OneFailedQuery(monkeypatch, source)
    load = JSONSource.load

    def loaded(self: JSONSource, ctx: Any) -> Any:
        query.armed = True
        return load(self, ctx)

    monkeypatch.setattr(JSONSource, "load", loaded)

    result = CliRunner().invoke(app, ["run", "--settings", str(settings), "--execute"])

    assert query.failed
    assert result.exit_code != 0
    assert os.strerror(errno.EIO) in result.output
    assert "not found" not in result.output


@pytest.mark.parametrize("code", [errno.EIO, errno.EACCES, errno.ENOTDIR], ids=errno.errorcode.get)
def test_only_not_found_means_that_no_file_is_there(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int) -> None:
    target = tmp_path / "file"
    assert stat_if_present(target) is None

    def refused(path: Any) -> os.stat_result:
        raise OSError(code, os.strerror(code), str(path))

    monkeypatch.setattr(os, "stat", refused)
    with pytest.raises(OSError) as failed:
        stat_if_present(target)
    assert failed.value.errno == code
