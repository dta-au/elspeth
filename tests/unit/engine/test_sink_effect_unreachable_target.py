"""A resume that cannot ask the target leaves the question open for the next resume."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from azure.core.exceptions import HttpResponseError, ServiceRequestError
from botocore.exceptions import ClientError, EndpointConnectionError, ReadTimeoutError
from sqlalchemy import Column, Integer, MetaData, Table, Text, create_engine

from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.sink_effect_http import SinkEffectHTTPEnvironment
from elspeth.contracts.sink_effects import (
    SinkEffectAttemptAction,
    SinkEffectReconcileKind,
    SinkEffectState,
    SinkEffectTargetUnavailableError,
)
from elspeth.engine.executors.sink_effects import (
    SinkEffectCoordinator,
    SinkEffectExecutionSeam,
    SinkEffectInjectedFault,
    SinkEffectUnknownError,
)
from elspeth.plugins.infrastructure.clients.dataverse import DataverseClientError
from elspeth.plugins.sinks.csv_sink import CSVSink
from elspeth.plugins.sinks.database_sink import DatabaseSink, database_effect_ledger_table
from elspeth.plugins.sinks.dataverse import DataverseSink
from elspeth.plugins.sinks.document_sink import DocumentSink
from elspeth.plugins.sinks.json_sink import JSONSink
from elspeth.plugins.sinks.power_automate import PowerAutomateSink
from elspeth.plugins.sinks.text_sink import TextSink
from tests.fixtures.base_classes import inject_write_failure
from tests.fixtures.landscape import RecorderSetup, make_landscape_db, make_recorder_with_run
from tests.unit.engine.test_sink_effect_fresh_member import _FlowPostFactory, _request, _TracingDataverseClient
from tests.unit.plugins.sinks import test_audit_export_bundle_effects as bundle
from tests.unit.plugins.sinks import test_dataverse_sink as dataverse
from tests.unit.plugins.sinks import test_power_automate_sink as power_automate
from tests.unit.plugins.sinks import test_remote_object_sink_effects as remote


@pytest.fixture
def setup() -> Iterator[RecorderSetup]:
    with closing(make_landscape_db()) as db:
        yield make_recorder_with_run(db=db)


@dataclass
class _Target:
    """One output: how to open it, how to disturb it, and how many times each row arrived."""

    row: dict[str, object]
    open_sink: Callable[[], Any]
    disturb: Callable[[], AbstractContextManager[None]]
    writes: Callable[[], int]
    flow: Any = None


# --- database ---------------------------------------------------------------


def _database(tmp_path: Path, disturbance: str) -> _Target:
    folder = tmp_path / "db"
    folder.mkdir()
    path = folder / "target.db"
    metadata = MetaData()
    Table("deals", metadata, Column("id", Integer), Column("customer", Text))
    ledger = database_effect_ledger_table(metadata, "_elspeth_sink_effects")
    engine = create_engine(f"sqlite:///{path}")
    metadata.create_all(engine)
    engine.dispose()

    def open_sink() -> DatabaseSink:
        return inject_write_failure(
            DatabaseSink(
                {
                    "url": f"sqlite:///{path}",
                    "table": "deals",
                    "if_exists": "append",
                    "schema": {"mode": "fixed", "fields": ["id: int", "customer: str"]},
                    "effect_ledger": {"table": ledger.name, "schema_version": 1, "permissions": ["select", "insert"]},
                }
            )
        )

    @contextmanager
    def disturb() -> Iterator[None]:
        if disturbance == "folder-gone":
            with _moved(folder):
                yield
        elif disturbance in ("folder-empty", "no-database"):
            with _moved(folder):
                folder.mkdir()
                if disturbance == "no-database":
                    path.write_bytes(b"no database " * 100)
                yield
                (folder / "target.db").unlink(missing_ok=True)
                folder.rmdir()
        elif disturbance == "no-permission":
            with _mode(path, 0):
                yield
        elif disturbance == "locked":
            with closing(sqlite3.connect(path, isolation_level=None)) as other:
                other.execute("BEGIN EXCLUSIVE")
                yield
                other.execute("ROLLBACK")
        elif disturbance == "ledger-dropped":
            with closing(sqlite3.connect(path)) as other:
                other.execute("ALTER TABLE _elspeth_sink_effects RENAME TO aside")
            yield
            with closing(sqlite3.connect(path)) as other:
                other.execute("ALTER TABLE aside RENAME TO _elspeth_sink_effects")
        else:
            assert disturbance == "marker-divergent"
            with closing(sqlite3.connect(path)) as other, other:
                (kept,) = other.execute("SELECT plan_hash FROM _elspeth_sink_effects").fetchone()
                other.execute("UPDATE _elspeth_sink_effects SET plan_hash = ?", ("0" * 64,))
            yield
            with closing(sqlite3.connect(path)) as other, other:
                other.execute("UPDATE _elspeth_sink_effects SET plan_hash = ?", (kept,))

    def writes() -> int:
        with closing(sqlite3.connect(path)) as conn:
            return int(conn.execute("SELECT count(*) FROM deals").fetchone()[0])

    return _Target({"id": 1, "customer": "ann"}, open_sink, disturb, writes)


# --- local files ------------------------------------------------------------


@contextmanager
def _moved(folder: Path) -> Iterator[None]:
    aside = folder.with_name(folder.name + "-aside")
    folder.rename(aside)
    try:
        yield
    finally:
        aside.rename(folder)


def _require_non_root() -> None:
    """A file mode denies nothing to uid 0, and a container job runs as root.

    Skipping there is truthful only because the `host-runner-unit` job
    (.github/workflows/ci.yaml) sets ELSPETH_CI_NON_ROOT_REQUIRED and runs
    this file as the runner user.
    """
    if os.geteuid() != 0:
        return
    if os.environ.get("ELSPETH_CI_NON_ROOT_REQUIRED"):
        pytest.fail("a non-root uid is required by ELSPETH_CI_NON_ROOT_REQUIRED but the process runs as root")
    pytest.skip("running as root: a file mode cannot deny access")


@contextmanager
def _mode(path: Path, mode: int) -> Iterator[None]:
    before = path.stat().st_mode
    path.chmod(mode)
    try:
        yield
    finally:
        path.chmod(before)


def _local(plugin: str) -> Callable[[Path, str], _Target]:
    def build(tmp_path: Path, disturbance: str) -> _Target:
        folder = tmp_path / "out"
        folder.mkdir()
        path = folder / "out.txt"
        observed = {"mode": "observed"}

        def open_sink() -> Any:
            if plugin == "csv":
                return inject_write_failure(CSVSink({"path": str(path), "mode": "write", "schema": observed}))
            if plugin == "json":
                return inject_write_failure(JSONSink({"path": str(path), "format": "jsonl", "mode": "write", "schema": observed}))
            if plugin == "text":
                return inject_write_failure(TextSink({"path": str(path), "field": "message", "mode": "write", "schema": observed}))
            return inject_write_failure(DocumentSink({"path": str(path), "field": "message", "schema": observed}))

        @contextmanager
        def disturb() -> Iterator[None]:
            if disturbance == "no-permission":
                with _mode(folder, 0):
                    yield
            elif disturbance == "folder-gone":
                with _moved(folder):
                    yield
            elif disturbance == "folder-empty":
                with _moved(folder):
                    folder.mkdir()
                    yield
                    for left in folder.iterdir():
                        left.unlink()
                    folder.rmdir()
            else:
                assert disturbance == "changed"
                kept = path.with_name("kept")
                os.link(path, kept)
                path.unlink()
                path.write_text("somebody else's bytes")
                yield
                kept.replace(path)

        return _Target({"message": "hello"}, open_sink, disturb, lambda: path.read_text().count("hello") if path.exists() else 0)

    return build


# --- objects ----------------------------------------------------------------


def _client_error(code: str, status: int) -> ClientError:
    return ClientError({"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, "HeadObject")


_S3_ERRORS: dict[str, Exception] = {
    "refused": EndpointConnectionError(endpoint_url="https://bucket.s3.test"),
    "timeout": ReadTimeoutError(endpoint_url="https://bucket.s3.test"),
    "403": _client_error("AccessDenied", 403),
    "429": _client_error("TooManyRequests", 429),
    "503": _client_error("SlowDown", 503),
}


def _http_error(status: int) -> HttpResponseError:
    error = HttpResponseError(f"status {status}")
    error.status_code = status
    return error


_AZURE_ERRORS: dict[str, Exception] = {
    "refused": ServiceRequestError("connection refused"),
    "403": _http_error(403),
    "429": _http_error(429),
    "503": _http_error(503),
}


def _object(provider: str) -> Callable[[Path, str], _Target]:
    def build(tmp_path: Path, disturbance: str) -> _Target:
        store: Any = remote._S3Store() if provider == "aws_s3" else remote._AzureStore()

        @contextmanager
        def disturb() -> Iterator[None]:
            if disturbance == "changed":
                kept, store.value = store.value, remote._Object(b"somebody else's bytes", '"other"', {})
                yield
                store.value = kept
            elif provider == "aws_s3":
                real = store.head_object

                def refuse(**request: object) -> dict[str, object]:
                    raise _S3_ERRORS[disturbance]

                store.head_object = refuse
                yield
                store.head_object = real
            else:
                store.control = _AZURE_ERRORS[disturbance]
                yield
                store.control = None

        def writes() -> int:
            return sum(request["operation"] in ("put", "upload") for request in store.requests)

        opened = remote._s3 if provider == "aws_s3" else remote._azure
        return _Target({"id": 1}, lambda: opened(store), disturb, writes)

    return build


# --- member effects ---------------------------------------------------------


class _DisturbedDataverseClient(_TracingDataverseClient):
    disturbance: str | None = None

    def get_page(self, url: str, **options: Any) -> Any:
        from dataclasses import replace

        if self.disturbance in (None, "two-records", "changed"):
            page = super().get_page(url, **options)
            if self.disturbance == "two-records":
                return replace(page, rows=[*page.rows, *page.rows])
            if self.disturbance == "changed":
                return replace(page, rows=[{**page.rows[0], "fullname": "Somebody Else"}])
            return page
        if self.disturbance == "unreadable":
            raise DataverseClientError("Invalid JSON from Dataverse", retryable=False, status_code=200)
        status = None if self.disturbance in ("refused", "timeout") else int(self.disturbance or 0)
        raise DataverseClientError(f"lookup failed: {self.disturbance}", retryable=False, status_code=status)


def _dataverse(tmp_path: Path, disturbance: str) -> _Target:
    client = _DisturbedDataverseClient()

    def open_sink() -> DataverseSink:
        sink = inject_write_failure(DataverseSink(dataverse._config()))
        sink._client = client  # type: ignore[assignment]
        return sink

    @contextmanager
    def disturb() -> Iterator[None]:
        client.disturbance = disturbance
        yield
        client.disturbance = None

    return _Target({"email": "a@example.com", "name": "Ann"}, open_sink, disturb, lambda: sum(client.patch_count_by_key.values()))


class _DisturbedFlow(power_automate._Flow):
    refuse_transport = False

    def post_json(self, request: Any) -> Any:
        if self.refuse_transport:
            raise RuntimeError("transport_failed")
        return super().post_json(request)


def _power_automate(tmp_path: Path, disturbance: str) -> _Target:
    flow = _DisturbedFlow()

    @contextmanager
    def disturb() -> Iterator[None]:
        kept = flow.state
        if disturbance == "refused":
            flow.refuse_transport = True
        elif disturbance == "answers-unknown":
            flow.state = "unknown"
        else:
            flow.status_code = int(disturbance)
        yield
        flow.refuse_transport, flow.state, flow.status_code = False, kept, 200

    def writes() -> int:
        return sum(body["operation"] == "write" for body in flow.requests)

    return _Target(
        {"record_id": "one", "result": "approved"},
        lambda: inject_write_failure(PowerAutomateSink(power_automate._config())),
        disturb,
        writes,
        flow,
    )


_BUILD: dict[str, Callable[[Path, str], _Target]] = {
    "database": _database,
    "csv": _local("csv"),
    "json": _local("json"),
    "text": _local("text"),
    "document": _local("document"),
    "aws_s3": _object("aws_s3"),
    "azure_blob": _object("azure_blob"),
    "dataverse": _dataverse,
    "power_automate": _power_automate,
}

_NOT_ASKED = [
    *(("database", how) for how in ("folder-gone", "folder-empty", "no-database", "no-permission", "locked")),
    *((name, how) for name in ("csv", "json", "text", "document") for how in ("no-permission", "folder-gone")),
    *(("aws_s3", how) for how in _S3_ERRORS),
    *(("azure_blob", how) for how in _AZURE_ERRORS),
    *(("dataverse", how) for how in ("refused", "timeout", "401", "403", "429", "503")),
    *(("power_automate", how) for how in ("refused", "401", "403", "429", "503")),
]
_CONTRADICTED = [
    ("database", "ledger-dropped"),
    ("database", "marker-divergent"),
    *((name, "changed") for name in ("csv", "json", "text", "document", "aws_s3", "azure_blob")),
    # The folder answers: neither the output nor its staged file is there.
    *((name, "folder-empty") for name in ("csv", "json", "text", "document")),
    ("dataverse", "400"),
    ("dataverse", "unreadable"),
    ("dataverse", "two-records"),
    ("dataverse", "changed"),
    ("power_automate", "answers-unknown"),
]


def _execute(setup: RecorderSetup, target: _Target, request: Any, *, fault: SinkEffectExecutionSeam | None = None) -> Any:
    def lose(seam: SinkEffectExecutionSeam) -> None:
        if seam is fault:
            raise SinkEffectInjectedFault(seam)

    sink = target.open_sink()
    http: dict[str, Any] = {}
    if target.flow is not None:
        http = {
            "http_post_factory": _FlowPostFactory(target.flow, stable_hash(sink.config)),
            "http_environment": SinkEffectHTTPEnvironment(lambda _event: None),
        }
    return SinkEffectCoordinator(
        factory=setup.factory,
        worker_id=setup.coordination_token.worker_id,
        coordination_token=setup.coordination_token,
        fault_hook=lose,
        **http,
    ).execute(request, sink)


def _story(
    setup: RecorderSetup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plugin: str, how: str, *, written: bool
) -> dict[str, Any]:
    monkeypatch.setenv("ELSPETH_EFFECT_SPOOL_DIR", str(tmp_path / "spool"))
    monkeypatch.setenv("ELSPETH_ALLOW_RAW_SECRETS", "true")
    target = _BUILD[plugin](tmp_path, how)
    request = _request(setup, target.open_sink().name, target.row)
    seam = SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN if written else SinkEffectExecutionSeam.BEFORE_EFFECT
    with pytest.raises(SinkEffectInjectedFault):
        _execute(setup, target, request, fault=seam)
    told: dict[str, Any] = {"plugin": plugin, "how": how, "written": written}
    with target.disturb():
        try:
            _execute(setup, target, request)
            told["during"] = "finished"
        except Exception as exc:
            told["during"] = f"{type(exc).__name__}: {str(exc)[:90]}"
    attempt = [
        attempt
        for attempt in setup.factory.execution.sink_effects.get_attempts_for_run(setup.run_id)
        if attempt.action is SinkEffectAttemptAction.RECONCILE
    ][-1]
    told["attempt"] = attempt.state.value
    told["evidence"] = (attempt.evidence_json or "")[:150]
    try:
        told["after"] = _execute(setup, target, request).effect.state.value
    except Exception as exc:
        told["after"] = f"{type(exc).__name__}: {str(exc)[:90]}"
    told["writes"] = target.writes()
    print("STORY", told)
    return told


@pytest.mark.parametrize("written", [True, False], ids=["written", "not-written"])
@pytest.mark.parametrize(("plugin", "how"), _NOT_ASKED)
def test_a_target_that_could_not_be_asked_is_asked_again(
    setup: RecorderSetup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plugin: str, how: str, written: bool
) -> None:
    if how == "no-permission":
        _require_non_root()
    told = _story(setup, tmp_path, monkeypatch, plugin, how, written=written)
    assert told["during"] != "finished"
    assert told["attempt"] == "response_lost"
    assert told["after"] == SinkEffectState.FINALIZED.value
    assert told["writes"] == 1


@pytest.mark.parametrize(("plugin", "how"), _CONTRADICTED)
def test_the_target_can_prove_the_write_after_a_contradiction(
    setup: RecorderSetup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plugin: str, how: str
) -> None:
    told = _story(setup, tmp_path, monkeypatch, plugin, how, written=True)
    assert told["during"].startswith("SinkEffectUnknownError")
    assert told["attempt"] == "returned"
    assert told["after"] == SinkEffectState.FINALIZED.value
    assert told["writes"] == 1


def test_a_ledger_made_anew_does_not_allow_a_second_write(setup: RecorderSetup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The rows are in the table, the ledger that says so is gone: an empty new ledger proves nothing."""
    monkeypatch.setenv("ELSPETH_ALLOW_RAW_SECRETS", "true")
    target = _database(tmp_path, "ledger-dropped")
    request = _request(setup, target.open_sink().name, target.row)
    with pytest.raises(SinkEffectInjectedFault):
        _execute(setup, target, request, fault=SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN)
    path = tmp_path / "db" / "target.db"
    with closing(sqlite3.connect(path)) as other:
        other.execute("DROP TABLE _elspeth_sink_effects")
    with pytest.raises(SinkEffectUnknownError):
        _execute(setup, target, request)
    metadata = MetaData()
    database_effect_ledger_table(metadata, "_elspeth_sink_effects")
    engine = create_engine(f"sqlite:///{path}")
    metadata.create_all(engine)
    engine.dispose()
    try:
        after = _execute(setup, target, request).effect.state.value
    except SinkEffectUnknownError as exc:
        after = type(exc).__name__
    print("STORY ledger made anew:", after, "writes", target.writes())
    assert target.writes() == 1


@pytest.mark.parametrize("how", ["refused", "timeout", "401", "403", "429", "503"])
def test_a_first_lookup_that_fails_in_a_running_pipeline_is_asked_again(
    setup: RecorderSetup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """No write was ever sent: the very first request of the run met the outage."""
    target = _dataverse(tmp_path, how)
    request = _request(setup, target.open_sink().name, target.row)
    with target.disturb(), pytest.raises(Exception) as during:
        _execute(setup, target, request)
    try:
        after = _execute(setup, target, request).effect.state.value
    except SinkEffectUnknownError as exc:
        after = type(exc).__name__
    print("STORY first lookup:", how, "during", type(during.value).__name__, "after", after, "writes", target.writes())
    assert after == SinkEffectState.FINALIZED.value
    assert target.writes() == 1


def test_a_replacing_output_waits_for_its_missing_folder(setup: RecorderSetup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The write was planned, not begun: without its folder the output is not planned anew somewhere else."""
    target = _local("csv")(tmp_path, "folder-gone")
    request = _request(setup, "csv", target.row)
    with pytest.raises(SinkEffectInjectedFault):
        _execute(setup, target, request, fault=SinkEffectExecutionSeam.AFTER_PLAN_CAS)
    with target.disturb():
        with pytest.raises(SinkEffectTargetUnavailableError, match=r"The output \(csv\) could not be reached .*FileNotFoundError"):
            _execute(setup, target, request)
        assert not (tmp_path / "out").exists()
    assert _execute(setup, target, request).effect.state is SinkEffectState.FINALIZED
    assert target.writes() == 1


@pytest.mark.parametrize("how", ["refused", "timeout"])
def test_the_error_names_the_output_and_never_the_providers_text(
    setup: RecorderSetup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    target = _dataverse(tmp_path, how)
    request = _request(setup, target.open_sink().name, target.row)
    with target.disturb(), pytest.raises(SinkEffectTargetUnavailableError) as told:
        _execute(setup, target, request)
    assert str(told.value) == (
        "The output (dataverse) could not be reached to check what it already holds (DataverseClientError). "
        "No row was written by this check. Restore access and resume the run. "
        "A resume right after this can wait, without a message, up to about five minutes for the ended command's lease."
    )


@pytest.mark.parametrize(
    ("how", "told"),
    [
        ("folder-gone", "could not be reached to check what it already holds (OperationalError)"),
        ("locked", "could not be reached to check what it already holds (OperationalError)"),
        ("folder-empty", "did not say what it already holds: it answered that it has no such table (NoSuchTableError)"),
        ("no-database", "did not say what it already holds: it answered the check with an error (DatabaseError)"),
    ],
)
def test_a_database_that_answers_the_check_with_an_error_was_reached(
    setup: RecorderSetup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str, told: str
) -> None:
    monkeypatch.setenv("ELSPETH_ALLOW_RAW_SECRETS", "true")
    target = _database(tmp_path, how)
    request = _request(setup, target.open_sink().name, target.row)
    with pytest.raises(SinkEffectInjectedFault):
        _execute(setup, target, request, fault=SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN)
    with target.disturb(), pytest.raises(SinkEffectTargetUnavailableError) as error:
        _execute(setup, target, request)
    assert str(error.value).startswith(f"The output (database) {told}. No row was written by this check. ")


# --- audit export bundle ----------------------------------------------------


@pytest.mark.parametrize("published", [True, False], ids=["written", "not-written"])
@pytest.mark.parametrize("how", ["folder-gone", "no-permission", "tree-no-permission", "file-no-permission"])
def test_an_audit_bundle_that_cannot_be_read_gives_no_verdict(tmp_path: Path, how: str, published: bool) -> None:
    if how.endswith("no-permission"):
        _require_non_root()
    folder = tmp_path / "exports"
    folder.mkdir()
    plan = bundle._prepare(folder / "audit")
    if published:
        bundle.bundle_effects.commit_audit_export_bundle(plan)
    tree = bundle._target(plan) if published else bundle._stage(plan)
    away = {
        "folder-gone": lambda: _moved(folder),
        "no-permission": lambda: _mode(folder, 0),
        "tree-no-permission": lambda: _mode(tree, 0),
        "file-no-permission": lambda: _mode(tree / "run.csv", 0),
    }[how]
    with away(), pytest.raises(SinkEffectTargetUnavailableError, match=r"The output \(csv\)"):
        bundle.bundle_effects.reconcile_audit_export_bundle(plan, plugin_name="csv")
    expected = SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR if published else SinkEffectReconcileKind.NOT_APPLIED
    assert bundle.bundle_effects.reconcile_audit_export_bundle(plan, plugin_name="csv").kind is expected


def test_an_audit_folder_replaced_by_something_else_is_an_answer(tmp_path: Path) -> None:
    folder = tmp_path / "exports"
    folder.mkdir()
    plan = bundle._prepare(folder / "audit")
    with _moved(folder):
        folder.write_text("a file")
        told = bundle.bundle_effects.reconcile_audit_export_bundle(plan, plugin_name="csv")
        folder.unlink()
    assert told.kind is SinkEffectReconcileKind.UNKNOWN
