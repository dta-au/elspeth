"""Local output permissions at publication and on either side of an interrupted swap."""

from __future__ import annotations

import csv
import errno
import json
import os
import shutil
import stat
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import select
from typer.testing import CliRunner

import elspeth
from elspeth.cli import app
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import runs_table
from elspeth.plugins.sinks import _local_file_effects as effects
from tests.integration.audit.test_export import _audit_export_config
from tests.integration.pipeline.quarantine_resume_matrix import lapse_crashed_leases

type Settings = dict[str, Any]


@pytest.fixture(autouse=True)
def _isolate_outputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ELSPETH_EFFECT_SPOOL_DIR", str(tmp_path / "spool"))


def _command(cfg: Settings, resume: str | None = None) -> list[str]:
    path = Path.cwd() / "settings.yaml"
    path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    args = ["resume", resume] if resume else ["run", "--format", "json"]
    return ["--no-dotenv", *args, "--execute", "--settings", str(path)]


def _publish(cfg: Settings, *, resume: str | None = None) -> None:
    result = CliRunner().invoke(app, _command(cfg, resume))
    assert result.exit_code == 0, f"{result.output}\n{result.exception!r}"


_CHILD = """
import os
import sys
from pathlib import Path

from elspeth.cli import app
from elspeth.plugins.sinks import _local_file_effects as effects

target = Path(sys.argv[1])
if sys.argv[2] == "before":
    replace = os.replace
    def cut(src, dst, *args, **kwargs):
        if Path(dst) == target and Path(src).suffix == ".stage":
            os._exit(137)
        return replace(src, dst, *args, **kwargs)
    os.replace = cut
else:
    def after(path):
        if path == target:
            os._exit(137)
    effects._after_replace = after
app(sys.argv[3:])
"""


def _interrupt(cfg: Settings, target: Path, *, before: bool = False) -> str:
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join([str(Path(elspeth.__file__).resolve().parents[1]), *filter(None, [env.get("PYTHONPATH")])])
    stopped = subprocess.run(
        [sys.executable, "-c", _CHILD, str(target), "before" if before else "after", *_command(cfg)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert stopped.returncode == 137, (stopped.stdout, stopped.stderr)
    with LandscapeDB.from_url(cfg["landscape"]["url"], create_tables=False) as db:
        with db.connection() as conn:
            run = conn.execute(select(runs_table.c.run_id).where(runs_table.c.status == "running")).scalar_one()
        lapse_crashed_leases(db, run, seat=True)
    return run


def _settings(root: Path, kind: str, mode: str, number: int, *, numbered: bool = False) -> tuple[Path, Settings]:
    source = root / "in.jsonl"
    row = {"id": number, "name": "old" if number == 1 else "new"}
    source.write_text(json.dumps(row) + "\n")
    target = root / f"data.{kind}"
    options: Settings = {"path": str(target), "mode": mode, "schema": {"mode": "observed"}}
    if kind in ("json", "jsonl"):
        options["format"] = kind
    if kind in ("document", "text"):
        options["field"] = "name"
    if mode == "append":
        options["collision_policy"] = "append_or_create"
    if numbered:
        options["collision_policy"] = "auto_increment"
    return target, {
        "sources": {
            "rows": {
                "plugin": "json",
                "on_success": "out",
                "options": {
                    "path": str(source),
                    "format": "jsonl",
                    "on_validation_failure": "discard",
                    "schema": {"mode": "observed"},
                },
            }
        },
        "sinks": {"out": {"plugin": "json" if kind == "jsonl" else kind, "on_write_failure": "discard", "options": options}},
        "landscape": {"url": f"sqlite:///{root / 'audit.db'}"},
        "payload_store": {"base_path": str(root / "payloads")},
    }


def _words(path: Path) -> list[str]:
    if path.suffix == ".csv":
        with path.open(newline="") as stream:
            return [row["name"] for row in csv.DictReader(stream)]
    if path.suffix == ".json":
        return [row["name"] for row in json.loads(path.read_text())]
    if path.suffix == ".jsonl":
        return [json.loads(line)["name"] for line in path.read_text().splitlines()]
    return path.read_text().splitlines()


def _access(path: Path) -> tuple[int, int]:
    info = path.stat()
    return stat.S_IMODE(info.st_mode), info.st_gid


def _seed(root: Path, kind: str = "csv") -> Path:
    target, cfg = _settings(root, kind, "write", 1)
    _publish(cfg)
    assert _words(target) == ["old"]
    target.chmod(0o664)
    return target


def _other_group(group: int) -> int:
    choices = sorted((set(os.getgroups()) | {os.getegid()}) - {group})
    if not choices:
        pytest.skip("needs a second permitted group")
    return choices[0]


@pytest.mark.parametrize(
    "kind,mode",
    [
        ("csv", "append"),
        ("csv", "write"),
        ("jsonl", "append"),
        ("json", "write"),
        ("jsonl", "write"),
        ("text", "append"),
        ("text", "write"),
        ("document", "write"),
    ],
)
def test_replacement(tmp_path: Path, kind: str, mode: str) -> None:
    target = _seed(tmp_path, kind)
    before = target.stat()
    _, cfg = _settings(tmp_path, kind, mode, 2)
    _publish(cfg)
    assert _words(target) == (["old", "new"] if mode == "append" else ["new"])
    assert target.stat().st_ino != before.st_ino
    assert _access(target) == (0o664, before.st_gid)


@pytest.mark.parametrize("change_group", [False, True])
def test_mode_at_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change_group: bool) -> None:
    target = _seed(tmp_path)
    group = target.stat().st_gid
    if change_group:
        group = _other_group(group)
    original = effects._bounded_lock
    observed = []

    @contextmanager
    def at_lock(lock: Path) -> Iterator[None]:
        with original(lock):
            if lock.parent == tmp_path and target.name in lock.name:
                if change_group:
                    os.chown(target, -1, group)
                target.chmod(0o640)
                observed.append(_access(target))
            yield

    monkeypatch.setattr(effects, "_bounded_lock", at_lock)
    _, cfg = _settings(tmp_path, "csv", "append", 2)
    _publish(cfg)
    assert observed == [(0o640, group)]
    assert _words(target) == ["old", "new"]
    assert _access(target) == observed[0]


def test_only_ordinary_access_bits_follow_the_output(tmp_path: Path) -> None:
    target = _seed(tmp_path)
    target.chmod(0o7754)
    assert _access(target)[0] == 0o7754
    _, cfg = _settings(tmp_path, "csv", "write", 2)
    _publish(cfg)
    assert _words(target) == ["new"]
    assert _access(target)[0] == 0o754


def test_optional_mode_change_can_be_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = _seed(tmp_path)
    original = os.fchmod

    def refuse(fd: int, mode: int) -> None:
        if mode == 0o664:
            raise PermissionError("mode change refused")
        original(fd, mode)

    monkeypatch.setattr(os, "fchmod", refuse)
    _, cfg = _settings(tmp_path, "csv", "write", 2)
    _publish(cfg)
    assert _words(target) == ["new"]
    assert _access(target)[0] == 0o600


@pytest.mark.parametrize("where", ["target", "inherited"])
def test_acl_stays_private(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str) -> None:
    tool = shutil.which("setfacl")
    if not tool:
        pytest.skip("need setfacl for the POSIX ACL fixture")
    folder = tmp_path / "output"
    folder.mkdir()
    target = folder / "data.csv"

    def publish(mode: str, number: int) -> None:
        _, cfg = _settings(tmp_path, "csv", mode, number)
        cfg["sinks"]["out"]["options"]["path"] = str(target)
        _publish(cfg)

    publish("write", 1)
    target.chmod(0o664)
    before = target.stat()
    uid = 65534 if before.st_uid != 65534 else 65533
    default = where == "inherited"
    entry = ("d:" if default else "") + f"u:{uid}:r--"
    host = folder if default else target
    result = subprocess.run([tool, "-m", entry, str(host)], capture_output=True, text=True, env={**os.environ, "LC_ALL": "C"})
    if result.returncode and "not supported" in result.stderr.lower():
        pytest.skip(f"filesystem lacks POSIX ACL support: {result.stderr.strip()}")
    assert result.returncode == 0, result.stderr
    attr = "system.posix_acl_default" if default else "system.posix_acl_access"
    assert attr in os.listxattr(host)
    assert _access(target)[0] == 0o664
    if default:
        assert "system.posix_acl_access" not in os.listxattr(target)
    original = effects._bounded_lock
    staged = []

    @contextmanager
    def at_lock(lock: Path) -> Iterator[None]:
        with original(lock):
            if lock.parent == folder and target.name in lock.name:
                (stage,) = folder.glob(f".{target.name}.elspeth-*.stage")
                staged.append((_access(stage)[0], "system.posix_acl_access" in os.listxattr(stage)))
            yield

    monkeypatch.setattr(effects, "_bounded_lock", at_lock)
    publish("append", 2)
    assert staged == [(0o600, default)]
    assert target.stat().st_ino != before.st_ino
    assert _words(target) == ["old", "new"]
    assert _access(target)[0] == 0o600


def test_unassignable_group(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = _seed(tmp_path)
    group = _other_group(target.stat().st_gid)
    os.chown(target, -1, group)
    target.chmod(0o664)
    original = os.fchown

    def deny_change(fd: int, uid: int, gid: int) -> None:
        if gid == group:
            assert stat.S_IMODE(os.fstat(fd).st_mode) == 0o600
            raise PermissionError("simulated group assignment failure")
        original(fd, uid, gid)

    monkeypatch.setattr(os, "fchown", deny_change)
    _, cfg = _settings(tmp_path, "csv", "append", 2)
    _publish(cfg)
    assert _words(target) == ["old", "new"]
    assert _access(target)[0] == 0o600


@pytest.mark.parametrize("mask", [0o002, 0o077])
def test_new_and_numbered(tmp_path: Path, mask: int) -> None:
    old = os.umask(mask)
    try:
        target, cfg = _settings(tmp_path, "csv", "write", 1)
        _publish(cfg)
        assert _access(target)[0] == 0o600
        target.chmod(0o664)
        _, cfg = _settings(tmp_path, "csv", "write", 2, numbered=True)
        _publish(cfg)
        assert _access(target)[0] == 0o664 and _words(target) == ["old"]
        numbered = tmp_path / "data-1.csv"
        assert _access(numbered)[0] == 0o600 and _words(numbered) == ["new"]
    finally:
        os.umask(old)


def test_identical(tmp_path: Path) -> None:
    target = _seed(tmp_path)
    before = target.stat()
    _, cfg = _settings(tmp_path, "csv", "write", 1)
    _publish(cfg)
    assert target.stat().st_ino == before.st_ino
    assert _access(target) == (0o664, before.st_gid)


def test_private_audit(tmp_path: Path) -> None:
    audit = tmp_path / "audit.json"
    for number in (1, 2):
        _, cfg = _settings(tmp_path, "csv", "write", number)
        cfg["landscape"]["export"] = _audit_export_config(signed=False)
        cfg["sinks"]["audit_export"] = {
            "plugin": "json",
            "on_write_failure": "discard",
            "options": {"path": str(audit), "schema": {"mode": "observed"}},
        }
        _publish(cfg)
        assert _access(audit)[0] == 0o600
        if number == 1:
            earlier = audit.read_bytes()
            audit.chmod(0o664)
        else:
            assert audit.read_bytes() != earlier


@pytest.mark.timing_sensitive
@pytest.mark.parametrize("refusal", [None, "reset", "acl"])
def test_resume_before_swap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: str | None) -> None:
    target = _seed(tmp_path)
    _, cfg = _settings(tmp_path, "csv", "append", 2)
    cfg["sources"]["rows"]["options"]["snapshot_for_resume"] = True
    run = _interrupt(cfg, target, before=True)
    (stage,) = tmp_path.glob(f".{target.name}.elspeth-*.stage")
    assert _words(target) == ["old"]
    staged, original = _access(stage), _access(target)
    target.chmod(0o640 if refusal == "acl" else 0o600)
    if refusal == "reset":
        change_mode = os.fchmod
        refused = []

        def refuse_reset(fd: int, mode: int) -> None:
            if os.path.samestat(os.fstat(fd), stage.stat()):
                refused.append(mode)
                raise PermissionError("private mode refused")
            change_mode(fd, mode)

        monkeypatch.setattr(os, "fchmod", refuse_reset)
        result = CliRunner().invoke(app, _command(cfg, run))
        assert result.exit_code != 0 and refused == [0o600], result.output
        assert _words(target) == ["old"] and _access(stage) == original
        return
    if refusal == "acl":
        checked = []

        read_attribute = os.getxattr

        def refuse_query(fd: int, name: str, **kwargs: Any) -> bytes:
            if name == "system.posix_acl_access":
                checked.append(_access(stage)[0])
                raise PermissionError("access list query refused")
            return read_attribute(fd, name, **kwargs)

        monkeypatch.setattr(os, "getxattr", refuse_query)
    _publish(cfg, resume=run)
    if refusal == "acl":
        assert checked and all(mode == 0o600 for mode in checked)
    assert _words(target) == ["old", "new"]
    assert _access(target)[0] == 0o600 and not stage.exists()
    assert staged == original


@pytest.mark.timing_sensitive
@pytest.mark.parametrize("mode", [0o600, 0o664])
def test_resume_after_swap(tmp_path: Path, mode: int) -> None:
    target = _seed(tmp_path)
    target.chmod(mode)
    group = target.stat().st_gid
    _, cfg = _settings(tmp_path, "csv", "append", 2)
    cfg["sources"]["rows"]["options"]["snapshot_for_resume"] = True
    run = _interrupt(cfg, target)
    published = (target.stat().st_ino, _access(target))
    assert _words(target) == ["old", "new"]
    _publish(cfg, resume=run)
    assert (target.stat().st_ino, _access(target)) == published
    assert _words(target) == ["old", "new"]
    assert _access(target) == (mode, group)


@pytest.mark.parametrize("code,kept", [(errno.ENODATA, True), (errno.EOPNOTSUPP, True), (errno.EIO, False)])
def test_replacement_keeps_the_bits_where_no_access_list_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, kept: bool
) -> None:
    target, cfg = _settings(tmp_path, "csv", "write", 1)
    _publish(cfg)
    target.chmod(0o640)

    def no_list(*_args: object) -> bytes:
        raise OSError(code, "no access list")

    monkeypatch.setattr(os, "getxattr", no_list)
    _, cfg = _settings(tmp_path, "csv", "write", 2)
    _publish(cfg)
    assert _words(target) == ["new"]
    assert stat.S_IMODE(target.stat().st_mode) == (0o640 if kept else 0o600)
