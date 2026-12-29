"""Secret values are resolved only at admitted document positions, by one resolver.

WHY THIS FILE EXISTS
--------------------
A run resolves secret references into its configuration at a handful of
places (validation, approval binding, envelope capture and restore, the run
itself). Each must resolve only the positions the secret evidence gate
admitted, carried as ``AdmittedSecretSites``. Two shapes of regression pass
every behavioural test of the existing sites:

* a new resolution site that calls ``resolve_secret_refs`` without admitted
  sites, or that builds its own ``AdmittedSecretSites`` from whatever it finds
  in a generated document (which admits everything the document holds); and
* a new site that skips ``resolve_secret_refs`` entirely, asks a resolver for
  a value with ``resolve``/``resolve_scoped`` and substitutes it by hand.

Both are pinned here as exact sets, so a new member fails until it is
reviewed and added. ``AdmittedSecretSites`` instances are also built by
pydantic when an execution envelope is parsed; that construction carries the
sites captured at admission and is not an AST call.

SCOPE
-----
An AST walk over the ``elspeth`` package, through the gate file-walk authority. A value-returning call is an
attribute call named ``resolve_scoped``, or ``resolve`` with at least two
arguments, positional or keyword (a principal and a name); ``Path.resolve()``
takes none. The shared-import receipt check is pinned separately by its
exact receiver and arguments. Every pin counts calls, so a second call inside a reviewed
function fails too. A pinned name imported under another name is followed,
and any use of ``resolve_secret_refs`` or ``replace_at_admitted_sites`` other
than a direct call (passing it as a value, binding it to another name, a
literal ``getattr``) is refused outright. A ``resolve`` call whose arguments
arrive unpacked counts as a value lookup. The callers of the admission
functions and of the one marker lookup are pinned as well.

Not covered: a value lookup through a bound method stored first
(``lookup = resolver.resolve``; ``lookup(user, name)``), a ``getattr`` whose
name is not a literal, and ``dataclasses.replace`` on an admitted site. The
behavioural position tests catch what these would resolve.
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

import elspeth
from tests.helpers.tree_gate import iter_gate_sources

PACKAGE_ROOT = Path(elspeth.__file__).resolve().parent

# (relative path, enclosing qualified name)
RESOLVE_SECRET_REFS_CALLERS = frozenset(
    {
        ("web/execution/_validation_runtime.py", "load_runtime_settings"),
        ("web/execution/envelope.py", "capture_execution_envelope"),
        ("web/execution/envelope.py", "restore_execution_envelope"),
        ("web/execution/service.py", "ExecutionServiceImpl._approval_inputs_from_frozen"),
        ("web/execution/service.py", "ExecutionServiceImpl._run_pipeline"),
    }
)

# The reviewed walks over admitted positions: resolution first verifies the
# complete position set and then replaces it, while the envelope paths write
# markers or perform position-aware checks, never values.
ADMITTED_SITE_WALK_CALLERS = (
    ("core/secrets.py", "resolve_secret_refs"),
    ("core/secrets.py", "resolve_secret_refs"),
    ("web/execution/envelope.py", "capture_execution_envelope"),
    # Validation without a resolver: an admitted exact ``${NAME}`` becomes its marker.
    ("web/execution/_validation_runtime.py", "load_runtime_settings"),
)

ADMITTED_SITES_CONSTRUCTIONS = frozenset(
    {
        # The one admission function, shared by the gate and both freeze sites.
        ("AdmittedSecretSites", "web/execution/secret_sites.py", "admit_secret_sites"),
        ("AdmittedSecretSite", "web/execution/secret_sites.py", "admit_secret_sites.account"),
        # A subset of the frozen sites (the author's), never new ones.
        ("AdmittedSecretSites", "web/execution/envelope.py", "capture_execution_envelope"),
    }
)

VALUE_RETURNING_RESOLVER_CALLS = frozenset(
    {
        ("resolve", "core/secrets.py", "_resolve_marker"),
        ("resolve_scoped", "core/secrets.py", "_resolve_marker"),
        ("resolve", "web/execution/envelope.py", "PinnedSecretResolver.has_ref"),
        ("resolve", "web/execution/envelope.py", "_RecordingResolver.has_ref"),
        ("resolve", "web/execution/envelope.py", "_RecordingResolver.resolve"),
        ("resolve_scoped", "web/execution/envelope.py", "_RecordingResolver.resolve_scoped"),
        ("resolve", "web/execution/envelope.py", "restore_execution_envelope"),
        ("resolve_scoped", "web/execution/envelope.py", "restore_execution_envelope"),
        ("resolve", "web/secrets/service.py", "ScopedSecretResolver.resolve"),
        ("resolve_scoped", "web/secrets/service.py", "ScopedSecretResolver.resolve_scoped"),
    }
)

CONFIG_SECRET_LOADER_CALLERS = (("load_secrets_from_config", "cli.py", "_load_settings_with_secrets"),)

SECRET_STORE_ACCESS_CALLS = (
    ("get_secret", "core/security/config_secrets.py", "load_bootstrap_secret"),
    ("get_secret", "core/security/config_secrets.py", "load_secrets_from_config"),
    ("get_secret", "core/security/secret_loader.py", "CachedSecretLoader.get_secret"),
    ("get_secret", "core/security/secret_loader.py", "KeyVaultSecretLoader.get_secret"),
    ("get_secret", "core/security/secret_loader.py", "KeyVaultSecretLoader._fetch_secret"),
    ("get_secret", "core/security/secret_loader.py", "CompositeSecretLoader.get_secret"),
    ("get_secret", "web/plugin_policy/availability.py", "_BoundSecretInventory.server_generation"),
    ("get_secret", "web/plugin_policy/availability.py", "_BoundSecretInventory.user_generation"),
    ("has_secret", "web/plugin_policy/availability.py", "_BoundSecretInventory.has_server_ref"),
    ("has_secret", "web/plugin_policy/availability.py", "_BoundSecretInventory.has_user_ref"),
    ("has_secret", "web/plugin_policy/availability.py", "_BoundSecretInventory.server_generation"),
    ("has_secret", "web/plugin_policy/availability.py", "_BoundSecretInventory.user_generation"),
    ("get_secret", "web/secrets/service.py", "WebSecretService.resolve"),
    ("get_secret", "web/secrets/service.py", "WebSecretService.resolve"),
    ("get_secret", "web/secrets/service.py", "WebSecretService.resolve_scoped"),
    ("get_secret", "web/secrets/service.py", "WebSecretService.resolve_scoped"),
    ("get_secret", "web/secrets/service.py", "WebSecretService.check_user_ref_resolvable"),
    ("get_secret", "web/secrets/service.py", "WebSecretService.check_user_ref_resolvable"),
    ("has_secret", "web/secrets/service.py", "WebSecretService.has_ref"),
    ("has_secret", "web/secrets/service.py", "WebSecretService.has_ref"),
    ("has_secret", "web/secrets/service.py", "WebSecretService.has_ref_scoped"),
    ("has_secret", "web/secrets/service.py", "WebSecretService.has_ref_scoped"),
    ("list_secrets", "web/secrets/service.py", "WebSecretService.list_refs"),
    ("list_secrets", "web/secrets/service.py", "WebSecretService.list_refs"),
)


# The judged-site producers and the one marker lookup: a new caller could
# admit or resolve outside the reviewed paths, so their callers are pinned too.
ADMISSION_AND_MARKER_CALLERS = frozenset(
    {
        ("_resolve_marker", "core/secrets.py", "resolve_secret_refs.resolve"),
        # The validation gate, and the frozen form both freeze sites use.
        ("admit_secret_sites", "web/execution/_validation_authoring.py", "validate_secret_evidence"),
        ("admit_secret_sites", "web/execution/secret_sites.py", "admit_frozen_secret_sites"),
        ("admit_frozen_secret_sites", "web/execution/service.py", "ExecutionServiceImpl.compile_approval_binding"),
        ("admit_frozen_secret_sites", "web/execution/service.py", "ExecutionServiceImpl._execute_locked"),
    }
)

_ADMISSION_AND_MARKER_FUNCTIONS = frozenset({"_resolve_marker", "admit_secret_sites", "admit_frozen_secret_sites"})
_CONFIG_SECRET_LOADERS = frozenset({"load_bootstrap_secret", "load_secrets_from_config"})
_PINNED_FUNCTIONS = (
    frozenset({"resolve_secret_refs", "replace_at_admitted_sites"}) | _ADMISSION_AND_MARKER_FUNCTIONS | _CONFIG_SECRET_LOADERS
)
_PINNED_NAMES = _PINNED_FUNCTIONS | {"AdmittedSecretSites", "AdmittedSecretSite"}
_VALUE_RETURNING_METHODS = frozenset({"resolve", "resolve_scoped"})
_SECRET_STORE_ACCESS_METHODS = frozenset({"get_secret", "has_secret", "list_secrets"})


class _Census(ast.NodeVisitor):
    def __init__(self, relative: str) -> None:
        self.relative = relative
        self.scope: list[str] = []
        self.aliases: dict[str, str] = {}
        self.called: set[int] = set()
        self.resolve_secret_refs: list[tuple[str, str, frozenset[str]]] = []
        self.walk_calls: list[tuple[str, str]] = []
        self.constructions: list[tuple[str, str, str]] = []
        self.value_calls: list[tuple[str, str, str]] = []
        self.import_receipt_calls = 0
        self.admission_calls: list[tuple[str, str, str]] = []
        self.config_secret_loader_calls: list[tuple[str, str, str, frozenset[str]]] = []
        self.secret_store_access_calls: list[tuple[str, str, str]] = []
        self.other_uses: list[tuple[str, str, str]] = []

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            if alias.name in _PINNED_NAMES and alias.asname is not None:
                self.aliases[alias.asname] = alias.name
        self.generic_visit(node)

    def _pinned(self, node: ast.expr) -> str | None:
        if isinstance(node, ast.Name):
            name = self.aliases.get(node.id, node.id)
        elif isinstance(node, ast.Attribute):
            name = node.attr
        else:
            return None
        return name if name in _PINNED_NAMES else None

    def visit_Name(self, node: ast.Name) -> None:
        name = self._pinned(node)
        if id(node) not in self.called and isinstance(node.ctx, ast.Load) and name is not None and name in _PINNED_FUNCTIONS:
            self.other_uses.append((name, self.relative, ".".join(self.scope)))
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        name = self._pinned(node)
        if id(node) not in self.called and isinstance(node.ctx, ast.Load) and name is not None and name in _PINNED_FUNCTIONS:
            self.other_uses.append((name, self.relative, ".".join(self.scope)))
        self.generic_visit(node)

    def _visit_scope(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_FunctionDef = _visit_scope
    visit_AsyncFunctionDef = _visit_scope
    visit_ClassDef = _visit_scope

    def visit_Call(self, node: ast.Call) -> None:
        qualified = ".".join(self.scope)
        func = node.func
        self.called.add(id(func))
        name = self._pinned(func)
        if name == "resolve_secret_refs":
            keywords = frozenset(keyword.arg for keyword in node.keywords if keyword.arg is not None)
            self.resolve_secret_refs.append((self.relative, qualified, keywords))
        if name == "replace_at_admitted_sites":
            self.walk_calls.append((self.relative, qualified))
        if name in ("AdmittedSecretSites", "AdmittedSecretSite"):
            self.constructions.append((name, self.relative, qualified))
        if name in _ADMISSION_AND_MARKER_FUNCTIONS:
            self.admission_calls.append((name, self.relative, qualified))
        if name in _CONFIG_SECRET_LOADERS:
            keywords = frozenset(keyword.arg for keyword in node.keywords if keyword.arg is not None)
            self.config_secret_loader_calls.append((name, self.relative, qualified, keywords))
        # Unpacked arguments (``*args``, ``**kwargs``) can carry a principal
        # and a name, so such a ``resolve`` call counts as a value lookup.
        unpacked = any(isinstance(arg, ast.Starred) for arg in node.args) or any(keyword.arg is None for keyword in node.keywords)
        if isinstance(func, ast.Attribute) and (
            func.attr == "resolve_scoped" or (func.attr == "resolve" and (unpacked or len(node.args) + len(node.keywords) >= 2))
        ):
            # This repository method settles a share grant against its copy manifest.
            if (
                self.relative == "web/sessions/shared_imports.py"
                and qualified == "SessionImportRepository.reconcile"
                and ast.unparse(node) == "self.resolve(manifest, grants)"
            ):
                self.import_receipt_calls += 1
            else:
                self.value_calls.append((func.attr, self.relative, qualified))
        if isinstance(func, ast.Attribute) and func.attr in _SECRET_STORE_ACCESS_METHODS:
            self.secret_store_access_calls.append((func.attr, self.relative, qualified))
        # A literal attribute lookup reaches the same callable without an
        # attribute call: refused outright, like any other indirect use.
        if (
            isinstance(func, ast.Name)
            and func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value in _PINNED_FUNCTIONS | _VALUE_RETURNING_METHODS
        ):
            self.other_uses.append((node.args[1].value, self.relative, qualified))
        self.generic_visit(node)


def _census(root: Path) -> list[_Census]:
    censuses: list[_Census] = []
    for parsed in iter_gate_sources(root):
        census = _Census(parsed.path.relative_to(root).as_posix())
        census.visit(parsed.tree)
        censuses.append(census)
    # An empty walk would pass every exact-set pin below as "nothing found".
    assert censuses, f"the census walked no Python file under {root}"
    return censuses


def _resolve_secret_refs_calls(root: Path) -> list[tuple[str, str, frozenset[str]]]:
    return [call for census in _census(root) for call in census.resolve_secret_refs]


def test_the_census_reads_the_package_under_test() -> None:
    # Known positive: the resolver's own module is walked and its internal
    # value call is found, so an empty census cannot pass as a clean one.
    calls = {call for census in _census(PACKAGE_ROOT) for call in census.value_calls}
    assert ("resolve", "core/secrets.py", "_resolve_marker") in calls


def test_resolve_secret_refs_callers_are_exactly_the_reviewed_sites() -> None:
    found = Counter((relative, qualified) for relative, qualified, _ in _resolve_secret_refs_calls(PACKAGE_ROOT))
    assert found == Counter(RESOLVE_SECRET_REFS_CALLERS)


def test_every_resolve_secret_refs_call_passes_admitted_sites() -> None:
    missing = [
        (relative, qualified) for relative, qualified, keywords in _resolve_secret_refs_calls(PACKAGE_ROOT) if "sites" not in keywords
    ]
    assert missing == []


def test_every_resolve_secret_refs_call_passes_a_secret_access_recorder() -> None:
    missing = [
        (relative, qualified) for relative, qualified, keywords in _resolve_secret_refs_calls(PACKAGE_ROOT) if "recorder" not in keywords
    ]
    assert missing == []


def test_admitted_site_walk_callers_are_exactly_the_reviewed_sites() -> None:
    found = Counter(call for census in _census(PACKAGE_ROOT) for call in census.walk_calls)
    assert found == Counter(ADMITTED_SITE_WALK_CALLERS)


def test_admitted_sites_are_built_only_by_admission() -> None:
    found = Counter(construction for census in _census(PACKAGE_ROOT) for construction in census.constructions)
    assert found == Counter(ADMITTED_SITES_CONSTRUCTIONS)


def test_value_returning_resolver_calls_are_exactly_the_reviewed_set() -> None:
    censuses = _census(PACKAGE_ROOT)
    found = Counter(call for census in censuses for call in census.value_calls)
    assert found == Counter(VALUE_RETURNING_RESOLVER_CALLS)
    assert sum(census.import_receipt_calls for census in censuses) == 1


def test_config_secret_loader_callers_are_exactly_the_reviewed_wrappers() -> None:
    found = Counter(
        (name, relative, qualified)
        for census in _census(PACKAGE_ROOT)
        for name, relative, qualified, _keywords in census.config_secret_loader_calls
    )
    assert found == Counter(CONFIG_SECRET_LOADER_CALLERS)


def test_every_config_secret_load_has_a_recorder() -> None:
    missing = [
        (relative, qualified)
        for census in _census(PACKAGE_ROOT)
        for name, relative, qualified, keywords in census.config_secret_loader_calls
        if name == "load_secrets_from_config" and "recorder" not in keywords
    ]
    assert missing == []


def test_secret_store_accesses_are_exactly_the_reviewed_chains() -> None:
    found = Counter(call for census in _census(PACKAGE_ROOT) for call in census.secret_store_access_calls)
    assert found == Counter(SECRET_STORE_ACCESS_CALLS)


def test_shared_import_receipt_pin_still_counts_value_lookups(tmp_path: Path) -> None:
    relative = "web/sessions/shared_imports.py"
    planted = tmp_path / relative
    planted.parent.mkdir(parents=True)
    planted.write_text(
        "class SessionImportRepository:\n"
        "    def reconcile(self, manifest, grants, resolver, user):\n"
        "        self.resolve(manifest, grants)\n"
        "        resolver.resolve(manifest, grants)\n"
        "        self.resolve(user, 'NAME')\n"
        "        resolver.resolve_scoped(user, 'NAME')\n"
        "    def other(self, manifest, grants):\n"
        "        self.resolve(manifest, grants)\n",
        encoding="utf-8",
    )
    [census] = _census(tmp_path)
    assert census.import_receipt_calls == 1
    assert Counter(census.value_calls) == Counter(
        {
            ("resolve", relative, "SessionImportRepository.reconcile"): 2,
            ("resolve_scoped", relative, "SessionImportRepository.reconcile"): 1,
            ("resolve", relative, "SessionImportRepository.other"): 1,
        }
    )


def test_admission_and_marker_callers_are_exactly_the_reviewed_sites() -> None:
    found = Counter(call for census in _census(PACKAGE_ROOT) for call in census.admission_calls)
    assert found == Counter(ADMISSION_AND_MARKER_CALLERS)


def test_pinned_functions_are_only_ever_called_directly() -> None:
    assert [use for census in _census(PACKAGE_ROOT) for use in census.other_uses] == []


def test_census_catches_a_planted_resolution_site(tmp_path: Path) -> None:
    # Mutants: a new resolve_secret_refs caller without sites, a site set built
    # from a document, a new caller of the admitted-site walk, and a by-hand
    # value lookup. Each must leave the pinned
    # sets, so each assertion above would go red on it.
    planted = tmp_path / "web" / "execution" / "planted.py"
    planted.parent.mkdir(parents=True)
    planted.write_text(
        "def run(config, resolver, user):\n"
        "    resolve_secret_refs(config, resolver, user)\n"
        "    AdmittedSecretSites(tuple(walk(config)))\n"
        "    replace_at_admitted_sites(config, sites, write)\n"
        "    config['k'] = resolver.resolve(user, 'NAME').value\n"
        "    load_secrets_from_config(config)\n"
        "    loader.get_secret('NAME')\n"
        "    return Path('x').resolve()\n",
        encoding="utf-8",
    )
    censuses = _census(tmp_path)
    assert [(call[0], call[1], call[2]) for call in _resolve_secret_refs_calls(tmp_path)] == [
        ("web/execution/planted.py", "run", frozenset())
    ]
    assert {construction for census in censuses for construction in census.constructions} == {
        ("AdmittedSecretSites", "web/execution/planted.py", "run")
    }
    assert {call for census in censuses for call in census.walk_calls} == {("web/execution/planted.py", "run")}
    # Path.resolve() with no arguments is not a value lookup (known negative).
    assert {call for census in censuses for call in census.value_calls} == {("resolve", "web/execution/planted.py", "run")}
    assert [call[:3] for census in censuses for call in census.config_secret_loader_calls] == [
        ("load_secrets_from_config", "web/execution/planted.py", "run")
    ]
    assert [call for census in censuses for call in census.secret_store_access_calls] == [("get_secret", "web/execution/planted.py", "run")]


def test_census_catches_keyword_alias_repeat_and_indirect_forms(tmp_path: Path) -> None:
    # Mutants the first census missed: a lookup by keyword arguments, a pinned
    # function imported under another name, a second call inside one function,
    # and a pinned function handed on as a value.
    planted = tmp_path / "web" / "execution" / "planted.py"
    planted.parent.mkdir(parents=True)
    planted.write_text(
        "from elspeth.core.secrets import resolve_secret_refs as resolve_all\n"
        "from elspeth.core.secrets import replace_at_admitted_sites\n"
        "def run(config, resolver, user, sites):\n"
        "    config['k'] = resolver.resolve(user_id=user, name='NAME').value\n"
        "    resolve_all(config, resolver, user, sites=sites)\n"
        "    resolve_all(config, resolver, user, sites=sites)\n"
        "    walk = replace_at_admitted_sites\n"
        "    return walk\n",
        encoding="utf-8",
    )
    censuses = _census(tmp_path)
    assert Counter((relative, qualified) for relative, qualified, _ in _resolve_secret_refs_calls(tmp_path)) == Counter(
        {("web/execution/planted.py", "run"): 2}
    )
    assert [call for census in censuses for call in census.value_calls] == [("resolve", "web/execution/planted.py", "run")]
    assert [use for census in censuses for use in census.other_uses] == [("replace_at_admitted_sites", "web/execution/planted.py", "run")]


def test_census_catches_admission_unpacked_and_getattr_forms(tmp_path: Path) -> None:
    # Mutants: a new admission or marker-lookup caller, a lookup whose principal
    # and name arrive unpacked, and a pinned callable reached by a literal
    # getattr. A zero-argument ``resolve()`` stays out (known negative).
    planted = tmp_path / "web" / "execution" / "planted.py"
    planted.parent.mkdir(parents=True)
    planted.write_text(
        "def run(authored, lowered, resolver, args, kwargs, marker):\n"
        "    admit_secret_sites(authored=authored, lowered=lowered)\n"
        "    admit_frozen_secret_sites(authored)\n"
        "    _resolve_marker(marker, resolver)\n"
        "    resolver.resolve(*args)\n"
        "    resolver.resolve(**kwargs)\n"
        "    getattr(resolver, 'resolve_scoped')\n"
        "    getattr(module, 'resolve_secret_refs')\n"
        "    getattr(resolver, 'other')\n"
        "    return resolver.resolve()\n",
        encoding="utf-8",
    )
    censuses = _census(tmp_path)
    assert Counter(call for census in censuses for call in census.admission_calls) == Counter(
        {
            ("admit_secret_sites", "web/execution/planted.py", "run"): 1,
            ("admit_frozen_secret_sites", "web/execution/planted.py", "run"): 1,
            ("_resolve_marker", "web/execution/planted.py", "run"): 1,
        }
    )
    assert Counter(call for census in censuses for call in census.value_calls) == Counter(
        {("resolve", "web/execution/planted.py", "run"): 2}
    )
    assert sorted(use for census in censuses for use in census.other_uses) == [
        ("resolve_scoped", "web/execution/planted.py", "run"),
        ("resolve_secret_refs", "web/execution/planted.py", "run"),
    ]
