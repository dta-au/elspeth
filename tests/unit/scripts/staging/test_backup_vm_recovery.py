"""Safety properties of scripts/staging/backup_vm_recovery.py.

No Docker, sudo or network: a FakeHost plays the subprocess boundary and a
real LocalDirectoryStore writes into tmp_path.
"""

from __future__ import annotations

import dataclasses
import gzip
import io
import json
import os
import signal
import subprocess
import sys
import tarfile
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from scripts.staging import backup_vm_recovery as backup
from scripts.staging.opslib import CommandFailed, CommandResult, OperationFailed, UsageError, run_tool

POSTGRES = "db-a"
WEB = "web-a"
GATEWAY = "gateway-a"
IDLE = {"composer": 0, "runs": 0, "states": 5, "messages": 9, "blobs": 2}


def physical_archive() -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        data = b"16\n"
        info = tarfile.TarInfo("PG_VERSION")
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    return gzip.compress(buffer.getvalue())


def container(name: str, *, mounts: list[dict[str, str]], env: list[str] | None = None) -> dict[str, object]:
    return {
        "Id": "id-" + name,
        "Name": "/" + name,
        "Image": "image-" + name,
        "Config": {"Env": env or ["PATH=/usr/bin"]},
        "Mounts": mounts,
        "NetworkSettings": {"Networks": {"net": {"NetworkID": "net-1"}}},
    }


@dataclass
class FakeHost:
    """The subprocess boundary: models paused containers, activity counts and a verification copy."""

    activity: Callable[[str, int], dict[str, int]] = lambda name, index: dict(IDLE)
    free_bytes: int = 10 * 1024**3
    fingerprints: list[str] = field(default_factory=lambda: ["fp-1"] * 4)
    fail_stream: str | None = None
    unpause_fails: bool = False
    unpause_hangs: frozenset[str] = frozenset()
    pause_fails: frozenset[str] = frozenset()
    on_stream: Callable[[str], None] | None = None
    paused: set[str] = field(default_factory=set)
    verifier_accepts_corruption: bool = False
    hmac_in_env: bool = False
    events: list[tuple[str, str]] = field(default_factory=list)
    calls: list[tuple[str, ...]] = field(default_factory=list)
    activity_reads: int = 0
    corrupted: bool = False
    restore_error: BaseException | None = None
    snapshot: str = "40:45:40,41"
    restore_timeouts: list[float] = field(default_factory=list)
    restore_free: int = 10 * 1024**3
    restored: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    drift: str | None = None
    launched: list[str] = field(default_factory=list)
    fail_step: str | None = None

    def containers(self) -> list[dict[str, object]]:
        env = ["ELSPETH_JUDGE_METADATA_HMAC_KEY=x"] if self.hmac_in_env else None
        return [
            container(
                POSTGRES, mounts=[{"Type": "volume", "Name": "pgdata", "Destination": "/var/lib/postgresql/data", "Source": "/v/pg"}]
            ),
            container(
                WEB,
                env=env,
                mounts=[
                    {"Type": "volume", "Name": "state", "Destination": "/app/state", "Source": "/v/state"},
                    {"Type": "bind", "Name": "", "Destination": "/app/config", "Source": "/srv/config/app.yaml"},
                ],
            ),
            container(GATEWAY, mounts=[]),
        ]

    @staticmethod
    def _strip(argv: Sequence[str]) -> list[str]:
        args = list(argv)
        return args[2:] if args[:2] == ["sudo", "-n"] else args

    def run(self, argv: Sequence[str], *, stdin: bytes | None = None, timeout: float | None = None) -> CommandResult:
        self.calls.append(tuple(argv))
        args = self._strip(argv)
        ok = CommandResult(0, b"", b"")
        if args[:2] == ["docker", "ps"]:
            return CommandResult(0, b"id-db-a\nid-web-a\nid-gateway-a\n", b"")
        if args[:2] == ["docker", "inspect"]:
            wanted = set(args[2:])
            found = [item for item in self.containers() if item["Id"] in wanted or str(item["Name"]).lstrip("/") in wanted]
            return CommandResult(0, json.dumps(found).encode(), b"")
        if args[:3] in (["docker", "image", "inspect"], ["docker", "network", "inspect"]):
            return CommandResult(0, b"[{}]", b"")
        if args[:3] == ["docker", "volume", "inspect"]:
            return CommandResult(0, json.dumps([{"Name": name, "Mountpoint": "/v/" + name} for name in args[3:]]).encode(), b"")
        if args[:2] == ["docker", "pause"]:
            self.events.append(("pause", args[2]))
            if args[2] in self.pause_fails:
                return CommandResult(1, b"", b"pause failed")
            self.paused.add(args[2])
            return ok
        if args[:2] == ["docker", "unpause"]:
            self.events.append(("unpause", args[2]))
            if args[2] in self.unpause_hangs:
                # What subprocess.run(timeout=60) raises when docker hangs.
                raise subprocess.TimeoutExpired(list(argv), timeout or 0)
            if args[2] not in self.paused:
                return CommandResult(1, b"", b"container is not paused")
            if self.unpause_fails:
                return CommandResult(1, b"", b"busy")
            self.paused.discard(args[2])
            return ok
        if args[:3] == ["docker", "container", "inspect"] and "{{.State.Paused}}" in args:
            return CommandResult(0, b"true\n" if args[-1] in self.paused else b"false\n", b"")
        if args[:2] == ["docker", "exec"] and backup.ACTIVITY_SQL in args:
            name = args[2]
            value = self.activity(name, self.activity_reads)
            self.activity_reads += 1
            self.events.append(("activity", json.dumps(value, sort_keys=True)))
            return CommandResult(0, json.dumps(value).encode(), b"")
        if args[:2] == ["docker", "exec"]:
            if "pg_database_size" in args[-1]:
                return CommandResult(0, b"12345678", b"")
            if "pg_current_snapshot()" in args[-1]:
                return CommandResult(0, self.snapshot.encode(), b"")
            if "pg_database" in args[-1]:
                if self.fail_step == "database_name":
                    return CommandResult(0, b'["elspeth_sessions","private diagnostic"]', b"")
                return CommandResult(0, b'["elspeth_sessions","postgres"]', b"")
            if "pg_isready" in args[-1]:
                return ok
            if stdin and b"pg_get_constraintdef" in stdin:
                restored = args[3] in self.launched
                maintenance = len(self.launched) == 2 if restored else args[args.index("-d") + 1] == "postgres"
                if maintenance:
                    return CommandResult(0, b"[]\n", b"")
                keys = [["public", "child", "parent_id_fkey", "FOREIGN KEY (id) REFERENCES public.parent(id)", True]]
                if restored and self.drift == "keys":
                    keys[0][3] = "FOREIGN KEY (id) REFERENCES public.another(id)"
                count = 4 if restored and self.drift == "rows" else 5
                return CommandResult(0, (json.dumps(keys) + "\n" + json.dumps(["public", "child", count, "p"]) + "\n").encode(), b"")
        if args[:2] == ["docker", "create"]:
            self.launched.append(args[args.index("--name") + 1])
            if self.fail_step in ("lost_create", "name_collision"):
                raise subprocess.TimeoutExpired(argv, 60)
            if self.fail_step == "interrupt_create":
                os.kill(os.getpid(), signal.SIGHUP)
            return ok
        if args[:3] == ["docker", "container", "inspect"] and args[-1] in self.launched:
            create = next(call for call in self.calls if "create" in call and args[-1] in call)
            owner = create[create.index("--label") + 1].split("=", 1)[1]
            return CommandResult(0, b"other" if self.fail_step == "name_collision" else owner.encode(), b"")
        if args[:2] == ["docker", "start"]:
            assert args[-1] in self.launched
            return ok
        if args[:2] == ["docker", "rm"]:
            assert "--volumes" in args and "--force" in args
            if self.fail_step == "cleanup":
                return CommandResult(1, b"", b"busy")
            self.removed.append(args[-1])
            return ok
        if args[:2] == ["docker", "run"]:
            if "df" in args:
                return CommandResult(
                    0,
                    f"Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/fs 1 1 {self.restore_free // 1024} 1% /\n".encode(),
                    b"",
                )
            self.events.append(("pg_verifybackup", args[-1]))
            accepted = not self.corrupted or self.verifier_accepts_corruption
            return ok if accepted else CommandResult(1, b"", b"checksum mismatch")
        if args[:3] == ["python3", "-B", "-c"]:
            code = args[3]
            if code == backup.DISK_FREE:
                return CommandResult(0, str(self.free_bytes).encode(), b"")
            if code == backup.SOURCE_FINGERPRINT:
                return CommandResult(0, self.fingerprints.pop(0).encode(), b"")
            if code == backup.CORRUPT_PG_VERSION:
                self.corrupted = True
                return CommandResult(0, b"31360a", b"")
            if code == backup.RESTORE_PG_VERSION:
                self.corrupted = False
                return ok
            if code == backup.REMOVE_TREE:
                self.events.append(("remove_copy", args[4]))
                if self.fail_step in ("remove_copy", "extract"):
                    return CommandResult(1, b"", b"private diagnostic")
                return ok
        if args[:1] == ["git"]:
            return ok
        raise AssertionError(f"unexpected command {args}")

    def stream(self, argv: Sequence[str], *, gzip: bool = False) -> Iterator[bytes]:
        self.calls.append(tuple(argv))
        args = self._strip(argv)
        label = " ".join(args)
        self.events.append(("stream", label))
        if self.on_stream is not None:
            self.on_stream(label)
        if self.fail_stream is not None and self.fail_stream in label:
            yield b"partial"
            raise CommandFailed(argv, 3, b"disk full")
        yield physical_archive() if "pg_basebackup" in args else b"artifact-bytes"

    def feed(self, argv: Sequence[str], chunks: Iterator[bytes], *, timeout: float = 300.0) -> bytes:
        self.calls.append(tuple(argv))
        consumed = b"".join(chunks)
        self.events.append(("feed", " ".join(self._strip(argv))[:40]))
        assert consumed
        if backup.EXTRACT in argv and self.fail_step == "extract":
            raise OSError("private diagnostic")
        if ("--list" in argv and self.fail_step == "toc") or ("psql" in argv and self.fail_step == "globals"):
            raise CommandFailed(argv, 3, b"private diagnostic")
        if "pg_restore" in argv and "--exit-on-error" in argv:
            self.restore_timeouts.append(timeout)
            self.restored.append(argv[argv.index("-i") + 1])
            if self.fail_step == "last" and len(self.restored) == 2:
                raise CommandFailed(argv, 3, b"private diagnostic")
            if self.restore_error is not None:
                raise self.restore_error
        return b""


@pytest.fixture(autouse=True)
def admitted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    def check(socket_dir: Path, user: str, kind: str) -> None:
        assert socket_dir.is_dir()
        seen.append(kind)

    load = backup.load_restore_probe

    def fake_probe() -> Callable[[Path, str, str], None]:
        load()
        return check

    monkeypatch.setattr(backup, "load_restore_probe", fake_probe)
    return seen


def make_capture(tmp_path: Path, host: FakeHost, **overrides: object) -> backup.RecoveryCapture:
    destination = tmp_path / "destination"
    destination.mkdir(exist_ok=True)
    (tmp_path / "etc").mkdir(exist_ok=True)
    base = backup.BackupConfig(
        postgres=(POSTGRES,),
        writers=(WEB, GATEWAY),
        verification_container=WEB,
        prefix="deployment/recovery",
        lock_file=tmp_path / "lock",
        host_config_root=tmp_path / "etc",
        drain_poll_seconds=0.0,
    )
    config = dataclasses.replace(base, **overrides)
    store = backup.LocalDirectoryStore(destination, repo_root=tmp_path / "repo")
    return backup.RecoveryCapture(config=config, runner=host, store=store, sleep=lambda seconds: None, label="label")


def index_of(events: list[tuple[str, str]], kind: str) -> int:
    return next(position for position, (event, _detail) in enumerate(events) if event == kind)


def previous_pointer(root: Path) -> Path:
    current = root / "destination" / "deployment" / "recovery" / "CURRENT.json"
    current.parent.mkdir(parents=True)
    current.write_bytes(b'{"prefix":"previous/"}')
    return current


def test_readable_toc_with_damaged_data_preserves_previous_set(tmp_path: Path) -> None:
    current = previous_pointer(tmp_path)
    host = FakeHost(restore_error=CommandFailed(["pg_restore"], 3, b"private COPY data"))
    with pytest.raises(OperationFailed, match=r"elspeth_sessions.dump.*pg_restore"):
        make_capture(tmp_path, host).run()
    assert current.read_bytes() == b'{"prefix":"previous/"}'
    assert host.removed == host.restored and len(host.restored) == 1
    assert any("--list" in call for call in host.calls)
    for path in current.parent.rglob("*.json"):
        assert b"private COPY data" not in path.read_bytes()


@pytest.mark.parametrize("after", ["40:46:40,41", "40:45:40"])
def test_equal_counts_update_between_dumps_refuses_publication(tmp_path: Path, after: str) -> None:
    current = previous_pointer(tmp_path)
    host = FakeHost()

    def write_after_dump(command: str) -> None:
        if "pg_dump " in command:
            host.snapshot = after

    host.on_stream = write_after_dump
    with pytest.raises(OperationFailed, match=r"db-a.*snapshot changed"):
        make_capture(tmp_path, host).run()
    assert current.read_bytes() == b'{"prefix":"previous/"}'
    assert not host.paused
    assert not any("pg_basebackup" in call for call in host.calls)


@pytest.mark.parametrize("value", ["", "40:45", "40:45:40,", "40:45:40,,42", "40:45:40\n41:46:"])
def test_invalid_snapshot_stops_before_dump(tmp_path: Path, value: str) -> None:
    host = FakeHost(snapshot=value)
    with pytest.raises(OperationFailed, match=r"invalid.*snapshot"):
        make_capture(tmp_path, host).run()
    assert not host.paused
    assert not any("pg_dump" in call for call in host.calls)


def test_restore_allows_an_hour_for_index_and_constraint_builds(tmp_path: Path) -> None:
    host = FakeHost(snapshot="40:40:")
    make_capture(tmp_path, host).run()
    assert host.restore_timeouts == [3600, 3600]


def test_lock_waits_are_bounded_on_source_queries(tmp_path: Path) -> None:
    host = FakeHost()
    make_capture(tmp_path, host).run()
    queries = [call for call in host.calls if "psql" in call and POSTGRES in call]
    assert any(backup.ACTIVITY_SQL in call for call in queries)
    assert any("-f" in call for call in queries)
    assert any("pg_database_size" in call[-1] for call in queries)
    assert all("lock_timeout=10s" in " ".join(call) for call in queries)


def test_lock_waits_are_bounded_on_dumps(tmp_path: Path) -> None:
    host = FakeHost()
    make_capture(tmp_path, host).run()
    dumps = [call for call in host.calls if "pg_dump" in call]
    assert len(dumps) == 2 and all("--lock-wait-timeout=10s" in call for call in dumps)


def test_failure_record_names_the_dump_and_step_without_database_text(tmp_path: Path) -> None:
    host = FakeHost(restore_error=CommandFailed(["pg_restore"], 1, b"private diagnostic"))
    run = make_capture(tmp_path, host)
    with pytest.raises(OperationFailed, match=r"elspeth_sessions\.dump.*pg_restore --exit-on-error") as error:
        run.run()
    run.record_failure(error.value)
    failure = (tmp_path / "destination" / run.base / "failure.json").read_text()
    assert "private diagnostic" not in failure
    assert json.loads(failure)["reason"] == str(error.value)


def test_failure_record_omits_unowned_exception_text(tmp_path: Path) -> None:
    run = make_capture(tmp_path, FakeHost())
    run.record_failure(ValueError("private diagnostic"))
    assert "private diagnostic" not in (tmp_path / "destination" / run.base / "failure.json").read_text()


def test_invalid_database_name_is_not_echoed_in_refusal(tmp_path: Path) -> None:
    run = make_capture(tmp_path, FakeHost(fail_step="database_name"))
    with pytest.raises(OperationFailed, match="invalid database name") as error:
        run.run()
    run.record_failure(error.value)
    assert "private diagnostic" not in (tmp_path / "destination" / run.base / "failure.json").read_text()


@pytest.mark.parametrize(
    ("step", "corruption_accepted", "reason"),
    [
        ("remove_copy", False, "cleanup failed"),
        ("remove_copy", True, "accepted a corrupted copy"),
        ("extract", False, "extraction failed"),
    ],
)
def test_physical_cleanup_names_target_and_preserves_first_failure(
    tmp_path: Path, step: str, corruption_accepted: bool, reason: str
) -> None:
    current = previous_pointer(tmp_path)
    host = FakeHost(fail_step=step, verifier_accepts_corruption=corruption_accepted)
    run = make_capture(tmp_path, host)
    with pytest.raises(OperationFailed, match=reason) as error:
        run.run()
    run.record_failure(error.value)
    target = next(detail for event, detail in host.events if event == "remove_copy")
    assert target in (tmp_path / "destination" / run.base / "failure.json").read_text()
    assert current.read_bytes() == b'{"prefix":"previous/"}'


def test_logical_cleanup_names_container_and_preserves_restore_failure(tmp_path: Path) -> None:
    host = FakeHost(fail_step="cleanup", restore_error=CommandFailed(["pg_restore"], 1, b"private diagnostic"))
    run = make_capture(tmp_path, host)
    with pytest.raises(OperationFailed, match="pg_restore --exit-on-error") as error:
        run.run()
    run.record_failure(error.value)
    failure = (tmp_path / "destination" / run.base / "failure.json").read_text()
    assert host.launched[0] in failure
    assert "private diagnostic" not in failure


@pytest.mark.parametrize("step", ["lost_create", "name_collision"])
def test_uncertain_create_identifies_container_and_removes_only_our_own(tmp_path: Path, step: str) -> None:
    current = previous_pointer(tmp_path)
    host = FakeHost(fail_step=step)
    run = make_capture(tmp_path, host)
    with pytest.raises(OperationFailed, match="start disposable cluster") as error:
        run.run()
    run.record_failure(error.value)
    assert len(host.launched) == 1
    report = json.loads((tmp_path / "destination" / run.base / "failure.json").read_bytes())
    assert host.launched[0] == report["unconfirmed_create"]
    if step == "name_collision":
        create = next(call for call in host.calls if "create" in call)
        assert report["restore_cleanup_failed"] == host.launched[0]
        assert report["restore_owner_label"] == create[create.index("--label") + 1]
    else:
        assert "restore_cleanup_failed" not in report
    assert host.removed == (host.launched if step == "lost_create" else [])
    assert current.read_bytes() == b'{"prefix":"previous/"}'


@pytest.mark.parametrize("module", ["sqlalchemy", "psycopg", "elspeth.web.schema_probe"])
def test_missing_restore_dependency_stops_before_space_probe_and_pause(
    tmp_path: Path, module: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = FakeHost()
    monkeypatch.setitem(sys.modules, module, None)
    with pytest.raises(OperationFailed, match="restore dependencies"):
        make_capture(tmp_path, host).run()
    assert not any("df" in call or "pause" in call or "save" in call for call in host.calls)


def test_restore_interruption_removes_disposable_database(tmp_path: Path) -> None:
    current = previous_pointer(tmp_path)
    host = FakeHost(restore_error=KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        make_capture(tmp_path, host).run()
    assert host.removed == host.restored and len(host.restored) == 1
    assert current.read_bytes() == b'{"prefix":"previous/"}'
    assert not host.paused


def test_stop_during_create_is_delivered_after_cleanup_is_armed(tmp_path: Path) -> None:
    current = previous_pointer(tmp_path)
    host = FakeHost(fail_step="interrupt_create")
    previous = signal.signal(signal.SIGHUP, backup._stop_requested)
    try:
        with pytest.raises(KeyboardInterrupt, match="signal"):
            make_capture(tmp_path, host).run()
    finally:
        signal.signal(signal.SIGHUP, previous)
    assert len(host.launched) == 1 and host.removed == host.launched
    assert current.read_bytes() == b'{"prefix":"previous/"}'


@pytest.mark.parametrize(
    ("failure", "dump", "step"),
    [
        ("toc", "elspeth_sessions", "pg_restore --list"),
        ("globals", "elspeth_sessions", "globals.sql"),
        ("last", "postgres", "pg_restore --exit-on-error"),
        ("cleanup", "elspeth_sessions", "remove disposable"),
    ],
)
def test_each_restore_step_blocks_publication(tmp_path: Path, failure: str, dump: str, step: str) -> None:
    current = previous_pointer(tmp_path)
    host = FakeHost(fail_step=failure)
    with pytest.raises(OperationFailed, match=rf"{dump}\.dump.*{step}"):
        make_capture(tmp_path, host).run()
    assert current.read_bytes() == b'{"prefix":"previous/"}'
    assert len(host.launched) == (2 if failure == "last" else 1)
    if failure != "cleanup":
        assert host.removed == host.launched
    (error,) = current.parent.rglob("verification-error-*.json")
    assert "private diagnostic" not in error.read_text()
    assert step in json.loads(error.read_bytes())["step"]


@pytest.mark.parametrize(
    "bad", [b'[]\n["public","child",false,"p"]', b'[]\n["public","child",1,"u"]', b'[["public","child","fk","definition",false]]']
)
def test_inventory_refuses_invalid_counts_unlogged_tables_and_unvalidated_keys(bad: bytes) -> None:
    with pytest.raises(OperationFailed):
        backup.DatabaseInventory.parse(bad)


def test_restore_disk_shortage_precedes_capture_and_pause(tmp_path: Path) -> None:
    host = FakeHost(restore_free=1)
    with pytest.raises(OperationFailed, match=r"restore.*bytes"):
        make_capture(tmp_path, host).run()
    assert not any(event in ("stream", "pause") for event, _ in host.events)


@pytest.mark.parametrize(("drift", "reason"), [("rows", "row counts"), ("keys", "foreign keys")])
def test_restored_inventory_must_match(tmp_path: Path, drift: str, reason: str) -> None:
    current = previous_pointer(tmp_path)
    host = FakeHost(drift=drift)
    with pytest.raises(OperationFailed, match=f"elspeth_sessions.dump.*{reason}"):
        make_capture(tmp_path, host).run()
    assert current.read_bytes() == b'{"prefix":"previous/"}'
    assert host.removed == host.launched


def test_rejected_epoch_stops_publication(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def stale(socket_dir: Path, user: str, kind: str) -> None:
        raise OperationFailed("incompatible epoch")

    monkeypatch.setattr(backup, "load_restore_probe", lambda: stale)
    current = previous_pointer(tmp_path)
    host = FakeHost()
    with pytest.raises(OperationFailed, match=r"elspeth_sessions.dump.*schema"):
        make_capture(tmp_path, host).run()
    assert current.read_bytes() == b'{"prefix":"previous/"}'
    assert host.removed == host.launched


def test_only_publish_after_isolated_restores_and_stable_snapshot(tmp_path: Path, admitted: list[str]) -> None:
    host = FakeHost()
    pointer = make_capture(tmp_path, host).run()
    assert len(host.restored) == 2
    assert len(set(host.restored)) == 2
    assert POSTGRES not in host.restored
    assert host.removed == host.restored
    assert admitted == ["session", "maintenance"]
    for name in host.restored:
        create = next(call for call in host.calls if "create" in call and name in call)
        assert "--network" in create
        assert create[create.index("--network") + 1] == "none"
        assert "image-db-a" in create and "--publish" not in create and "-p" not in create
        assert create[create.index("--volume") + 1] == "/var/lib/postgresql/data"
        assert any("pg_restore" in call and "--exit-on-error" in call and "-d" in call and name in call for call in host.calls)
    assert pointer["logical_restores_passed"] == {POSTGRES: ["elspeth_sessions", "postgres"]}
    manifest = json.loads((tmp_path / "destination" / pointer["manifest"]["key"]).read_bytes())
    assert manifest["stable_snapshot"] == {POSTGRES: host.snapshot}
    probes = [i for i, call in enumerate(host.calls) if "pg_current_snapshot()" in call[-1]]
    dumps = [i for i, call in enumerate(host.calls) if "pg_dump" in call or "pg_dumpall" in call]
    base = next(i for i, call in enumerate(host.calls) if "pg_basebackup" in call)
    assert len(probes) == 2 and probes[0] < min(dumps) < max(dumps) < probes[1] < base


def test_waits_for_drain_before_pausing_writers(tmp_path: Path) -> None:
    def activity(name: str, index: int) -> dict[str, int]:
        # Reads 0 (start) and 1, 2 (drain polls) still show running work.
        return {**IDLE, "composer": 1} if index in (1, 2) else dict(IDLE)

    host = FakeHost(activity=activity)
    make_capture(tmp_path, host).run()

    busy = [position for position, (event, detail) in enumerate(host.events) if event == "activity" and '"composer": 1' in detail]
    assert busy, "control: the fake reported active work"
    assert index_of(host.events, "pause") > max(busy)


def test_activity_change_after_pause_aborts_and_unpauses(tmp_path: Path) -> None:
    def activity(name: str, index: int) -> dict[str, int]:
        # Read 2 is the recheck after pausing: a message landed between drain and pause.
        return {**IDLE, "messages": 10} if index >= 2 else dict(IDLE)

    host = FakeHost(activity=activity)
    with pytest.raises(OperationFailed, match="activity changed before writers were paused"):
        make_capture(tmp_path, host).run()

    assert [detail for event, detail in host.events if event == "unpause"] == [GATEWAY, WEB]
    assert not any(event == "stream" and "pg_dump" in detail for event, detail in host.events)


def test_writers_unpaused_when_capture_fails_and_no_partial_artifact(tmp_path: Path) -> None:
    host = FakeHost(fail_stream="pg_dump")
    with pytest.raises(OperationFailed, match="details retained"):
        make_capture(tmp_path, host).run()

    assert [detail for event, detail in host.events if event == "unpause"] == [GATEWAY, WEB]
    base = tmp_path / "destination" / "deployment" / "recovery" / "label"
    assert not (base / "postgres" / POSTGRES / "elspeth_sessions.dump").exists()
    assert not list(base.rglob("*.partial"))
    assert list(base.glob("failed-command-*.json"))


def test_unpause_failure_is_reported_not_swallowed(tmp_path: Path) -> None:
    host = FakeHost(unpause_fails=True)
    with pytest.raises(OperationFailed, match="need a manual unpause"):
        make_capture(tmp_path, host).run()


def test_unpause_timeout_still_resumes_every_other_writer_and_names_the_stuck_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    host = FakeHost(fail_stream="pg_dump", unpause_hangs=frozenset({GATEWAY}))
    with pytest.raises(OperationFailed, match="need a manual unpause"):
        make_capture(tmp_path, host).run()

    assert host.paused == {GATEWAY}
    assert [detail for event, detail in host.events if event == "unpause"] == [GATEWAY, GATEWAY, GATEWAY, WEB]
    captured = capsys.readouterr()
    stuck = next(json.loads(line) for line in captured.out.splitlines() if '"writers_still_paused"' in line)
    assert stuck["containers"] == [GATEWAY]
    assert stuck["manual_command"] == f"sudo -n docker unpause {GATEWAY}"
    assert f"docker unpause {GATEWAY}" in captured.err


def test_lost_stdout_during_unpause_timeout_still_tries_every_writer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host = FakeHost(paused={WEB, GATEWAY}, unpause_hangs=frozenset({GATEWAY}))

    def disconnected(event: str, **details: object) -> None:
        raise BrokenPipeError

    monkeypatch.setattr(backup, "emit", disconnected)
    with pytest.raises(OperationFailed, match=GATEWAY):
        make_capture(tmp_path, host).unpause([WEB, GATEWAY])
    assert host.paused == {GATEWAY}
    assert [name for event, name in host.events if event == "unpause"] == [GATEWAY, GATEWAY, GATEWAY, WEB]


def test_interrupt_between_writers_is_deferred_until_both_resume(tmp_path: Path) -> None:
    class InterruptBetweenWriters(list[str]):
        def __reversed__(self) -> Iterator[str]:
            yield self[1]
            signal.raise_signal(signal.SIGINT)
            yield self[0]

    host = FakeHost(paused={WEB, GATEWAY})
    # A shell starts background jobs with SIGINT ignored, and pytest inherits that.
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        with pytest.raises(KeyboardInterrupt):
            make_capture(tmp_path, host).unpause(InterruptBetweenWriters([WEB, GATEWAY]))
    finally:
        signal.signal(signal.SIGINT, previous)
    assert not host.paused
    assert [name for event, name in host.events if event == "unpause"] == [GATEWAY, WEB]


def test_failure_mid_pause_unpauses_the_writers_already_listed(tmp_path: Path) -> None:
    host = FakeHost(pause_fails=frozenset({GATEWAY}))
    with pytest.raises(OperationFailed, match="exited 1"):
        make_capture(tmp_path, host).run()

    # The gateway pause failed, so its unpause is refused; its state shows it is not paused.
    assert host.paused == set()
    assert [detail for event, detail in host.events if event == "unpause"] == [GATEWAY, WEB]


def test_a_stop_signal_during_capture_unpauses_every_writer(tmp_path: Path) -> None:
    previous = {number: signal.getsignal(number) for number in backup.STOP_SIGNALS}

    def hang_up(label: str) -> None:
        if "pg_dump" in label:
            os.kill(os.getpid(), signal.SIGHUP)

    host = FakeHost(on_stream=hang_up)
    try:
        backup.install_stop_handlers()
        with pytest.raises(KeyboardInterrupt, match="signal"):
            make_capture(tmp_path, host).run()
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
    assert set(backup.STOP_SIGNALS) == {signal.SIGTERM, signal.SIGHUP}
    assert host.paused == set()
    assert [detail for event, detail in host.events if event == "unpause"] == [GATEWAY, WEB]


def test_physical_verification_not_run_when_disk_is_short(tmp_path: Path) -> None:
    host = FakeHost(free_bytes=1024)
    current = previous_pointer(tmp_path)
    run = make_capture(tmp_path, host)
    with pytest.raises(OperationFailed, match=r"physical.tar.gz.*space"):
        run.run()
    assert current.read_bytes() == b'{"prefix":"previous/"}'
    assert run.report["physical_verification_not_run"] == [POSTGRES]
    assert run.report["physical_verification_passed"] == []
    assert not any(event == "pg_verifybackup" for event, _detail in host.events)
    assert run.report["physical_verification"][POSTGRES]["pg_verifybackup"] == "not_run_insufficient_local_space"


def test_physical_verification_passes_with_corruption_negative_control(tmp_path: Path) -> None:
    host = FakeHost()
    pointer = make_capture(tmp_path, host).run()

    assert pointer["physical_verification_passed"] == [POSTGRES]
    assert [event for event, _detail in host.events if event == "pg_verifybackup"] == ["pg_verifybackup"] * 3
    assert any(event == "remove_copy" for event, _detail in host.events)
    current = json.loads((tmp_path / "destination" / "deployment" / "recovery" / "CURRENT.json").read_text())
    assert current["status"] == "complete"


def test_verifier_that_accepts_corruption_fails_the_run(tmp_path: Path) -> None:
    host = FakeHost(verifier_accepts_corruption=True)
    with pytest.raises(OperationFailed, match="accepted a corrupted copy"):
        make_capture(tmp_path, host).run()
    assert not (tmp_path / "destination" / "deployment" / "recovery" / "CURRENT.json").exists()
    assert any(event == "remove_copy" for event, _detail in host.events)


def test_refuses_to_back_up_a_container_holding_the_hmac_key(tmp_path: Path) -> None:
    host = FakeHost(hmac_in_env=True)
    with pytest.raises(OperationFailed, match="HMAC key"):
        make_capture(tmp_path, host).run()
    assert not any(event == "pause" for event, _detail in host.events)


def test_source_change_during_archive_aborts(tmp_path: Path) -> None:
    host = FakeHost(fingerprints=["before", "after"])
    with pytest.raises(OperationFailed, match="changed during its archive"):
        make_capture(tmp_path, host, source_root=tmp_path / "checkout").run()


def test_source_fingerprint_script_sees_a_change(tmp_path: Path) -> None:
    root = tmp_path / "tree"
    (root / "keep").mkdir(parents=True)
    (root / ".venv").mkdir()
    (root / "keep" / "file.txt").write_text("one")

    def fingerprint() -> str:
        argv = [sys.executable, "-B", "-c", backup.SOURCE_FINGERPRINT, str(root), json.dumps([".venv"])]
        return subprocess.run(argv, check=True, capture_output=True, text=True).stdout.strip()

    first = fingerprint()
    (root / ".venv" / "ignored").write_text("cache")
    assert fingerprint() == first, "an excluded directory must not move the fingerprint"
    (root / "keep" / "file.txt").write_text("two!")
    assert fingerprint() != first


def test_local_store_refuses_unsafe_keys_and_repository_destinations(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "inside").mkdir(parents=True)
    with pytest.raises(UsageError, match="outside the repository"):
        backup.LocalDirectoryStore(repo / "inside", repo_root=repo)
    store = backup.LocalDirectoryStore(tmp_path, repo_root=repo)
    for key in ("../escape", "/abs", "a//b", "a/./b", "a/b c"):
        with pytest.raises(OperationFailed, match="safe relative path"):
            store.write_stream(key, [b"x"])
    record = store.write_stream("a/b.bin", [b"one", b"two"])
    assert record["bytes"] == 6 and record["full_remote_readback_verified"] is True
    with pytest.raises(OperationFailed, match="already exists"):
        store.write_stream("a/b.bin", [b"again"])
    assert (tmp_path / "a" / "b.bin").read_bytes() == b"onetwo"


def test_dry_run_runs_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    host = FakeHost()
    args = ["--postgres", POSTGRES, "--writer", WEB, "--writer", GATEWAY, "--verification-container", WEB]
    args += ["--destination", str(tmp_path), "--prefix", "deployment/recovery", "--lock-file", str(tmp_path / "lock")]
    assert backup.main(args, runner=host) == 0
    assert host.calls == []
    assert '"dry_run"' in capsys.readouterr().out


def test_missing_deployment_value_is_a_usage_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in (
        "ELSPETH_OPS_BACKUP_PREFIX",
        "ELSPETH_OPS_BACKUP_LOCK",
        "ELSPETH_OPS_BACKUP_DESTINATION",
        "ELSPETH_OPS_VERIFICATION_CONTAINER",
    ):
        monkeypatch.delenv(name, raising=False)
    args = ["--postgres", POSTGRES, "--writer", WEB, "--verification-container", WEB, "--destination", str(tmp_path)]
    assert run_tool(backup.main, args) == 2


def test_lock_held_by_another_backup_refuses(tmp_path: Path) -> None:
    import fcntl

    lock = tmp_path / "lock"
    lock.write_bytes(b"")
    destination = tmp_path / "destination"
    destination.mkdir()
    args = ["--postgres", POSTGRES, "--writer", WEB, "--verification-container", WEB, "--destination", str(destination)]
    args += ["--prefix", "p", "--lock-file", str(lock), "--execute"]
    host = FakeHost()
    with lock.open("r+b") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(OperationFailed, match="holds the lock"):
            backup.main(args, runner=host, store_factory=lambda root: backup.LocalDirectoryStore(root, repo_root=tmp_path / "repo"))
    assert host.calls == []


def test_help_needs_no_environment() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "scripts.staging.backup_vm_recovery", "--help"],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(Path(backup.__file__).resolve().parents[2])},
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "--execute" in result.stdout
