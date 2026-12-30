"""Enforce the dependency boundaries of the web, base CLI and Composer MCP profiles."""

from __future__ import annotations

import ast
import inspect
import json
import os
import re
import subprocess
import sys
import tomllib
from base64 import b64encode
from collections.abc import Callable, Iterator
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import dedent
from typing import Literal

import click
import pytest
import typer
import yaml
from _pytest.mark import ParameterSet
from packaging.markers import Marker
from pydantic import SecretBytes
from typer.main import get_command

from elspeth.cli import ElspethCommand, _MachineOutput, app
from elspeth.cli_output import machine_document
from elspeth.core.logging import route_elspeth_logs_to_stderr
from tests.unit.web.test_app import _settings

_ROOT = Path(__file__).resolve().parents[3]


def _lean_extras() -> tuple[str, ...]:
    workflow = yaml.safe_load((_ROOT / ".github/workflows/build-push.yaml").read_text(encoding="utf-8"))
    (script,) = (
        step["run"]
        for job in workflow["jobs"].values()
        for step in job["steps"]
        if step.get("name") == "Verify lean PostgreSQL image contract"
    )
    (assignment,) = re.findall(r'^\s*INSTALL_EXTRAS="([^"]+)"$', script, flags=re.MULTILINE)
    return tuple(assignment.split())


def _profile_distributions(extras: tuple[str, ...]) -> set[str]:
    lock = tomllib.loads((_ROOT / "uv.lock").read_text(encoding="utf-8"))
    packages = {pkg["name"]: pkg for pkg in lock["package"]}
    assert len(packages) == len(lock["package"]), "Resolve version-forked lock entries before walking this lock"
    pending = [("elspeth", ""), *(("elspeth", extra) for extra in extras)]
    visited: set[tuple[str, str]] = set()
    while pending:
        name, extra = pending.pop()
        if (name, extra) in visited:
            continue
        visited.add((name, extra))
        package = packages[name]
        dependencies = package.get("dependencies", ()) if not extra else package["optional-dependencies"][extra]
        for dependency in dependencies:
            if "marker" in dependency and not Marker(dependency["marker"]).evaluate({"extra": extra}):
                continue
            child = dependency["name"]
            pending.append((child, ""))
            pending.extend((child, requested) for requested in dependency.get("extra", ()))
    return {name for name, _ in visited}


_STARTUP = """
startup_modules = dict(sys.modules)
# The interpreter loaded these modules before the program under test ran.
# Bind the environment's startup modules by identity so later controls still apply.
import importlib.abc
import importlib.util
import json
import os
import site
import sys
import sysconfig
from contextlib import redirect_stdout
from importlib.machinery import BuiltinImporter, ExtensionFileLoader, FrozenImporter, ModuleSpec, NamespaceLoader, PathFinder
from importlib.metadata import distributions
from io import StringIO
from pathlib import Path
from types import ModuleType
import re

(
    allowed, controls, target, settings, early_exit, unattributed_module, preloaded_module, stdlib_symlink,
    fileless_child, fileless_loader, startup_replacement,
) = json.load(sys.stdin)
allowed = frozenset(allowed)
paths = sysconfig.get_paths()
stdlib_roots = tuple(Path(os.path.abspath(paths[key])) for key in ("stdlib", "platstdlib"))
if stdlib_symlink is not None:
    stdlib_roots += (Path(stdlib_symlink).parent,)
site_roots = tuple(
    Path(os.path.abspath(path))
    for path in (
        paths["purelib"],
        paths["platlib"],
        site.getusersitepackages(),
        *site.getsitepackages([sys.prefix, sys.exec_prefix, sys.base_prefix, sys.base_exec_prefix]),
    )
)
source_roots = tuple(Path.cwd() / path for path in ("src", "elspeth-lints/src", "tests"))

file_profiles = {}
namespace_profiles = {}
native_fileless_children = {}
for distribution in distributions():
    name = re.sub(r"[-_.]+", "-", distribution.metadata["Name"]).lower()
    in_profile = name in allowed
    for entry in distribution.files or ():
        if ".." in entry.parts or entry.suffix not in {".py", ".pyc", ".so", ".pyd"}:
            continue
        location = os.path.abspath(distribution.locate_file(entry))
        file_profiles.setdefault(location, set()).add(in_profile)
        # PEP 420 ancestors have no package file to attribute. Record which
        # distributions actually contribute files under each namespace path.
        ancestor = os.path.dirname(location)
        for _ in entry.parts[:-1]:
            namespace_profiles.setdefault(ancestor, set()).add(in_profile)
            ancestor = os.path.dirname(ancestor)

def allows_unattributed(location):
    # Import provenance belongs to the path the interpreter selected. Some
    # distributions install stdlib files as symlinks to system configuration.
    path = Path(os.path.abspath(location))
    return any(path.is_relative_to(root) for root in source_roots) or (
        any(path.is_relative_to(root) for root in stdlib_roots)
        and not any(path.is_relative_to(root) for root in site_roots)
    )

def file_is_admitted(origin):
    owners = file_profiles.get(os.path.abspath(origin))
    return True in owners if owners else allows_unattributed(origin)

def loader_definition_is_admitted(loader):
    if isinstance(loader, type):
        return False
    loader_class = type(loader)
    owner = sys.modules.get(loader_class.__module__)
    if not isinstance(owner, ModuleType):
        return False
    # Resolve the actual class in its defining module before attributing it.
    definition = owner
    for part in loader_class.__qualname__.split("."):
        if not isinstance(definition, (ModuleType, type)):
            return False
        definition = vars(definition).get(part)
    if definition is not loader_class:
        return False
    owner_spec = vars(owner).get("__spec__")
    origin = owner_spec.origin if owner_spec is not None else None
    if origin is None:
        origin = vars(owner).get("__file__")
    return origin not in (None, "built-in", "frozen") and file_is_admitted(origin)

def require_profile(fullname, spec, loaded_file=None, *, module=None, finder=None):
    if spec is None and loaded_file is None:
        parent_name, separator, child = fullname.rpartition(".")
        parent = sys.modules.get(parent_name)
        if separator and parent is not None and vars(parent).get(child) is sys.modules[fullname]:
            require_loaded_profile(parent_name, parent)
            return
        native_child = native_fileless_children.get(fullname)
        if native_child is not None:
            native_module, loader = native_child
            parent = sys.modules.get(loader.name)
            parent_spec = vars(parent).get("__spec__") if parent is not None else None
            if sys.modules[fullname] is native_module and parent_spec is not None and parent_spec.loader is loader:
                require_loaded_profile(loader.name, parent)
                return

    origin = spec.origin if spec is not None and spec.origin is not None else loaded_file
    if spec is not None and spec.origin in ("built-in", "frozen"):
        importer = BuiltinImporter if spec.origin == "built-in" else FrozenImporter
        if module is None:
            bound = finder is importer
        else:
            bound = (
                isinstance(module, ModuleType)
                and vars(module).get("__spec__") is spec
                and vars(module).get("__loader__") is importer
            )
        admitted = bound and spec.loader is importer and importer.find_spec(fullname) is not None
    elif origin is not None:
        admitted = file_is_admitted(origin)
    elif spec is not None and spec.loader is not None and type(spec.loader) is not NamespaceLoader:
        # At audit time the cached module must still carry this spec and its
        # exact loader. Re-resolve the defining file from the loaded modules.
        bound = module is None or (
            isinstance(module, ModuleType)
            and vars(module).get("__spec__") is spec
            and vars(module).get("__loader__") is spec.loader
        )
        admitted = bound and loader_definition_is_admitted(spec.loader)
    elif spec is not None:
        locations = tuple(spec.submodule_search_locations or ())
        owners = set()
        for location in locations:
            contributors = namespace_profiles.get(os.path.abspath(location), ())
            if not contributors and not allows_unattributed(location):
                raise ModuleNotFoundError(f"outside dependency profile: {fullname}", name=fullname)
            owners.update(contributors)
        admitted = bool(locations) and owners != {False}
    else:
        admitted = False
    if not admitted:
        raise ModuleNotFoundError(f"outside dependency profile: {fullname}", name=fullname)

def record_native_fileless_children(before, loader):
    # An admitted extension can register its own support modules directly in
    # sys.modules. They have no import spec, including top-level helpers such
    # as Cython's cython_runtime. Keep custody of the actual created objects.
    for name in sys.modules.keys() - before:
        module = sys.modules[name]
        if isinstance(module, ModuleType) and vars(module).get("__spec__") is None and vars(module).get("__file__") is None:
            native_fileless_children.setdefault(name, (module, loader))

class ProfileExtensionLoader(ExtensionFileLoader):
    def create_module(self, spec):
        before = set(sys.modules)
        module = super().create_module(spec)
        record_native_fileless_children(before, self)
        return module

    def exec_module(self, module):
        before = set(sys.modules)
        super().exec_module(module)
        record_native_fileless_children(before, self)

class ProfileImportFinder(importlib.abc.MetaPathFinder):
    def __init__(self):
        self.rejected = {}

    def find_spec(self, fullname, path=None, target=None):
        for finder in original_finders:
            spec = finder.find_spec(fullname, path, target)
            if spec is not None:
                try:
                    require_profile(fullname, spec, finder=finder)
                except ModuleNotFoundError as exc:
                    if exc.name != fullname:
                        raise
                    # This is the sole finder. Returning None makes an optional
                    # probe see absence and lets Python reject an actual import.
                    self.rejected[fullname] = str(exc)
                    return None
                if type(spec.loader) is ExtensionFileLoader:
                    spec.loader = ProfileExtensionLoader(fullname, spec.loader.path)
                return spec
        return None

    def find_distributions(self, context):
        for finder in original_finders:
            discover = getattr(finder, "find_distributions", None)
            if discover is not None:
                yield from discover(context=context)

def require_loaded_profile(name, module):
    if module is not None and module is startup_modules.get(name):
        return
    try:
        spec = module.__spec__
    except AttributeError:
        spec = None
    loaded_file = None
    if spec is None or spec.origin is None:
        try:
            loaded_file = module.__file__
        except AttributeError:
            pass
    if spec is not None and spec.origin in ("built-in", "frozen") and sys.modules.get(spec.name) is module:
        # The stdlib registers aliases such as os.path for an already-loaded
        # module. Ask the importer about the canonical name of that same object.
        name = spec.name
    require_profile(name, spec, loaded_file, module=module)

def check_loaded_modules():
    for name, module in tuple(sys.modules.items()):
        if module is not None:
            require_loaded_profile(name, module)

if preloaded_module is not None:
    path = Path(preloaded_module)
    module = ModuleType(path.stem)
    module.__file__ = str(path)
    module.__spec__ = None
    sys.modules[module.__name__] = module
if startup_replacement is not None:
    name = next(
        candidate for candidate, original in startup_modules.items()
        if candidate not in {"sys", "builtins", "__main__"}
        and isinstance(original, ModuleType)
        and vars(original).get("__file__") is not None
        and sys.modules.get(candidate) is original
    )
    assert name in startup_modules and sys.modules[name] is startup_modules[name]
    assert startup_replacement not in file_profiles and not allows_unattributed(startup_replacement)
    module = ModuleType(name)
    module.__file__ = startup_replacement
    sys.modules[name] = module
    print(json.dumps({"replaced_startup_module": name}), flush=True)
if fileless_child is not None:
    module = ModuleType(fileless_child)
    if fileless_loader == "fileless-definition":
        owner = ModuleType(f"{fileless_child}_loader")
        exec("class ControlLoader: pass", vars(owner))
        loader = owner.ControlLoader()
        module.__spec__ = ModuleSpec(fileless_child, loader)
        module.__loader__ = loader
    elif fileless_loader == "builtin-mismatch":
        assert BuiltinImporter.find_spec(fileless_child) is not None
        module.__spec__ = ModuleSpec(fileless_child, FrozenImporter, origin="built-in")
        module.__loader__ = BuiltinImporter
    elif fileless_loader == "builtin-unknown":
        assert BuiltinImporter.find_spec(fileless_child) is None
        module.__spec__ = ModuleSpec(fileless_child, BuiltinImporter, origin="built-in")
        module.__loader__ = BuiltinImporter
    if fileless_loader in ("builtin-mismatch", "builtin-unknown"):
        require_profile(fileless_child, module.__spec__, module=module)
    else:
        sys.modules[fileless_child] = module
        if fileless_loader == "fileless-definition":
            sys.modules[owner.__name__] = owner
check_loaded_modules()
original_finders = tuple(sys.meta_path)
profile_finder = ProfileImportFinder()
sys.meta_path[:] = [profile_finder]
print(json.dumps({"finder_armed": True}), flush=True)
if stdlib_symlink is not None:
    control = Path(stdlib_symlink)
    sys.path.insert(0, str(control.parent))
    imported = importlib.import_module(control.stem)
    assert imported.__file__ == str(control)
if unattributed_module is not None:
    control = Path(unattributed_module)
    sys.path.insert(0, str(control.parent))
    spec = PathFinder.find_spec(control.stem)
    assert spec is not None and spec.origin == str(control)
    assert str(control) not in file_profiles and not allows_unattributed(control)
    controls.append(control.stem)
if "opentelemetry.exporter.prometheus" in controls:
    importlib.import_module("opentelemetry.exporter")
assert importlib.util.find_spec("h11") is not None
if "psycopg" in allowed:
    assert importlib.util.find_spec("psycopg") is not None
else:
    controls.append("psycopg")
for blocked_control in controls:
    # Prove each operation rejected an installed module independently.
    expected = f"outside dependency profile: {blocked_control}"
    assert importlib.util.find_spec(blocked_control) is None, blocked_control
    assert profile_finder.rejected.pop(blocked_control) == expected
    try:
        importlib.import_module(blocked_control)
    except ModuleNotFoundError as exc:
        assert exc.name == blocked_control
        assert profile_finder.rejected.pop(blocked_control) == expected
    else:
        raise AssertionError(f"import finder did not block {blocked_control}")

import elspeth

assert Path(elspeth.__file__).resolve().is_relative_to(Path.cwd() / "src" / "elspeth"), elspeth.__file__
if early_exit:
    raise SystemExit(0)

from elspeth.core.litellm_policy import configure_litellm_pricing

configure_litellm_pricing()
if target.startswith("cli-"):
    if target == "cli-health":
        os.environ.pop("DATABASE_URL", None)
        args = ["health", "--json", "--skip-web"]
    elif target == "cli-list":
        args = ["plugins", "list", "--format", "json"]
    elif target == "cli-list-text":
        args = ["plugins", "list", "--format", "text"]
    else:
        assert target == "cli-inspect"
        args = ["plugins", "inspect", "source", "csv", "--format", "json"]
    with redirect_stdout(StringIO()) as output:
        from elspeth.cli import app

        app(args=["--no-dotenv", *args], standalone_mode=False)
    stdout = output.getvalue()
    assert "jinja2" not in sys.modules
    if target == "cli-list-text":
        assert "Skipping plugin file" in stdout, stdout
        assert "SOURCES:" in stdout, stdout
    else:
        payload = json.loads(stdout)
        if target == "cli-health":
            assert payload["checks"]["plugins"]["status"] == "ok"
        else:
            source = next(item for item in payload["source"] if item["name"] == "csv") if target == "cli-list" else payload
            assert source["name"] == "csv"
            assert source["composer_hints"]
            assert all(type(hint) is str for hint in source["composer_hints"])
elif target == "catalog":
    from elspeth.web.dependencies import create_catalog_service

    catalog = create_catalog_service()
elif target == "composer-mcp":
    from elspeth.composer_mcp.standalone import create_catalog_service

    catalog = create_catalog_service()
    # This profile permits the SDK and web stack. Catalog initialization
    # must still be independent of provider-delivery projection.
    assert "elspeth.web.composer.hint_projection" not in sys.modules
else:
    assert target == "app"
    from elspeth.web.app import create_app
    from elspeth.web.config import WebSettings
    from tests.fixtures.process_watchdog import OwnedTestProcessWatchdog

    app = create_app(WebSettings.model_validate(settings), process_watchdog_factory=OwnedTestProcessWatchdog)
    catalog = app.state.catalog_service
if not target.startswith("cli-"):
    assert any(source.composer_hints for source in catalog.list_sources())
check_loaded_modules()
print(json.dumps({"lean_startup_completed": target}))
"""


def _run_startup(
    tmp_path: Path,
    target: str,
    *,
    early_exit: bool = False,
    unattributed_module: Path | None = None,
    preloaded_module: Path | None = None,
    stdlib_symlink: Path | None = None,
    fileless_child: str | None = None,
    fileless_loader: Literal["fileless-definition", "builtin-mismatch", "builtin-unknown"] | None = None,
    startup_replacement: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    if target in {"catalog", "app"}:
        distributions = _profile_distributions(_lean_extras())
        assert {"jinja2", "psycopg", "starlette"} <= distributions and "mcp" not in distributions
        controls = ["mcp"]
    elif target == "composer-mcp":
        distributions = _profile_distributions(("mcp", "webui"))
        assert {"jinja2", "mcp", "starlette"} <= distributions
        assert {"pytest", "psycopg"}.isdisjoint(distributions)
        controls = ["pytest"]
    else:
        distributions = _profile_distributions(())
        assert {"jinja2", "starlette", "opentelemetry-exporter-prometheus", "psycopg"}.isdisjoint(distributions)
        assert "opentelemetry-api" in distributions
        controls = ["jinja2", "starlette", "opentelemetry.exporter.prometheus"]
    assert {"sqlalchemy", "pydantic"} <= distributions

    settings = None
    if target == "app":
        test_settings = _settings(
            tmp_path,
            secret_key="lean-startup-test-key-for-app-construction",
            shareable_link_signing_key=SecretBytes(bytes(range(32))),
        )
        settings = test_settings.model_dump(mode="json", exclude_unset=True)
        assert test_settings.shareable_link_signing_key is not None
        assert test_settings.operator_metrics_bearer_token is not None
        settings["shareable_link_signing_key"] = b64encode(test_settings.shareable_link_signing_key.get_secret_value()).decode()
        settings["operator_metrics_bearer_token"] = test_settings.operator_metrics_bearer_token.get_secret_value()
    # The child program comes from this file. Attribute its __main__ module
    # to that source even though the interpreter launches it via -c.
    bootstrap = "import sys\n__file__ = sys.argv[1]\nexec(compile(sys.argv[2], __file__, 'exec'))"
    return subprocess.run(
        [sys.executable, "-c", bootstrap, str(Path(__file__).resolve()), _STARTUP],
        cwd=_ROOT,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(map(str, (_ROOT / "src", _ROOT / "elspeth-lints" / "src")))},
        input=json.dumps(
            [
                sorted(distributions),
                controls,
                target,
                settings,
                early_exit,
                unattributed_module and str(unattributed_module),
                preloaded_module and str(preloaded_module),
                stdlib_symlink and str(stdlib_symlink),
                fileless_child,
                fileless_loader,
                startup_replacement and str(startup_replacement),
            ]
        ),
        text=True,
        capture_output=True,
        check=False,
    )


def _startup_records(stdout: str) -> Iterator[dict[str, object]]:
    for line in stdout.splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            yield record


def _assert_completed(result: subprocess.CompletedProcess[str], target: str) -> None:
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-1:] == [json.dumps({"lean_startup_completed": target})], "missing startup completion record"


@pytest.mark.parametrize("target", ["catalog", "app", "cli-list", "cli-inspect", "cli-health", "composer-mcp"])
def test_lean_startup_blocks_non_profile_imports(tmp_path: Path, target: str) -> None:
    result = _run_startup(tmp_path, target)
    _assert_completed(result, target)
    if target.startswith("cli-"):
        assert "Skipping plugin file" in result.stderr
        assert "Skipping plugin file" not in result.stdout


def test_base_cli_text_keeps_plugin_skip_warning_on_stdout(tmp_path: Path) -> None:
    result = _run_startup(tmp_path, "cli-list-text")
    _assert_completed(result, "cli-list-text")
    assert "Skipping plugin file" not in result.stderr


def test_lean_startup_refuses_successful_exit_before_assertions(tmp_path: Path) -> None:
    result = _run_startup(tmp_path, "cli-list", early_exit=True)
    assert result.returncode == 0
    with pytest.raises(AssertionError, match="missing startup completion record"):
        _assert_completed(result, "cli-list")


def test_lean_startup_refuses_unattributed_module() -> None:
    temp_root = Path(os.environ.get("TMPDIR", _ROOT)).resolve()
    if temp_root.is_relative_to(Path("/tmp").resolve()):
        temp_root = _ROOT
    with TemporaryDirectory(dir=temp_root) as temp:
        directory = Path(temp).resolve()
        module = directory / "lean_profile_unattributed_control.py"
        module.write_text("imported = True\n", encoding="utf-8")
        result = _run_startup(directory, "cli-list", unattributed_module=module)
        _assert_completed(result, "cli-list")


def test_lean_startup_refuses_preloaded_external_module_without_spec() -> None:
    temp_root = Path(os.environ.get("TMPDIR", _ROOT)).resolve()
    if temp_root.is_relative_to(Path("/tmp").resolve()):
        temp_root = _ROOT
    with TemporaryDirectory(dir=temp_root) as temp:
        directory = Path(temp).resolve()
        module = directory / "lean_profile_preloaded_control.py"
        module.write_text("imported = True\n", encoding="utf-8")
        result = _run_startup(directory, "cli-list", preloaded_module=module)
        assert result.returncode != 0
        assert f"outside dependency profile: {module.stem}" in result.stderr
        assert "lean_startup_completed" not in result.stdout


def test_lean_startup_refuses_a_new_object_under_a_startup_module_name(tmp_path: Path) -> None:
    module = tmp_path / "lean_profile_replacement_control.py"
    module.write_text("imported = True\n", encoding="utf-8")
    result = _run_startup(tmp_path, "cli-list", startup_replacement=module)
    assert result.returncode != 0
    assert "lean_startup_completed" not in result.stdout
    records = list(_startup_records(result.stdout))
    assert {"finder_armed": True} not in records
    name = next(record["replaced_startup_module"] for record in records if "replaced_startup_module" in record)
    assert f"outside dependency profile: {name}\n" in result.stderr


@pytest.mark.parametrize("name", ["json.fake", "cython_runtime"])
def test_lean_startup_refuses_fileless_child_absent_from_its_parent(tmp_path: Path, name: str) -> None:
    result = _run_startup(tmp_path, "cli-list", fileless_child=name)
    assert result.returncode != 0
    assert f"outside dependency profile: {name}" in result.stderr
    assert "lean_startup_completed" not in result.stdout


@pytest.mark.parametrize("loader", [None, "fileless-definition"], ids=["without-spec-or-loader", "fileless-loader-definition"])
def test_lean_startup_refuses_fileless_module_without_file_backed_creator(
    tmp_path: Path, loader: Literal["fileless-definition"] | None
) -> None:
    name = "lean_profile_fileless_control"
    result = _run_startup(tmp_path, "cli-list", fileless_child=name, fileless_loader=loader)
    assert result.returncode != 0
    assert f"outside dependency profile: {name}\n" in result.stderr
    assert "lean_startup_completed" not in result.stdout


@pytest.mark.parametrize(
    ("name", "loader"),
    [("sys", "builtin-mismatch"), ("lean_profile_unknown_builtin", "builtin-unknown")],
    ids=["mismatched-spec-loader", "name-absent-from-importer"],
)
def test_lean_startup_checks_builtin_name_and_both_loaders(
    tmp_path: Path, name: str, loader: Literal["builtin-mismatch", "builtin-unknown"]
) -> None:
    result = _run_startup(tmp_path, "cli-list", fileless_child=name, fileless_loader=loader)
    assert result.returncode != 0
    assert f"outside dependency profile: {name}\n" in result.stderr
    assert "lean_startup_completed" not in result.stdout


def test_lean_startup_uses_the_import_path_of_symlinked_modules() -> None:
    temp_root = Path(os.environ.get("TMPDIR", _ROOT)).resolve()
    if temp_root.is_relative_to(Path("/tmp").resolve()):
        temp_root = _ROOT
    with TemporaryDirectory(dir=temp_root) as temp:
        directory = Path(temp).resolve()
        stdlib = directory / "stdlib"
        stdlib.mkdir()
        external_file = directory / "external.py"
        external_file.write_text("imported = True\n", encoding="utf-8")
        inside_link = stdlib / "lean_profile_stdlib_link.py"
        inside_link.symlink_to(external_file)
        stdlib_file = stdlib / "owned.py"
        stdlib_file.write_text("imported = True\n", encoding="utf-8")
        outside_link = directory / "lean_profile_external_link.py"
        outside_link.symlink_to(stdlib_file)
        result = _run_startup(directory, "cli-list", unattributed_module=outside_link, stdlib_symlink=inside_link)
        _assert_completed(result, "cli-list")


def _command_leaves(command: click.Command, path: str) -> Iterator[tuple[str, click.Command]]:
    if isinstance(command, click.Group):
        for name, subcommand in command.commands.items():
            yield from _command_leaves(subcommand, f"{path} {name}")
    else:
        yield path, command


def _json_modes(command: click.Command, path: str) -> Iterator[tuple[str, _MachineOutput, Callable[..., object]]]:
    """Read the effective options on Typer's registered command tree."""
    for param in command.params:
        if not isinstance(param, click.Option):
            continue
        assert param.name is not None
        if "--json" in param.opts and param.is_flag:
            option, mode = "--json", _MachineOutput(param.name, True)
        elif "--format" in param.opts and (
            param.type is click.STRING or (isinstance(param.type, click.Choice) and "json" in param.type.choices)
        ):
            option, mode = "--format json", _MachineOutput(param.name, "json")
        else:
            continue
        assert command.callback is not None, f"{path} declares {option} without a callback"
        yield option, mode, command.callback


# ElspethCommand.invoke routes logs before any callback runs. These are the
# exact setup calls before the callback repeats the routing for direct calls.
_REFUSE_DEFERRED = "refuse_deferred_secret_validation_in_run()"
_CALLBACK_SETUP = {
    "elspeth run": [_REFUSE_DEFERRED, "_record_secret_accesses('run', settings)"],
    "elspeth explain": ["_record_secret_accesses('explain', settings, database=database, run_id=None if run_id == 'latest' else run_id)"],
    "elspeth resume": [
        _REFUSE_DEFERRED,
        "_record_secret_accesses('resume', settings_file or 'settings.yaml', database=database, run_id=run_id)",
    ],
    "elspeth export-resume": [
        "_record_secret_accesses('export_resume', settings_file or 'settings.yaml', database=database, run_id=run_id)"
    ],
    "elspeth abandon": ["_record_secret_accesses('abandon', settings_file or 'settings.yaml', database=database, run_id=run_id)"],
    "elspeth join": [
        _REFUSE_DEFERRED,
        "_record_secret_accesses('join', settings_file or 'settings.yaml', database=database, run_id=run_id)",
    ],
}


def _assert_json_log_routing_first(path: str, mode: _MachineOutput, callback: Callable[..., object]) -> None:
    definition = ast.parse(dedent(inspect.getsource(inspect.unwrap(callback)))).body[0]
    assert isinstance(definition, ast.FunctionDef)
    body = definition.body[1:] if ast.get_docstring(definition) is not None else definition.body
    condition = mode.parameter if mode.value is True else f"{mode.parameter} == {mode.value!r}"
    expected_condition = ast.parse(condition, mode="eval").body
    expected_call = ast.parse("route_elspeth_logs_to_stderr()", mode="eval").body
    message = f"{path} must route logs to stderr first when {condition}"
    setup = _CALLBACK_SETUP.get(path, [])
    assert [ast.unparse(statement) for statement in body[: len(setup)]] == setup, message
    body = body[len(setup) :]
    assert body and isinstance(body[0], ast.If), message
    guard = body[0]
    assert ast.dump(guard.test) == ast.dump(expected_condition), message
    first_statement = guard.body[0]
    assert isinstance(first_statement, ast.Expr) and ast.dump(first_statement.value) == ast.dump(expected_call), message


def _registered_json_cases() -> list[ParameterSet]:
    cases = [
        pytest.param(path, mode, command, id=f"{path} {option}")
        for path, command in _command_leaves(get_command(app), "elspeth")
        for option, mode, _callback in _json_modes(command, path)
    ]
    assert cases, "Typer command discovery found no JSON options"
    return cases


@pytest.mark.parametrize(("path", "mode", "command"), _registered_json_cases())
def test_registered_json_mode_routes_logs_to_stderr_first(
    path: str, mode: _MachineOutput, command: click.Command, monkeypatch: pytest.MonkeyPatch
) -> None:
    leaf = _assert_elspeth_command(path, command)
    assert leaf.callback is not None
    _assert_json_log_routing_first(path, mode, leaf.callback)
    stdout = sys.stdout
    routed: list[bool] = []

    def record_route(*, json_lines: bool) -> None:
        routed.append(json_lines)

    def enter_leaf(ctx: click.Context) -> click.Context:
        assert routed == [mode.value == "json"]
        assert sys.stdout is sys.stderr
        assert machine_document().stream is stdout
        return ctx

    monkeypatch.setattr("elspeth.cli.route_elspeth_logs_to_stderr", record_route)
    monkeypatch.setattr(leaf, "_invoke_leaf", enter_leaf)
    with click.Context(leaf) as ctx:
        ctx.params[mode.parameter] = mode.value
        assert leaf.invoke(ctx) is ctx
    assert sys.stdout is stdout


def test_json_log_routing_checker_rejects_missing_and_late_calls() -> None:
    fixture_app = typer.Typer()

    @fixture_app.command()
    def missing(output_format: str = typer.Option("text", "--format")) -> None:
        pass

    @fixture_app.command()
    def late(json_output: bool = typer.Option(False, "--json")) -> None:
        if json_output:
            typer.echo("output before log routing")
            route_elspeth_logs_to_stderr()

    modes = [
        (path, option, mode, callback)
        for path, command in _command_leaves(get_command(fixture_app), "fixture")
        for option, mode, callback in _json_modes(command, path)
    ]
    assert [(path, option) for path, option, _, _ in modes] == [("fixture missing", "--format json"), ("fixture late", "--json")]
    for path, _, mode, callback in modes:
        with pytest.raises(AssertionError, match=f"{path} must route logs to stderr first"):
            _assert_json_log_routing_first(path, mode, callback)


def _assert_elspeth_command(path: str, command: click.Command) -> ElspethCommand:
    assert isinstance(command, ElspethCommand), f"{path} must use ElspethCommand"
    return command


def _assert_machine_output(path: str, command: ElspethCommand) -> bool:
    modes = [mode for _, mode, _ in _json_modes(command, path)]
    declared = [] if command.machine_output is None else [command.machine_output]
    assert declared == modes, f"{path} must declare its parsed machine output option"
    return bool(modes)


def test_registered_leaves_use_elspeth_command_and_declare_json_modes() -> None:
    leaves = list(_command_leaves(get_command(app), "elspeth"))
    assert sum(_assert_machine_output(path, _assert_elspeth_command(path, command)) for path, command in leaves) == 12


def test_leaf_registry_checks_reject_missing_command_class_and_machine_output() -> None:
    fixture_app = typer.Typer()

    @fixture_app.command()
    def plain() -> None:
        pass

    @fixture_app.command(cls=ElspethCommand)
    def undeclared(json_output: bool = typer.Option(False, "--json")) -> None:
        pass

    leaves = dict(_command_leaves(get_command(fixture_app), "fixture"))
    with pytest.raises(AssertionError, match="fixture plain must use ElspethCommand"):
        _assert_elspeth_command("fixture plain", leaves["fixture plain"])
    command = _assert_elspeth_command("fixture undeclared", leaves["fixture undeclared"])
    with pytest.raises(AssertionError, match="fixture undeclared must declare its parsed machine output option"):
        _assert_machine_output("fixture undeclared", command)


def _pre_dotenv_environment_accesses(source: str) -> list[str]:
    """Inspect group callbacks and the CLI's option and argument parsing inputs."""
    tree = ast.parse(source)
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    environment_names = {"environ", "environb", "getenv"}

    def reads_environment(node: ast.AST, seen: frozenset[str] = frozenset()) -> bool:
        for child in ast.walk(node):
            if (
                isinstance(child, ast.Attribute)
                and isinstance(child.value, ast.Name)
                and child.value.id == "os"
                and child.attr in environment_names
            ):
                return True
            if isinstance(child, ast.Name) and child.id in environment_names:
                return True
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Name):
                name = child.func.id
                if name in functions and name not in seen and reads_environment(functions[name], seen | {name}):
                    return True
        return False

    findings = []
    for name, function in functions.items():
        for decorator in function.decorator_list:
            called = decorator.func if isinstance(decorator, ast.Call) else decorator
            if isinstance(called, ast.Attribute) and called.attr == "callback" and reads_environment(function):
                findings.append(f"group callback {name} reads the environment")
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute) or call.func.attr not in {"Option", "Argument"}:
            continue
        arguments = [("default", value) for value in call.args]
        arguments.extend((kw.arg or "**kwargs", kw.value) for kw in call.keywords)
        for name, value in arguments:
            if name == "envvar":
                findings.append("CLI parsing declares envvar")
            target = functions[value.id] if isinstance(value, ast.Name) and value.id in functions else value
            if reads_environment(target):
                findings.append(f"CLI parsing {name} reads the environment")
    return findings


def test_cli_parsing_does_not_depend_on_dotenv_loading() -> None:
    findings = _pre_dotenv_environment_accesses((_ROOT / "src/elspeth/cli.py").read_text(encoding="utf-8"))
    assert not findings, "\n".join(findings)


def test_pre_dotenv_check_rejects_environment_dependent_parsing() -> None:
    source = """
    @app.callback()
    def root():
        return os.environ["ROOT"]

    def factory():
        return os.getenv("FACTORY")

    def option_callback(value):
        return factory()

    def leaf(
        first=typer.Option(envvar="PARSE"),
        second=typer.Option(default_factory=factory),
        third=typer.Argument(callback=option_callback),
        fourth=typer.Option(os.getenv("FORMAT"), "--format"),
        fifth=typer.Option(default=os.environ["FORMAT"]),
        sixth=typer.Argument(factory()),
        seventh=typer.Option("text", "--format"),
    ):
        return os.getenv("ALLOWED_IN_LEAF")
    """
    assert sorted(_pre_dotenv_environment_accesses(dedent(source))) == [
        "CLI parsing callback reads the environment",
        "CLI parsing declares envvar",
        "CLI parsing default reads the environment",
        "CLI parsing default reads the environment",
        "CLI parsing default reads the environment",
        "CLI parsing default_factory reads the environment",
        "group callback root reads the environment",
    ]
