"""Contracts for dependencies required by every ELSPETH installation."""

from __future__ import annotations

import ast
import base64
import hashlib
import importlib.metadata
import sys
import tomllib
from pathlib import Path

import pytest
import typer
from packaging.requirements import Requirement

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_typer_runtime_matches_declared_distribution() -> None:
    """The CLI must execute the supported Typer, regardless of install order."""
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())["project"]
    declared = {Requirement(item).name: Requirement(item) for item in project["dependencies"]}
    assert typer.__version__ == importlib.metadata.version("typer")
    assert typer.__version__ in declared["typer"].specifier


def test_typer_import_files_have_one_owner() -> None:
    """A transitive CLI distribution must not overwrite the full Typer package."""
    owner = importlib.metadata.distribution("typer")
    owned = [path for path in owner.files or () if str(path).startswith("typer/") and str(path).endswith(".py")]
    assert owned
    for distribution in importlib.metadata.distributions():
        if distribution.metadata["Name"] == "typer":
            continue
        overlap = set(owned).intersection(distribution.files or ())
        assert not overlap, f"{distribution.metadata['Name']} also owns {sorted(map(str, overlap))}"


def test_typer_import_files_match_distribution_record() -> None:
    """Metadata alone cannot certify package files written by another wheel."""
    owner = importlib.metadata.distribution("typer")
    assert Path(typer.__file__).resolve() == owner.locate_file("typer/__init__.py").resolve()
    owned = [path for path in owner.files or () if str(path).startswith("typer/") and str(path).endswith(".py")]
    assert owned
    for path in owned:
        assert path.hash is not None and path.hash.mode == "sha256"
        digest = base64.urlsafe_b64encode(hashlib.sha256(owner.locate_file(path).read_bytes()).digest()).decode().rstrip("=")
        assert digest == path.hash.value, f"Installed {path} differs from Typer RECORD"


def test_rfc8785_is_a_base_runtime_dependency() -> None:
    """Canonical audit JSON must work without selecting any package extra."""
    with (REPO_ROOT / "pyproject.toml").open("rb") as handle:
        project = tomllib.load(handle)["project"]

    base_names = {Requirement(item).name for item in project["dependencies"]}
    optional_names = {Requirement(item).name for dependencies in project["optional-dependencies"].values() for item in dependencies}

    assert "rfc8785" in base_names
    assert "rfc8785" not in optional_names


def test_base_fsspec_declaration_and_lock_exclude_unsafe_reference_templates() -> None:
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())["project"]
    declared = {Requirement(item).name: Requirement(item) for item in project["dependencies"]}
    requirement = declared["fsspec"]
    assert "2026.1.0" not in requirement.specifier
    assert "2026.6.0" in requirement.specifier
    locked = tomllib.loads((REPO_ROOT / "uv.lock").read_text())["package"]
    selected = [package for package in locked if package["name"] == "fsspec"]
    assert len(selected) == 1
    assert selected[0]["version"] in requirement.specifier


@pytest.mark.parametrize("extra", ["llm", "webui", "all"])
def test_each_litellm_extra_excludes_leaking_multidict_versions(extra: str) -> None:
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())["project"]
    declared = {Requirement(item).name: Requirement(item) for item in project["optional-dependencies"][extra]}
    assert "litellm" in declared
    requirement = declared["multidict"]
    assert "6.7.0" not in requirement.specifier
    assert "6.9.0" not in requirement.specifier
    assert "6.9.1" in requirement.specifier
    base_names = {Requirement(item).name for item in project["dependencies"]}
    assert "multidict" not in base_names
    locked = tomllib.loads((REPO_ROOT / "uv.lock").read_text())["package"]
    selected = [package for package in locked if package["name"] == "multidict"]
    assert len(selected) == 1
    assert selected[0]["version"] in requirement.specifier


# Every third-party module that src/elspeth imports must come from a distribution
# the project declares (base dependencies or a runtime extra). A module that only
# arrives through another package's requirements works until that package drops
# it: newer typer stopped requiring click, and replay failed at import.
_NON_RUNTIME_EXTRAS = frozenset({"dev", "all"})
_UNDECLARED_IMPORT_ALLOWLIST: dict[str, str] = {
    "pydantic_core": "pydantic pins pydantic-core to one exact version; a separate range could only conflict",
    "ddtrace": "optional Datadog exporter: a TYPE_CHECKING import plus a guarded ImportError with an install hint; no extra",
}


def _normalise(name: str) -> str:
    return name.replace("_", "-").replace(".", "-").lower()


def _declared_runtime_distributions() -> frozenset[str]:
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())["project"]
    requirements = list(project["dependencies"])
    for extra, items in project["optional-dependencies"].items():
        if extra not in _NON_RUNTIME_EXTRAS:
            requirements.extend(items)
    return frozenset(_normalise(Requirement(item).name) for item in requirements)


def _first_party_module_stems() -> frozenset[str]:
    package = REPO_ROOT / "src" / "elspeth"
    return frozenset(path.stem for path in package.rglob("*.py")) | frozenset(path.name for path in package.rglob("*") if path.is_dir())


def _src_top_level_imports() -> dict[str, str]:
    """Top-level module -> first import site, over every import statement in src/elspeth.

    Nested, function-local and TYPE_CHECKING imports all count: click was only
    ever imported inside functions.
    """
    sites: dict[str, str] = {}
    for path in sorted((REPO_ROOT / "src" / "elspeth").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(), str(path))):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module is not None:
                modules = [node.module]
            else:
                continue
            for module in modules:
                top = module.partition(".")[0]
                if top in sys.stdlib_module_names or top in {"elspeth", "__future__"}:
                    continue
                sites.setdefault(top, f"{path.relative_to(REPO_ROOT)}:{node.lineno}")
    return sites


def _undeclared_imports() -> dict[str, str]:
    declared = _declared_runtime_distributions()
    distributions = importlib.metadata.packages_distributions()
    first_party = _first_party_module_stems()
    undeclared: dict[str, str] = {}
    for module, site in _src_top_level_imports().items():
        owners = {_normalise(name) for name in distributions.get(module, ())}
        if not owners:
            # Not installed under any distribution. A script-mode import of one
            # of our own modules (sys.path fallback) is first party; anything
            # else is an import nobody declared, so it fails closed.
            if module in first_party:
                continue
            undeclared[module] = f"{site} (no installed distribution provides it)"
        elif not owners & declared:
            undeclared[module] = f"{site} (provided by {sorted(owners)}, none declared)"
    return undeclared


def test_every_src_third_party_import_is_a_declared_dependency() -> None:
    unexpected = {module: site for module, site in _undeclared_imports().items() if module not in _UNDECLARED_IMPORT_ALLOWLIST}
    assert not unexpected, f"src/elspeth imports modules no declared dependency provides: {unexpected}"


def test_undeclared_import_allowlist_has_no_stale_entries() -> None:
    undeclared = _undeclared_imports()
    stale = sorted(module for module in _UNDECLARED_IMPORT_ALLOWLIST if module not in undeclared)
    assert not stale, f"allow-listed modules are no longer imported or are now declared; remove them: {stale}"
