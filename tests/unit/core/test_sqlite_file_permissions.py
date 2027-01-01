"""Database-file creation contracts shared by SQLite product writers."""

from __future__ import annotations

import multiprocessing
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from multiprocessing.connection import Connection
from multiprocessing.synchronize import Event
from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine
from sqlalchemy.exc import OperationalError

from elspeth.contracts.database_url import parse_database_url
from elspeth.core.landscape.database import LandscapeDB, SchemaCompatibilityError
from elspeth.core.sqlite import install_sqlite_full_sync
from elspeth.plugins.sinks.database_sink import DatabaseSink
from elspeth.web.doctor import _inspect_database
from elspeth.web.schema_probe import SchemaState, probe_landscape_schema
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.schema import initialize_session_schema


@contextmanager
def _process_umask(mask: int) -> Iterator[None]:
    previous = os.umask(mask)
    try:
        yield
    finally:
        os.umask(previous)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _database_family(path: Path) -> tuple[Path, Path, Path]:
    return path, Path(f"{path}-wal"), Path(f"{path}-shm")


def _assert_database_family_mode(path: Path, mode: int) -> None:
    for member in _database_family(path):
        assert member.exists(), member.name
        assert _mode(member) == mode, member.name


@contextmanager
def _open_landscape(path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{path}") as database:
        yield database


@contextmanager
def _open_sessions(path: Path) -> Iterator[Engine]:
    engine = create_session_engine(f"sqlite:///{path}")
    try:
        initialize_session_schema(engine)
        yield engine
    finally:
        engine.dispose()


def _race_create(path: str, start: Event, sender: Connection) -> None:
    from elspeth.core.sqlite_files import create_private_sqlite_file

    start.wait()
    try:
        sender.send(create_private_sqlite_file(parse_database_url(f"sqlite:///{path}")))
    finally:
        sender.close()


@pytest.mark.parametrize("mask", [0o022, 0o002], ids=["umask-022", "umask-002"])
@pytest.mark.parametrize("opening", ["constructor", "from-url"])
def test_new_landscape_database_family_is_private(mask: int, opening: str, tmp_path: Path) -> None:
    """Fails if either writable Landscape opening reaches SQLite before exclusive creation."""
    path = tmp_path / "audit.db"
    with _process_umask(mask):
        database = LandscapeDB(f"sqlite:///{path}") if opening == "constructor" else LandscapeDB.from_url(f"sqlite:///{path}")
    try:
        _assert_database_family_mode(path, 0o600)
    finally:
        database.close()


@pytest.mark.parametrize("mask", [0o022, 0o002], ids=["umask-022", "umask-002"])
def test_new_session_database_family_is_private(mask: int, tmp_path: Path) -> None:
    """Fails if the session startup probe runs before exclusive creation or requests a wider mode."""
    path = tmp_path / "sessions.db"
    with _process_umask(mask), _open_sessions(path):
        _assert_database_family_mode(path, 0o600)


def test_new_encrypted_landscape_database_family_is_private(tmp_path: Path) -> None:
    """Fails if SQLCipher creation uses its creator engine URL instead of the admitted target URL."""
    pytest.importorskip("sqlcipher3", reason="sqlcipher3 is not installed")
    path = tmp_path / "encrypted-audit.db"
    with _process_umask(0o022), LandscapeDB.from_url(f"sqlite:///{path}", passphrase="test-database-file-mode"):
        _assert_database_family_mode(path, 0o600)


@pytest.mark.parametrize("mode", [0o640, 0o644, 0o660])
@pytest.mark.parametrize("writer", ["landscape", "sessions"])
def test_existing_database_mode_is_preserved(mode: int, writer: str, tmp_path: Path) -> None:
    """Fails if a writer chmods or replaces an existing database file."""
    path = tmp_path / f"{writer}.db"
    opener = _open_landscape if writer == "landscape" else _open_sessions
    with opener(path):
        pass
    path.chmod(mode)

    with opener(path):
        assert _mode(path) == mode


def test_two_processes_exclusively_create_one_database_file(tmp_path: Path) -> None:
    """Fails if creation is not atomic or more than one process reports creating the file."""
    path = tmp_path / "contended.db"
    context = multiprocessing.get_context("spawn")
    start = context.Event()
    pipes = [context.Pipe(duplex=False) for _ in range(2)]
    processes = [context.Process(target=_race_create, args=(str(path), start, sender)) for (_receiver, sender) in pipes]
    for process in processes:
        process.start()
    for _receiver, sender in pipes:
        sender.close()

    start.set()
    outcomes = [receiver.recv() for receiver, _sender in pipes]
    for receiver, _sender in pipes:
        receiver.close()
    for process in processes:
        process.join()

    assert [process.exitcode for process in processes] == [0, 0]
    assert sorted(outcomes) == [False, True]
    assert _mode(path) == 0o600


def test_exclusive_creation_does_not_follow_a_link(tmp_path: Path) -> None:
    """Fails if creation follows or replaces an existing symbolic link."""
    from elspeth.core.sqlite_files import create_private_sqlite_file

    target = tmp_path / "target.db"
    link = tmp_path / "link.db"
    link.symlink_to(target)

    created = create_private_sqlite_file(parse_database_url(f"sqlite:///{link}"))

    assert created is False
    assert link.is_symlink()
    assert not target.exists()


@pytest.mark.parametrize("writer", ["landscape", "sessions"])
def test_database_writer_keeps_its_symlink_refusal(writer: str, tmp_path: Path) -> None:
    """Fails if private allocation moves ahead of either writer's symlink admission."""
    target = tmp_path / "target.db"
    link = tmp_path / "link.db"
    link.symlink_to(target)

    with pytest.raises(ValueError, match="symlink"):
        if writer == "landscape":
            LandscapeDB.from_url(f"sqlite:///{link}")
        else:
            create_session_engine(f"sqlite:///{link}")

    assert link.is_symlink()
    assert not target.exists()


@pytest.mark.parametrize(
    "address",
    [
        ":memory:",
        "file::memory:?uri=true&cache=shared",
        "file:shared.db?uri=true&mode=memory",
        "file:missing.db?uri=true&mode=ro",
        "file:missing.db?uri=true&mode=rw",
        "file:missing.db?uri=true&mode=%72o",
        "file:?uri=true",
    ],
)
def test_install_creates_no_file_for_an_address_that_names_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, address: str) -> None:
    """Fails if the shared installer creates a file that SQLite would not create."""
    monkeypatch.chdir(tmp_path)
    engine = create_engine(parse_database_url(f"sqlite:///{address}"))
    try:
        install_sqlite_full_sync(engine)
        assert not any(tmp_path.iterdir())
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "address",
    [
        "file:out 1.db?uri=true&cache=shared",
        "file:out%201.db?uri=true",
        "file:out%201.db?uri=true&mode=rwc",
        "file:{folder}/out%201.db?uri=true",
        "file://{folder}/out%201.db?uri=true",
    ],
)
def test_install_creates_the_file_that_sqlite_then_opens(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, address: str) -> None:
    """Fails if a file: address leads to another file, or to a wider mode, than the connection's own."""
    monkeypatch.chdir(tmp_path)
    engine = create_engine(parse_database_url(f"sqlite:///{address.format(folder=tmp_path)}"))
    try:
        with _process_umask(0o022):
            install_sqlite_full_sync(engine)
            with engine.begin() as connection:
                connection.exec_driver_sql("CREATE TABLE output(id INTEGER)")
        assert {path.name for path in tmp_path.iterdir()} == {"out 1.db"}
        assert _mode(tmp_path / "out 1.db") == 0o600
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "address", ["file:a%FFb.db", "file:{folder}/a%FFb.db", "file:{folder}/a%09b.db", "file://localhost{folder}/a%09b.db"]
)
def test_install_reads_the_bytes_of_an_address_as_sqlite_does(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, address: str) -> None:
    monkeypatch.chdir(tmp_path)
    engine = create_engine(parse_database_url(f"sqlite:///{address.format(folder=tmp_path)}?uri=true"))
    try:
        with _process_umask(0o022):
            install_sqlite_full_sync(engine)
            with engine.begin() as connection:
                connection.exec_driver_sql("CREATE TABLE output(id INTEGER)")
        (created,) = tmp_path.iterdir()
        assert os.fsencode(created.name) == (b"a\xffb.db" if "%FF" in address else b"a\tb.db")
        assert _mode(created) == 0o600
    finally:
        engine.dispose()


def test_sqlite_itself_refuses_an_address_on_another_host(tmp_path: Path) -> None:
    engine = create_engine(parse_database_url(f"sqlite:///file://another{tmp_path}/a.db?uri=true"))
    try:
        install_sqlite_full_sync(engine)
        with pytest.raises(OperationalError, match="invalid uri authority"), engine.connect():
            pass
        assert not any(tmp_path.iterdir())
    finally:
        engine.dispose()


def test_product_memory_databases_leave_no_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if either changed writer turns an in-memory address into a filename."""
    monkeypatch.chdir(tmp_path)
    with LandscapeDB.in_memory():
        session_engine = create_session_engine("sqlite:///:memory:")
        session_engine.dispose()
    assert not any(tmp_path.iterdir())


def test_private_creation_skips_other_database_backends(tmp_path: Path) -> None:
    """Fails if the allocation helper treats a non-SQLite URL as a local filename."""
    from elspeth.core.sqlite_files import create_private_sqlite_file

    created = create_private_sqlite_file(parse_database_url("postgresql://database.example/elspeth"))

    assert created is False
    assert not any(tmp_path.iterdir())


def test_install_does_not_create_a_read_only_target(tmp_path: Path) -> None:
    """Fails if the shared installer creates the target of a read-only URI."""
    path = tmp_path / "missing.db"
    engine = create_engine(parse_database_url(f"sqlite:///file:{path}?mode=ro&uri=true"))
    try:
        install_sqlite_full_sync(engine)
        with pytest.raises(OperationalError):
            engine.connect()
        assert not path.exists()
    finally:
        engine.dispose()


@pytest.mark.parametrize("reader", ["landscape", "sessions"])
def test_product_read_only_open_preserves_the_database_mode(reader: str, tmp_path: Path) -> None:
    """Fails if a read-only product open allocates, replaces, or chmods its target."""
    path = tmp_path / "read-only.db"
    with _open_landscape(path):
        pass
    path.chmod(0o640)

    if reader == "landscape":
        with LandscapeDB.from_url(f"sqlite:///{path}", create_tables=False, read_only=True):
            pass
    else:
        engine = create_session_engine(f"sqlite:///{path}", read_only=True)
        engine.dispose()

    assert _mode(path) == 0o640


def test_absent_landscape_without_table_creation_stays_absent(tmp_path: Path) -> None:
    """Fails if allocation moves ahead of the existing create_tables=False refusal."""
    path = tmp_path / "absent.db"

    with pytest.raises(SchemaCompatibilityError):
        LandscapeDB.from_url(f"sqlite:///{path}", create_tables=False)

    assert not path.exists()


def test_doctor_then_landscape_run_keeps_new_file_private(tmp_path: Path) -> None:
    """Fails if doctor bypasses the shared installer or a later run replaces its file."""
    path = tmp_path / "doctor-audit.db"
    url = f"sqlite:///{path}"
    with _process_umask(0o022):
        inspection = _inspect_database(
            "landscape_schema",
            url,
            probe_landscape_schema,
            require_authenticated_tls=False,
        )
    assert inspection.state is SchemaState.MISSING
    assert _mode(path) == 0o600

    with LandscapeDB.from_url(url):
        assert _mode(path) == 0o600


def test_database_output_uses_shared_private_creation(tmp_path: Path) -> None:
    """Fails if database output stops installing the shared SQLite policy."""
    path = tmp_path / "output.db"
    sink = DatabaseSink(
        {
            "url": f"sqlite:///{path}",
            "table": "output",
            "schema": {"mode": "fixed", "fields": ["id: int"]},
            "effect_ledger": {"table": "_elspeth_sink_effects", "schema_version": 1, "permissions": ["select", "insert"]},
        }
    )
    try:
        with _process_umask(0o022):
            assert sink.validate_output_target().valid is True
        assert _mode(path) == 0o600
    finally:
        sink.close()


def test_group_mode_is_inherited_by_new_side_files(tmp_path: Path) -> None:
    """Fails if reopening no longer lets SQLite copy the main file's group mode."""
    path = tmp_path / "group-audit.db"
    with _open_landscape(path):
        pass
    path.chmod(0o660)

    with LandscapeDB.from_url(f"sqlite:///{path}", create_tables=False):
        _assert_database_family_mode(path, 0o660)


def test_existing_side_files_keep_their_mode_until_recreated(tmp_path: Path) -> None:
    """Fails if documentation assumes changing the open main file also changes its side files."""
    path = tmp_path / "open-audit.db"
    with _open_landscape(path):
        _assert_database_family_mode(path, 0o600)
        path.chmod(0o660)
        assert _mode(path) == 0o660
        assert _mode(Path(f"{path}-wal")) == 0o600
        assert _mode(Path(f"{path}-shm")) == 0o600


@pytest.mark.parametrize("writer", ["landscape", "sessions", "shared"])
def test_a_missing_folder_is_still_reported_by_sqlite(writer: str, tmp_path: Path) -> None:
    """Fails if allocation raises its own error in place of the one that the callers handle."""
    url = f"sqlite:///{tmp_path / 'absent' / 'store.db'}"
    with pytest.raises(OperationalError, match="unable to open database file"):
        if writer == "landscape":
            LandscapeDB.from_url(url)
        elif writer == "sessions":
            create_session_engine(url)
        else:
            engine = create_engine(parse_database_url(url))
            install_sqlite_full_sync(engine)
            engine.connect()
