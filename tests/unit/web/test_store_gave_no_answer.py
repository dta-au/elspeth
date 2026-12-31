"""Which failed statements of the session store got no answer at all, by the driver's own code."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import psycopg
import pytest
from psycopg import errors as server_errors
from sqlalchemy import Engine, create_engine
from sqlalchemy.exc import DBAPIError, DisconnectionError, InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from elspeth.web.async_workers import AsyncWorkerAdmissionTimeoutError
from elspeth.web.coordination.lifecycle import leaves_the_lease_unproved, store_gave_no_answer
from tests.helpers.sqlite_driver_errors import sqlite_driver_error


@pytest.fixture
def sqlite_engine() -> Engine:
    return create_engine("sqlite://")


@pytest.fixture
def postgres_engine() -> Engine:
    """The dialect and its driver's error classes only: nothing connects."""
    return create_engine("postgresql+psycopg://nobody@localhost/nothing")


def test_a_lock_held_by_another_connection_is_no_answer(tmp_path: Path, sqlite_engine: Engine) -> None:
    busy = sqlite_driver_error(tmp_path, "busy")
    assert isinstance(busy.orig, sqlite3.OperationalError) and busy.orig.sqlite_errorcode == sqlite3.SQLITE_BUSY
    assert store_gave_no_answer(busy, sqlite_engine)


@pytest.mark.parametrize(("fault", "code"), [("missing table", sqlite3.SQLITE_ERROR), ("read-only", sqlite3.SQLITE_READONLY)])
def test_a_lasting_fault_of_the_store_is_an_answer(tmp_path: Path, sqlite_engine: Engine, fault: str, code: int) -> None:
    answered = sqlite_driver_error(tmp_path, fault)
    assert isinstance(answered.orig, sqlite3.OperationalError) and answered.orig.sqlite_errorcode & 0xFF == code
    assert not store_gave_no_answer(answered, sqlite_engine)
    # The lease's own rule is the wider one: there the lease's length bounds the tries.
    assert leaves_the_lease_unproved(answered)


def test_an_error_without_the_drivers_code_is_an_answer(sqlite_engine: Engine) -> None:
    by_its_text_only = OperationalError("composer_operations", {}, sqlite3.OperationalError("database is locked"))
    assert not store_gave_no_answer(by_its_text_only, sqlite_engine)


@pytest.mark.parametrize(
    "unanswered",
    [
        PoolTimeoutError("no connection came free"),
        DisconnectionError("the connection was found dead at checkout"),
        AsyncWorkerAdmissionTimeoutError("no free worker"),
    ],
)
def test_a_statement_that_was_never_sent_got_no_answer(sqlite_engine: Engine, postgres_engine: Engine, unanswered: Exception) -> None:
    assert store_gave_no_answer(unanswered, sqlite_engine)
    assert store_gave_no_answer(unanswered, postgres_engine)


@pytest.mark.parametrize(
    "waited_out",
    [
        server_errors.LockNotAvailable,
        server_errors.DeadlockDetected,
        server_errors.SerializationFailure,
        server_errors.IdleInTransactionSessionTimeout,
    ],
)
def test_a_statement_the_server_put_aside_got_no_answer(postgres_engine: Engine, waited_out: type[psycopg.Error]) -> None:
    put_aside = DBAPIError.instance("UPDATE composer_operations", {}, waited_out("the server's own words"), psycopg.Error)
    assert isinstance(put_aside, DBAPIError)
    assert store_gave_no_answer(put_aside, postgres_engine)


@pytest.mark.parametrize(
    "answer",
    [
        server_errors.UndefinedTable,
        server_errors.ReadOnlySqlTransaction,
        server_errors.DiskFull,
        server_errors.InsufficientPrivilege,
        server_errors.DataCorrupted,
        # The audit store's own statement limit; this store sets none, so here it is another's cancellation.
        server_errors.QueryCanceled,
    ],
)
def test_a_lasting_fault_of_the_server_is_an_answer(postgres_engine: Engine, answer: type[psycopg.Error]) -> None:
    answered = DBAPIError.instance("UPDATE composer_operations", {}, answer("the server's own words"), psycopg.Error)
    assert isinstance(answered, DBAPIError)
    assert not store_gave_no_answer(answered, postgres_engine)


@pytest.mark.parametrize("error_class", [OperationalError, InterfaceError, DBAPIError])
def test_a_connection_that_ended_got_no_answer_whatever_its_class(postgres_engine: Engine, error_class: type[DBAPIError]) -> None:
    ended = error_class("SELECT 1", {}, Exception("the connection is closed"), connection_invalidated=True)
    still_open = error_class("SELECT 1", {}, Exception("a fault of the call"), connection_invalidated=False)
    assert store_gave_no_answer(ended, postgres_engine)
    assert not store_gave_no_answer(still_open, postgres_engine)


def test_an_error_that_is_not_the_stores_is_an_answer_to_nobody(sqlite_engine: Engine, postgres_engine: Engine) -> None:
    own_fault = RuntimeError("not an answer of the store")
    assert not store_gave_no_answer(own_fault, sqlite_engine)
    assert not store_gave_no_answer(own_fault, postgres_engine)
