"""Cold enrollment creates only the SQLite credential schema."""

import sqlite3
from contextlib import closing
from pathlib import Path
from stat import S_IMODE

import pytest

from elspeth.web.auth import local
from elspeth.web.auth.local_schema import AUTH_SCHEMA_STATEMENTS, LocalAuthSchemaError


def test_managed_admission_requires_current_credentials_without_bootstrapping(tmp_path: Path) -> None:
    path = tmp_path / "auth.db"
    with pytest.raises(FileNotFoundError):
        local.validate_existing_local_auth_store(path, require_current=True)
    assert not path.exists()
    path.touch(mode=0o600)
    local.validate_existing_local_auth_store(path)
    with pytest.raises(LocalAuthSchemaError, match="empty"):
        local.validate_existing_local_auth_store(path, require_current=True)
    assert path.read_bytes() == b""
    local.initialize_local_auth_store(path)
    local.validate_existing_local_auth_store(path, require_current=True)


def test_schema_only_initialization_keeps_pending_work_intact(tmp_path: Path) -> None:
    path = tmp_path / "auth.db"
    local.initialize_local_auth_store(path)
    assert S_IMODE(path.stat().st_mode) == 0o600
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("INSERT INTO users (user_id, password_hash, display_name, email_verified) VALUES ('demo', 'synthetic', 'Demo', 0)")
        conn.execute("INSERT INTO token_audit_intents VALUES ('intent', 'demo', 'register', NULL, 1, 1)")
    before = path.read_bytes()
    local.initialize_local_auth_store(path)
    local.validate_existing_local_auth_store(path, require_current=True)
    assert path.read_bytes() == before


def test_interrupted_auth_schema_rolls_back_and_retries_without_adopting_partial_stores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "auth.db"

    def interrupted(conn: sqlite3.Connection) -> None:
        conn.execute(AUTH_SCHEMA_STATEMENTS[0])
        raise OSError("interrupted")

    with monkeypatch.context() as isolated:
        isolated.setattr(local, "create_local_auth_schema", interrupted)
        with pytest.raises(OSError, match="interrupted"):
            local.initialize_local_auth_store(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        assert conn.execute("SELECT name FROM sqlite_master").fetchall() == []
        conn.execute(AUTH_SCHEMA_STATEMENTS[0])
    before = path.read_bytes()
    with pytest.raises(LocalAuthSchemaError):
        local.initialize_local_auth_store(path)
    assert path.read_bytes() == before
