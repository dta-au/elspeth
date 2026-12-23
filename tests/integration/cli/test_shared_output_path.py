"""Two outputs of one run that write to one path: refused before the run, or every row is kept."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from elspeth.cli import app

_POLICIES: dict[str, dict[str, str]] = {
    "write": {"mode": "write"},
    "fail": {"mode": "write", "collision_policy": "fail_if_exists"},
    "auto": {"mode": "write", "collision_policy": "auto_increment"},
    "append": {"mode": "append", "collision_policy": "append_or_create"},
}
_SHARING = ("auto", "append")


def _source(tmp_path: Path, name: str, rows: str, on_success: str) -> dict[str, Any]:
    path = tmp_path / f"{name}.csv"
    path.write_text(f"id,text\n{rows}", encoding="utf-8")
    options = {"path": str(path), "schema": {"mode": "observed"}, "on_validation_failure": "discard"}
    return {"plugin": "csv", "on_success": on_success, "options": options}


def _sink(path: str, policy: str, *, plugin: str = "json", on_write_failure: str = "discard") -> dict[str, Any]:
    own = {"json": {"format": "jsonl"}, "text": {"field": "text"}, "document": {"field": "text"}, "csv": {}}[plugin]
    options = {"path": path, "schema": {"mode": "observed"}, **own, **_POLICIES[policy]}
    return {"plugin": plugin, "on_write_failure": on_write_failure, "options": options}


def _run(tmp_path: Path, sources: dict[str, Any], sinks: dict[str, Any], **landscape: Any) -> tuple[int, str]:
    settings = tmp_path / "settings.yaml"
    config = {
        "sources": sources,
        "sinks": sinks,
        "landscape": {"url": f"sqlite:///{tmp_path / 'audit.db'}", **landscape},
        "payload_store": {"base_path": str(tmp_path / "payloads")},
    }
    settings.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    result = CliRunner().invoke(app, ["run", "--settings", str(settings), "--execute"])
    return result.exit_code, result.output


def _two_sources(tmp_path: Path) -> dict[str, Any]:
    return {"one": _source(tmp_path, "one", "1,t1\n2,t2\n", "first"), "two": _source(tmp_path, "two", "3,t3\n", "second")}


@pytest.fixture
def out(tmp_path: Path) -> Path:
    folder = tmp_path / "out"
    folder.mkdir()
    return folder


@pytest.mark.parametrize("second", _POLICIES)
@pytest.mark.parametrize("first", _POLICIES)
def test_one_path_for_two_outputs_is_refused_or_keeps_every_row(tmp_path: Path, out: Path, first: str, second: str) -> None:
    path = str(out / "rows.jsonl")
    exit_code, output = _run(tmp_path, _two_sources(tmp_path), {"first": _sink(path, first), "second": _sink(path, second)})
    written = sorted(line for file in out.glob("*.jsonl") for line in file.read_text(encoding="utf-8").splitlines())
    if first in _SHARING and second in _SHARING:
        assert exit_code == 0, output
        assert [line.split('"text"')[1] for line in written] == [': "t1"}', ': "t2"}', ': "t3"}']
        return
    assert exit_code == 1, output
    assert f"Outputs 'first', 'second' write to the same target: {path}." in output
    assert "Give each output its own path" in output
    assert "collision_policy: append_or_create on all of them" in output
    assert "collision_policy: auto_increment on all of them" in output
    assert written == []
    assert not (tmp_path / "audit.db").exists()


def _relative(path: Path) -> str:
    return path.name


def _dotted(path: Path) -> str:
    return f"{path.parent}/../{path.parent.name}/{path.name}"


def _linked(path: Path) -> str:
    link = path.parent.parent / "link"
    link.symlink_to(path.parent, target_is_directory=True)
    return str(link / path.name)


@pytest.mark.parametrize("respell", [_relative, _dotted, _linked])
def test_two_spellings_of_one_path_are_one_target(
    tmp_path: Path, out: Path, monkeypatch: pytest.MonkeyPatch, respell: Callable[[Path], str]
) -> None:
    path = out / "rows.jsonl"
    other = respell(path)
    monkeypatch.chdir(out)
    sinks = {"first": _sink(str(path), "write"), "second": _sink(other, "write")}
    exit_code, output = _run(tmp_path, _two_sources(tmp_path), sinks)
    assert exit_code == 1, output
    assert f"write to the same target: {path} = {other}." in output


@pytest.mark.parametrize("plugin", ["csv", "text", "document"])
def test_every_local_file_output_is_compared(tmp_path: Path, out: Path, plugin: str) -> None:
    path = str(out / "rows.dat")
    sinks = {"first": _sink(path, "write", plugin=plugin), "second": _sink(path, "write", plugin="json")}
    exit_code, output = _run(tmp_path, _two_sources(tmp_path), sinks)
    assert exit_code == 1, output
    assert "Outputs 'first', 'second' write to the same target" in output
    assert "append_or_create" not in output


@pytest.mark.parametrize("policies", [("append", "append"), ("append", "auto"), ("auto", "append")])
def test_two_formats_cannot_share_one_file(tmp_path: Path, out: Path, policies: tuple[str, str]) -> None:
    path = str(out / "rows.dat")
    sinks = {"first": _sink(path, policies[0], plugin="csv"), "second": _sink(path, policies[1], plugin="json")}
    exit_code, output = _run(tmp_path, _two_sources(tmp_path), sinks)
    assert exit_code == 1, output
    assert "write to the same target" in output
    assert "append_or_create" not in output
    assert "collision_policy: auto_increment on all of them" in output


def test_two_formats_may_be_numbered_beside_each_other(tmp_path: Path, out: Path) -> None:
    path = str(out / "rows.dat")
    sinks = {"first": _sink(path, "auto", plugin="csv"), "second": _sink(path, "auto", plugin="json")}
    exit_code, output = _run(tmp_path, _two_sources(tmp_path), sinks)
    assert exit_code == 0, output
    assert sorted(file.name for file in out.glob("*.dat")) == ["rows-1.dat", "rows.dat"]


@pytest.mark.parametrize("policy", _POLICIES)
def test_an_output_that_also_receives_refused_rows_is_one_output(tmp_path: Path, out: Path, policy: str) -> None:
    sources = {"one": _source(tmp_path, "one", "1,t1\n", "first"), "two": _source(tmp_path, "two", '2,t2\n3,"a\nb"\n', "second")}
    sinks = {
        "first": _sink(str(out / "rows.jsonl"), policy),
        "second": _sink(str(out / "lines.txt"), "write", plugin="text", on_write_failure="first"),
    }
    _exit_code, output = _run(tmp_path, sources, sinks)
    assert "write to the same target" not in output
    assert (out / "lines.txt").read_text(encoding="utf-8") == "t2\n"
    if policy == "append":
        assert len((out / "rows.jsonl").read_text(encoding="utf-8").splitlines()) == 2


_EXPORT = {
    "enabled": True,
    "sink": "trail",
    "format": "json",
    "compartment_id": "shared-path",
    "signing_mode": "unsigned",
    "signer_key_id": "UNSIGNED",
    "total_record_limit": 10000,
    "total_byte_limit": 10000000,
    "chunk_limit": 100,
    "per_chunk_record_limit": 1000,
    "per_chunk_byte_limit": 1000000,
    "spool_root": ".elspeth/audit-export-spool/shared-path",
    "content_store": {
        "content_store_id": "shared-path-v1",
        "namespace": "shared-path",
        "root": ".elspeth/audit-export-content-store/shared-path",
        "policy_version": "v1",
        "retention_days": 1,
        "durability": "fsync",
    },
}


@pytest.mark.parametrize("policy", [*_POLICIES, "own path"])
@pytest.mark.parametrize("export_policy", ["write", "fail"])
def test_the_audit_export_needs_its_own_path(
    tmp_path: Path, out: Path, monkeypatch: pytest.MonkeyPatch, export_policy: str, policy: str
) -> None:
    monkeypatch.chdir(tmp_path)
    trail = _sink("out/../out/trail.json", export_policy)
    trail["options"]["format"] = "json"
    own = policy == "own path"
    rows = _sink(str(out / ("rows.jsonl" if own else "trail.json")), "write" if own else policy)
    sources = {"one": _source(tmp_path, "one", "1,t1\n2,t2\n", "rows")}
    exit_code, output = _run(tmp_path, sources, {"trail": trail, "rows": rows}, export=_EXPORT)
    if own:
        assert exit_code == 0, output
        assert len((out / "rows.jsonl").read_text(encoding="utf-8").splitlines()) == 2
        assert (out / "trail.json").stat().st_size > 0
        return
    assert exit_code == 1, output
    assert "The audit export 'trail' and output 'rows' write to the same target: out/../out/trail.json." in output
    assert list(out.iterdir()) == []
