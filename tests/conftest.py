# tests/conftest.py
"""Root conftest for test suite v2.

Responsibilities:
- Register ALL pytest markers
- Register Hypothesis profiles (ci, nightly, debug)
- Auto-mark tests by directory location
- Autouse secrets fixture for CI parity
"""

from __future__ import annotations

import gc
import hashlib
import importlib
import logging
import os
import stat
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from hypothesis import Phase, Verbosity, settings

from elspeth.core import logging as elspeth_logging
from elspeth.core.litellm_policy import configure_litellm_pricing
from tests.helpers.app_session_engines import close_app_session_engines

# Belt-and-suspenders fence: the Tier-1 guards in production code are
# explicit ``raise AuditIntegrityError`` (survives ``python -O``), but a
# handful of existing tests still use plain ``assert`` statements in
# arrange/act lines.  Running the suite under ``-O`` would silently erase
# those assertions, turning coverage-theatre into green-on-broken.  We
# refuse to import the suite under an optimised interpreter so the
# failure is loud and unmistakable.  Expressed as an ``if / raise`` (not
# ``assert``) because ``-O`` strips asserts at import time.
if sys.flags.optimize != 0:
    raise RuntimeError(
        "ELSPETH tests must not run under `python -O` — assert statements are stripped, "
        "which silently disables assertion-based test contracts.  Re-run without -O."
    )

# Typer colours its help and error text whenever GITHUB_ACTIONS, FORCE_COLOR or
# PY_COLORS is set, also when the output is captured. The colour codes split
# option names and sentences, so a test that looks for a text fails there, and a
# test that a text is absent passes for the wrong reason. Typer reads this once,
# at its import, so it is set before anything imports typer. Child processes
# inherit it. tests/unit/cli/test_cli.py asserts the effect.
os.environ["_TYPER_FORCE_DISABLE_TERMINAL"] = "1"

# ---------------------------------------------------------------------------
# DeclarationContract registry population
# ---------------------------------------------------------------------------
#
# ADR-010 Phase 2A introduced a set-equality bootstrap check against
# EXPECTED_CONTRACTS (issue elspeth-b03c6112c0 / C2). Every contract in
# the manifest MUST be registered before ``prepare_for_run()`` is called,
# or bootstrap raises. Registration is a module-import side effect — see
# ``src/elspeth/contracts/declaration_contracts.py`` CLOSED-SET comment.
#
# Test files that invoke the orchestrator (directly or via ``elspeth
# run``) but do not transitively import the contract-defining executors
# hit an empty-registry bootstrap failure. In xdist-distributed runs the
# failure manifests non-deterministically depending on which worker
# receives which test file first. Importing the authoritative production
# bootstrap surface at root-conftest level populates the registry once
# per pytest process (xdist workers included) so every test starts from
# the same contract set production uses. Individual tests that need to
# clear or mutate the registry use the
# ``_snapshot_registry_for_tests`` / ``_restore_registry_snapshot_for_tests``
# helpers, which are pytest-gated (issue elspeth-cc511e7234 / C3).
import elspeth.engine.executors.declaration_contract_bootstrap  # noqa: F401

# LiteLLM picks its model cost map once, at its first import: the remote
# map unless LITELLM_LOCAL_MODEL_COST_MAP is already set. This call only
# sets that default (an explicit operator or test value wins), and it must
# run before anything in the process imports litellm, because a later call
# cannot undo a remote load. Production calls it from core/llm_pricing.py
# and plugins/llm/model_catalog.py, but a bare ``import elspeth`` loads
# neither, so without this line a test module that imports litellm first
# gets the remote map. None of the imports above loads litellm (measured,
# S1 T11), so this is the first point in the process where it can run
# without breaking the import block. The wire fidelity matrix
# (tests/unit/web/composer/test_wire_fidelity_matrix.py) asserts the map is
# local before any row runs.
configure_litellm_pricing()

# ``elspeth.cli_helpers`` re-exports the plugin factory by name, and the CLI
# imports it lazily. A test that patches the factory in ``runtime_factory``
# and is the first in its process to reach that import would leave the patched
# object bound in ``cli_helpers`` for every later test. Bind the real one here.
importlib.import_module("elspeth.cli_helpers")


@pytest.fixture(autouse=True)
def _bundled_openrouter_catalog() -> Iterator[None]:
    """Hold every test to the bundled model catalog unless it primes its own.

    Starting the web app with an OpenRouter profile replaces the process-wide
    catalog with a live snapshot, which would decide model checks in every
    later test in the process.
    """

    def reset() -> None:
        # Nothing to reset until some import has loaded the catalog module.
        module = sys.modules.get("elspeth.plugins.llm.model_catalog")
        if module is not None:
            module.reset_live_openrouter_catalog()

    reset()
    yield
    reset()


@pytest.fixture
def clean_provider_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate admission cases, including when run against earlier provider tables."""
    prefixes = ("ANTHROPIC_", "AWS_", "AZURE_", "BEDROCK_", "BOTO_", "BOTOCORE_", "_X_AMZN_", "LITELLM_", "OPENAI_", "OPENROUTER_", "OR_")
    for name in tuple(os.environ):
        if name.startswith(prefixes) or name in {"ACTIONS_ID_TOKEN_REQUEST_TOKEN", "IDENTITY_HEADER", "MSI_SECRET", "USE_LITELLM_PROXY"}:
            monkeypatch.delenv(name)
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")


pytest_plugins = ["tests.fixtures.azurite"]

# ---------------------------------------------------------------------------
# Marker Registration
# ---------------------------------------------------------------------------


def pytest_configure(config: pytest.Config) -> None:
    """Register custom markers for test tiers."""
    config.addinivalue_line("markers", "integration: multi-component tests with real DB")
    config.addinivalue_line("markers", "e2e: full pipeline, real I/O, file-based DB")
    config.addinivalue_line("markers", "performance: benchmarks and regression detection")
    config.addinivalue_line("markers", "stress: load tests requiring ChaosLLM HTTP server")
    config.addinivalue_line("markers", "slow: long-running tests (>10s)")
    config.addinivalue_line(
        "markers",
        "live_provider: protected tests that cross a real remote-provider boundary",
    )
    config.addinivalue_line(
        "markers",
        "composer_llm_eval: characterization/replay tests for the 2026-04-28 composer LLM evaluation scenarios",
    )
    config.addinivalue_line(
        "markers",
        "chaosllm(preset=None, **kwargs): Configure ChaosLLM server for the test. "
        "Use preset='name' to load a preset, and keyword args to override specific settings.",
    )


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register the operator-only live-provider execution gate."""
    group = parser.getgroup("live-provider")
    group.addoption(
        "--run-live-provider",
        action="store_true",
        default=False,
        help="Authorize execution of tests marked live_provider (credentials alone never authorize execution).",
    )


# pytest-dotenv 0.5.2 registers this default in pytest_dotenv.plugin.
_PYTEST_DOTENV_DEFAULT_ENVFILE = "foo"


@pytest.hookimpl(tryfirst=True)
def pytest_sessionstart(session: pytest.Session) -> None:
    """Apply the session envfile only when explicitly requested."""
    config = session.config
    if not config.pluginmanager.has_plugin("dotenv") or config.getoption("envfile") != _PYTEST_DOTENV_DEFAULT_ENVFILE:
        return

    # The parsed value cannot distinguish the default from an explicit path of the same name.
    for argument in config.invocation_params.args:
        if argument == "--":
            break
        if argument == "--envfile" or argument.startswith("--envfile="):
            return
    config.option.envfile = None


# ---------------------------------------------------------------------------
# Auto-Marking by Directory
# ---------------------------------------------------------------------------


def _is_declared_remote_service_node(item: pytest.Item) -> bool:
    """Return whether repository placement or a legacy marker declares remote I/O."""
    path = item.path.as_posix()
    return (
        item.get_closest_marker("live_aws") is not None
        or item.get_closest_marker("live_azure") is not None
        or item.get_closest_marker("live_dataverse") is not None
        or ("/tests/integration/plugins/" in path and path.endswith("_live.py"))
        or path.endswith("/tests/integration/web/composer/test_bedrock_live_smoke.py")
        or path.endswith("/tests/e2e/recovery/test_run_lifecycle_aws_live.py")
    )


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Auto-mark test tiers and reject uncontained remote-service tests."""
    uncontained_remote_nodes: list[str] = []
    for item in items:
        path = item.path.as_posix()
        if "/e2e/" in path:
            item.add_marker(pytest.mark.e2e)
        elif "/performance/" in path and "/stress/" in path:
            item.add_marker(pytest.mark.stress)
            item.add_marker(pytest.mark.performance)
        elif "/performance/" in path:
            item.add_marker(pytest.mark.performance)
        # integration/ tests get marker from their conftest
        if _is_declared_remote_service_node(item) and item.get_closest_marker("live_provider") is None:
            uncontained_remote_nodes.append(item.nodeid)
    if uncontained_remote_nodes:
        joined = "\n".join(f"- {node_id}" for node_id in sorted(uncontained_remote_nodes))
        raise pytest.UsageError("remote-service test nodes must carry @pytest.mark.live_provider:\n" + joined)
    selected_live_nodes = [item.nodeid for item in items if item.get_closest_marker("live_provider") is not None]
    if selected_live_nodes and not config.getoption("run_live_provider") and not config.getoption("collectonly"):
        # Collection-only inventory (the selector-manifest validator's exact
        # node accounting) is authority-free; execution stays double-gated by
        # this check and pytest_runtest_setup below.
        raise pytest.UsageError("--run-live-provider is required to select @pytest.mark.live_provider nodes")


def pytest_runtest_setup(item: pytest.Item) -> None:
    """Require explicit CLI authority independently of dotenv credentials."""
    if item.get_closest_marker("live_provider") is not None and not item.config.getoption("run_live_provider"):
        raise pytest.UsageError("--run-live-provider is required to execute @pytest.mark.live_provider nodes")


# ---------------------------------------------------------------------------
# Hypothesis Profiles
# ---------------------------------------------------------------------------

settings.register_profile(
    "ci",
    max_examples=100,
    deadline=None,
    phases=[Phase.explicit, Phase.reuse, Phase.generate, Phase.shrink],
)
settings.register_profile(
    "nightly",
    max_examples=1000,
    deadline=None,
    phases=[Phase.explicit, Phase.reuse, Phase.generate, Phase.shrink],
)
settings.register_profile(
    "debug",
    max_examples=10,
    deadline=None,
    verbosity=Verbosity.verbose,
    phases=[Phase.explicit, Phase.reuse, Phase.generate, Phase.shrink],
)
settings.load_profile(os.getenv("HYPOTHESIS_PROFILE", "ci"))


@pytest.fixture(autouse=True)
def _no_run_marks_the_test_thread() -> Iterator[None]:
    """Take back the mark of a run whose pipeline a test drove in its own thread.

    A pipeline thread keeps its mark because it runs pipelines only. The test
    thread would hand it on to every later async test in the process.
    """
    yield
    module = sys.modules.get("elspeth.web.execution.service")
    if module is not None:
        module._BRIDGED_RUN.set(None)


@pytest.fixture(autouse=True)
def _logging_as_before_the_test() -> Iterator[None]:
    """Take back what a test's ``configure_logging()`` did to the process.

    It installs a handler on pytest's capture stream, which closes with the
    test, and sets the level of the root and of the noisy libraries. A later
    test in the process would write to the dead stream or miss their records.
    """
    root = logging.getLogger()
    loggers = [root, *(logging.getLogger(name) for name in elspeth_logging._NOISY_LOGGERS)]
    levels = [logger.level for logger in loggers]
    handlers = list(root.handlers)
    handler_ids = set(elspeth_logging._elspeth_handler_ids)
    stream_handler = elspeth_logging._elspeth_stream_handler
    yield
    for logger, level in zip(loggers, levels, strict=True):
        if logger.level != level:
            logger.setLevel(level)
    root.handlers = handlers
    elspeth_logging._elspeth_handler_ids.clear()
    elspeth_logging._elspeth_handler_ids.update(handler_ids)
    elspeth_logging._elspeth_stream_handler = stream_handler


@pytest.fixture(autouse=True)
def _allow_raw_secrets_in_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Allow raw secrets in all tests — CI has no .env file.

    Locally, .env sets ELSPETH_ALLOW_RAW_SECRETS=true which bypasses
    the fingerprint key requirement for test API keys.  CI doesn't load
    .env, so tests that create AuditedHTTPClient with auth headers fail
    with FrameworkBugError.  This fixture ensures consistent behaviour.
    """
    monkeypatch.setenv("ELSPETH_ALLOW_RAW_SECRETS", "true")


# Keys a root autouse fixture above owns for every test; the dotenv-free
# fixture below must not undo them even when ``.env`` carries the same value.
_TEST_HARNESS_OWNED_ENV_KEYS = frozenset({"ELSPETH_ALLOW_RAW_SECRETS"})


@pytest.fixture
def dotenv_free_environment(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Give an in-process ``elspeth --no-dotenv`` the environment it asks for.

    pytest-dotenv's ``env_files`` default (``[".env"]``, pinned in
    ``tests/unit/cicd/test_pytest_strictness.py``) makes it load the
    checkout's ``.env`` into ``os.environ`` before collection.  ``--no-dotenv``
    only stops the CLI's own load, so a ``CliRunner`` invocation still sees
    every variable that file set -- in a checkout whose ``.env`` points
    ``ELSPETH_WEB__SESSION_DB_URL`` at a live server, the test reaches the live
    sessions store (GitHub issue #353).  CI has no ``.env``, which is why it
    stayed green there.

    This removes each variable pytest-dotenv loaded, found the way that plugin
    finds the file (each ``env_files`` name, searched upward from the pytest
    invocation directory), when its current value still equals the file's
    value.  A variable the shell exported with a different value is kept: it
    did not come from ``.env``.
    """
    if not request.config.pluginmanager.has_plugin("dotenv"):
        return

    from dotenv import dotenv_values

    invocation_dir = request.config.invocation_params.dir
    for filename in request.config.getini("env_files"):
        candidates = [directory / filename for directory in (invocation_dir, *invocation_dir.parents)]
        found = [candidate for candidate in candidates if candidate.is_file()]
        if not found:
            continue
        for key, value in dotenv_values(found[0]).items():
            if key in _TEST_HARNESS_OWNED_ENV_KEYS or value is None:
                continue
            if os.environ.get(key) == value:
                monkeypatch.delenv(key)


@pytest.fixture(autouse=True)
def _isolate_planner_authoring_aids_memo() -> Iterator[None]:
    """Clear the process-global authoring-aids memo between tests.

    ``build_planner_authoring_aids`` memoizes on ``snapshot_hash`` alone
    (``planner_authoring_aids._AIDS_MEMO``). That key is sound in production —
    one plugin registry per process, so equal availability implies equal
    catalog CONTENT — but tests violate the premise. ``StubCatalog`` in
    ``test_prompts.py`` and ``_mock_catalog`` in
    ``tests/unit/web/composer/conftest.py`` expose the identical plugin id set
    (csv / passthrough / csv) and therefore hash identically, while carrying
    different ``composer_hints``. Whichever built first won, and the other
    silently received its aids.

    That surfaced as ``test_context_includes_discovery_time_composer_hints``
    failing only under the full suite, at whatever xdist distribution put both
    on one worker — invisible to any scoped run. Isolate the memo rather than
    weaken the production key, which is a measured cost optimisation
    (elspeth-a79f1b2e6b).
    """
    from elspeth.web.composer.planner_authoring_aids import _AIDS_MEMO

    _AIDS_MEMO.clear()
    yield
    _AIDS_MEMO.clear()


@pytest.fixture(autouse=True, scope="session")
def _sink_effect_spool_outside_repo(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Keep the default sink-effect spool out of the repository tree.

    The remote-object spool defaults to the project-local
    ``.elspeth/sink-effect-spool`` (CWD-relative), so tests that prepare
    remote effects without an explicit override would otherwise write into
    the checkout. Tests asserting spool behaviour still win: function-scoped
    monkeypatch.setenv/delenv overrides this session-level default.
    """
    patch = pytest.MonkeyPatch()
    patch.setenv("ELSPETH_EFFECT_SPOOL_DIR", str(tmp_path_factory.mktemp("sink-effect-spool")))
    yield
    patch.undo()


_REPO_ROOT = Path(__file__).resolve().parent.parent
_REPO_ELSPETH = _REPO_ROOT / ".elspeth"
_WRITE_OPEN_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC


def _in_elspeth_root(candidate: object, root: Path) -> Path | None:
    """Return the resolved path when ``candidate`` targets ``root``, else None."""
    if not isinstance(candidate, (str, bytes, os.PathLike)):
        return None
    raw_candidate = os.fspath(candidate)
    if isinstance(raw_candidate, bytes):
        raw_candidate = raw_candidate.decode(errors="replace")

    resolved = Path(raw_candidate).expanduser().resolve()
    if resolved == root or root in resolved.parents:
        return resolved
    return None


def _in_repo_elspeth(candidate: object) -> Path | None:
    """Return the resolved path when it targets ``<repo>/.elspeth``, else None."""
    return _in_elspeth_root(candidate, _REPO_ELSPETH)


def _write_open_requested(mode: object, flags: object) -> bool:
    """Return whether an ``open`` audit event requests write authority."""
    if isinstance(mode, str) and any(marker in mode for marker in ("w", "a", "x", "+")):
        return True
    return isinstance(flags, int) and bool(flags & _WRITE_OPEN_FLAGS)


def _elspeth_tree_snapshot(root: Path) -> bytes:
    """Return a compact fingerprint of path and inode metadata beneath ``root``."""
    digest = hashlib.sha256()

    def add_entry(relative_path: Path, entry_stat: os.stat_result) -> None:
        path_bytes = os.fsencode(relative_path.as_posix())
        metadata = (
            entry_stat.st_dev,
            entry_stat.st_ino,
            entry_stat.st_mode,
            entry_stat.st_nlink,
            entry_stat.st_uid,
            entry_stat.st_gid,
            entry_stat.st_size,
            entry_stat.st_mtime_ns,
            entry_stat.st_ctime_ns,
        )
        record = path_bytes + b"\0" + b"\0".join(str(value).encode("ascii") for value in metadata)
        digest.update(len(record).to_bytes(8, byteorder="big"))
        digest.update(record)

    try:
        root_stat = root.lstat()
    except FileNotFoundError:
        return digest.digest()

    add_entry(Path("."), root_stat)
    if not stat.S_ISDIR(root_stat.st_mode):
        return digest.digest()

    def raise_walk_error(error: OSError) -> None:
        raise error

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=raise_walk_error):
        dirnames.sort(key=os.fsencode)
        filenames.sort(key=os.fsencode)
        directory = Path(dirpath)
        for name in (*dirnames, *filenames):
            entry = directory / name
            add_entry(entry.relative_to(root), entry.lstat())

    return digest.digest()


@pytest.fixture(autouse=True, scope="session")
def _refuse_in_repo_elspeth_writes() -> Iterator[None]:
    """Fail closed when the suite writes into the checkout's ``.elspeth/``.

    Several settings default to CWD-relative ``.elspeth/`` paths and pytest
    runs with the checkout as CWD, so a test that drives a real run without
    redirecting them silently accumulates state in the developer's tree. It is
    gitignored, so ``git status`` never surfaces it. Two defaults have already
    done this: ``payload_store.base_path`` (~800K per full run) and the
    sign-bundle rotation log.

    Three layers, because no single one covers every write:

    * Python's ``open`` audit event covers built-in, ``pathlib``, and
      ``os.open`` write modes. Refusing there catches writes beneath an
      existing directory as well as overwrites of an existing file.
    * ``os.mkdir`` is the choke point for ``Path.mkdir`` and ``os.makedirs``.
      Refusing there names the offending test and, by raising before the call,
      keeps the directory from being created at all.
    * The fd-relative walk in ``core.audit_export_content_store`` passes bare
      component names against a parent descriptor. The ``os.mkdir`` patch
      resolves ``dir_fd`` through ``/proc/self/fd`` (Linux), so directory
      creation there is attributed to the running test; fd-relative file
      writes beneath pre-existing directories, subprocess writes, and
      native-extension writes fall to the recursive session-end fingerprint.

    Fix a firing guard at the test, never by relaxing this fixture:

    * ``payload_store.base_path`` is user-configurable — declare it under
      ``tmp_path`` in the test's settings.
    * ``landscape.export`` ``spool_root`` / ``content_store.root`` are
      code-owned and reject absolute paths, so CWD is the only lever —
      use ``monkeypatch.chdir(tmp_path)``.
    """
    before = _elspeth_tree_snapshot(_REPO_ELSPETH)
    guarded_root = _REPO_ELSPETH
    audit_active = True

    def guard_write_open(event: str, args: tuple[object, ...]) -> None:
        if not audit_active or event != "open" or len(args) < 3:
            return
        candidate, mode, flags = args[:3]
        if not _write_open_requested(mode, flags):
            return
        resolved = _in_elspeth_root(candidate, guarded_root)
        if resolved is not None:
            pytest.fail(
                f"Test wrote into the repository checkout: {resolved}\n"
                f"A CWD-relative `.elspeth/` default was left unredirected. Redirect it in "
                f"the test — see tests/conftest.py::_refuse_in_repo_elspeth_writes.",
                pytrace=True,
            )

    sys.addaudithook(guard_write_open)

    original_mkdir = os.mkdir

    def guarded_mkdir(path: object, mode: int = 0o777, *, dir_fd: int | None = None) -> None:
        candidate = os.fspath(path) if isinstance(path, (str, bytes, os.PathLike)) else None
        if isinstance(candidate, bytes):
            candidate = candidate.decode(errors="replace")
        if dir_fd is not None and candidate is not None:
            # dir_fd calls carry a bare component name; on Linux the parent
            # directory is recoverable from the descriptor, which lets this
            # layer name the offending test instead of deferring to the
            # anonymous session-end sweep.
            try:
                parent = os.readlink(f"/proc/self/fd/{dir_fd}")
            except OSError:
                parent = None
            candidate = os.path.join(parent, candidate) if parent is not None else None
        # Cheap pre-filter: almost no mkdir in the suite mentions .elspeth,
        # and resolve() is a syscall we should not pay on every call.
        if candidate is not None and ".elspeth" in candidate:
            resolved = _in_repo_elspeth(candidate)
            if resolved is not None:
                # BaseException-derived (pytest.fail), so the `except OSError`
                # and `suppress(FileExistsError)` guards around production
                # mkdir calls cannot swallow it.
                pytest.fail(
                    f"Test wrote into the repository checkout: {resolved}\n"
                    f"A CWD-relative `.elspeth/` default was left unredirected. Redirect it in "
                    f"the test — see tests/conftest.py::_refuse_in_repo_elspeth_writes.",
                    pytrace=True,
                )
        return original_mkdir(path, mode, dir_fd=dir_fd)  # type: ignore[arg-type]

    patch = pytest.MonkeyPatch()
    patch.setattr(os, "mkdir", guarded_mkdir)
    try:
        yield
    finally:
        audit_active = False
        patch.undo()

        after = _elspeth_tree_snapshot(_REPO_ELSPETH)
        if after != before:
            pytest.fail(
                f"Contents under {_REPO_ELSPETH} changed while this worker ran.\n"
                f"This is the anonymous end-of-session sweep: the writer was NOT the test "
                f"named above (the per-write hooks would have failed it directly). Either a "
                f"test wrote through a channel the hooks cannot see (subprocess, fd-relative "
                f"file write), or a concurrent process outside pytest wrote into the checkout "
                f"— e.g. an `elspeth run` of an example, or a signing/staging tool. Compare "
                f"mtimes under {_REPO_ELSPETH} against the suite window before hunting in the "
                f"suite — see tests/conftest.py::_refuse_in_repo_elspeth_writes.",
                pytrace=False,
            )


@pytest.fixture(autouse=True)
def _freeze_runtime_val_registries_before_begin_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mirror the runtime-VAL manifest precondition for direct repository tests.

    Production reaches ``RunLifecycleRepository.begin_run()`` only after
    orchestrator bootstrap has sealed the declaration and Tier-1 registries.
    Many tests exercise the repository layer directly or register test-only
    declaration contracts that are intentionally outside
    ``EXPECTED_CONTRACT_SITES``. For those paths we freeze the current test
    registry state immediately before ``begin_run()`` rather than forcing the
    full production bootstrap equality check.

    Empty declaration registries are left unfrozen so ``begin_run()`` still
    fails closed when a test genuinely models the unsafe path.
    """
    import functools

    from elspeth.contracts.declaration_contracts import (
        freeze_declaration_registry,
        registered_declaration_contracts,
    )
    from elspeth.contracts.tier_registry import _TIER_1_ERRORS_VIEW, freeze_tier_registry
    from elspeth.core.landscape.run_lifecycle_repository import RunLifecycleRepository

    original_begin_run = RunLifecycleRepository.begin_run

    @functools.wraps(original_begin_run)
    def wrapped_begin_run(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        if registered_declaration_contracts():
            freeze_declaration_registry()
        if len(_TIER_1_ERRORS_VIEW) > 0:
            freeze_tier_registry()
        # OpenRouter catalog snapshot is mandatory at the runs row.  In
        # production, the L3 entry point (web lifespan / CLI bootstrap)
        # resolves these via ``read_openrouter_catalog_snapshot_id``;
        # the resulting tuple is non-None by construction (the bundled
        # fallback is always available).  Unit tests construct repos
        # directly and bypass that resolution — supply a deterministic
        # synthetic snapshot so tests don't need to thread the value
        # through every call site.  Tests that exercise the snapshot
        # contract supply their own values (or call the real reader).
        kwargs.setdefault("openrouter_catalog_sha256", "0" * 64)
        kwargs.setdefault("openrouter_catalog_source", "bundled")
        return original_begin_run(self, *args, **kwargs)

    monkeypatch.setattr(RunLifecycleRepository, "begin_run", wrapped_begin_run)

    # Mirror the snapshot defaulting at ``orchestrator.run`` so tests
    # invoking the orchestrator directly (without the L3 entry-point
    # wiring that resolves the snapshot in production) don't need to
    # thread the value through every call site. Production callers
    # (web/execution/service.py, cli.py, cli_helpers.py) always supply
    # both fields explicitly.  ``functools.wraps`` preserves
    # ``inspect.signature(Orchestrator.run)`` so signature-introspection
    # tests still see the real parameter names.
    from elspeth.engine.orchestrator.core import Orchestrator

    original_orch_run = Orchestrator.run

    def with_test_sink_effect_modes(config):  # type: ignore[no-untyped-def]
        """Mirror RuntimePluginFactory mode resolution for test-only sinks."""
        from dataclasses import replace
        from unittest.mock import Mock

        from elspeth.contracts import (
            ResolvedSinkEffectMode,
            SinkEffectContract,
            SinkEffectExecutionPurpose,
            SinkEffectInputKind,
        )
        from elspeth.contracts.enums import RunMode
        from elspeth.engine.orchestrator import PipelineConfig
        from elspeth.engine.orchestrator.preflight import validate_pipeline_sink_effect_capabilities

        if isinstance(config, Mock):
            # Resume unit tests use a spec-bound PipelineConfig mock for fields
            # unrelated to sink execution. Give the new admission boundary an
            # exact empty surface instead of letting auto-created Mock fields
            # masquerade as a forged admission receipt.
            config.sinks = {}
            config.sink_effect_modes = {}
            config.sink_effect_admission = None
            config.sink_effect_bindings = {}
            return config
        if type(config) is not PipelineConfig:
            return config
        modes: dict[str, str] = dict(config.sink_effect_modes)
        if not modes:
            for sink_name, sink in config.sinks.items():
                # Nominal, not structural: production admission
                # (``preflight._resolved_modes_for_sinks``) gates on this exact
                # marker class before calling the adapter-owned resolver, and
                # ``BaseSink`` declares it, so every sink that owns a mode
                # resolver is a ``SinkEffectContract``. A legacy sink that
                # declares nothing simply has no mode to contribute.
                if not isinstance(sink, SinkEffectContract):
                    continue
                resolved = type(sink)._resolve_sink_effect_mode(dict(sink.config), purpose=SinkEffectExecutionPurpose.FRESH)
                if resolved is None:
                    continue
                if not isinstance(resolved, ResolvedSinkEffectMode):
                    raise TypeError("test sink effect resolver must return ResolvedSinkEffectMode")
                modes[sink_name] = resolved.value
        admission = validate_pipeline_sink_effect_capabilities(
            config.sinks,
            configured_modes=modes,
            required_input_kind=SinkEffectInputKind.PIPELINE_MEMBERS,
            runtime_bindings=config.sink_effect_bindings,
            run_mode=RunMode(config.config["run_mode"] if "run_mode" in config.config else RunMode.LIVE),
        )
        return replace(config, sink_effect_modes=modes, sink_effect_admission=admission)

    @functools.wraps(original_orch_run)
    def wrapped_orch_run(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        # Direct orchestrator tests bypass RuntimePluginFactory, which is the
        # production authority that resolves and binds sink-effect modes. Keep
        # test-only sink fixtures honest under the same effect-only runtime by
        # resolving their declared mode before the call. Production sink types
        # and tests that provide an explicit mode map are left untouched.
        if "config" in kwargs:
            kwargs["config"] = with_test_sink_effect_modes(kwargs["config"])
        elif args:
            args = (with_test_sink_effect_modes(args[0]), *args[1:])
        kwargs.setdefault("openrouter_catalog_sha256", "0" * 64)
        kwargs.setdefault("openrouter_catalog_source", "bundled")
        return original_orch_run(self, *args, **kwargs)

    monkeypatch.setattr(Orchestrator, "run", wrapped_orch_run)

    original_orch_resume = Orchestrator.resume

    @functools.wraps(original_orch_resume)
    def wrapped_orch_resume(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        if "config" in kwargs:
            kwargs["config"] = with_test_sink_effect_modes(kwargs["config"])
        elif len(args) >= 2:
            args = (args[0], with_test_sink_effect_modes(args[1]), *args[2:])
        return original_orch_resume(self, *args, **kwargs)

    monkeypatch.setattr(Orchestrator, "resume", wrapped_orch_resume)

    # ExecutionServiceImpl: in production the lifespan calls
    # ``set_openrouter_catalog_snapshot()`` after construction. Tests
    # construct the service directly and skip that step; auto-prime the
    # synthetic snapshot in ``__init__`` so ``_run_pipeline`` doesn't
    # raise on the wiring check. Production ``app.py`` still calls
    # ``set_openrouter_catalog_snapshot`` explicitly — and the setter
    # validates inputs — so this wrapper doesn't mask production bugs.
    from elspeth.web.execution.service import ExecutionServiceImpl

    original_exec_init = ExecutionServiceImpl.__init__

    @functools.wraps(original_exec_init)
    def wrapped_exec_init(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        original_exec_init(self, *args, **kwargs)
        self._openrouter_catalog_sha256 = "0" * 64
        self._openrouter_catalog_source = "bundled"

    monkeypatch.setattr(ExecutionServiceImpl, "__init__", wrapped_exec_init)


@pytest.fixture(autouse=True)
def _restore_runtime_val_registries_after_each_test() -> None:
    """Restore runtime-VAL registries and fail on leaked registry membership.

    Tests may freeze registries through production bootstrap paths; that flag
    is restored without failing. Membership and reason/site-map mutations must
    be restored by the test that made them, because leaking synthetic contracts
    or Tier-1 classes changes every later runtime-VAL manifest.
    """
    import elspeth.contracts.declaration_contracts as dc
    import elspeth.contracts.tier_registry as tr

    with dc._REGISTRY_LOCK:
        saved_dc_registry = list(dc._REGISTRY)
        saved_dc_per_site = {site: list(lst) for site, lst in dc._REGISTRY_BY_SITE.items()}
        saved_dc_frozen = dc._FROZEN

    with tr._REGISTRY_LOCK:
        saved_tr_registry = list(tr._REGISTRY)
        saved_tr_reasons = dict(tr._REASONS)
        saved_tr_frozen = tr._FROZEN

    yield

    leaked: list[str] = []
    with dc._REGISTRY_LOCK:
        if saved_dc_registry != dc._REGISTRY or any(saved_dc_per_site[site] != dc._REGISTRY_BY_SITE[site] for site in dc.DispatchSite):
            leaked.append("declaration-contract registry")
        dc._REGISTRY[:] = saved_dc_registry
        for site in dc.DispatchSite:
            dc._REGISTRY_BY_SITE[site][:] = saved_dc_per_site[site]
        dc._FROZEN = saved_dc_frozen

    with tr._REGISTRY_LOCK:
        if saved_tr_registry != tr._REGISTRY or saved_tr_reasons != tr._REASONS:
            leaked.append("Tier-1 error registry")
        tr._REGISTRY[:] = saved_tr_registry
        tr._REASONS.clear()
        tr._REASONS.update(saved_tr_reasons)
        tr._FROZEN = saved_tr_frozen

    if leaked:
        pytest.fail(f"Runtime-VAL registry state leaked from test: {', '.join(leaked)}")


@pytest.fixture(autouse=True)
def explicit_required_executor_recovery(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every standalone harness names a safe recovery owner before submission."""
    import threading

    from elspeth.web import async_workers
    from tests.fixtures.required_executor import RecordingRequiredGenerationRecovery, assert_owned_executor_fixture_settled

    assert_owned_executor_fixture_settled(async_workers._GENERATION_CUSTODIAN)
    for recovering in async_workers._RECOVERING_GENERATIONS:
        assert_owned_executor_fixture_settled(recovering)
    monkeypatch.setattr(async_workers, "_APPLICATION_FINALIZER_OWNER", None)
    monkeypatch.setattr(async_workers, "_SHARED_SHUTDOWN_STARTED", False)
    monkeypatch.setattr(async_workers, "_GENERATION_CUSTODIAN", None)
    monkeypatch.setattr(async_workers, "_RECOVERING_GENERATIONS", set())
    monkeypatch.setattr(async_workers, "_RECOVERY_CALLBACK", RecordingRequiredGenerationRecovery())
    monkeypatch.setattr(async_workers, "_GENERATION_UNAVAILABLE", threading.Event())
    monkeypatch.setattr(async_workers, "_INSTANCE_DRAINING", threading.Event())
    monkeypatch.setattr(async_workers, "_CAPTURED_DRAIN_SECONDS", 10.0)
    yield
    assert_owned_executor_fixture_settled(async_workers._GENERATION_CUSTODIAN)
    for recovering in async_workers._RECOVERING_GENERATIONS:
        assert_owned_executor_fixture_settled(recovering)


@pytest.fixture(autouse=True)
def explicit_owned_process_watchdog(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace only the factory dependency before any ordinary test app boots."""
    import elspeth.web.app as web_app
    from tests.fixtures.process_watchdog import OwnedTestProcessWatchdog

    monkeypatch.setattr(web_app, "create_process_watchdog", OwnedTestProcessWatchdog)
    monkeypatch.setattr(web_app, "_FAILED_BOOTSTRAP_RECOVERY", None)


class _FunctionTelemetryIsolation:
    """How many ``explicit_owned_test_telemetry`` scopes are active now."""

    active = 0


@pytest.fixture(scope="session", autouse=True)
def refuse_production_operator_telemetry() -> Iterator[None]:
    """Refuse a production telemetry owner made outside a test function's isolation.

    The rule: while no ``explicit_owned_test_telemetry`` scope is active, an
    owner that selects the production installation (no installation, or
    ``PRODUCTION_TELEMETRY_INSTALLATION``) raises at once. An owner given an
    explicit test installation is never refused, and inside a test function's
    isolation nothing is refused.

    The production installation is write-once and cannot be reset, so an app
    booted on it would refuse every later test that resets telemetry in the same
    worker. A module-, class-, package- or session-scoped fixture runs before the
    per-test isolation; refusing here makes such a fixture fail at its own first
    test, naming the cause, instead of in a later file.
    """
    from elspeth.web.operator_telemetry_custody import OperatorTelemetryCleanupOwner
    from elspeth.web.operator_telemetry_installation import PRODUCTION_TELEMETRY_INSTALLATION, TelemetryInstallation

    original_init = OperatorTelemetryCleanupOwner.__init__

    def refusing_init(self: OperatorTelemetryCleanupOwner, *, installation: TelemetryInstallation | None = None) -> None:
        selects_production = installation is None or installation is PRODUCTION_TELEMETRY_INSTALLATION
        if selects_production and _FunctionTelemetryIsolation.active == 0:
            raise AssertionError(
                "A telemetry owner took the production installation outside a test function's "
                "isolation. A fixture wider than one test that boots the web app must wrap it in "
                "tests.fixtures.operator_telemetry.owned_test_telemetry."
            )
        original_init(self, installation=installation)

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(OperatorTelemetryCleanupOwner, "__init__", refusing_init)
        yield


@pytest.fixture(autouse=True)
def explicit_owned_test_telemetry(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every ordinary app owns an isolated SDK provider with no exporter I/O."""
    from tests.fixtures.operator_telemetry import owned_test_telemetry

    _FunctionTelemetryIsolation.active += 1
    try:
        with owned_test_telemetry(monkeypatch):
            yield
    finally:
        _FunctionTelemetryIsolation.active -= 1


# ---------------------------------------------------------------------------
# Collect and freeze the heap between tests
# ---------------------------------------------------------------------------
#
# CI runs the timing_sensitive selection serially in one process, so by the
# time a late test runs, the heap holds everything earlier tests left alive
# and the cyclic garbage they left for the collector. A full (oldest
# generation) collection that lands inside a test's timing window then holds
# the event-loop thread for as long as it takes to scan that heap and destroy
# that garbage: about 1.9 s in CI, against windows of one second or less.
#
# Before each timing_sensitive test, collect everything now (outside any
# window) and move what survives into the permanent generation, which later
# collections do not scan. A collection inside the window then only sees
# objects the test itself made. This covers this process only; child
# processes a test spawns have their own heaps.
#
# The heap stays frozen while consecutive timing_sensitive tests run, so the
# next test's collection does not rescan it. A frozen object that later
# becomes cyclic garbage is not reclaimed until the heap is unfrozen, so it
# stays in memory until then. Ordinary tests refresh the frozen generation
# before setup every 256 tests per worker. Automatic GC stays on for new
# objects. Thaw on entry to a timed sequence so its first collection sees
# the whole heap, just as it does in a timing-only run.

_ORDINARY_TESTS = pytest.StashKey[int]()
_SEPARATE_SELECTIONS = {"timing_sensitive", "testcontainer", "landscape_long_run", "live_provider", "slow", "stress", "performance"}


def _is_timing_sensitive(item: pytest.Item) -> bool:
    return item.get_closest_marker("timing_sensitive") is not None


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_protocol(item: pytest.Item) -> None:
    stash = item.session.stash
    if any(mark.name in _SEPARATE_SELECTIONS for mark in item.iter_markers()):
        if _ORDINARY_TESTS in stash:
            gc.unfreeze()
            del stash[_ORDINARY_TESTS]
        return
    count = stash.get(_ORDINARY_TESTS, 0)
    if count % 256 == 0:
        gc.unfreeze()
        gc.collect()
        gc.freeze()
    stash[_ORDINARY_TESTS] = count + 1


def pytest_sessionfinish(session: pytest.Session) -> None:
    if _ORDINARY_TESTS in session.stash:
        gc.unfreeze()


@pytest.fixture(autouse=True)
def _timing_sensitive_tests_start_from_a_frozen_heap(request: pytest.FixtureRequest) -> None:
    """Collect and freeze the heap before a timing_sensitive test; do nothing otherwise."""
    if not _is_timing_sensitive(request.node):
        return
    gc.collect()
    gc.freeze()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item: pytest.Item, nextitem: pytest.Item | None) -> Iterator[None]:
    """Let go of what the finished test built.

    Pytest keeps every test item until the session ends, and an item keeps the
    test class instance with everything ``setup_method`` put on it.
    """
    # Unfreeze after a timing_sensitive test unless the next test is one too.
    if _is_timing_sensitive(item) and (nextitem is None or not _is_timing_sensitive(nextitem)):
        gc.unfreeze()
    try:
        return (yield)
    finally:
        if isinstance(item, pytest.Function) and item.cls is not None:
            for name in ("_instance", "_obj"):
                item.__dict__.pop(name, None)
        close_app_session_engines()
