"""Bounded, redacted dependency readiness probes for the web service."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import functools
import os
import stat
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

import structlog
from sqlalchemy import URL, Connection, Engine, create_engine, text

from elspeth.contracts.database_url import InvalidDatabaseURL, parse_database_url
from elspeth.core.landscape.database import LandscapeDB
from elspeth.web.auth.providers import PROFILE_REGISTRY, registered_provider_names
from elspeth.web.config import WebSettings, configured_auth_settings
from elspeth.web.deployment_contract import resolve_deployment_state_mode
from elspeth.web.paths import managed_blob_directory
from elspeth.web.schema_probe import (
    SchemaState,
    postgres_engine_kwargs,
    probe_landscape_schema,
    probe_session_schema,
)
from elspeth.web.sessions.engine import create_session_engine

ReadinessProbeLabel = Literal["session", "landscape", "data_dir", "payload_store", "blob_dir"]
SchemaKind = Literal["session", "landscape"]
_SCHEMA_KINDS: tuple[SchemaKind, ...] = ("session", "landscape")
# How long a CURRENT schema-shape verdict is served before readiness reflects
# the schema again. Startup already refuses a non-current schema (validate-only
# for external PostgreSQL, initialize-or-refuse for local SQLite), so after
# startup the shape changes only if someone alters the database under a
# running server. Reflecting both schemas costs ~160 ms of CPU per probe on
# SQLite and more on PostgreSQL, where it is the dominant readiness cost. Sixty
# seconds sits inside the window in which the shipped orchestrators act on a
# failing probe (Azure Container Apps 10 s x 3, ALB target group 30 s x 3), so
# drift is still reported within about one more failure window, while the
# reflection runs about once a minute instead of on every uncached probe.
# Connectivity is still proven on every probe, and any failed probe discards
# the verdict (see SchemaShapeVerdicts).
SCHEMA_SHAPE_REFRESH_SECONDS: Final[float] = 60.0
# Per-probe deadline inside one readiness request, and the bound on the whole
# request. A probe past its deadline reports "probe timed out"; its worker keeps
# its single-flight registration until it returns.
PROBE_DEADLINE_SECONDS: Final[float] = 2.0
READINESS_REQUEST_TIMEOUT_SECONDS: Final[float] = 5.0
READINESS_CHECK_NAMES: tuple[str, ...] = (
    "auth_mode",
    "session_db",
    "session_schema",
    "landscape_db",
    "landscape_schema",
    "data_dir",
    "payload_store",
    "blob_dir",
    "instance_membership",
)
_PROBE_SENTINEL = b"elspeth-readiness-probe"
_slog = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class ReadinessCheck:
    name: str
    ok: bool
    detail: str


@dataclass(frozen=True, slots=True)
class ReadinessReport:
    ready: bool
    checks: tuple[ReadinessCheck, ...]


_ProbeResult = tuple[ReadinessCheck, ...]
_SourceFuture = concurrent.futures.Future[_ProbeResult]
_WrappedRegistration = tuple[_SourceFuture, asyncio.Future[_ProbeResult], asyncio.AbstractEventLoop]


def _static_failures(check_names: tuple[str, ...], detail: str) -> _ProbeResult:
    return tuple(ReadinessCheck(name=name, ok=False, detail=detail) for name in check_names)


def _failure_label(exc: BaseException) -> str:
    if isinstance(exc, InvalidDatabaseURL):
        return f"InvalidDatabaseURL: {exc.reason.value}"
    return type(exc).__name__


def _exception_failures(check_names: tuple[str, ...], exc: BaseException) -> _ProbeResult:
    exc_class = _failure_label(exc)
    db_name = next((name for name in check_names if name.endswith("_db")), None)
    if db_name is None:
        return _static_failures(check_names, f"probe failed ({exc_class})")
    schema_name = f"{db_name.removesuffix('_db')}_schema"
    return tuple(
        ReadinessCheck(
            name=name,
            ok=False,
            detail=(
                f"probe failed ({exc_class})"
                if name == db_name
                else "not checked: connectivity probe failed"
                if name == schema_name
                else f"probe failed ({exc_class})"
            ),
        )
        for name in check_names
    )


def _drain_source(future: _SourceFuture) -> None:
    """Mark a completed worker future's exception observed (never raises).

    Failure CONVERSION happens at the retrieval site in
    ``ReadinessProbeRunner.run`` (``_exception_failures``); this done-callback
    drain only retrieves the stored exception so it is not reported as
    never-observed. ``exception()`` on a done, non-cancelled
    concurrent.futures.Future returns the stored exception rather than
    raising, so no suppression is needed — the guards make retrieval total.
    """
    if future.cancelled() or not future.done():
        return
    future.exception()


def _drain_wrapped(future: asyncio.Future[_ProbeResult]) -> None:
    """Mark a completed wrapper future's exception observed (never raises).

    Same contract as :func:`_drain_source`; the not-done guard covers the
    direct timeout/cancellation call sites in ``run`` where ``cancel()`` did
    not take effect because the wrapper had already completed.
    """
    if future.cancelled() or not future.done():
        return
    future.exception()


def _cancel_wrapped_on_loop(
    wrapped: asyncio.Future[_ProbeResult],
    loop: asyncio.AbstractEventLoop,
) -> None:
    """Thread-safely cancel and drain a loop-owned wrapper."""

    def cancel_and_drain() -> None:
        wrapped.cancel()
        _drain_wrapped(wrapped)

    if loop.is_closed():
        return
    with contextlib.suppress(RuntimeError):
        loop.call_soon_threadsafe(cancel_and_drain)


class SchemaShapeVerdicts:
    """Serve a recent CURRENT schema-shape verdict instead of reflecting on every probe.

    Only CURRENT is ever cached: a MISSING, PARTIAL or STALE answer, or a
    probe that raised, leaves nothing behind, so the next probe reflects again
    and a repaired schema reports ready at once. A CURRENT verdict is served
    for ``SCHEMA_SHAPE_REFRESH_SECONDS`` measured from when its reflection
    STARTED, and ``invalidate`` discards it at once; readiness invalidates
    after any probe whose connectivity check did not pass.

    Probes run on worker threads and can overlap. One reflection per database
    runs at a time; a probe that arrives during it waits and then takes the
    verdict that reflection produced. A reflection that was running when
    ``invalidate`` was called does not store its answer (generation check), so
    a probe that timed out cannot have its late success cached.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._refresh_locks: dict[SchemaKind, threading.Lock] = {kind: threading.Lock() for kind in _SCHEMA_KINDS}
        self._current_since: dict[SchemaKind, float | None] = dict.fromkeys(_SCHEMA_KINDS)
        self._generation: dict[SchemaKind, int] = dict.fromkeys(_SCHEMA_KINDS, 0)

    def _now(self) -> float:
        return time.monotonic()

    def state(self, kind: SchemaKind, conn: Connection) -> SchemaState:
        with self._refresh_locks[kind]:
            started = self._now()
            with self._lock:
                since = self._current_since[kind]
                if since is not None and started - since < SCHEMA_SHAPE_REFRESH_SECONDS:
                    return SchemaState.CURRENT
                generation = self._generation[kind]
            # A reflection that raises stores nothing; the expired verdict
            # stays expired, so the next probe reflects again.
            state = probe_session_schema(conn) if kind == "session" else probe_landscape_schema(conn)
            with self._lock:
                if state is SchemaState.CURRENT and self._generation[kind] == generation:
                    self._current_since[kind] = started
            return state

    def invalidate(self, kind: SchemaKind) -> None:
        with self._lock:
            self._generation[kind] += 1
            self._current_since[kind] = None


def _schema_checks(kind: Literal["session", "landscape"], state: SchemaState) -> _ProbeResult:
    return (
        ReadinessCheck(f"{kind}_db", True, "connected"),
        ReadinessCheck(f"{kind}_schema", state is SchemaState.CURRENT, f"schema state: {state.name}"),
    )


def _probe_database_engine(
    engine: Engine,
    *,
    kind: Literal["session", "landscape"],
    schema_verdicts: SchemaShapeVerdicts,
) -> _ProbeResult:
    with engine.connect() as conn:
        if engine.dialect.name == "postgresql":
            conn.execute(text("SET LOCAL statement_timeout = '1000ms'"))
        if kind == "landscape" and engine.dialect.name == "sqlite":
            # A constant SELECT never reads an encrypted page. Check the file
            # on each new connection, even while the shape verdict is fresh.
            if conn.execute(text("SELECT 1 FROM sqlite_master LIMIT 1")).first() is None:
                # An empty catalog contradicts a cached CURRENT verdict.
                # Reflect again to distinguish a pristine file from a stale header.
                schema_verdicts.invalidate(kind)
        else:
            conn.execute(text("SELECT 1"))
        state = schema_verdicts.state(kind, conn)
    return _schema_checks(kind, state)


def _readiness_engine_kwargs(url: str | URL) -> dict[str, Any]:
    kwargs: dict[str, Any] = dict(postgres_engine_kwargs(url))
    if not kwargs:
        return {}
    kwargs.update(
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.5,
        connect_args={"connect_timeout": 1},
    )
    return kwargs


def _owned_database_check(
    url: str,
    *,
    kind: Literal["session", "landscape"],
    schema_verdicts: SchemaShapeVerdicts,
    landscape_passphrase: str | None = None,
) -> _ProbeResult:
    # A fresh engine per probe is deliberate: it proves a NEW connection can
    # be opened (credentials, network policy, connection limits) within the
    # bounded connect/pool timeouts above, which a pooled connection from the
    # application's engine would not. Construction is cheap; the schema
    # reflection it used to carry is what SchemaShapeVerdicts amortises.
    parsed = parse_database_url(url)
    if kind == "landscape" and parsed.get_backend_name() == "sqlite":
        with LandscapeDB.sqlite_inspection_engine(url, passphrase=landscape_passphrase) as engine:
            return _probe_database_engine(engine, kind=kind, schema_verdicts=schema_verdicts)
    kwargs = _readiness_engine_kwargs(parsed)
    engine = create_session_engine(url, **kwargs) if kind == "session" else create_engine(parsed, **kwargs)
    try:
        return _probe_database_engine(engine, kind=kind, schema_verdicts=schema_verdicts)
    finally:
        engine.dispose()


def _is_in_memory_sqlite(engine: Engine) -> bool:
    return engine.dialect.name == "sqlite" and engine.url.database in (None, ":memory:")


def _check_session_database(
    settings: WebSettings,
    session_engine: Engine,
    deployment_state_mode: Literal["sqlite-single", "external-postgresql"] | None = None,
    *,
    schema_verdicts: SchemaShapeVerdicts,
) -> _ProbeResult:
    state_mode = deployment_state_mode or resolve_deployment_state_mode(settings)
    if state_mode == "external-postgresql":
        assert settings.session_db_url is not None
        return _owned_database_check(settings.session_db_url, kind="session", schema_verdicts=schema_verdicts)
    if _is_in_memory_sqlite(session_engine):
        remedy = "in-memory SQLite is not readiness-probeable; use a file-backed session database"
        return (
            ReadinessCheck("session_db", False, remedy),
            ReadinessCheck("session_schema", False, remedy),
        )
    if session_engine.dialect.name == "sqlite":
        return _probe_database_engine(session_engine, kind="session", schema_verdicts=schema_verdicts)
    return _owned_database_check(settings.get_session_db_url(), kind="session", schema_verdicts=schema_verdicts)


def _check_landscape_database(
    settings: WebSettings,
    deployment_state_mode: Literal["sqlite-single", "external-postgresql"] | None = None,
    *,
    schema_verdicts: SchemaShapeVerdicts,
) -> _ProbeResult:
    state_mode = deployment_state_mode or resolve_deployment_state_mode(settings)
    if state_mode == "external-postgresql":
        assert settings.landscape_url is not None
        url = settings.landscape_url
    else:
        url = settings.get_landscape_url()
    return _owned_database_check(url, kind="landscape", schema_verdicts=schema_verdicts, landscape_passphrase=settings.landscape_passphrase)


def _probe_directory(name: str, directory: Path) -> _ProbeResult:
    # Each failed step records the declared failure ReadinessCheck; a cleanup
    # failure is appended after a probe failure and takes precedence (last
    # record wins below). Process-control exceptions (KeyboardInterrupt,
    # CancelledError) propagate: the worker future stores them and run()
    # converts at retrieval — a readiness check must not eat them.
    fd: int | None = None
    probe_name: str | None = None
    unlinked = False
    failures: list[ReadinessCheck] = []
    try:
        fd, probe_name = tempfile.mkstemp(prefix=".readiness-probe-", dir=directory)
        os.unlink(probe_name)
        unlinked = True
        with os.fdopen(fd, "w+b") as probe:
            fd = None
            probe.write(_PROBE_SENTINEL)
            probe.flush()
            os.fsync(probe.fileno())
            probe.seek(0)
            if probe.read() != _PROBE_SENTINEL:
                raise OSError("readiness probe readback did not match")
    except Exception as exc:
        failures.append(ReadinessCheck(name, False, f"directory probe failed ({type(exc).__name__})"))
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError as exc:
                failures.append(ReadinessCheck(name, False, f"directory probe cleanup failed ({type(exc).__name__})"))
        if probe_name is not None and not unlinked:
            try:
                Path(probe_name).unlink(missing_ok=True)
            except OSError as exc:
                failures.append(ReadinessCheck(name, False, f"directory probe cleanup failed ({type(exc).__name__})"))

    if failures:
        return (failures[-1],)
    return (ReadinessCheck(name, True, "directory is writable"),)


def _validate_directory(name: str, candidate: Path) -> _ProbeResult:
    try:
        candidate_stat = candidate.lstat()
        if stat.S_ISLNK(candidate_stat.st_mode):
            return (ReadinessCheck(name, False, f"{name} directory must not be a symlink"),)
        if not stat.S_ISDIR(candidate_stat.st_mode):
            return (ReadinessCheck(name, False, "directory is required and must already exist"),)
        if candidate_stat.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            return (ReadinessCheck(name, False, f"{name} group/world-writable directory is not allowed"),)
        directory = candidate.resolve(strict=True)
    except BaseException as exc:
        return (ReadinessCheck(name, False, f"directory validation failed ({type(exc).__name__})"),)
    return _probe_directory(name, directory)


def _check_data_dir(settings: WebSettings) -> _ProbeResult:
    return _validate_directory("data_dir", Path(settings.data_dir))


def _check_payload_store(
    settings: WebSettings,
    deployment_state_mode: Literal["sqlite-single", "external-postgresql"] | None = None,
) -> _ProbeResult:
    state_mode = deployment_state_mode or resolve_deployment_state_mode(settings)
    if state_mode == "external-postgresql":
        assert settings.payload_store_path is not None
        path = Path(settings.payload_store_path)
    else:
        path = settings.get_payload_store_path()
    try:
        path_stat = path.lstat()
        if stat.S_ISLNK(path_stat.st_mode):
            return (ReadinessCheck("payload_store", False, "payload_store directory must not be a symlink"),)
        if not stat.S_ISDIR(path_stat.st_mode):
            return (ReadinessCheck("payload_store", False, "payload_store path must be an existing directory"),)
        if path_stat.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            return (ReadinessCheck("payload_store", False, "payload_store group/world-writable directory is not allowed"),)
        directory = path.resolve(strict=True)
    except BaseException as exc:
        return (ReadinessCheck("payload_store", False, f"directory validation failed ({type(exc).__name__})"),)
    return _probe_directory("payload_store", directory)


def _check_blob_dir(settings: WebSettings) -> _ProbeResult:
    try:
        path = managed_blob_directory(str(settings.data_dir))
    except BaseException as exc:
        return (ReadinessCheck("blob_dir", False, f"directory resolution failed ({type(exc).__name__})"),)
    return _validate_directory("blob_dir", path)


def _workflow_governance_refusal(settings: WebSettings, provider: str) -> str | None:
    """Name unsafe governance settings without weakening enforcement."""
    if settings.workflow_governance != "on":
        return None
    if provider == "local" and settings.registration_mode == "open":
        return (
            "workflow_governance=on is refused with auth_provider=local and registration_mode=open (R11): "
            "one person can hold many local identities, so every author-is-not-approver rule is defeatable; "
            "set registration_mode=closed or email_verified, or set workflow_governance=off"
        )
    if not configured_auth_settings(settings)["compartment_id"]:
        return "workflow_governance=on requires compartment_id: library rows and audit metadata carry the compartment marking"
    return None


def _governance_suffix(settings: WebSettings) -> str:
    return "; workflow governance on" if settings.workflow_governance == "on" else ""


def _check_auth_mode(settings: WebSettings) -> ReadinessCheck:
    """Report whether the ACTIVE profile has everything it needs.

    Driven entirely by the profile registry: there is no per-provider branch
    here, so adding an IdP cannot leave readiness silently reporting an
    unconfigured deployment as ready. The previous form was a hand-written
    if/elif over the three providers that existed when it was written, which
    meant a fifth provider fell through to "unsupported" — and the ECS runbook
    gates its traffic cutover on this check.

    The detail names each MISSING field, because an operator reading a
    not-ready readiness response has no other way to find out which of eight
    settings they left out of the task definition.
    """
    # Treat the runtime value as open even though validated settings narrow it
    # statically; readiness is a total boundary if state is corrupted/mocked.
    provider = str(settings.auth_provider)
    if provider == "local":
        refusal = _workflow_governance_refusal(settings, provider)
        if refusal is not None:
            return ReadinessCheck("auth_mode", False, refusal)
        return ReadinessCheck("auth_mode", True, f"local authentication configured{_governance_suffix(settings)}")
    if provider not in PROFILE_REGISTRY:
        return ReadinessCheck(
            "auth_mode",
            False,
            f"unsupported authentication provider (registered: {', '.join(registered_provider_names())})",
        )
    profile = PROFILE_REGISTRY[provider]
    configured = configured_auth_settings(settings)
    missing = [name for name in profile.required_settings if not configured[name]]
    if missing:
        return ReadinessCheck("auth_mode", False, f"{provider} configuration incomplete: missing {', '.join(missing)}")
    refusal = _workflow_governance_refusal(settings, provider)
    if refusal is not None:
        return ReadinessCheck("auth_mode", False, refusal)
    return ReadinessCheck("auth_mode", True, f"{provider} authentication configured{_governance_suffix(settings)}")


def _finalize(checks: tuple[ReadinessCheck, ...]) -> ReadinessReport:
    report = ReadinessReport(ready=all(check.ok for check in checks), checks=checks)
    for check in checks:
        if not check.ok:
            _slog.warning("readiness_check_not_ready", check=check.name, detail=check.detail)
    return report


def overall_timeout_report() -> ReadinessReport:
    return _finalize(_static_failures(READINESS_CHECK_NAMES, "readiness request timed out"))


async def readiness_report(
    settings: WebSettings,
    session_engine: Engine,
    runner: ReadinessProbeRunner,
    deployment_state_mode: Literal["sqlite-single", "external-postgresql"] | None = None,
    *,
    instance_draining: threading.Event,
) -> ReadinessReport:
    state_mode = deployment_state_mode or resolve_deployment_state_mode(settings)
    schema_verdicts = runner.schema_verdicts
    tasks: list[asyncio.Task[_ProbeResult]] = []
    try:
        async with asyncio.timeout(READINESS_REQUEST_TIMEOUT_SECONDS):
            tasks = [
                asyncio.create_task(
                    runner.run(
                        "session",
                        ("session_db", "session_schema"),
                        functools.partial(_check_session_database, schema_verdicts=schema_verdicts),
                        settings,
                        session_engine,
                        state_mode,
                    )
                ),
                asyncio.create_task(
                    runner.run(
                        "landscape",
                        ("landscape_db", "landscape_schema"),
                        functools.partial(_check_landscape_database, schema_verdicts=schema_verdicts),
                        settings,
                        state_mode,
                    )
                ),
                asyncio.create_task(runner.run("data_dir", ("data_dir",), _check_data_dir, settings)),
                asyncio.create_task(
                    runner.run(
                        "payload_store",
                        ("payload_store",),
                        _check_payload_store,
                        settings,
                        state_mode,
                    )
                ),
                asyncio.create_task(runner.run("blob_dir", ("blob_dir",), _check_blob_dir, settings)),
            ]
            groups = await asyncio.gather(*tasks)
        by_name = {check.name: check for group in groups for check in group}
        by_name["auth_mode"] = _check_auth_mode(settings)
        by_name["instance_membership"] = _check_instance_membership(state_mode, instance_draining)
        # Every runner.run() returns a complete named tuple for its labels
        # (timeout and exception paths included), so a missing name is a
        # first-party contract breach: the KeyError propagates into the
        # except BaseException arm below and becomes the fail-closed
        # "readiness evaluation failed (KeyError)" report instead of a
        # fabricated synthetic check.
        checks = tuple(by_name[name] for name in READINESS_CHECK_NAMES)
        # A probe whose connectivity check did not pass (error, timeout,
        # still in flight) discards that database's cached shape verdict, so
        # the next probe that connects reflects the schema again.
        for kind in _SCHEMA_KINDS:
            if not by_name[f"{kind}_db"].ok:
                schema_verdicts.invalidate(kind)
        return _finalize(checks)
    except asyncio.CancelledError:
        _invalidate_all(schema_verdicts)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        raise
    except TimeoutError:
        _invalidate_all(schema_verdicts)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        return overall_timeout_report()
    except BaseException as exc:
        _invalidate_all(schema_verdicts)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        return _finalize(_static_failures(READINESS_CHECK_NAMES, f"readiness evaluation failed ({_failure_label(exc)})"))


def _invalidate_all(schema_verdicts: SchemaShapeVerdicts) -> None:
    for kind in _SCHEMA_KINDS:
        schema_verdicts.invalidate(kind)


class ReadinessProbeRunner:
    """Admit at most one unresolved worker future for each closed label.

    It also owns the schema-shape verdicts its database workers share, so the
    verdicts live exactly as long as the application's readiness runner.
    """

    def __init__(self) -> None:
        self.schema_verdicts = SchemaShapeVerdicts()
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=5,
            thread_name_prefix="readiness-worker",
        )
        self._lock = threading.Lock()
        self._futures: dict[ReadinessProbeLabel, _SourceFuture] = {}
        self._wrappers: dict[ReadinessProbeLabel, _WrappedRegistration] = {}
        self._closed = False

    async def run(
        self,
        label: ReadinessProbeLabel,
        check_names: tuple[str, ...],
        fn: Callable[..., _ProbeResult],
        *args: object,
    ) -> _ProbeResult:
        loop = asyncio.get_running_loop()
        with self._lock:
            if self._closed:
                return _static_failures(check_names, "probe runner closed")
            # Absence is the common legal state: first probe for this label,
            # or the prior worker's done-callback already retired its entry.
            existing = self._futures[label] if label in self._futures else None
            if existing is not None and not existing.done():
                return _static_failures(check_names, "probe already in flight")
            source = self._executor.submit(fn, *args)
            wrapped = asyncio.wrap_future(source, loop=loop)
            self._futures[label] = source
            self._wrappers[label] = (source, wrapped, loop)

        def source_done(completed: _SourceFuture) -> None:
            with self._lock:
                if self._futures.get(label) is completed:
                    del self._futures[label]
            _drain_source(completed)

        def wrapped_done(completed: asyncio.Future[_ProbeResult]) -> None:
            with self._lock:
                # Absence is a legal state: a stale callback can run after a
                # newer registration for the same label was already cleaned
                # up. The identity check below makes the same decision for a
                # mismatched live registration; only OUR OWN registration is
                # deleted.
                registration = self._wrappers[label] if label in self._wrappers else None
                if registration is not None and registration[0] is source and registration[1] is completed:
                    del self._wrappers[label]
            _drain_wrapped(completed)

        # A Future that completed synchronously calls this callback inline.
        # Registration therefore must remain outside the registry lock.
        source.add_done_callback(source_done)
        wrapped.add_done_callback(wrapped_done)
        deadline = loop.time() + PROBE_DEADLINE_SECONDS
        try:
            while not wrapped.done():
                remaining = deadline - loop.time()
                if remaining <= 0:
                    wrapped.cancel()
                    source.cancel()
                    _drain_wrapped(wrapped)
                    return _static_failures(check_names, "probe timed out")
                await asyncio.wait({wrapped}, timeout=min(0.1, remaining))
            try:
                return wrapped.result()
            except asyncio.CancelledError:
                raise
            except BaseException as exc:
                return _exception_failures(check_names, exc)
        except asyncio.CancelledError:
            wrapped.cancel()
            source.cancel()
            _drain_wrapped(wrapped)
            raise

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            futures = tuple(self._futures.values())
            wrappers = tuple(self._wrappers.values())
        for _source, wrapped, loop in wrappers:
            _cancel_wrapped_on_loop(wrapped, loop)
        for future in futures:
            future.cancel()
        self._executor.shutdown(wait=False, cancel_futures=True)


@dataclass(frozen=True, slots=True)
class _HarvestOutcome:
    """Explicit terminal state of a retired readiness compute task."""

    report: ReadinessReport | None = None
    cancelled: bool = False
    failure_class: str | None = None


class ReadinessCache:
    """Cancellation-safe single-flight cache with a two-second success TTL."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._report: ReadinessReport | None = None
        self._completed_at: float | None = None
        self._task: asyncio.Task[ReadinessReport] | None = None
        self._task_completed_at: float | None = None

    def _now(self) -> float:
        return asyncio.get_running_loop().time()

    def _record_completion(self, task: asyncio.Task[ReadinessReport]) -> None:
        if self._task is task:
            self._task_completed_at = self._now()

    def _harvest_locked(self, task: asyncio.Task[ReadinessReport]) -> _HarvestOutcome:
        """Retire a done compute task, reporting its terminal state explicitly.

        A failed task's exception class is returned in the outcome record so
        the waiterless-harvest path can log it (previously the failure was
        consumed with nothing recorded anywhere). A cancelled task retires
        quietly. A stored non-Exception BaseException (process control)
        propagates to the caller.
        """
        try:
            report = task.result()
        except asyncio.CancelledError:
            self._clear_if_current(task)
            return _HarvestOutcome(cancelled=True)
        except Exception as exc:
            self._clear_if_current(task)
            return _HarvestOutcome(failure_class=type(exc).__name__)
        if self._task is task:
            self._report = report
            self._completed_at = self._task_completed_at if self._task_completed_at is not None else self._now()
            self._task = None
            self._task_completed_at = None
        return _HarvestOutcome(report=report)

    def _clear_if_current(self, task: asyncio.Task[ReadinessReport]) -> None:
        if self._task is task:
            self._task = None
            self._task_completed_at = None

    async def get_or_compute(self, compute: Callable[[], Awaitable[ReadinessReport]]) -> ReadinessReport:
        async with self._lock:
            if self._task is not None and self._task.done():
                stale = self._harvest_locked(self._task)
                if stale.failure_class is not None:
                    # Waiterless failure: every original waiter was cancelled
                    # before this task finished. Record it — the next compute
                    # starts fresh, but the failure must not vanish.
                    _slog.warning("readiness_compute_failed_without_waiter", exc_class=stale.failure_class)

            now = self._now()
            if self._report is not None and self._completed_at is not None and now - self._completed_at < 2.0:
                return self._report

            if self._task is None:

                async def invoke() -> ReadinessReport:
                    return await compute()

                self._task = asyncio.create_task(invoke())
                self._task_completed_at = None
                self._task.add_done_callback(self._record_completion)
            task = self._task

        try:
            report = await asyncio.shield(task)
        except BaseException:
            # The awaited failure re-raises below for this waiter; the
            # harvest only retires cache state for a done task.
            if task.done():
                async with self._lock:
                    if self._task is task:
                        self._harvest_locked(task)
            raise

        async with self._lock:
            if self._task is task:
                harvested = self._harvest_locked(task)
                if harvested.report is not None:
                    report = harvested.report
        return report


def _check_instance_membership(
    state_mode: Literal["sqlite-single", "external-postgresql"],
    instance_draining: threading.Event,
) -> ReadinessCheck:
    """Not ready once the lifespan has begun draining this instance.

    The signal is the membership lifecycle's draining event, set as the first
    act of shutdown — before the ``draining`` row write and before the
    executor drains — so the platform stops routing new work here at once.
    A single-process deployment keeps no membership lease but owns the same
    signal, so draining reads identically on both database modes.
    """
    if type(instance_draining) is not threading.Event:
        raise TypeError("instance_draining must be an exact threading.Event")
    if instance_draining.is_set():
        return ReadinessCheck("instance_membership", False, "instance draining; new work refused")
    if state_mode == "sqlite-single":
        return ReadinessCheck("instance_membership", True, "single-process deployment; no membership lease")
    return ReadinessCheck("instance_membership", True, "instance not draining")
