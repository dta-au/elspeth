"""Whole-tree guard against loading test modules as pytest plugins.

A fixture borrowed from a test module through ``pytest_plugins`` resolves by
accident. Inside a package, pytest registers a module's fixtures once, so when
the provider file is collected before its consumer the fixtures stay scoped to
the provider and the consumer fails with ``fixture '...' not found``. Outside a
package, the provider is imported under two module names with two copies of its
state, and adding an ``__init__.py`` breaks every consumer. Shared fixtures live
in ``tests/fixtures/`` or a ``conftest.py`` instead.

The checker reads the AST and fails closed on anything it cannot read
statically. It accepts only a module-level plain assignment (``=`` with one
target, or an annotated assignment with a value) whose right-hand side is a literal string,
split on commas exactly as pytest's ``_get_plugin_specs_as_list`` splits it, or
a literal list or tuple of strings, whose elements pytest does not split. Any
module whose last dotted component starts with ``test_`` or ends with ``_test``
is reported: that is what pytest's default ``python_files`` (``test_*.py`` and
``*_test.py``) collects, and a separate case fails if the effective
configuration ever sets ``python_files`` to anything else. Every
other place the name is spelled as a variable, an attribute, an import, a
keyword, or the name of a ``def``, ``class``, ``except`` capture or ``match``
capture is a finding rather than being guessed at: an
assignment inside a function, class or compound statement, an augmented
assignment, a method call or item write, ``del``, destructuring, a chained
assignment (its other targets would alias the list), a walrus, an
annotation without a value, a read (so an alias cannot be mutated later), an
import of it under any alias, a keyword argument or class-pattern keyword of
that name, a ``def`` or ``class`` of that name, and an attribute named
``pytest_plugins`` on any object.

Residual limits, which this gate does not claim to cover: writes that never
spell the name (``globals()`` or ``vars()`` item writes, ``setattr``, ``exec``),
a star import of a module that declares it, a module ``__getattr__``, plugins
named outside ``tests/`` (``-p`` options, ``PYTEST_PLUGINS``), and a fixture
module that itself imports from a test module (only the named module's last
component is checked). Nor does it report a spelling that cannot bind the
module's name: a function or lambda parameter, a type parameter, a bare
``global`` or ``nonlocal`` (a write after it is a finding), or the module in
``from pytest_plugins import x``.
"""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import pytest

from tests.helpers.tree_gate import iter_gate_sources

ROOT = Path(__file__).resolve().parents[3]
SCAN_ROOT = ROOT / "tests"
PLUGINS = "pytest_plugins"

TEST_MODULE = "test-module"
NOT_LITERAL = "not-literal"
NOT_PLAIN = "not-plain-assignment"

Finding = tuple[int, str, str]

# pytest's default ``python_files`` (``_pytest/python.py``); ``_is_test_module`` mirrors exactly these two patterns.
DEFAULT_PYTHON_FILES = ["test_*.py", "*_test.py"]


def _is_test_module(spec: str) -> bool:
    """Whether pytest's default ``python_files`` collects the module ``spec`` names as a test module."""
    leaf = spec.rsplit(".", 1)[-1]
    return leaf.startswith("test_") or leaf.endswith("_test")


def _plugin_specs(value: ast.expr) -> list[str] | None:
    """The module names pytest imports for a literal value, or None when the value is not one."""
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return value.value.split(",") if value.value else []
    if isinstance(value, (ast.List, ast.Tuple)):
        specs = [item.value for item in value.elts if isinstance(item, ast.Constant) and isinstance(item.value, str)]
        return specs if len(specs) == len(value.elts) else None
    return None


def _plain_declaration(node: ast.AST) -> tuple[ast.Name, ast.expr] | None:
    """The ``pytest_plugins`` target and value of a plain single-target assignment, if ``node`` is one.

    A chained assignment is not one: its other targets alias the value, so a list could be mutated through them.
    """
    if isinstance(node, ast.Assign) and len(node.targets) == 1:
        target, value = node.targets[0], node.value
    elif isinstance(node, ast.AnnAssign) and node.value is not None:
        target, value = node.target, node.value
    else:
        return None
    return (target, value) if isinstance(target, ast.Name) and target.id == PLUGINS else None


def _spells_plugins(node: ast.AST) -> bool:
    """Whether ``node`` binds, reads or reaches ``pytest_plugins`` by name."""
    if isinstance(node, ast.Name):
        return node.id == PLUGINS
    if isinstance(node, ast.Attribute):
        return node.attr == PLUGINS
    if isinstance(node, ast.alias):
        return node.asname == PLUGINS or PLUGINS in node.name.split(".")
    if isinstance(node, ast.keyword):
        return node.arg == PLUGINS
    if isinstance(node, ast.MatchClass):
        return PLUGINS in node.kwd_attrs
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return node.name == PLUGINS
    if isinstance(node, ast.ExceptHandler):
        return node.name == PLUGINS
    if isinstance(node, (ast.MatchAs, ast.MatchStar)):
        return node.name == PLUGINS
    if isinstance(node, ast.MatchMapping):
        return node.rest == PLUGINS
    return False


def scan_plugin_declarations(tree: ast.Module) -> tuple[int, list[Finding]]:
    """Count the module-level plain ``pytest_plugins`` declarations in ``tree`` and list its findings, sorted."""
    declarations = 0
    admitted: set[int] = set()
    findings: list[Finding] = []
    for node in tree.body:
        declaration = _plain_declaration(node)
        if declaration is None:
            continue
        target, value = declaration
        declarations += 1
        admitted.add(id(target))
        specs = _plugin_specs(value)
        if specs is None:
            findings.append((value.lineno, NOT_LITERAL, ""))
            continue
        findings.extend((value.lineno, TEST_MODULE, spec) for spec in specs if _is_test_module(spec))
    for node in ast.walk(tree):
        if _spells_plugins(node) and id(node) not in admitted:
            findings.append((node.lineno, NOT_PLAIN, ""))
    return declarations, sorted(findings)


_EXPLANATIONS = {
    TEST_MODULE: "pytest_plugins names test module {detail}; move the fixtures it provides to tests/fixtures/ or a conftest",
    NOT_LITERAL: "pytest_plugins must be a literal string or a literal list/tuple of strings",
    NOT_PLAIN: "pytest_plugins is used other than as a module-level plain assignment of a literal, which this gate cannot check",
}


def plugin_target_failures(scan_root: Path, this_file: Path, base: Path) -> list[str]:
    """Every failure the gate reports for the tree under ``scan_root``, with paths shown relative to ``base``.

    Besides each finding at its file and line, the walk fails when it never reaches ``this_file`` or finds no
    declaration at all, so a wrong root cannot pass it vacuously.
    """
    own_file = this_file.resolve()
    saw_own_file = False
    declarations = 0
    failures: list[str] = []
    for parsed in iter_gate_sources(scan_root):
        saw_own_file = saw_own_file or parsed.path.resolve() == own_file
        found, findings = scan_plugin_declarations(parsed.tree)
        declarations += found
        location = parsed.path.relative_to(base)
        failures.extend(f"{location}:{line}: {_EXPLANATIONS[kind].format(detail=detail)}" for line, kind, detail in findings)
    # Non-vacuity: the walk must reach this file, and the tree must hold at least one declaration to check.
    if not saw_own_file:
        failures.append(f"the walk of {scan_root.relative_to(base)} never reached {own_file.relative_to(base)}")
    if declarations == 0:
        failures.append(f"no pytest_plugins declaration found under {scan_root.relative_to(base)}; the gate checked nothing")
    return failures


def python_files_mismatch(configured: list[str]) -> str | None:
    """Why the configured ``python_files`` breaks the leaf rule, or None when it is pytest's default."""
    if configured == DEFAULT_PYTHON_FILES:
        return None
    return (
        f"python_files is configured as {configured!r}, but _is_test_module mirrors only pytest's default "
        f"{DEFAULT_PYTHON_FILES!r}; update the gate's leaf rule and DEFAULT_PYTHON_FILES to match the configured patterns"
    )


def test_pytest_plugins_never_names_test_modules() -> None:
    failures = plugin_target_failures(SCAN_ROOT, Path(__file__), ROOT)
    assert not failures, "\n".join(failures)


def test_python_files_is_the_default_the_leaf_rule_mirrors(pytestconfig: pytest.Config) -> None:
    mismatch = python_files_mismatch(pytestconfig.getini("python_files"))
    assert mismatch is None, mismatch


_BAD = "tests.unit.web.coordination.test_composer_operation_authority"
_BAD_SUFFIX = "tests.unit.web.sessions.store_test"
_GOOD = "tests.fixtures.multi_run"
_OTHER = "tests.fixtures.azurite"

_CASES = [
    pytest.param(f'pytest_plugins = ("{_GOOD}",)', (1, []), id="good-tuple"),
    pytest.param(f'pytest_plugins = ["{_GOOD}", "{_OTHER}"]', (1, []), id="good-list"),
    pytest.param(f'pytest_plugins = "{_GOOD}"', (1, []), id="good-string"),
    pytest.param(f'pytest_plugins = "{_GOOD},{_OTHER}"', (1, []), id="good-comma-string"),
    pytest.param(f'pytest_plugins: tuple[str, ...] = ("{_GOOD}",)', (1, []), id="good-annotated"),
    pytest.param('pytest_plugins = ("package.test_x.helper",)', (1, []), id="non-test-leaf-admitted"),
    pytest.param('pytest_plugins = ["tests.fixtures.testing", "package.test"]', (1, []), id="prefix-lookalikes-admitted"),
    pytest.param(f'pytest_plugins = ("{_BAD}",)', (1, [(1, TEST_MODULE, _BAD)]), id="bad-tuple"),
    pytest.param(f'pytest_plugins = ["{_GOOD}", "{_BAD}"]', (1, [(1, TEST_MODULE, _BAD)]), id="bad-list"),
    pytest.param(f'pytest_plugins = "{_BAD}"', (1, [(1, TEST_MODULE, _BAD)]), id="bad-string"),
    pytest.param(f'pytest_plugins = "{_BAD},{_GOOD}"', (1, [(1, TEST_MODULE, _BAD)]), id="comma-string-bad-first"),
    pytest.param(f'pytest_plugins = "{_GOOD},{_BAD}"', (1, [(1, TEST_MODULE, _BAD)]), id="comma-string-bad-last"),
    pytest.param(f'pytest_plugins: list[str] = ["{_BAD}"]', (1, [(1, TEST_MODULE, _BAD)]), id="bad-annotated"),
    pytest.param(f'pytest_plugins = ("{_BAD_SUFFIX}",)', (1, [(1, TEST_MODULE, _BAD_SUFFIX)]), id="bad-suffix-leaf"),
    pytest.param(f'pytest_plugins = "{_GOOD},{_BAD_SUFFIX}"', (1, [(1, TEST_MODULE, _BAD_SUFFIX)]), id="bad-suffix-leaf-comma-string"),
    pytest.param(
        'pytest_plugins = ["package.store_test.helper", "tests.fixtures.latest", "tests.unit.web.sessions.session_test_authority"]',
        (1, []),
        id="suffix-lookalikes-admitted",
    ),
    pytest.param(f'PLUGINS = pytest_plugins = ("{_BAD}",)', (0, [(1, NOT_PLAIN, "")]), id="chained-targets"),
    pytest.param(f'pytest_plugins = alias = []\nalias.append("{_BAD}")', (0, [(1, NOT_PLAIN, "")]), id="chained-alias-append"),
    pytest.param(f'pytest_plugins = ["{_GOOD}"]\npytest_plugins += ["{_BAD}"]', (1, [(2, NOT_PLAIN, "")]), id="augmented-bad-literal"),
    pytest.param(
        'pytest_plugins = "tests.unit.web.coordination.te"\npytest_plugins += "st_composer_operation_authority"',
        (1, [(2, NOT_PLAIN, "")]),
        id="augmented-split-fragment",
    ),
    pytest.param(f'pytest_plugins = []\npytest_plugins.append("{_BAD}")', (1, [(2, NOT_PLAIN, "")]), id="append"),
    pytest.param(f'pytest_plugins = []\npytest_plugins.extend(["{_BAD}"])', (1, [(2, NOT_PLAIN, "")]), id="extend"),
    pytest.param(f'pytest_plugins = []\npytest_plugins.insert(0, "{_BAD}")', (1, [(2, NOT_PLAIN, "")]), id="insert"),
    pytest.param(f'pytest_plugins = ["{_GOOD}"]\npytest_plugins[0] = "{_BAD}"', (1, [(2, NOT_PLAIN, "")]), id="item-assignment"),
    pytest.param(
        f'pytest_plugins = ["{_GOOD}"]\nalias = pytest_plugins\nalias.append("{_BAD}")', (1, [(2, NOT_PLAIN, "")]), id="alias-read"
    ),
    pytest.param("pytest_plugins = tuple(MODULES)", (1, [(1, NOT_LITERAL, "")]), id="non-literal-call"),
    pytest.param('pytest_plugins = ["tests.unit.te" + "st_x"]', (1, [(1, NOT_LITERAL, "")]), id="non-literal-concatenation"),
    pytest.param(f'pytest_plugins = ["{_GOOD}", 3]', (1, [(1, NOT_LITERAL, "")]), id="non-string-element"),
    pytest.param("pytest_plugins = None", (1, [(1, NOT_LITERAL, "")]), id="non-string-constant"),
    pytest.param(f'pytest_plugins, other = ["{_BAD}"], []', (0, [(1, NOT_PLAIN, "")]), id="destructuring"),
    pytest.param(f'(pytest_plugins := ["{_BAD}"])', (0, [(1, NOT_PLAIN, "")]), id="walrus"),
    pytest.param("pytest_plugins: tuple[str, ...]", (0, [(1, NOT_PLAIN, "")]), id="annotation-only"),
    pytest.param(f'pytest_plugins = ["{_GOOD}"]\ndel pytest_plugins', (1, [(2, NOT_PLAIN, "")]), id="del"),
    pytest.param(f'def load():\n    pytest_plugins = ("{_GOOD}",)', (0, [(2, NOT_PLAIN, "")]), id="function-level"),
    pytest.param(f'class Holder:\n    pytest_plugins = ("{_GOOD}",)', (0, [(2, NOT_PLAIN, "")]), id="class-level"),
    pytest.param(f'if FLAG:\n    pytest_plugins = ("{_GOOD}",)', (0, [(2, NOT_PLAIN, "")]), id="conditional"),
    pytest.param(f"from {_BAD} import pytest_plugins", (0, [(1, NOT_PLAIN, "")]), id="imported"),
    pytest.param(f'import sys\nsys.modules[__name__].pytest_plugins = ["{_BAD}"]', (0, [(2, NOT_PLAIN, "")]), id="attribute-write"),
    pytest.param(
        f'pytest_plugins = []\nfrom {_GOOD} import pytest_plugins as alias\nalias.append("{_BAD}")',
        (1, [(2, NOT_PLAIN, "")]),
        id="imported-alias",
    ),
    pytest.param(f'globals().update(pytest_plugins=["{_BAD}"])', (0, [(1, NOT_PLAIN, "")]), id="keyword-argument"),
    pytest.param(
        f'pytest_plugins = []\nmatch MODULE:\n    case object(pytest_plugins=handle):\n        handle.append("{_BAD}")',
        (1, [(3, NOT_PLAIN, "")]),
        id="class-pattern-keyword",
    ),
    pytest.param(f'@lambda function: ["{_BAD}"]\ndef pytest_plugins(): ...', (0, [(2, NOT_PLAIN, "")]), id="decorated-def"),
    pytest.param(f'@lambda function: ["{_BAD}"]\nasync def pytest_plugins(): ...', (0, [(2, NOT_PLAIN, "")]), id="decorated-async-def"),
    pytest.param(f'@lambda cls: ["{_BAD}"]\nclass pytest_plugins: ...', (0, [(2, NOT_PLAIN, "")]), id="decorated-class"),
    pytest.param("try:\n    pass\nexcept ValueError as pytest_plugins:\n    pass", (0, [(3, NOT_PLAIN, "")]), id="except-as"),
    pytest.param(f'match ["{_BAD}"]:\n    case list() as pytest_plugins:\n        pass', (0, [(2, NOT_PLAIN, "")]), id="match-as"),
    pytest.param(f'match ["{_GOOD}", "{_BAD}"]:\n    case [_, *pytest_plugins]:\n        pass', (0, [(2, NOT_PLAIN, "")]), id="match-star"),
    pytest.param(
        f'match {{"{_BAD}": 1}}:\n    case {{**pytest_plugins}}:\n        pass', (0, [(2, NOT_PLAIN, "")]), id="match-mapping-rest"
    ),
    pytest.param(f"from {_GOOD} import SPECS as pytest_plugins", (0, [(1, NOT_PLAIN, "")]), id="imported-as-name"),
    pytest.param("import pytest_plugins.helpers", (0, [(1, NOT_PLAIN, "")]), id="imported-dotted"),
    pytest.param(
        f'def load():\n    pytest_plugins = ()\npytest_plugins = ["{_BAD_SUFFIX}", "{_BAD}"]',
        (1, [(2, NOT_PLAIN, ""), (3, TEST_MODULE, _BAD), (3, TEST_MODULE, _BAD_SUFFIX)]),
        id="multiple-findings-sorted",
    ),
]


@pytest.mark.parametrize(("source", "expected"), _CASES)
def test_declaration_grammar(source: str, expected: tuple[int, list[Finding]]) -> None:
    assert scan_plugin_declarations(ast.parse(source)) == expected


# The scan root sits one level below the base, so every expected path shows it is relative to the base.
_SCAN_DIR = "repo/tests"
_OWN_FILE = "repo/tests/gate.py"
_DECLARES_GOOD = f'pytest_plugins = ("{_GOOD}",)\n'

_TREE_CASES = [
    pytest.param(
        {"repo/tests/conftest.py": _DECLARES_GOOD}, ["the walk of repo/tests never reached repo/tests/gate.py"], id="own-file-not-reached"
    ),
    pytest.param(
        {_OWN_FILE: "VALUE = 1\n"}, ["no pytest_plugins declaration found under repo/tests; the gate checked nothing"], id="no-declaration"
    ),
    pytest.param({_OWN_FILE: "", "repo/tests/conftest.py": _DECLARES_GOOD}, [], id="reached-and-declared"),
    pytest.param(
        {_OWN_FILE: "", "repo/tests/unit/conftest.py": f'pytest_plugins = ("{_BAD}",)\n'},
        [
            f"repo/tests/unit/conftest.py:1: pytest_plugins names test module {_BAD}; "
            "move the fixtures it provides to tests/fixtures/ or a conftest"
        ],
        id="finding-located",
    ),
]


@pytest.mark.parametrize(("files", "expected"), _TREE_CASES)
def test_tree_walk_failures(tmp_path: Path, files: dict[str, str], expected: list[str]) -> None:
    # A repository of its own, so no gitignore rule above the base temp directory can hide these files from the walk.
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for relative, source in files.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    assert plugin_target_failures(tmp_path / _SCAN_DIR, tmp_path / _OWN_FILE, tmp_path) == expected


_MISMATCH = (
    "python_files is configured as {}, but _is_test_module mirrors only pytest's default ['test_*.py', '*_test.py']; "
    "update the gate's leaf rule and DEFAULT_PYTHON_FILES to match the configured patterns"
)


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        pytest.param(["test_*.py", "*_test.py"], None, id="default"),
        pytest.param(["test_*.py"], _MISMATCH.format("['test_*.py']"), id="narrowed"),
        pytest.param(["test_*.py", "*_test.py", "check_*.py"], _MISMATCH.format("['test_*.py', '*_test.py', 'check_*.py']"), id="widened"),
    ],
)
def test_python_files_mismatch(configured: list[str], expected: str | None) -> None:
    assert python_files_mismatch(configured) == expected
