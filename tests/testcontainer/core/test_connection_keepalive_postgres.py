"""Both ends of Landscape and session connections probe a silent peer."""

import socket
import threading
from collections.abc import Callable, Iterator

import pytest
from sqlalchemy import URL, Connection, Engine, create_engine, make_url, text
from tests.helpers.postgres_target import postgres_test_target

from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS
from elspeth.core.landscape.connection_keepalive import (
    KEEPALIVE_IDLE_SECONDS,
    KEEPALIVE_INTERVAL_SECONDS,
    KEEPALIVE_PROBES,
    keep_connections_alive,
)
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.held_locks import RunLockWaits
from elspeth.web.sessions.engine import create_session_engine

pytestmark = pytest.mark.testcontainer

type Numbers = tuple[int, ...]

_OURS = (KEEPALIVE_IDLE_SECONDS, KEEPALIVE_INTERVAL_SECONDS, KEEPALIVE_PROBES)


@pytest.fixture(scope="module", params=["psycopg2", "psycopg"])
def url(request: pytest.FixtureRequest) -> Iterator[URL]:
    with postgres_test_target(driver=request.param) as target:
        yield make_url(target)


def _probed(url: URL) -> Engine:
    engine = create_engine(url)
    keep_connections_alive(engine)
    return engine


def _servers_end(conn: Connection) -> Numbers:
    return tuple(int(conn.scalar(text(f"SHOW tcp_keepalives_{name}")) or 0) for name in ("idle", "interval", "count"))


def _our_end(conn: Connection) -> Numbers:
    driver = conn.connection.driver_connection
    assert driver is not None
    with socket.fromfd(driver.fileno(), socket.AF_INET, socket.SOCK_STREAM) as link:
        if not link.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE):
            return ()
        return tuple(link.getsockopt(socket.IPPROTO_TCP, name) for name in (socket.TCP_KEEPIDLE, socket.TCP_KEEPINTVL, socket.TCP_KEEPCNT))


def _both_ends(engine: Engine) -> tuple[Numbers, Numbers]:
    try:
        with engine.connect() as conn:
            session = conn.scalar(text("SELECT pg_backend_pid()"))
            ends = _our_end(conn), _servers_end(conn)
            conn.execute(text("CREATE TABLE undone (id INTEGER)"))
            conn.rollback()
            # The session is transactional, and its setting outlives a transaction that is undone.
            assert conn.scalar(text("SELECT to_regclass('undone')")) is None
            assert (_our_end(conn), _servers_end(conn)) == ends
        # So it does when the pool takes the session back, which rolls back, and hands it out again.
        with engine.connect() as conn:
            assert conn.scalar(text("SELECT pg_backend_pid()")) == session
            assert (_our_end(conn), _servers_end(conn)) == ends
        return ends
    finally:
        engine.dispose()


def _system(url: URL) -> Numbers:
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            return _servers_end(conn)
    finally:
        engine.dispose()


@pytest.mark.parametrize("opened", [LandscapeDB, LandscapeDB.from_url], ids=["constructor", "from-url"])
def test_a_landscape_connection_is_probed_from_both_ends(url: URL, opened: Callable[[str], LandscapeDB]) -> None:
    with opened(url.render_as_string(hide_password=False)) as db:
        assert _both_ends(db.engine) == (_OURS, _OURS)
    assert _system(url) != _OURS


def test_the_connection_that_looks_for_the_waits_of_a_run_is_probed_too(url: URL) -> None:
    with LandscapeDB(url.render_as_string(hide_password=False)) as db:
        stop = threading.Event()
        waits = RunLockWaits(db.engine, run_id="a-run", stop=stop)
        with waits.at_work(), waits.stopped_by(stop):
            watch = waits._server
            assert watch is not None
            assert _both_ends(watch._looks) == (_OURS, _OURS)


def test_a_session_connection_is_probed_from_both_ends(url: URL) -> None:
    assert _system(url) != _OURS
    engine = create_session_engine(url.render_as_string(hide_password=False))
    assert _both_ends(engine) == (_OURS, _OURS)


@pytest.mark.parametrize(
    ("query", "ours", "servers"),
    [
        ({"keepalives_idle": "100", "keepalives_interval": "20", "keepalives_count": "5"}, (100, 20, 5), (100, 20, 5)),
        ({"keepalives_count": "5"}, (*_OURS[:2], 5), (*_OURS[:2], 5)),
        ({"keepalives": "0"}, (), None),
        ({"options": "-c tcp_keepalives_idle=50"}, _OURS, (50, None, None)),
    ],
    ids=["all", "one", "off", "server-options"],
)
def test_the_values_of_the_url_win(url: URL, query: dict[str, str], ours: Numbers, servers: tuple[int | None, ...] | None) -> None:
    system = _system(url)
    expected = system if servers is None else tuple(mine if mine is not None else its for mine, its in zip(servers, system, strict=True))
    assert _both_ends(_probed(url.update_query_dict(query))) == (ours, expected)


def test_an_engine_that_commits_each_statement_keeps_doing_so(url: URL) -> None:
    engine = create_session_engine(url.render_as_string(hide_password=False), isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as conn:
            conn.execute(text("CREATE DATABASE outside_a_transaction"))
            conn.execute(text("DROP DATABASE outside_a_transaction"))
    finally:
        engine.dispose()


def test_a_server_that_refuses_the_setting_still_serves_the_connection(url: URL) -> None:
    system = _system(url)
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    revoked = "EXECUTE ON FUNCTION pg_catalog.set_config(text, text, boolean)"
    try:
        with admin.connect() as conn:
            conn.execute(text("CREATE ROLE plain LOGIN PASSWORD 'plain'"))
            conn.execute(text("GRANT CREATE ON SCHEMA public TO plain"))
            conn.execute(text(f"REVOKE {revoked} FROM PUBLIC"))
        assert _both_ends(_probed(url.set(username="plain", password="plain"))) == (_OURS, system)
    finally:
        with admin.connect() as conn:
            conn.execute(text(f"GRANT {revoked} TO PUBLIC"))
            conn.execute(text("DROP OWNED BY plain"))
            conn.execute(text("DROP ROLE plain"))
        admin.dispose()


def test_a_holder_that_is_gone_is_noticed_within_the_liveness_window() -> None:
    assert KEEPALIVE_IDLE_SECONDS + KEEPALIVE_INTERVAL_SECONDS * KEEPALIVE_PROBES < DEFAULT_RUN_LIVENESS_WINDOW_SECONDS
