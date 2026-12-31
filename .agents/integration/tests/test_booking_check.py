"""Controls for booking_check.py and mutants for one-change regressions.

Every control builds a repository under tmp_path, runs the tool as a
subprocess and returns (ok, detail). Each mutant must fail its named control
after matching the real tool's exit on the fully booked runner leg.
"""

import ast
import os
import re
import subprocess
import sys
from functools import partial
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "booking_check.py"
SUMMARY = re.compile(
    r"booking_check: direct missing [0-9]+, one-hop missing [0-9]+, conftest [0-9]+, "
    r"unparseable [0-9]+, patch-target missing [0-9]+, package-exec missing [0-9]+, "
    r"package-exec blocking missing [0-9]+, legs over cap [0-9]+"
)
ALPHA = "src/elspeth/core/alpha.py"
BETA = "src/elspeth/core/beta.py"
OTHER = "src/elspeth/other.py"
CORE_INIT = "src/elspeth/core/__init__.py"
ELSPETH_INIT = "src/elspeth/__init__.py"
MODULE = "elspeth.core.alpha"
BETA_MODULE = "elspeth.core.beta"
CORE_OTHER = "tests/unit/test_core_other.py"
DIRECT = "tests/unit/test_direct.py"
ALPHA_TEST = "tests/unit/alpha_test.py"
PKGFORM = "tests/unit/test_pkgform.py"
REEXPORT = "tests/unit/test_reexport.py"
REEXPORT_CHAIN = "tests/unit/test_reexport_chain.py"
UNTOUCHED_NAME = "tests/unit/test_untouched_name.py"
DECOY = "tests/unit/test_decoy.py"
PATCHER = "tests/unit/test_patcher.py"
PATCH_OBJECT = "tests/unit/test_patch_object.py"
PATCH_DECOY = "tests/unit/test_patch_decoy.py"
HELPER = "tests/helpers/alpha_helper.py"
VIA_HELPER = "tests/unit/test_via_helper.py"
CONFTEST = "tests/integration/conftest.py"
INTEGRATION = "tests/integration/test_int.py"
DIRECT_BOOKED = (DIRECT, ALPHA_TEST, PKGFORM, REEXPORT, REEXPORT_CHAIN)
BOOKED = (*DIRECT_BOOKED, PATCHER, PATCH_OBJECT)


def git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True).stdout.strip()


def write(repo, path, content):
    file = repo / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(content, encoding="utf-8")


def commit(repo, message):
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD")


def init_repo(d):
    repo = d / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "--local", "user.name", "Booking Fixture")
    git(repo, "config", "--local", "user.email", "fixture@example.invalid")
    git(repo, "config", "--local", "commit.gpgsign", "false")
    return repo


def fixture_repo(d):
    repo = init_repo(d)
    files = {
        ALPHA: "def f():\n    return 1\n",
        CORE_INIT: "from .alpha import f as public_f\nfrom elspeth.other import thing\n",
        ELSPETH_INIT: "from .core import public_f\n",
        OTHER: "thing = 1\n",
        DIRECT: (
            "from elspeth.core.alpha import f\n\n"
            "def test_direct():\n    assert f()\n\n"
            "class TestAlpha:\n    async def test_method(self):\n        pass\n\n"
            "class Other:\n    def test_ignored(self):\n        pass\n"
        ),
        ALPHA_TEST: "from elspeth.core.alpha import f\n",
        PKGFORM: (
            "import pytest\nfrom elspeth.core import alpha\n\n"
            '@pytest.mark.parametrize("value", [\n'
            '    pytest.param(1, id="param", marks=pytest.mark.timing_sensitive),\n'
            '    pytest.param(2, id="container", marks=pytest.mark.testcontainer),\n'
            '    pytest.param(3, id="plain"),\n'
            '    pytest.param(4, id="second-container", marks=pytest.mark.testcontainer),\n'
            "])\ndef test_package(value):\n    assert alpha.f() and value\n"
        ),
        REEXPORT: "from elspeth.core import public_f\n",
        REEXPORT_CHAIN: "from elspeth import public_f\n",
        UNTOUCHED_NAME: "from elspeth.core import thing\n",
        DECOY: 'from elspeth import other\n\nlabel = "alpha elspeth.core.alpha"\n# alpha elspeth.core.alpha\n',
        PATCHER: (
            "from unittest.mock import patch\n\n"
            '@patch("elspeth.core.alpha.f")\n'
            "def test_patch(mock_f):\n    pass\n\n"
            "def test_monkeypatch(monkeypatch):\n"
            '    monkeypatch.setattr("elspeth.core.alpha.g", 1)\n\n'
            "def test_renamed_fixture(mp):\n"
            '    mp.setattr("elspeth.core.alpha.h", 1)\n'
            '    mp.delattr("elspeth.core.alpha.i")\n'
        ),
        PATCH_OBJECT: ('from unittest.mock import patch\n\ndef test_patch_object():\n    patch.object("elspeth.core.alpha", "f")\n'),
        PATCH_DECOY: (
            '"""elspeth.core.alpha.f"""\n'
            '# patch("elspeth.core.alpha.f")\n'
            'x = "elspeth.core.alpha.f"\n'
            'patch("elspeth.other.thing")\n'
            'monkeypatch.setattr(obj, "f", 1)\n'
            'print("elspeth.core.alpha")\n'
            'patch("elspeth.core.alphabet.x")\n'
            'patch(f"elspeth.core.alpha.f")\n'
            'patch("elspeth.core.alpha." + "f")\n'
            'setattr(obj, "elspeth.core.alpha", 1)\n'
        ),
        HELPER: "import elspeth.core.alpha\n\ndef h():\n    return elspeth.core.alpha.f()\n",
        VIA_HELPER: ("from tests.helpers.alpha_helper import h\nfrom tests.unit import alpha_test\n\ndef test_helper():\n    assert h()\n"),
        CONFTEST: "from elspeth.core.alpha import f\n",
        INTEGRATION: "def test_integration():\n    pass\n",
    }
    for path, content in files.items():
        write(repo, path, content)
    base = commit(repo, "base")
    write(repo, ALPHA, "def f():\n    return 2\n")
    tip = commit(repo, "change alpha")
    return repo, base, tip


def run(tool, repo, base, tip, selected=(INTEGRATION,), *, collect=False, env=None, legs=(), runner=None, timeout=None):
    command = [sys.executable, tool, "--repo", repo, "--base", base, "--tip", tip]
    if selected is not None:
        selection = repo.parent / "selection.txt"
        selection.write_text("".join(f"{entry}\n" for entry in selected), encoding="utf-8")
        command.extend(("--selection", selection))
    for leg in legs:
        command.extend(("--leg", leg))
    if runner is not None:
        command.extend(("--runner", runner))
    if collect:
        command.append("--collect")
    return subprocess.run(command, capture_output=True, text=True, env=env, timeout=timeout)


def section(out, heading):
    # Indented lines below a heading belong to that list.
    lines = out.splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith(f"{heading}:")), len(lines))
    end = next((i for i in range(start + 1, len(lines)) if not lines[i].startswith("  ")), len(lines))
    return lines[start:end]


def outcome(result, ok):
    return ok, f"exit {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"


def legacy_summary(out):
    # Existing assertions still check the original fields and any trailing backlog count.
    return re.sub(
        r", src-route missing [0-9]+ \(hops=1 [0-9]+, deeper [0-9]+\)(?=(?:, backlog shapes [0-9]+)?$)",
        "",
        out.rstrip(),
    )


def backlog_matches(result, *expected):
    lines = result.stdout.splitlines()
    hits = [line for line in lines if line.startswith("BACKLOG-SHAPE ")]
    summaries = [line for line in lines if line.startswith("booking_check:") and ", backlog shapes " in line]
    if expected:
        return hits == list(expected) and len(summaries) == 1 and summaries[0].endswith(f", backlog shapes {len(expected)}")
    return not hits and not summaries


def c_direct(tool, d):
    result = run(tool, *fixture_repo(d))
    direct = section(result.stdout, "DIRECT")
    ast_counts = section(result.stdout, "AST TEST COUNTS")
    ok = (
        "DIRECT: 5" in direct
        and f"  MISSING {DIRECT} -> {MODULE}" in direct
        and f"  MISSING {ALPHA_TEST} -> {MODULE}" in direct
        and f"  {DIRECT}: 2" in ast_counts
    )
    return outcome(result, result.returncode == 1 and ok and backlog_matches(result))


def c_from_package(tool, d):
    result = run(tool, *fixture_repo(d))
    ok = f"  MISSING {PKGFORM} -> {MODULE}" in section(result.stdout, "DIRECT")
    return outcome(result, result.returncode == 1 and ok)


def c_decoy(tool, d):
    result = run(tool, *fixture_repo(d))
    ok = all(
        DECOY not in line
        for heading in ("DIRECT", "ONE-HOP", "CONFTEST", "PATCH-TARGET", "AST TEST COUNTS")
        for line in section(result.stdout, heading)
    ) and f"  MISSING {DECOY} -> {ELSPETH_INIT} -> {MODULE}" in section(result.stdout, "PACKAGE-EXEC")
    return outcome(result, result.returncode == 1 and ok)


def c_all_direct_booked(tool, d):
    result = run(tool, *fixture_repo(d), BOOKED)
    direct = section(result.stdout, "DIRECT")
    ok = "DIRECT: 5" in direct and not any(line.startswith("  MISSING ") for line in direct)
    return outcome(result, result.returncode == 0 and ok)


def c_package_form_missing(tool, d):
    result = run(tool, *fixture_repo(d), tuple(path for path in BOOKED if path != PKGFORM))
    direct = section(result.stdout, "DIRECT")
    ok = f"  MISSING {PKGFORM} -> {MODULE}" in direct and f"  {DIRECT} -> {MODULE}" in direct
    return outcome(result, result.returncode == 1 and ok)


def c_patch_target(tool, d):
    result = run(tool, *fixture_repo(d), BOOKED)
    patches = section(result.stdout, "PATCH-TARGET")
    ok = (
        "PATCH-TARGET: 2" in patches
        and f"  {PATCHER}:3 patches '{MODULE}.f' -> {MODULE}" in patches
        and f"  {PATCHER}:8 patches '{MODULE}.g' -> {MODULE}" in patches
        and f"  {PATCHER}:11 patches '{MODULE}.h' -> {MODULE}" in patches
        and f"  {PATCHER}:12 patches '{MODULE}.i' -> {MODULE}" in patches
        and f"  {PATCH_OBJECT}:4 patches '{MODULE}' -> {MODULE}" in patches
        and not any(line.startswith("  MISSING ") for line in patches)
        and not any(PATCHER in line for line in section(result.stdout, "DIRECT"))
    )
    return outcome(result, result.returncode == 0 and ok)


def c_patch_decoy(tool, d):
    result = run(tool, *fixture_repo(d), BOOKED)
    return outcome(result, PATCH_DECOY not in result.stdout and result.returncode == 0)


def c_patch_prefix(tool, d):
    result = run(tool, *fixture_repo(d), BOOKED)
    patches = section(result.stdout, "PATCH-TARGET")
    ok = f"  MISSING {PATCH_DECOY}:7 patches 'elspeth.core.alphabet.x' -> {MODULE}" not in patches
    return outcome(result, ok and result.returncode == 0)


def c_missing_patcher(tool, d):
    result = run(tool, *fixture_repo(d), (*DIRECT_BOOKED, PATCH_OBJECT))
    ok = (
        not any(line.startswith("  MISSING ") for line in section(result.stdout, "DIRECT"))
        and f"  MISSING {PATCHER}:3 patches '{MODULE}.f' -> {MODULE}" in section(result.stdout, "PATCH-TARGET")
        and f"  {PATCHER}: 3" in section(result.stdout, "AST TEST COUNTS")
        and legacy_summary(result.stdout).endswith(
            ", patch-target missing 1, package-exec missing 2, package-exec blocking missing 0, legs over cap 0"
        )
    )
    return outcome(result, result.returncode == 1 and ok)


def c_direct_also_patches(tool, d):
    repo, base, _ = fixture_repo(d)
    write(
        repo,
        DIRECT,
        "import unittest.mock\nfrom unittest import mock\nfrom elspeth.core.alpha import f\n"
        "from elspeth.core import public_f as exported\n\n"
        "def test_direct(monkeypatch):\n"
        '    with mock.patch("elspeth.core.alpha"):\n        f()\n'
        '    with unittest.mock.patch("elspeth.core.alpha.f"):\n        f()\n'
        '    monkeypatch.delattr("elspeth.core.alpha.g")\n',
    )
    tip = commit(repo, "add patches to a direct importer")
    result = run(tool, repo, base, tip, tuple(path for path in BOOKED if path != DIRECT))
    direct = section(result.stdout, "DIRECT")
    route = f"  MISSING {DIRECT} -> {MODULE}"
    note = f"    via re-export elspeth.core.public_f -> {MODULE}"
    ok = (
        route in direct
        and direct[direct.index(route) + 1] == note
        and f"    {DIRECT}:7 also patches '{MODULE}' -> {MODULE}" in direct
        and f"    {DIRECT}:9 also patches '{MODULE}.f' -> {MODULE}" in direct
        and f"    {DIRECT}:11 also patches '{MODULE}.g' -> {MODULE}" in direct
        and not any(DIRECT in line for line in section(result.stdout, "PATCH-TARGET"))
        and legacy_summary(result.stdout).endswith(
            ", patch-target missing 0, package-exec missing 2, package-exec blocking missing 0, legs over cap 0"
        )
    )
    return outcome(result, result.returncode == 1 and ok)


def c_one_hop(tool, d):
    result = run(tool, *fixture_repo(d), BOOKED)
    route = f"{VIA_HELPER} -> {HELPER} -> {MODULE}"
    one_hop = section(result.stdout, "ONE-HOP")
    ok = one_hop == ["ONE-HOP: 1", f"  MISSING {route}", "  AREA tests/unit: 1 total, 1 missing"]
    return outcome(result, result.returncode == 0 and ok)


def c_conftest(tool, d):
    repo, base, tip = fixture_repo(d)
    uncovered = run(tool, repo, base, tip, BOOKED)
    covered = run(tool, repo, base, tip, (*BOOKED, INTEGRATION))
    route = f"{CONFTEST} -> {MODULE} (governs tests/integration/)"
    missing = section(uncovered.stdout, "CONFTEST")
    booked = section(covered.stdout, "CONFTEST")
    ok = (
        uncovered.returncode == covered.returncode == 0
        and missing
        == ["CONFTEST: 1", f"  MISSING {route}", "    conftest governs no selected file", "  AREA tests/integration: 1 total, 1 missing"]
        and booked == ["CONFTEST: 1", f"  {route}", f"    SELECTED {INTEGRATION}", "  AREA tests/integration: 1 total, 0 missing"]
    )
    return ok, outcome(uncovered, ok)[1] + "\nWith a governed file booked:\n" + outcome(covered, ok)[1]


def c_unparseable(tool, d):
    repo, base, _ = fixture_repo(d)
    bad = "tests/helpers/broken.py"
    write(repo, bad, "def broken(:\n")
    tip = commit(repo, "add invalid Python")
    result = run(tool, repo, base, tip)
    ok = f"UNPARSEABLE {bad}:" in result.stdout and "invalid syntax" in result.stdout
    summary = legacy_summary(result.stdout).endswith(
        "unparseable 1, patch-target missing 2, package-exec missing 2, package-exec blocking missing 0, legs over cap 0"
    )
    return outcome(result, result.returncode == 3 and ok and summary)


def c_bad_ref(tool, d):
    repo, base, _ = fixture_repo(d)
    result = run(tool, repo, base, "unknown-ref")
    return outcome(result, result.returncode == 2 and "unknown-ref" in result.stderr)


def c_nothing_touched(tool, d):
    repo, base, _ = fixture_repo(d)
    git(repo, "checkout", "-q", "--detach", base)
    write(repo, INTEGRATION, "def test_edited():\n    pass\n")
    write(repo, "docs/note.md", "# A change outside src\n")
    tip = commit(repo, "change a test and a doc")
    result = run(tool, repo, base, tip)
    return outcome(result, result.returncode == 4 and "no src modules touched" in result.stdout)


def c_merge_base(tool, d):
    repo, fork, tip = fixture_repo(d)
    git(repo, "checkout", "-q", "--detach", fork)
    write(repo, OTHER, "thing = 2\n")
    base = commit(repo, "change other on the base line")
    result = run(tool, repo, base, tip, BOOKED)
    ok = (
        f"merge-base: {fork}" in result.stdout
        and f"touched modules: 1\n  {MODULE}\n" in result.stdout
        and "elspeth.other" not in result.stdout
    )
    return outcome(result, result.returncode == 0 and ok)


def c_node_ids(tool, d):
    selected = (
        "",
        "# existing booking",
        f"{DIRECT}::TestAlpha::test_method",
        f"{PKGFORM}::test_package[param]",
        ALPHA_TEST,
        REEXPORT,
        REEXPORT_CHAIN,
        PATCHER,
        PATCH_OBJECT,
    )
    result = run(tool, *fixture_repo(d), selected)
    direct = section(result.stdout, "DIRECT")
    return outcome(result, result.returncode == 0 and all(f"  {path} -> {MODULE}" in direct for path in DIRECT_BOOKED))


def c_reads_tip_objects(tool, d):
    repo, base, _ = fixture_repo(d)
    write(repo, DECOY, "import elspeth.core.alpha\n")
    tip = commit(repo, "add a tip-only import to the decoy file")
    git(repo, "checkout", "-q", "--detach", base)
    result = run(tool, repo, base, tip, BOOKED)
    ok = f"  MISSING {DECOY} -> {MODULE}" in section(result.stdout, "DIRECT")
    return outcome(result, result.returncode == 1 and ok)


def c_relative_import(tool, d):
    repo, base, _ = fixture_repo(d)
    relative = "tests/unit/test_rel.py"
    write(repo, relative, "from ..helpers.alpha_helper import h\n\ndef test_relative():\n    assert h()\n")
    tip = commit(repo, "add a relative import")
    result = run(tool, repo, base, tip, BOOKED)
    route = f"  MISSING {relative} -> {HELPER} -> {MODULE}"
    return outcome(result, result.returncode == 0 and route in section(result.stdout, "ONE-HOP"))


def c_deleted_module(tool, d):
    repo, base, _ = fixture_repo(d)
    (repo / ALPHA).unlink()
    tip = commit(repo, "delete alpha")
    result = run(tool, repo, base, tip)
    ok = (
        f"  DELETED {ALPHA}" in result.stdout.splitlines()
        and f"  MISSING {DIRECT} -> {MODULE}" in section(result.stdout, "DIRECT")
        and f"  MISSING {PATCHER}:3 patches '{MODULE}.f' -> {MODULE}" in section(result.stdout, "PATCH-TARGET")
        and f"  MISSING {VIA_HELPER} -> {HELPER} -> {MODULE}" in section(result.stdout, "ONE-HOP")
        and f"  {CONFTEST} -> {MODULE} (governs tests/integration/)" in section(result.stdout, "CONFTEST")
    )
    return outcome(result, result.returncode == 1 and ok)


def c_renamed_module(tool, d):
    repo, base, _ = fixture_repo(d)
    git(repo, "checkout", "-q", "--detach", base)
    git(repo, "mv", ALPHA, "src/elspeth/core/renamed.py")
    tip = commit(repo, "rename alpha")
    result = run(tool, repo, base, tip)
    lines = result.stdout.splitlines()
    ok = (
        "  elspeth.core.renamed" in lines
        and f"  DELETED {ALPHA}" in lines
        and f"  MISSING {DIRECT} -> {MODULE}" in section(result.stdout, "DIRECT")
    )
    return outcome(result, result.returncode == 1 and ok)


def c_lints_root(tool, d):
    repo, base, _ = fixture_repo(d)
    test = "tests/unit/test_lints.py"
    write(repo, "elspeth-lints/src/elspeth_lints/x.py", "value = 1\n")
    write(repo, test, "import elspeth_lints.x\n")
    tip = commit(repo, "add a lints module and an importer")
    result = run(tool, repo, base, tip, BOOKED)
    return outcome(result, result.returncode == 1 and f"  MISSING {test} -> elspeth_lints.x" in section(result.stdout, "DIRECT"))


def c_parent_packages(tool, d):
    repo, base, _ = fixture_repo(d)
    git(repo, "checkout", "-q", "--detach", base)
    write(repo, CORE_INIT, '"""The core package."""\n' + (repo / CORE_INIT).read_text(encoding="utf-8"))
    tip = commit(repo, "change the parent package only")
    result = run(tool, repo, base, tip)
    return outcome(result, result.returncode == 1 and f"  MISSING {DIRECT} -> elspeth.core" in section(result.stdout, "DIRECT"))


def c_alias_and_star_imports(tool, d):
    repo, base, _ = fixture_repo(d)
    aliased = "tests/unit/test_alias.py"
    star = "tests/unit/test_star.py"
    write(repo, aliased, "import elspeth.core.alpha as a\n")
    write(repo, star, "from elspeth.core.alpha import *\n")
    tip = commit(repo, "add alias and star imports")
    git(repo, "checkout", "-q", "--detach", base)
    result = run(tool, repo, base, tip, BOOKED)
    booked = run(tool, repo, base, tip, (*BOOKED, aliased, star))
    no_change = run(tool, repo, tip, tip, (*BOOKED, aliased, star))
    runner = fixture_runner(d, "MAXPATHS=1\n")
    leg = write_leg(d, "over-cap.txt", BOOKED)
    over_cap = run(tool, repo, tip, tip, None, legs=(leg,), runner=runner)
    invalid = run(tool, repo, tip, tip, ())
    direct = section(result.stdout, "DIRECT")
    hit = f"BACKLOG-SHAPE B4: {star}:1 wildcard import from source module {MODULE}"
    ok = (
        all(f"  MISSING {path} -> {MODULE}" in direct for path in (aliased, star))
        and f"LEG-OVER-CAP {leg}: {len(BOOKED)} paths > cap 1" in over_cap.stdout.splitlines()
        and invalid.returncode == 2
        and backlog_matches(invalid)
        and all(scan.returncode == 3 and backlog_matches(scan, hit) for scan in (result, booked, no_change, over_cap))
    )
    return ok, "\n".join(outcome(scan, ok)[1] for scan in (result, booked, no_change, over_cap, invalid))


def c_nested_import(tool, d):
    repo, base, _ = fixture_repo(d)
    test = "tests/unit/test_nested_import.py"
    write(repo, test, "def test_nested():\n    import elspeth.core.alpha\n")
    tip = commit(repo, "add a nested import")
    result = run(tool, repo, base, tip, BOOKED)
    return outcome(result, result.returncode == 1 and f"  MISSING {test} -> {MODULE}" in section(result.stdout, "DIRECT"))


def c_wider_patch_forms(tool, d):
    repo, base, _ = fixture_repo(d)
    test = "tests/unit/test_patch_forms.py"
    write(
        repo,
        test,
        "from unittest import mock\n"
        "from unittest.mock import patch, patch as replace\n"
        "from mock import patch as substitute\n\n"
        "def test_patches(mp):\n"
        '    mock.patch.object("elspeth.core.alpha", "f")\n'
        '    mp.delattr("elspeth.core.alpha.f")\n'
        '    patch(target="elspeth.core.alpha.f")\n'
        '    patch.multiple("elspeth.core.alpha", f=None)\n'
        '    mock.patch.multiple("elspeth.core.alpha", f=None)\n'
        '    replace("elspeth.core.alpha.f")\n'
        '    substitute.object("elspeth.core.alpha", "f")\n'
        '    substitute.multiple("elspeth.core.alpha", f=None)\n',
    )
    tip = commit(repo, "add wider patch forms")
    result = run(tool, repo, base, tip, BOOKED)
    patches = section(result.stdout, "PATCH-TARGET")
    targets = (MODULE, f"{MODULE}.f", f"{MODULE}.f", MODULE, MODULE, f"{MODULE}.f", MODULE, MODULE)
    ok = all(f"  MISSING {test}:{line} patches {target!r} -> {MODULE}" in patches for line, target in enumerate(targets, 6))
    return outcome(result, result.returncode == 1 and ok)


def c_helper_and_conftest_patches(tool, d):
    repo, base, _ = fixture_repo(d)
    write(repo, HELPER, 'from unittest.mock import patch\n\ndef h():\n    return patch("elspeth.core.alpha.f")\n')
    write(repo, CONFTEST, 'from tests.helpers import alpha_helper\n\ndef configure(mp):\n    mp.delattr("elspeth.core.alpha.f")\n')
    tip = commit(repo, "patch alpha in a helper and conftest")
    result = run(tool, repo, base, tip, BOOKED)
    conftest = f"  MISSING {CONFTEST} -> {MODULE} | {HELPER} -> {MODULE} (governs tests/integration/)"
    ok = (
        f"  MISSING {VIA_HELPER} -> {HELPER} -> {MODULE}" in section(result.stdout, "ONE-HOP")
        and conftest in section(result.stdout, "CONFTEST")
        and "PATCH-TARGET: 2" in section(result.stdout, "PATCH-TARGET")
    )
    return outcome(result, result.returncode == 0 and ok)


def c_implicit_initializers(tool, d):
    repo, base, _ = fixture_repo(d)
    test = "tests/pkg/test_in_pkg.py"
    write(repo, "tests/__init__.py", "import elspeth.core.alpha\n")
    write(repo, "tests/pkg/__init__.py", "import elspeth.core.alpha\n")
    write(repo, test, "def test_in_pkg():\n    pass\n")
    tip = commit(repo, "add test package initializers")
    result = run(tool, repo, base, tip, BOOKED)
    route = f"  MISSING {test} -> tests/__init__.py -> {MODULE} | tests/pkg/__init__.py -> {MODULE}"
    return outcome(result, result.returncode == 0 and route in section(result.stdout, "ONE-HOP"))


def c_relative_same_package(tool, d):
    repo, base, _ = fixture_repo(d)
    helper = "tests/unit/local_helper.py"
    from_package = "tests/unit/test_relative_package.py"
    from_module = "tests/unit/test_relative_module.py"
    write(repo, "tests/unit/__init__.py", "")
    write(repo, helper, "from elspeth.core.alpha import f\n")
    write(repo, from_package, "from . import local_helper\n")
    write(repo, from_module, "from .local_helper import f\n")
    tip = commit(repo, "add same-package relative imports")
    result = run(tool, repo, base, tip, BOOKED)
    one_hop = section(result.stdout, "ONE-HOP")
    ok = all(f"  MISSING {path} -> {helper} -> {MODULE}" in one_hop for path in (from_package, from_module))
    return outcome(result, result.returncode == 0 and ok)


def c_empty_selection(tool, d):
    result = run(tool, *fixture_repo(d), ("", "  ", "  # comment"))
    return outcome(result, result.returncode == 2 and "selection has no entries" in result.stderr)


def c_malformed_node_ids(tool, d):
    repo, base, tip = fixture_repo(d)
    details = []
    for node in ("", "::test_method", "TestAlpha::", "TestAlpha::   ::test_method"):
        result = run(tool, repo, base, tip, (*BOOKED, f"{DIRECT}::{node}"))
        ok, detail = outcome(result, result.returncode == 2 and "expected tests/...py or a pytest node id" in result.stderr)
        details.append(detail)
        if not ok:
            return False, "\n".join(details)
    return True, "\n".join(details)


def c_control_characters(tool, d):
    repo = fixture_repo(d)
    runner = fixture_runner(d)
    details = []
    for character in ("\0", "\t", "\r", "\v", "\x1c", "\x7f"):
        entries = (*BOOKED, f"{DIRECT}::test_direct[{character}]")
        leg = write_leg(d, "leg.txt", entries)
        selected = run(tool, *repo, entries)
        legged = run(tool, *repo, None, legs=(leg,), runner=runner)
        for result in (selected, legged):
            ok, detail = outcome(result, result.returncode == 2 and "expected tests/...py or a pytest node id" in result.stderr)
            details.append(detail)
            if not ok:
                return False, "\n".join(details)
    return True, "\n".join(details)


def c_not_at_tip(tool, d):
    repo, base, tip = fixture_repo(d)
    trial_only = "tests/unit/test_trial_only.py"
    write(repo, trial_only, "def test_trial_only():\n    pass\n")
    result = run(tool, repo, base, tip, (*BOOKED, trial_only))
    return outcome(result, result.returncode == 0 and f"NOT-AT-TIP {trial_only}" in result.stdout.splitlines())


def c_symlink(tool, d):
    repo, base, _ = fixture_repo(d)
    symlink = "tests/unit/test_link.py"
    (repo / symlink).symlink_to("test_direct.py")
    tip = commit(repo, "add a symlinked test")
    result = run(tool, repo, base, tip, BOOKED)
    return outcome(result, result.returncode == 3 and f"SYMLINK {symlink}" in result.stdout.splitlines())


def c_source_initializer_symlink(tool, d):
    repo, base, _ = fixture_repo(d)
    (repo / CORE_INIT).unlink()
    (repo / CORE_INIT).symlink_to("alpha.py")
    tip = commit(repo, "replace a source initializer with a symlink")
    result = run(tool, repo, base, tip, BOOKED)
    return outcome(result, result.returncode == 3 and f"SYMLINK {CORE_INIT}" in result.stdout.splitlines())


def c_test_directory_symlink(tool, d):
    repo, base, _ = fixture_repo(d)
    git(repo, "checkout", "-q", "--detach", base)
    symlink = "tests/linked"
    (repo / symlink).symlink_to("unit", target_is_directory=True)
    tip = commit(repo, "add a directory symlink without a source change")
    result = run(tool, repo, base, tip, BOOKED)
    return outcome(result, result.returncode == 3 and f"SYMLINK {symlink}" in result.stdout.splitlines())


def c_no_test_files(tool, d):
    repo, base, _ = fixture_repo(d)
    git(repo, "rm", "--", *BOOKED, DECOY, PATCH_DECOY, UNTOUCHED_NAME, VIA_HELPER, INTEGRATION)
    tip = commit(repo, "leave only helpers and conftest under tests")
    result = run(tool, repo, base, tip, BOOKED)
    return outcome(result, result.returncode == 3 and "no test files under tests/ at TIP" in result.stdout.splitlines())


def c_nested_test_classes(tool, d):
    repo, base, _ = fixture_repo(d)
    write(
        repo,
        DIRECT,
        "import elspeth.core.alpha\n\n"
        "def test_module():\n    pass\n\n"
        "class TestOuter:\n"
        "    def test_outer(self):\n        pass\n\n"
        "    class TestInner:\n"
        "        async def test_inner(self):\n            pass\n\n"
        "        class TestDeep:\n"
        "            def test_deep(self):\n                pass\n\n"
        "        class Other:\n"
        "            def test_ignored(self):\n                pass\n",
    )
    tip = commit(repo, "add nested test classes")
    selected = tuple(path for path in (*BOOKED, VIA_HELPER) if path != DIRECT)
    result = run(tool, repo, base, tip, selected)
    counts = section(result.stdout, "AST TEST COUNTS")
    return outcome(result, result.returncode == 1 and counts == ["AST TEST COUNTS: 4", f"  {DIRECT}: 4"])


def c_collect(tool, d):
    repo, base, _ = fixture_repo(d)
    write(repo, "pytest.ini", "[pytest]\npythonpath = src\nmarkers =\n    timing_sensitive\n    testcontainer\n")
    # The fixture only uses serial collection. Accept the tool's xdist option
    # without loading plugins from the environment running this suite.
    write(repo, "conftest.py", 'def pytest_addoption(parser):\n    parser.getgroup("xdist")._addoption("-n", default="0")\n')
    tip = commit(repo, "configure fixture collection")
    env = dict(os.environ, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTEST_ADDOPTS="", PYTEST_PLUGINS="")
    selected = tuple(path for path in (*BOOKED, VIA_HELPER) if path != PKGFORM)
    result = run(tool, repo, base, tip, selected, collect=True, env=env)
    lines = [line for line in result.stdout.splitlines() if line.startswith("COLLECTED ")]
    expected = ["COLLECTED default: 4", "COLLECTED timing_sensitive: 1", "COLLECTED testcontainer: 2"]
    return outcome(result, result.returncode == 1 and lines == expected)


def c_booked_importers_printed(tool, d):
    result = run(tool, *fixture_repo(d), (*BOOKED, VIA_HELPER))
    direct = section(result.stdout, "DIRECT")
    one_hop = section(result.stdout, "ONE-HOP")
    ok = (
        all(f"  {path} -> {MODULE}" in direct for path in DIRECT_BOOKED)
        and f"  {VIA_HELPER} -> {HELPER} -> {MODULE}" in one_hop
        and all(not line.startswith("  MISSING ") for line in direct + one_hop)
    )
    return outcome(result, result.returncode == 0 and ok)


def c_reexport(tool, d):
    selected = tuple(path for path in BOOKED if path != REEXPORT)
    result = run(tool, *fixture_repo(d), selected)
    direct = section(result.stdout, "DIRECT")
    ok = (
        f"  MISSING {REEXPORT} -> {MODULE}" in direct
        and f"    via re-export elspeth.core.public_f -> {MODULE}" in direct
        and [line for line in direct if line.startswith("  MISSING ")] == [f"  MISSING {REEXPORT} -> {MODULE}"]
    )
    return outcome(result, result.returncode == 1 and ok)


def c_reexport_chain(tool, d):
    selected = tuple(path for path in BOOKED if path != REEXPORT_CHAIN)
    result = run(tool, *fixture_repo(d), selected)
    direct = section(result.stdout, "DIRECT")
    ok = f"  MISSING {REEXPORT_CHAIN} -> {MODULE}" in direct and f"    via re-export elspeth.public_f -> {MODULE}" in direct
    return outcome(result, result.returncode == 1 and ok)


def c_reexport_intermediate_package(tool, d):
    repo, base, _ = fixture_repo(d)
    git(repo, "checkout", "-q", "--detach", base)
    write(repo, CORE_INIT, (repo / CORE_INIT).read_text(encoding="utf-8") + "# Change only the intermediate package.\n")
    tip = commit(repo, "change the intermediate package only")
    selected = tuple(path for path in BOOKED if path != REEXPORT_CHAIN)
    result = run(tool, repo, base, tip, (*selected, UNTOUCHED_NAME))
    direct = "\n".join(section(result.stdout, "DIRECT"))
    ok = (
        "touched modules: 1\n  elspeth.core\n" in result.stdout
        and f"  MISSING {REEXPORT_CHAIN} -> elspeth.core\n    via re-export elspeth.public_f -> elspeth.core" in direct
    )
    return outcome(result, result.returncode == 1 and ok)


def c_reexport_multiple_bindings(tool, d):
    repo, _, _ = fixture_repo(d)
    fast = "src/backend/fast.py"
    slow = "src/backend/slow.py"
    test = "tests/unit/test_backend.py"
    write(repo, "src/backend/__init__.py", "try:\n    from .fast import f\nexcept ImportError:\n    from .slow import f\n")
    write(repo, fast, "f = 1\n")
    write(repo, slow, "f = 1\n")
    write(repo, test, "from backend import f\n")
    base = commit(repo, "add a re-export with a fallback binding")
    write(repo, fast, "f = 2\n")
    tip = commit(repo, "change the first binding's module")
    result = run(tool, repo, base, tip, BOOKED)
    direct = section(result.stdout, "DIRECT")
    ok = direct == [
        "DIRECT: 1",
        f"  MISSING {test} -> backend.fast",
        "    via re-export backend.f -> backend.fast",
        "  AREA tests/unit: 1 total, 1 missing",
    ]
    if result.returncode != 1 or not ok:
        return outcome(result, False)

    write(repo, slow, "f = 2\n")
    tip = commit(repo, "also change the fallback binding's module")
    result = run(tool, repo, base, tip, BOOKED)
    direct = section(result.stdout, "DIRECT")
    ok = direct == [
        "DIRECT: 1",
        f"  MISSING {test} -> backend.fast, backend.slow",
        "    via re-export backend.f -> backend.fast",
        "    via re-export backend.f -> backend.slow",
        "  AREA tests/unit: 1 total, 1 missing",
    ]
    return outcome(result, result.returncode == 1 and ok)


def c_untouched_name(tool, d):
    result = run(tool, *fixture_repo(d), BOOKED)
    package_exec = section(result.stdout, "PACKAGE-EXEC")
    ok = not any(UNTOUCHED_NAME in line for line in section(result.stdout, "DIRECT")) and package_exec == [
        "PACKAGE-EXEC: 2",
        f"  MISSING {DECOY} -> {ELSPETH_INIT} -> {MODULE}",
        f"  MISSING {UNTOUCHED_NAME} -> {ELSPETH_INIT} -> {MODULE} | {CORE_INIT} -> {MODULE}",
        "  AREA tests/unit: 2 total, 2 missing",
    ]
    return outcome(result, result.returncode == 0 and ok)


def c_package_exec_information(tool, d):
    repo, base, _ = fixture_repo(d)
    write(repo, PATCHER, (repo / PATCHER).read_text(encoding="utf-8") + "\nfrom elspeth.core import thing\n")
    tip = commit(repo, "give a patch target a package-execution route")
    result = run(tool, repo, base, tip, (*BOOKED, DECOY, VIA_HELPER, INTEGRATION))
    package_exec = section(result.stdout, "PACKAGE-EXEC")
    ok = (
        f"  {DECOY} -> {ELSPETH_INIT} -> {MODULE}" in package_exec
        and f"  MISSING {UNTOUCHED_NAME} -> {ELSPETH_INIT} -> {MODULE} | {CORE_INIT} -> {MODULE}" in package_exec
        and not any(PATCHER in line for line in package_exec)
        and "  AREA tests/unit: 2 total, 1 missing" in package_exec
        and section(result.stdout, "AST TEST COUNTS") == ["AST TEST COUNTS: 0"]
        and legacy_summary(result.stdout).endswith(", package-exec missing 1, package-exec blocking missing 0, legs over cap 0")
    )
    return outcome(result, result.returncode == 0 and ok)


def c_star_initializer(tool, d):
    repo, _, _ = fixture_repo(d)
    initializer = "elspeth-lints/src/example/__init__.py"
    alpha = "elspeth-lints/src/example/alpha.py"
    test = "tests/unit/test_star_initializer.py"
    upstream = "tests/unit/test_star_upstream.py"
    write(repo, initializer, "from .alpha import *\n")
    write(repo, alpha, '__all__ = ["f"]\nf = 1\ng = 1\n')
    write(repo, test, "from example import f\n")
    write(repo, "src/gateway/__init__.py", "import example\nimport idle\n")
    write(repo, "src/idle/__init__.py", "from .static import *\n")
    write(repo, "src/idle/static.py", "value = 1\n")
    write(repo, upstream, "import gateway\n")
    base = commit(repo, "add a package with a literal star export list")
    write(repo, alpha, '__all__ = ["f"]\nf = 2\ng = 1\n')
    tip = commit(repo, "change the star export origin")
    result = run(tool, repo, base, tip, BOOKED)
    entries = section(result.stdout, "PACKAGE-EXEC")
    ok = (
        "UNDECIDABLE example: star import at line 1" in result.stdout.splitlines()
        and "SIDE-EFFECT MODULES: 0" in result.stdout.splitlines()
        and section(result.stdout, "DIRECT") == ["DIRECT: 0"]
        and f"  BLOCKING (undecidable example) MISSING {test} -> {initializer} -> example.alpha" in entries
        and f"  BLOCKING (undecidable example) (undecidable idle) MISSING {upstream} -> src/gateway/__init__.py -> example.alpha" in entries
        and legacy_summary(result.stdout).endswith(", package-exec blocking missing 2, legs over cap 0")
    )
    return outcome(result, result.returncode == 1 and ok)


def c_undecidable_without_touch_route(tool, d):
    repo, _, _ = fixture_repo(d)
    initializer = "src/api/__init__.py"
    plugin = "src/backend/plugin.py"
    test = "tests/unit/test_api.py"
    write(repo, "src/backend/__init__.py", '__all__ = ["plugin"]\n')
    write(repo, initializer, "from backend import *\n")
    write(repo, plugin, "value = 1\n")
    write(repo, test, "from api import plugin\n")
    base = commit(repo, "expose the plugin through a star import")
    write(repo, plugin, "value = 2\n")
    tip = commit(repo, "change only the plugin")
    missing = run(tool, repo, base, tip)
    booked = run(tool, repo, base, tip, (test,))
    ok = (
        missing.returncode == 1
        and booked.returncode == 0
        and "UNDECIDABLE api: star import at line 1" in missing.stdout.splitlines()
        and section(missing.stdout, "DIRECT") == ["DIRECT: 0"]
        and f"  BLOCKING (undecidable api) MISSING {test} -> {initializer}" in section(missing.stdout, "PACKAGE-EXEC")
        and f"  BLOCKING (undecidable api) {test} -> {initializer}" in section(booked.stdout, "PACKAGE-EXEC")
        and legacy_summary(missing.stdout).endswith(", package-exec blocking missing 1, legs over cap 0")
    )
    return ok, "\n".join(outcome(result, ok)[1] for result in (missing, booked))


def c_assignment_reexport(tool, d):
    repo, _, _ = fixture_repo(d)
    initializer = "src/p/__init__.py"
    impl = "src/p/impl.py"
    test = "tests/unit/test_assignment_reexport.py"
    write(
        repo,
        initializer,
        "from .impl import calculate as _calculate\ncalculate = _calculate\nfrom . import impl as mod\nother: object = mod.calculate\n",
    )
    write(repo, impl, "def calculate(): return 1\n")
    write(repo, test, "from p import calculate\n")
    base = commit(repo, "add assignment re-exports")
    write(repo, impl, "def calculate(): return 2\n")
    tip = commit(repo, "change the implementation")
    result = run(tool, repo, base, tip, BOOKED)
    ok = (
        "UNDECIDABLE p: re-export by assignment at line 2" in result.stdout.splitlines()
        and "UNDECIDABLE p: re-export by assignment at line 4" in result.stdout.splitlines()
        and f"  BLOCKING (undecidable p) MISSING {test} -> {initializer} -> p.impl" in section(result.stdout, "PACKAGE-EXEC")
        and backlog_matches(result)
    )
    return outcome(result, result.returncode == 1 and ok)


def c_backlog_b1(tool, d):
    repo, _, _ = fixture_repo(d)
    path = "elspeth-lints/src/example.py"
    write(repo, path, "import settings\nclass Config:\n    settings.enabled = True\n    import fallback as settings\n")
    base = commit(repo, "add a class with a later local binding")
    write(repo, ALPHA, "def f(): return 3\n")
    tip = commit(repo, "change unrelated source")
    result = run(tool, repo, base, tip, BOOKED)
    hit = f"BACKLOG-SHAPE B1: {path}:3 class-local binding of settings after attribute write"
    return outcome(result, result.returncode == 3 and backlog_matches(result, hit))


def c_backlog_b2(tool, d):
    repo, base, _ = fixture_repo(d)
    path = "src/example/__init__.py"
    write(repo, path, "import provider as p\nif enabled:\n    with context:\n        exported: object = p.api.value\n")
    tip = commit(repo, "add an alias in a nested initializer suite")
    result = run(tool, repo, base, tip, BOOKED)
    hit = f"BACKLOG-SHAPE B2: {path}:4 conditional alias of imported name p"
    return outcome(result, result.returncode == 3 and backlog_matches(result, hit))


def c_backlog_b3(tool, d):
    repo, base, _ = fixture_repo(d)
    path = "src/example/__init__.py"
    write(repo, path, "def factory():\n    from .provider import calculate as compute\n    return compute\n")
    write(repo, "src/example/provider/__init__.py", "def __getattr__(name):\n    return lookup(name)\n")
    tip = commit(repo, "add an initializer import of an unbound lazy name")
    result = run(tool, repo, base, tip, BOOKED)
    hit = f"BACKLOG-SHAPE B3: {path}:2 unbound lazy import example.provider.calculate"
    return outcome(result, result.returncode == 3 and backlog_matches(result, hit))


def c_backlog_b3_bound_or_submodule(tool, d):
    repo, base, _ = fixture_repo(d)
    write(repo, "src/example/__init__.py", "from .provider import calculate, impl, nested\n")
    write(
        repo,
        "src/example/provider/__init__.py",
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n    from .impl import calculate\n"
        "def __getattr__(name):\n    return lookup(name)\n",
    )
    write(repo, "src/example/provider/impl.py", "def calculate(): return 1\n")
    write(repo, "src/example/provider/nested/__init__.py", "pass\n")
    tip = commit(repo, "add imports of a mirrored lazy name and submodules")
    result = run(tool, repo, base, tip, BOOKED)
    return outcome(result, result.returncode == 0 and backlog_matches(result))


def c_backlog_near_misses(tool, d):
    repo, base, _ = fixture_repo(d)
    write(repo, "src/example/__init__.py", "import settings\nclass Config:\n    settings.enabled = True\n")
    write(repo, INTEGRATION, "from typing import *\n\ndef test_integration():\n    pass\n")
    tip = commit(repo, "add a class write and a standard-library wildcard import")
    result = run(tool, repo, base, tip, BOOKED)
    return outcome(result, result.returncode == 0 and backlog_matches(result))


def c_assignment_call_is_not_reexport(tool, d):
    repo, _, _ = fixture_repo(d)
    test = "tests/unit/test_versioned.py"
    write(repo, "src/versioned/__init__.py", 'from importlib.metadata import version\n__version__ = version("x")\n')
    write(repo, test, "from versioned import __version__\n")
    base = commit(repo, "add a package with a version lookup")
    write(repo, ALPHA, "def f(): return 3\n")
    tip = commit(repo, "change unrelated source")
    result = run(tool, repo, base, tip, BOOKED)
    ok = "UNDECIDABLE versioned:" not in result.stdout and all(test not in line for line in section(result.stdout, "PACKAGE-EXEC"))
    return outcome(result, result.returncode == 0 and ok)


def c_lazy_exports(tool, d):
    repo, _, _ = fixture_repo(d)
    initializer = "src/p/__init__.py"
    impl = "src/p/impl.py"
    test = "tests/unit/test_lazy_export.py"
    lazy = (
        "from importlib import import_module\n"
        "from typing import TYPE_CHECKING\n"
        'LAZY = {"calculate": (".impl", "calculate")}\n'
        "def __getattr__(name):\n"
        "    if name not in LAZY:\n"
        "        raise AttributeError(name)\n"
        "    module, symbol = LAZY[name]\n"
        "    return getattr(import_module(module, __name__), symbol)\n"
    )
    write(repo, initializer, lazy)
    write(repo, impl, "def calculate(): return 1\n")
    write(repo, test, "from p import calculate as compute\n")
    base = commit(repo, "add a lazy export")
    write(repo, impl, "def calculate(): return 2\n")
    tip = commit(repo, "change the lazy export's implementation")
    unbound = run(tool, repo, base, tip, BOOKED)
    no_change = run(tool, repo, base, base, BOOKED)

    write(repo, initializer, lazy + "if TYPE_CHECKING:\n    from .impl import calculate\n")
    base = commit(repo, "mirror the lazy name")
    write(repo, impl, "def calculate(): return 3\n")
    tip = commit(repo, "change the mirrored export's implementation")
    bound = run(tool, repo, base, tip, BOOKED)
    direct = section(bound.stdout, "DIRECT")
    ok = (
        unbound.returncode == bound.returncode == 1
        and no_change.returncode == 4
        and section(unbound.stdout, "DIRECT") == ["DIRECT: 0"]
        and f"  BLOCKING (lazy name p.calculate unbound) MISSING {test} -> {initializer}" in section(unbound.stdout, "PACKAGE-EXEC")
        and legacy_summary(unbound.stdout).endswith(", package-exec blocking missing 1, legs over cap 0")
        and f"  MISSING {test} -> p.impl" in direct
        and "    via re-export p.calculate -> p.impl" in direct
        and "lazy name" not in bound.stdout
        and "lazy name" not in no_change.stdout
    )
    return ok, "\n".join(outcome(result, ok)[1] for result in (unbound, no_change, bound))


def c_lazy_submodules(tool, d):
    repo, _, _ = fixture_repo(d)
    initializer = "src/pkg/__init__.py"
    submodule_test = "tests/unit/test_lazy_submodule.py"
    subpackage_test = "tests/unit/test_lazy_subpackage.py"
    ghost_test = "tests/unit/test_lazy_ghost.py"
    write(repo, initializer, "def __getattr__(name):\n    raise AttributeError(name)\n")
    write(repo, submodule_test, "from pkg import sub\n")
    write(repo, subpackage_test, "from pkg import nested\n")
    write(repo, ghost_test, "from pkg import ghost\n")
    base = commit(repo, "add lazy package imports")
    write(repo, "src/pkg/sub.py", "value = 1\n")
    write(repo, "src/pkg/nested/__init__.py", "value = 2\n")
    tip = commit(repo, "add a submodule and subpackage")
    result = run(tool, repo, base, tip, (*BOOKED, submodule_test, subpackage_test))
    direct = section(result.stdout, "DIRECT")
    package_exec = section(result.stdout, "PACKAGE-EXEC")
    ok = (
        result.returncode == 1
        and f"  {submodule_test} -> pkg.sub" in direct
        and f"  {subpackage_test} -> pkg.nested" in direct
        and "PACKAGE-EXEC: 1" in package_exec
        and f"  BLOCKING (lazy name pkg.ghost unbound) MISSING {ghost_test} -> {initializer}" in package_exec
    )
    return outcome(result, ok)


def c_module_reexports(tool, d):
    repo, _, _ = fixture_repo(d)
    write(
        repo,
        "src/broker/__init__.py",
        "import elspeth.core.alpha as named\nfrom elspeth.core import alpha as sub\n",
    )
    test = "tests/unit/test_broker.py"
    write(repo, test, "from broker import named, sub\n")
    base = commit(repo, "add module aliases")
    write(repo, ALPHA, "def f():\n    return 3\n")
    tip = commit(repo, "change the re-exported module")
    git(repo, "checkout", "-q", "--detach", base)
    result = run(tool, repo, base, tip, BOOKED)
    direct = section(result.stdout, "DIRECT")
    ok = f"  MISSING {test} -> {MODULE}" in direct and all(
        f"    via re-export broker.{name} -> {MODULE}" in direct for name in ("named", "sub")
    )
    return outcome(result, result.returncode == 1 and ok)


def c_unaliased_module_reexports(tool, d):
    repo, _, _ = fixture_repo(d)
    test = "tests/unit/test_api.py"
    write(repo, "src/api/__init__.py", "import backend\nimport engine.impl\n")
    write(repo, "src/backend.py", "value = 1\n")
    write(repo, "src/engine/__init__.py", "value = 1\n")
    write(repo, "src/engine/impl.py", "value = 1\n")
    write(repo, test, "from api import backend, engine\n")
    base = commit(repo, "add plain and dotted module imports")
    write(repo, "src/backend.py", "value = 2\n")
    write(repo, "src/engine/__init__.py", "value = 2\n")
    tip = commit(repo, "change both bound modules")
    result = run(tool, repo, base, tip, BOOKED)
    direct = section(result.stdout, "DIRECT")
    return outcome(
        result,
        result.returncode == 1
        and f"  MISSING {test} -> backend, engine" in direct
        and "    via re-export api.backend -> backend" in direct
        and "    via re-export api.engine -> engine" in direct,
    )


def c_shadowing_submodule(tool, d):
    repo, _, _ = fixture_repo(d)
    test = "tests/unit/test_shadow.py"
    write(repo, "src/api/__init__.py", "from backend import plugin\n")
    write(repo, "src/backend/__init__.py", "from registry import handler as plugin\n")
    write(repo, "src/backend/plugin.py", "handler = 0\n")
    write(repo, "src/registry.py", "handler = 1\n")
    write(repo, test, "from api import plugin\n")
    base = commit(repo, "add a submodule and a competing import binding")
    write(repo, "src/backend/plugin.py", "handler = 2\n")
    write(repo, "src/registry.py", "handler = 2\n")
    tip = commit(repo, "change both possible origins")
    result = run(tool, repo, base, tip, BOOKED)
    return outcome(
        result,
        result.returncode == 1
        and "UNDECIDABLE api: shadowing submodule backend.plugin at line 1" in result.stdout.splitlines()
        and "SIDE-EFFECT MODULES: 0" in result.stdout.splitlines()
        and section(result.stdout, "DIRECT") == ["DIRECT: 0"]
        and f"  BLOCKING (undecidable api) MISSING {test} -> src/api/__init__.py -> backend.plugin, registry"
        in section(result.stdout, "PACKAGE-EXEC"),
    )


def c_reexport_cycle(tool, d):
    repo, _, _ = fixture_repo(d)
    write(repo, "src/left/__init__.py", "from right import inner as public\n")
    right = "src/right/__init__.py"
    right_import = "from left import public as inner\n"
    write(repo, right, right_import)
    direct = "tests/unit/test_cycle_name.py"
    execution = "tests/unit/test_cycle_package.py"
    fallback = "tests/unit/test_cycle_fallback.py"
    write(repo, direct, "from left import public\n")
    write(repo, execution, "import left\n")
    write(repo, fallback, "from fallback import public\n")
    write(
        repo,
        "src/fallback/__init__.py",
        "try:\n    from left import public\nexcept ImportError:\n    from values import f as public\n",
    )
    write(repo, "src/values.py", "f = 1\n")
    base = commit(repo, "add a two-package cycle")
    write(repo, right, right_import + "# Change the visited package.\n")
    write(repo, "src/values.py", "f = 2\n")
    tip = commit(repo, "touch a cycle origin and the terminating fallback")
    result = run(tool, repo, base, tip, (*BOOKED, direct, fallback))
    lines = result.stdout.splitlines()
    direct_entries = section(result.stdout, "DIRECT")
    package_entries = section(result.stdout, "PACKAGE-EXEC")
    return outcome(
        result,
        result.returncode == 1
        and "UNDECIDABLE left: re-export public hits cycle at line 1" in lines
        and "UNDECIDABLE right: re-export inner hits cycle at line 1" in lines
        and "UNDECIDABLE fallback: re-export public hits cycle at line 2" in lines
        and "SIDE-EFFECT MODULES: 0" in lines
        and f"  {direct} -> right" in direct_entries
        and "    via re-export left.public -> right" in direct_entries
        and f"  {fallback} -> right, values" in direct_entries
        and "    via re-export fallback.public -> values" in direct_entries
        and f"  BLOCKING (undecidable left) (undecidable right) {direct} -> src/left/__init__.py -> right" in package_entries
        and f"  BLOCKING (undecidable left) (undecidable right) MISSING {execution} -> src/left/__init__.py -> right" in package_entries,
    )


def c_reexport_step_limit(tool, d):
    repo, _, _ = fixture_repo(d)
    for step in range(21):
        origin = f"chain{step + 1}" if step < 20 else "backend"
        write(repo, f"src/chain{step}/__init__.py", f"from {origin} import f\n")
    write(repo, "src/backend.py", "f = 1\n")
    direct = "tests/unit/test_long_chain_name.py"
    at_limit = "tests/unit/test_at_limit.py"
    execution = "tests/unit/test_long_chain_package.py"
    write(repo, direct, "from chain0 import f\n")
    write(repo, at_limit, "from chain1 import f\n")
    write(repo, execution, "import chain0\n")
    base = commit(repo, "add a 21-step acyclic re-export chain")
    write(repo, "src/chain1/__init__.py", "from chain2 import f\n# Touch a visited package.\n")
    write(repo, "src/backend.py", "f = 2\n")
    tip = commit(repo, "change a visited package and the terminal module")
    result = run(tool, repo, base, tip, (*BOOKED, direct, at_limit))
    lines = result.stdout.splitlines()
    direct_entries = section(result.stdout, "DIRECT")
    return outcome(
        result,
        result.returncode == 1
        and [line for line in lines if line.startswith("UNDECIDABLE ")] == ["UNDECIDABLE chain0: re-export f hits step limit at line 1"]
        and "SIDE-EFFECT MODULES: 0" in lines
        and f"  {direct} -> chain1" in direct_entries
        and "    via re-export chain0.f -> chain1" in direct_entries
        and f"  {at_limit} -> backend, chain1" in direct_entries
        and "    via re-export chain1.f -> backend" in direct_entries
        and f"  BLOCKING (undecidable chain0) MISSING {execution} -> src/chain0/__init__.py -> backend, chain1"
        in section(result.stdout, "PACKAGE-EXEC"),
    )


BETA_DEF = "def f():\n    pass\n"
BETA_CALL = "register(f)\n"
BETA_BOOKED = (*BOOKED, DECOY, UNTOUCHED_NAME)
BETA_ROUTE = f"{CORE_OTHER} -> {ELSPETH_INIT} -> {BETA_MODULE} | {CORE_INIT} -> {BETA_MODULE}"


def side_effect_repo(d, before, after):
    repo, _, _ = fixture_repo(d)
    write(repo, CORE_INIT, (repo / CORE_INIT).read_text(encoding="utf-8") + "from . import beta\n")
    write(repo, CORE_OTHER, "from elspeth.core import thing\n")
    if before is not None:
        write(repo, BETA, before)
    base = commit(repo, "add the beta route")
    if after is None:
        git(repo, "rm", "--", BETA)
    else:
        write(repo, BETA, after)
    tip = commit(repo, "change beta")
    return repo, base, tip


def side_effect_outcome(result, expected, *, booked=False):
    lines = result.stdout.splitlines()
    effects = [line for line in lines if line.startswith("SIDE-EFFECT ")]
    reported = [f"SIDE-EFFECT {BETA_MODULE}: {stmt}" for stmt in expected]
    reported.append(f"SIDE-EFFECT MODULES: {int(bool(expected))}")
    blocking_missing = int(bool(expected) and not booked)
    status = ("BLOCKING " if expected else "") + ("" if booked else "MISSING ")
    return outcome(
        result,
        result.returncode == blocking_missing
        and effects == reported
        and f"  {status}{BETA_ROUTE}" in section(result.stdout, "PACKAGE-EXEC")
        and legacy_summary(result.stdout).endswith(f", package-exec blocking missing {blocking_missing}, legs over cap 0"),
    )


def c_package_exec_side_effect(tool, d):
    repo, base, tip = side_effect_repo(d, BETA_DEF, BETA_DEF + BETA_CALL)
    expected = ["Expr at line 3"]
    missing = run(tool, repo, base, tip, BETA_BOOKED)
    booked = run(tool, repo, base, tip, (*BETA_BOOKED, CORE_OTHER))
    missing_ok, missing_detail = side_effect_outcome(missing, expected)
    booked_ok, booked_detail = side_effect_outcome(booked, expected, booked=True)
    return missing_ok and booked_ok, f"{missing_detail}\nWith the promoted test booked:\n{booked_detail}"


def c_package_exec_promotion_scope(tool, d):
    repo, base, _ = side_effect_repo(d, BETA_DEF, BETA_DEF + BETA_CALL)
    git(repo, "checkout", "-q", "--detach", base)
    init = "src/extra/__init__.py"
    module = "src/extra/values.py"
    test = "tests/unit/test_extra.py"
    write(repo, init, "from . import values\nthing = 0\n")
    write(repo, module, "LIMIT = 4\n")
    write(repo, test, "from extra import thing\n")
    base = commit(repo, "add an independent package route")
    write(repo, BETA, BETA_DEF + BETA_CALL)
    write(repo, module, "LIMIT = 5\n")
    tip = commit(repo, "change both routes")
    result = run(tool, repo, base, tip, (*BETA_BOOKED, CORE_OTHER))
    entries = section(result.stdout, "PACKAGE-EXEC")
    ok = f"  BLOCKING {BETA_ROUTE}" in entries and f"  MISSING {test} -> {init} -> extra.values" in entries
    return outcome(result, result.returncode == 0 and ok)


def check_beta_addition(tool, d, *, change, expected):
    result = run(tool, *side_effect_repo(d, BETA_DEF, BETA_DEF + change), BETA_BOOKED)
    return side_effect_outcome(result, expected)


BETA_ADDITIONS = {
    "c_side_effect_subscript": ('REGISTRY["k"] = f\n', ["Assign at line 3"]),
    "c_side_effect_environment": ('import os\nos.environ["X"] = "1"\n', ["Assign at line 4"]),
    "c_side_effect_local_final": (
        "def final(f):\n    REGISTRY.append(f)\n    return f\n@final\ndef g(): ...\n",
        ["FunctionDef (decorated) at line 7", "unresolvable decorator final at line 6"],
    ),
    "c_side_effect_rebound_import": (
        "from dataclasses import dataclass\ndataclass = register\n@dataclass\nclass K: ...\n",
        ["ClassDef (decorated) at line 6", "unresolvable decorator dataclass at line 5"],
    ),
    "c_side_effect_router_decorator": (
        'from routes import router\n@router.post("/x")\ndef g(): ...\n',
        ["FunctionDef (decorated) at line 5"],
    ),
    "c_side_effect_shadowed_property": (
        "def property(f): ...\nclass K:\n    @property\n    def x(self): ...\n",
        ["ClassDef at line 4", "unresolvable decorator property at line 5"],
    ),
    "c_side_effect_class_body": ("class K:\n    register(f)\n", ["ClassDef at line 3"]),
    "c_side_effect_fake_setter": (
        "class K:\n    x = MyRegistry()\n    @x.setter\n    def x(self, value): ...\n",
        ["ClassDef at line 3", "unresolvable decorator x.setter at line 5"],
    ),
    "c_side_effect_rebound_property": (
        "class K:\n    @property\n    def x(self): ...\n    x = MyRegistry()\n    @x.setter\n    def x(self, value): ...\n",
        ["ClassDef at line 3", "unresolvable decorator x.setter at line 7"],
    ),
    "c_side_effect_class_shadowing": (
        "class K:\n    @property\n    def x(self): ...\n    property = register\n",
        ["ClassDef at line 3", "unresolvable decorator property at line 4"],
    ),
    "c_side_effect_duplicate_import": (
        "from typing import final\nfrom typing_extensions import final\n@final\nclass K: pass\n",
        ["ClassDef (decorated) at line 6", "unresolvable decorator final at line 5"],
    ),
    "c_side_effect_other_statements": (
        'module.attr: int = 1\nmodule.attr += 1\ndel module.attr\n"Not a docstring."\n'
        "class K(metaclass=Meta): pass\ntry:\n    pass\nfinally:\n    register(f)\n",
        [
            "AnnAssign at line 3",
            "AugAssign at line 4",
            "Delete at line 5",
            "Expr at line 6",
            "ClassDef at line 7",
            "Try at line 8",
        ],
    ),
    "c_side_effect_for_target": ("for registry.current in values: pass\n", ["For at line 3"]),
    "c_side_effect_decorated_loop": (
        "from typing import final\nwhile waiting:\n    if ready:\n        @final\n        def g(): ...\n",
        ["While at line 4"],
    ),
    "c_side_effect_constant": ("LIMIT = 5\n", []),
    "c_side_effect_call_assignment": ("R = make()\n", []),
    "c_side_effect_annotated_constructor": ('T: Final = MappingProxyType({"a": 1})\n', []),
    "c_side_effect_plain_def": ("def g(): ...\n", []),
    "c_side_effect_dataclass_call": (
        "from dataclasses import dataclass\n@dataclass(frozen=True)\nclass K: x: int = 1\n",
        [],
    ),
    "c_side_effect_dataclass_alias": ("import dataclasses as dc\n@dc.dataclass\nclass K: ...\n", []),
    "c_side_effect_typing_final": ("from typing import final\n@final\nclass K: pass\n", []),
    "c_side_effect_shadowed_write_receiver": (
        "import typing as t\ndef update():\n    import other as t\n    t.final = register\n@t.final\nclass K: pass\n",
        [],
    ),
    "c_side_effect_builtin_decorators": (
        "class K:\n"
        "    @staticmethod\n    def static(): ...\n"
        "    @classmethod\n    def factory(cls): ...\n"
        "    @property\n    def x(self): ...\n"
        "    @x.setter\n    def x(self, value): ...\n",
        [],
    ),
    "c_side_effect_contextmanager": ("from contextlib import contextmanager\n@contextmanager\ndef g(): yield\n", []),
    "c_side_effect_import_fallback": ("try:\n    import fast\nexcept ImportError:\n    fast = None\n", []),
    "c_side_effect_pass_and_ellipsis": ("class Empty: pass\nclass Stub: ...\n", []),
}


def c_side_effect_type_alias(tool, d):
    if not hasattr(ast, "TypeAlias"):
        pytest.skip("type statements require Python 3.12 or newer")
    return check_beta_addition(tool, d, change="type A = int\n", expected=[])


def c_side_effect_decorator_ref(tool, d):
    before = BETA_DEF + "from other import final as mark\n@mark\nclass Old: pass\n"
    after = BETA_DEF + "from typing import final as mark\n\n@mark\nclass New: pass\n"
    result = run(tool, *side_effect_repo(d, before, after), BETA_BOOKED)
    return side_effect_outcome(result, ["ClassDef (decorated) at line 5"])


def c_side_effect_decorator_origin(tool, d):
    before = BETA_DEF + "from typing import final\n@final\nclass Item: pass\n"
    after = before.replace("from typing import final", "from registry import final")
    result = run(tool, *side_effect_repo(d, before, after), BETA_BOOKED)
    return side_effect_outcome(result, ["ClassDef (decorated) at line 5"])


def c_side_effect_relative_decorator_origin(tool, d):
    before = BETA_DEF + "from .first import register\n@register\nclass Item: pass\n"
    repo, base, tip = side_effect_repo(d, before, before.replace(".first", ".second"))
    changed = run(tool, repo, base, tip, BETA_BOOKED)
    ok, detail = side_effect_outcome(changed, ["ClassDef (decorated) at line 5"] * 2)
    details = [detail]
    for equivalent in ("..core.first", "elspeth.core.first"):
        write(repo, BETA, before.replace(".first", equivalent))
        tip = commit(repo, "spell the original decorator import differently")
        unchanged = run(tool, repo, base, tip, BETA_BOOKED)
        unchanged_ok, unchanged_detail = side_effect_outcome(unchanged, [])
        ok = ok and unchanged_ok
        details.append(unchanged_detail)
    return ok, "\n".join(details)


def c_side_effect_unresolvable_star_import(tool, d):
    before = BETA_DEF + "from .first import *\n@register\nclass Item: pass\n"
    result = run(tool, *side_effect_repo(d, before, before.replace(".first", ".second")), BETA_BOOKED)
    return side_effect_outcome(result, ["unresolvable decorator register at line 4"])


def c_side_effect_unresolvable_alias_assignment(tool, d):
    before = BETA_DEF + "from .first import register as implementation\nregister = implementation\n@register\nclass Item: pass\n"
    result = run(tool, *side_effect_repo(d, before, before.replace(".first", ".second")), BETA_BOOKED)
    return side_effect_outcome(result, ["unresolvable decorator register at line 5"])


def c_side_effect_unresolvable_merge_base(tool, d):
    before = BETA_DEF + "from typing import final\nasync def factory(final):\n    @final('item')\n    class Item: pass\n"
    after = before.replace("    @final('item')\n", "")
    result = run(tool, *side_effect_repo(d, before, after), BETA_BOOKED)
    return side_effect_outcome(result, ["unresolvable decorator final('item') at line 5"])


def c_side_effect_pure_decorators_on_both_sides(tool, d):
    before = BETA_DEF + "from typing import final\ndef factory():\n    @final\n    class Item: pass\n"
    result = run(tool, *side_effect_repo(d, before, before + "# Touch the module.\n"), BETA_BOOKED)
    return side_effect_outcome(result, [])


def c_side_effect_written_receiver(tool, d):
    before = BETA_DEF + "import typing\ntyping.final = register\n"
    after = before + "@typing.final\nclass Item: pass\n"
    result = run(tool, *side_effect_repo(d, before, after), BETA_BOOKED)
    return side_effect_outcome(result, ["ClassDef (decorated) at line 6", "unresolvable decorator typing.final at line 5"])


def c_side_effect_written_module(tool, d):
    before = BETA_DEF + "import typing\nimport typing as t\nfrom typing import final as mark\ntyping.final = register\n"
    after = before + "@t.final\nclass Item: pass\n@mark\nclass Other: pass\n"
    result = run(tool, *side_effect_repo(d, before, after), BETA_BOOKED)
    return side_effect_outcome(
        result,
        [
            "ClassDef (decorated) at line 8",
            "ClassDef (decorated) at line 10",
            "unresolvable decorator t.final at line 7",
            "unresolvable decorator mark at line 9",
        ],
    )


def c_side_effect_removed(tool, d):
    result = run(tool, *side_effect_repo(d, BETA_DEF + BETA_CALL, BETA_DEF), BETA_BOOKED)
    return side_effect_outcome(result, ["Expr at line 3"])


def c_side_effect_moved(tool, d):
    result = run(tool, *side_effect_repo(d, BETA_DEF + BETA_CALL, BETA_DEF + "\n# Move the call.\n" + BETA_CALL), BETA_BOOKED)
    return side_effect_outcome(result, [])


def c_side_effect_deleted_module(tool, d):
    before = BETA_DEF + BETA_CALL + "def factory():\n    @register\n    def item(): pass\n"
    result = run(tool, *side_effect_repo(d, before, None), BETA_BOOKED)
    return side_effect_outcome(result, ["Expr at line 3", "unresolvable decorator register at line 5"])


def c_side_effect_multiset(tool, d):
    repo, base, tip = side_effect_repo(d, BETA_DEF + BETA_CALL * 2, BETA_DEF + "\n" + BETA_CALL + "register(g)\n")
    write(repo, BETA, "# The worktree is not an input.\n")
    result = run(tool, repo, base, tip, BETA_BOOKED)
    return side_effect_outcome(result, ["Expr at line 5", "Expr at line 4"])


def c_side_effect_definitions(tool, d):
    definitions = (
        '"""Beta fixtures."""\n'
        "from typing import TYPE_CHECKING\nimport typing\n"
        "if TYPE_CHECKING:\n    import decimal\nelse:\n    import math\n"
        "if typing.TYPE_CHECKING:\n    from pathlib import Path\n"
        "class Child(Parent): ...\nasync def helper(): ...\n"
        "pending: Thing\nLIMIT: int = -settings.limits.default + 2\n"
        "VALUES = {'tuple': (LIMIT,), 'list': [3], 'set': {4}}\n"
        "__all__ = ['f']\n__all__ += ['helper']\n"
        "a, [b, c] = make()\ndel a, b, c\npass\n...\n"
        "for item in values:\n    if item:\n        result = make()\nelse:\n    result = None\n"
        "while waiting:\n    waiting = ready()\nelse:\n    del waiting\n"
    )
    result = run(tool, *side_effect_repo(d, None, definitions + BETA_DEF), BETA_BOOKED)
    return side_effect_outcome(result, [])


RUNNER_TEXT = '[ $# -le "${MAXPATHS:-40}" ] || refuse "too many paths"\n'


def fixture_runner(d, config="MAXPATHS=60\n", script=RUNNER_TEXT):
    runner = d / "runner" / "run.sh"
    write(d, runner, script)
    if config is not None:
        write(d, runner.with_name("run.conf"), config)
    return runner


def write_leg(d, filename, entries):
    leg = d / filename
    write(d, leg, "\n  # leg entries\n" + "".join(f"{entry}\n" for entry in entries))
    return leg


def cap_control(tool, d, *, count, cap, origin="run.conf", config="MAXPATHS=60\n", node_ids=False, script=RUNNER_TEXT):
    repo = fixture_repo(d)
    runner = fixture_runner(d, config, script)
    if node_ids:
        entries = [f"{DIRECT}::test_direct[{index}]" for index in range(count)]
        selection = tuple(path for path in BOOKED if path != DIRECT)
    else:
        entries = [*BOOKED, *([INTEGRATION] * (count - len(BOOKED)))]
        selection = None
    leg = write_leg(d, "leg.txt", entries)
    result = run(tool, *repo, selection, legs=(leg,), runner=runner)
    over_cap = int(count > cap)
    lines = result.stdout.splitlines()
    flags = [line for line in lines if line.startswith("LEG-OVER-CAP ")]
    expected = [f"LEG-OVER-CAP {leg}: {count} paths > cap {cap}"] if over_cap else []
    return outcome(
        result,
        result.returncode == over_cap
        and f"RUNNER CAP: {cap} (from {origin})" in lines
        and flags == expected
        and legacy_summary(result.stdout).endswith(f", legs over cap {over_cap}"),
    )


def c_leg_over_cap(tool, d):
    return cap_control(tool, d, count=61, cap=60)


def c_leg_at_cap(tool, d):
    return cap_control(tool, d, count=60, cap=60)


def c_leg_runner_default(tool, d):
    config = "# use the runner default\nLABEL=example\n"
    return cap_control(tool, d, count=41, cap=40, origin="runner default", config=config)


def c_leg_last_override(tool, d):
    return cap_control(tool, d, count=50, cap=60, config="MAXPATHS=30\nMAXPATHS=60\n")


def c_leg_override_without_default(tool, d):
    return cap_control(tool, d, count=60, cap=60, script='[ $# -le "$MAXPATHS" ]\n')


def c_leg_node_ids(tool, d):
    return cap_control(tool, d, count=61, cap=60, node_ids=True)


def c_leg_selection_union(tool, d):
    repo = fixture_repo(d)
    runner = fixture_runner(d)
    write(d, "run.conf", "MAXPATHS=0\n")
    first = write_leg(d, "first.txt", DIRECT_BOOKED)
    second = write_leg(d, "second.txt", [PATCHER])
    result = run(tool, *repo, [PATCH_OBJECT], legs=(first, second), runner=runner)
    return outcome(result, result.returncode == 0 and "RUNNER CAP: 60 (from run.conf)" in result.stdout.splitlines())


def c_leg_per_call(tool, d):
    repo = fixture_repo(d)
    runner = fixture_runner(d)
    details = []
    for first_count, second_count in ((40, 40), (30, 61)):
        first = write_leg(d, "first.txt", [*BOOKED, *([INTEGRATION] * (first_count - len(BOOKED)))])
        second = write_leg(d, "second.txt", [INTEGRATION] * second_count)
        result = run(tool, *repo, None, legs=(first, second), runner=runner)
        flags = [line for line in result.stdout.splitlines() if line.startswith("LEG-OVER-CAP ")]
        expected = [f"LEG-OVER-CAP {second}: 61 paths > cap 60"] if second_count > 60 else []
        ok, detail = outcome(
            result,
            result.returncode == len(expected)
            and flags == expected
            and legacy_summary(result.stdout).endswith(f", legs over cap {len(expected)}"),
        )
        details.append(detail)
        if not ok:
            return False, "\n".join(details)
    return True, "\n".join(details)


def c_leg_over_cap_no_source_change(tool, d):
    repo, base, _ = fixture_repo(d)
    runner = fixture_runner(d)
    leg = write_leg(d, "leg.txt", [INTEGRATION] * 61)
    result = run(tool, repo, base, base, None, legs=(leg,), runner=runner)
    return outcome(
        result,
        result.returncode == 1
        and f"LEG-OVER-CAP {leg}: 61 paths > cap 60" in result.stdout.splitlines()
        and "no src modules touched" in result.stdout
        and legacy_summary(result.stdout).endswith(", legs over cap 1"),
    )


def c_leg_invalid_override(tool, d):
    repo = fixture_repo(d)
    leg = write_leg(d, "leg.txt", BOOKED)
    details = []
    for assignment in (
        "MAXPATHS=$X",
        "export MAXPATHS=60",
        'export "MAXPATHS=60"',
        'export "MAXPATHS"=10',
        'LABEL="unused MAXPATHS=60"',
        "LABEL=example # MAXPATHS=60",
        "# MAXPATHS=60",
        " MAXPATHS=60",
        "MAXPATHS+=60",
        "MAXPATHS==60",
        "MAXPATHS=60 # comment",
    ):
        runner = fixture_runner(d, f"MAXPATHS=50\n{assignment}\nMAXPATHS=60\n")
        result = run(tool, *repo, None, legs=(leg,), runner=runner)
        ok, detail = outcome(result, result.returncode == 3 and "run.conf:2: expected MAXPATHS=<digits>" in result.stderr)
        details.append(detail)
        if not ok:
            return False, "\n".join(details)
    return True, "\n".join(details)


def c_leg_missing_config(tool, d):
    repo = fixture_repo(d)
    runner = fixture_runner(d, None)
    leg = write_leg(d, "leg.txt", BOOKED)
    result = run(tool, *repo, None, legs=(leg,), runner=runner)
    return outcome(result, result.returncode == 3 and "cannot determine runner cap" in result.stderr and "run.conf" in result.stderr)


def c_leg_missing_runner(tool, d):
    repo = fixture_repo(d)
    runner = fixture_runner(d)
    runner.unlink()
    leg = write_leg(d, "leg.txt", BOOKED)
    result = run(tool, *repo, None, legs=(leg,), runner=runner)
    return outcome(result, result.returncode == 3 and "cannot determine runner cap" in result.stderr and runner.name in result.stderr)


def c_leg_non_utf8(tool, d):
    repo = fixture_repo(d)
    leg = write_leg(d, "leg.txt", BOOKED)
    details = []
    for filename, content in (("run.sh", RUNNER_TEXT), ("run.conf", "MAXPATHS=60\n")):
        runner = fixture_runner(d)
        runner.with_name(filename).write_bytes(content.encode("utf-8") + b"# \xff\n")
        result = run(tool, *repo, None, legs=(leg,), runner=runner)
        ok, detail = outcome(result, result.returncode == 3 and "cannot determine runner cap" in result.stderr)
        details.append(detail)
        if not ok:
            return False, "\n".join(details)
    return True, "\n".join(details)


def c_leg_repeated_raw_default(tool, d):
    script = "cat <<'TEXT'\n${MAXPATHS:-40} ${MAXPATHS:-40}\nTEXT\n"
    return cap_control(tool, d, count=40, cap=40, origin="runner default", config="", script=script)


def c_leg_runner_defaults(tool, d):
    repo = fixture_repo(d)
    leg = write_leg(d, "leg.txt", BOOKED)
    script = 'echo "${MAXPATHS:-40} ${MAXPATHS:-41}"\n'
    runner = fixture_runner(d, config="", script=script)
    conflicting = run(tool, *repo, None, legs=(leg,), runner=runner)
    runner = fixture_runner(d, config="", script='[ $# -le "$MAXPATHS" ]\n')
    absent = run(tool, *repo, None, legs=(leg,), runner=runner)
    runner = fixture_runner(d, script=script)
    overridden = run(tool, *repo, None, legs=(leg,), runner=runner)
    ok = (
        conflicting.returncode == absent.returncode == 3
        and "conflicting MAXPATHS defaults" in conflicting.stderr
        and "missing ${MAXPATHS:-N} default" in absent.stderr
        and overridden.returncode == 0
        and "RUNNER CAP: 60 (from run.conf)" in overridden.stdout.splitlines()
    )
    return ok, "\n".join(outcome(result, ok)[1] for result in (conflicting, absent, overridden))


def c_leg_without_runner(tool, d):
    repo = fixture_repo(d)
    leg = write_leg(d, "leg.txt", BOOKED)
    result = run(tool, *repo, None, legs=(leg,))
    return outcome(result, result.returncode == 2 and "--leg requires --runner" in result.stderr)


def src_route_repo(d, files, *, delete_leaf=False):
    repo = init_repo(d)
    leaf = "src/alpha/leaf.py"
    write(repo, "src/alpha/__init__.py", "")
    write(repo, leaf, "value = 1\n")
    write(repo, "src/alpha/mid.py", "from . import leaf\n")
    write(repo, INTEGRATION, "def test_integration(): pass\n")
    for path, content in files.items():
        write(repo, path, content)
    base = commit(repo, "add alpha routes")
    if delete_leaf:
        git(repo, "rm", "--", leaf)
    else:
        write(repo, leaf, "value = 2\n")
    return repo, base, commit(repo, "change alpha leaf")


def c_src_route_one_hop(tool, d):
    test = "tests/unit/test_mid.py"
    repo = src_route_repo(d, {test: "import alpha.mid\n"})
    missing = run(tool, *repo)
    booked = run(tool, *repo, (test,))
    entry = f"{test} hops=1 carrier=alpha.mid route={test} -> alpha.mid -> alpha.leaf"
    ok = section(missing.stdout, "SRC-ROUTE") == [
        "SRC-ROUTE: 1 (hops=1 1, deeper 0)",
        "  CARRIER alpha.mid: 1 tests, 1 missing",
        f"  MISSING {entry}",
        "  AREA tests/unit: 1 total, 1 missing",
    ] and section(booked.stdout, "SRC-ROUTE") == [
        "SRC-ROUTE: 1 (hops=1 1, deeper 0)",
        "  CARRIER alpha.mid: 1 tests, 0 missing",
        f"  {entry}",
        "  AREA tests/unit: 1 total, 0 missing",
    ]
    return ok, "\n".join(outcome(result, ok)[1] for result in (missing, booked))


def c_src_route_second_root(tool, d):
    test = "tests/unit/test_beta_mid.py"
    files = {
        test: "import beta.mid\n",
        "elspeth-lints/src/beta/__init__.py": "",
        "elspeth-lints/src/beta/mid.py": "import alpha.leaf\n",
    }
    result = run(tool, *src_route_repo(d, files))
    entry = f"  MISSING {test} hops=1 carrier=beta.mid route={test} -> beta.mid -> alpha.leaf"
    return outcome(result, result.returncode == 0 and entry in section(result.stdout, "SRC-ROUTE"))


def c_src_route_deeper(tool, d):
    test = "tests/unit/test_a.py"
    files = {
        test: "import alpha.a\n",
        "src/alpha/a.py": "from . import c, b\n",
        "src/alpha/b.py": "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from . import leaf\n",
        "src/alpha/c.py": "def load():\n    from . import leaf\n",
    }
    result = run(tool, *src_route_repo(d, files, delete_leaf=True))
    return outcome(
        result,
        "  DELETED src/alpha/leaf.py" in result.stdout.splitlines()
        and section(result.stdout, "SRC-ROUTE")
        == [
            "SRC-ROUTE: 1 (hops=1 0, deeper 1)",
            "  CARRIER alpha.a: 1 tests, 1 missing",
            f"  MISSING {test} hops=2 carrier=alpha.a route={test} -> alpha.a -> alpha.b -> alpha.leaf",
            "  AREA tests/unit: 1 total, 1 missing",
        ],
    )


def c_src_route_sibling(tool, d):
    positive = "tests/unit/test_mid.py"
    negative = "tests/unit/test_gamma.py"
    files = {
        positive: "import alpha.mid\n",
        negative: "import alpha.gamma\n",
        "src/alpha/gamma.py": "value = 1\n",
    }
    result = run(tool, *src_route_repo(d, files))
    entries = section(result.stdout, "SRC-ROUTE")
    return outcome(result, any(positive in line for line in entries) and all(negative not in line for line in entries))


def c_src_route_cycle(tool, d):
    mid_test = "tests/unit/test_mid.py"
    other_test = "tests/unit/test_other.py"
    files = {
        mid_test: "import alpha.mid\n",
        other_test: "import alpha.other\n",
        "src/alpha/mid.py": "from . import other, leaf\n",
        "src/alpha/other.py": "from . import mid\n",
    }
    repo = src_route_repo(d, files)
    try:
        result = run(tool, *repo, timeout=30)
    except subprocess.TimeoutExpired:
        return False, "booking_check did not finish scanning the source cycle"
    return outcome(
        result,
        result.returncode == 0
        and section(result.stdout, "SRC-ROUTE")
        == [
            "SRC-ROUTE: 2 (hops=1 1, deeper 1)",
            "  CARRIER alpha.mid: 1 tests, 1 missing",
            "  CARRIER alpha.other: 1 tests, 1 missing",
            f"  MISSING {mid_test} hops=1 carrier=alpha.mid route={mid_test} -> alpha.mid -> alpha.leaf",
            f"  MISSING {other_test} hops=2 carrier=alpha.other route={other_test} -> alpha.other -> alpha.mid -> alpha.leaf",
            "  AREA tests/unit: 2 total, 2 missing",
        ],
    )


def c_src_route_test_helper(tool, d):
    test = "tests/unit/test_mid.py"
    implicit = "tests/beta/test_mid.py"
    files = {
        test: "import tests.unit.helper\n",
        "tests/unit/helper.py": "import alpha.mid\n",
        implicit: "def test_mid(): pass\n",
        "tests/beta/__init__.py": "import alpha.mid\n",
    }
    result = run(tool, *src_route_repo(d, files))
    entries = section(result.stdout, "SRC-ROUTE")
    explicit_entry = f"  MISSING {test} hops=2 carrier=alpha.mid route={test} -> tests.unit.helper -> alpha.mid -> alpha.leaf"
    implicit_entry = f"  MISSING {implicit} hops=2 carrier=alpha.mid route={implicit} -> tests.beta -> alpha.mid -> alpha.leaf"
    return outcome(result, explicit_entry in entries and implicit_entry in entries)


def c_src_route_conftest(tool, d):
    conftest = "tests/unit/conftest.py"
    test = "tests/unit/test_beta.py"
    repo = src_route_repo(
        d,
        {
            conftest: "import alpha.mid\n",
            test: "def test_beta(): pass\n",
            "tests/unit/test_gamma.py": "def test_gamma(): pass\n",
        },
    )
    missing = run(tool, *repo)
    booked = run(tool, *repo, (test,))
    entry = f"CONFTEST {conftest} hops=1 carrier=alpha.mid route={conftest} -> alpha.mid -> alpha.leaf"
    ok = section(missing.stdout, "SRC-ROUTE") == [
        "SRC-ROUTE: 1 (hops=1 1, deeper 0)",
        "  CARRIER alpha.mid: 0 tests, 0 missing",
        f"  MISSING {entry}",
        "  AREA tests/unit: 1 total, 1 missing",
    ] and section(booked.stdout, "SRC-ROUTE") == [
        "SRC-ROUTE: 1 (hops=1 1, deeper 0)",
        "  CARRIER alpha.mid: 0 tests, 0 missing",
        f"  {entry}",
        "  AREA tests/unit: 1 total, 0 missing",
    ]
    return ok, "\n".join(outcome(result, ok)[1] for result in (missing, booked))


def c_src_route_conftest_precedence(tool, d):
    conftest = "tests/unit/conftest.py"
    test = "tests/unit/test_mid.py"
    files = {
        conftest: 'from unittest.mock import patch\nimport alpha.mid\npatch("alpha.leaf.value")\n',
        test: "import alpha.mid\n",
    }
    result = run(tool, *src_route_repo(d, files))
    entries = section(result.stdout, "SRC-ROUTE")
    return outcome(
        result,
        result.returncode == 0
        and f"  MISSING {conftest} -> alpha.leaf (governs tests/unit/)" in section(result.stdout, "CONFTEST")
        and all(conftest not in line for line in entries)
        and f"  MISSING {test} hops=1 carrier=alpha.mid route={test} -> alpha.mid -> alpha.leaf" in entries,
    )


def c_src_route_precedence(tool, d):
    direct = "tests/unit/test_direct_beta.py"
    package = "tests/unit/test_package_beta.py"
    patch = "tests/unit/test_mid_patch.py"
    one_hop = "tests/unit/test_mid_helper.py"
    files = {
        "src/beta/__init__.py": "from alpha.leaf import value as public\n",
        direct: "from beta import public\n",
        package: "import beta\n",
        patch: 'import alpha.mid\npatch("alpha.leaf.value")\n',
        one_hop: "import alpha.mid\nimport tests.unit.helper\n",
        "tests/unit/helper.py": "import alpha.leaf\n",
    }
    result = run(tool, *src_route_repo(d, files))
    return outcome(
        result,
        f"  MISSING {direct} -> alpha.leaf" in section(result.stdout, "DIRECT")
        and f"  MISSING {package} -> src/beta/__init__.py -> alpha.leaf" in section(result.stdout, "PACKAGE-EXEC")
        and f"  MISSING {patch}:2 patches 'alpha.leaf.value' -> alpha.leaf" in section(result.stdout, "PATCH-TARGET")
        and f"  MISSING {one_hop} -> tests/unit/helper.py -> alpha.leaf" in section(result.stdout, "ONE-HOP")
        and section(result.stdout, "SRC-ROUTE") == ["SRC-ROUTE: 0 (hops=1 0, deeper 0)"],
    )


def c_src_route_size(tool, d):
    paths = [f"tests/unit/test_mid_{index:03d}.py" for index in range(201)]
    result = run(tool, *src_route_repo(d, dict.fromkeys(paths, "import alpha.mid\n")))
    entries = section(result.stdout, "SRC-ROUTE")
    routes = [line for line in entries if line.startswith("  MISSING tests/")]
    return outcome(
        result,
        f"SRC-ROUTE SIZE WARNING: {len(paths)} files; carriers: alpha.mid {len(paths)}" in result.stdout.splitlines()
        and f"  CARRIER alpha.mid: {len(paths)} tests, {len(paths)} missing" in entries
        and len(routes) == len(paths)
        and routes == [f"  MISSING {path} hops=1 carrier=alpha.mid route={path} -> alpha.mid -> alpha.leaf" for path in paths],
    )


def c_src_route_summary(tool, d):
    booked = "tests/unit/test_booked.py"
    files = {
        "tests/unit/test_mid.py": "import alpha.mid\n",
        "tests/unit/test_other.py": "import alpha.other\n",
        booked: "import alpha.mid\n",
        "src/alpha/other.py": "from . import mid\n",
    }
    repo, base, tip = src_route_repo(d, files)
    routed = run(tool, repo, base, tip, (booked,))
    untouched = run(tool, repo, tip, tip)
    ok = (
        routed.returncode == 0
        and untouched.returncode == 4
        and not section(untouched.stdout, "SRC-ROUTE")
        and routed.stdout.rstrip().endswith(", src-route missing 2 (hops=1 1, deeper 1)")
        and untouched.stdout.rstrip().endswith(", src-route missing 0 (hops=1 0, deeper 0)")
        and all(SUMMARY.fullmatch(legacy_summary(result.stdout.splitlines()[-1])) for result in (routed, untouched))
    )
    return ok, "\n".join(outcome(result, ok)[1] for result in (routed, untouched))


def c_src_route_report_only(tool, d):
    test = "tests/unit/test_mid.py"
    result = run(tool, *src_route_repo(d, {test: "import alpha.mid\n"}))
    entry = f"  MISSING {test} hops=1 carrier=alpha.mid route={test} -> alpha.mid -> alpha.leaf"
    return outcome(
        result,
        result.returncode == 0
        and entry in section(result.stdout, "SRC-ROUTE")
        and section(result.stdout, "AST TEST COUNTS") == ["AST TEST COUNTS: 0"],
    )


CONTROLS = {
    control.__name__: control
    for control in (
        c_direct,
        c_from_package,
        c_decoy,
        c_all_direct_booked,
        c_package_form_missing,
        c_patch_target,
        c_patch_decoy,
        c_patch_prefix,
        c_missing_patcher,
        c_direct_also_patches,
        c_one_hop,
        c_conftest,
        c_unparseable,
        c_bad_ref,
        c_nothing_touched,
        c_merge_base,
        c_node_ids,
        c_reads_tip_objects,
        c_relative_import,
        c_deleted_module,
        c_renamed_module,
        c_lints_root,
        c_parent_packages,
        c_alias_and_star_imports,
        c_nested_import,
        c_wider_patch_forms,
        c_helper_and_conftest_patches,
        c_implicit_initializers,
        c_relative_same_package,
        c_empty_selection,
        c_malformed_node_ids,
        c_control_characters,
        c_not_at_tip,
        c_symlink,
        c_source_initializer_symlink,
        c_test_directory_symlink,
        c_no_test_files,
        c_nested_test_classes,
        c_collect,
        c_booked_importers_printed,
        c_reexport,
        c_reexport_chain,
        c_reexport_intermediate_package,
        c_reexport_multiple_bindings,
        c_untouched_name,
        c_package_exec_information,
        c_star_initializer,
        c_undecidable_without_touch_route,
        c_assignment_reexport,
        c_backlog_b1,
        c_backlog_b2,
        c_backlog_b3,
        c_backlog_b3_bound_or_submodule,
        c_backlog_near_misses,
        c_assignment_call_is_not_reexport,
        c_lazy_exports,
        c_lazy_submodules,
        c_module_reexports,
        c_unaliased_module_reexports,
        c_shadowing_submodule,
        c_reexport_cycle,
        c_reexport_step_limit,
        c_package_exec_side_effect,
        c_package_exec_promotion_scope,
        c_side_effect_type_alias,
        c_side_effect_decorator_ref,
        c_side_effect_decorator_origin,
        c_side_effect_relative_decorator_origin,
        c_side_effect_unresolvable_star_import,
        c_side_effect_unresolvable_alias_assignment,
        c_side_effect_unresolvable_merge_base,
        c_side_effect_pure_decorators_on_both_sides,
        c_side_effect_written_receiver,
        c_side_effect_written_module,
        c_side_effect_removed,
        c_side_effect_moved,
        c_side_effect_deleted_module,
        c_side_effect_multiset,
        c_side_effect_definitions,
        c_leg_over_cap,
        c_leg_at_cap,
        c_leg_runner_default,
        c_leg_last_override,
        c_leg_override_without_default,
        c_leg_node_ids,
        c_leg_selection_union,
        c_leg_per_call,
        c_leg_over_cap_no_source_change,
        c_leg_invalid_override,
        c_leg_missing_config,
        c_leg_missing_runner,
        c_leg_non_utf8,
        c_leg_repeated_raw_default,
        c_leg_runner_defaults,
        c_leg_without_runner,
        c_src_route_one_hop,
        c_src_route_second_root,
        c_src_route_deeper,
        c_src_route_sibling,
        c_src_route_cycle,
        c_src_route_test_helper,
        c_src_route_conftest,
        c_src_route_conftest_precedence,
        c_src_route_precedence,
        c_src_route_size,
        c_src_route_summary,
        c_src_route_report_only,
    )
}
CONTROLS.update(
    {name: partial(check_beta_addition, change=change, expected=expected) for name, (change, expected) in BETA_ADDITIONS.items()}
)

MUTANTS = [
    (
        "drop from-package imports",
        '            names.update(f"{module}.{alias.name}" for alias in aliases if alias.name != "*")',
        "            pass",
        "c_from_package",
    ),
    (
        "read the working tree",
        '        source = git(repo, "show", f"{tip}:{path}")',
        "        source = (repo / path).read_bytes()",
        "c_reads_tip_objects",
    ),
    (
        "one-hop changes the exit code",
        "    return int(bool(missing_direct or missing_patch_targets or missing_blocking or legs_over_cap))",
        "    return int(bool(missing_direct or missing_patch_targets or missing_blocking or legs_over_cap or missing_one_hop))",
        "c_one_hop",
    ),
    (
        "skip unparseable files silently",
        "        unparseable[path] = str(exc)",
        "        pass",
        "c_unparseable",
    ),
    ("two-dot diff", "{base}...{tip}", "{base}..{tip}", "c_merge_base"),
    ("nothing to check passes", "return 1 if legs_over_cap else 4", "return 1 if legs_over_cap else 0", "c_nothing_touched"),
    (
        "drop relative import resolution",
        "            module = from_import_module(node, package)",
        "            module = node.module if not node.level else None",
        "c_relative_import",
    ),
    (
        "search patch targets as text",
        "        hits = find_patch_hits(tree, touched)",
        "        hits = [(1, module, module) for module in sorted(touched) if os.fsencode(module) in source]",
        "c_patch_decoy",
    ),
    (
        "patch-target misses do not change the exit code",
        "    return int(bool(missing_direct or missing_patch_targets or missing_blocking or legs_over_cap))",
        "    return int(bool(missing_direct or missing_blocking or legs_over_cap))",
        "c_missing_patcher",
    ),
    (
        "patch targets match a plain prefix",
        'target.value.startswith(module + ".")',
        "target.value.startswith(module)",
        "c_patch_prefix",
    ),
    (
        "test basenames require a prefix",
        'return fnmatchcase(name, "test_*.py") or fnmatchcase(name, "*_test.py")',
        'return fnmatchcase(name, "test_*.py")',
        "c_direct",
    ),
    (
        "setattr and delattr require the monkeypatch receiver name",
        'or callee.attr in {"setattr", "delattr"}',
        'or (callee.attr in {"setattr", "delattr"} and isinstance(receiver, ast.Name) and receiver.id == "monkeypatch")',
        "c_patch_target",
    ),
    (
        "deleted modules do not match",
        "return sources, sources.keys() - present",
        "return {path: sources[path] for path in sources.keys() & present}, set()",
        "c_deleted_module",
    ),
    ("recognize renames in the diff", '"--no-renames"', '"--find-renames"', "c_renamed_module"),
    ("omit the lints root", '("src/", "elspeth-lints/src/")', '("src/",)', "c_lints_root"),
    ("skip parent packages", 'name = name.rpartition(".")[0]', 'name = ""', "c_parent_packages"),
    (
        "use the local alias as the module name",
        "names.update(alias.name for alias in aliases)",
        "names.update(alias.asname or alias.name for alias in aliases)",
        "c_alias_and_star_imports",
    ),
    (
        "skip star imports",
        "        else:\n            names.add(module)",
        '        elif all(alias.name != "*" for alias in aliases):\n            names.add(module)',
        "c_alias_and_star_imports",
    ),
    (
        "scan module-level imports only",
        "[node for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))]",
        "[node for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom))]",
        "c_nested_import",
    ),
    (
        "patch.object and patch.multiple require a name receiver",
        '                        or (isinstance(receiver, ast.Attribute) and receiver.attr == "patch")\n',
        "",
        "c_wider_patch_forms",
    ),
    ("skip delattr", 'or callee.attr in {"setattr", "delattr"}', 'or callee.attr == "setattr"', "c_wider_patch_forms"),
    (
        "ignore keyword targets",
        'node.args[:1] + [keyword.value for keyword in node.keywords if keyword.arg == "target"]',
        "node.args[:1]",
        "c_wider_patch_forms",
    ),
    ("skip patch.multiple", 'callee.attr in {"object", "multiple"}', 'callee.attr == "object"', "c_wider_patch_forms"),
    (
        "ignore patch aliases",
        '            patch_names.update(alias.asname for alias in node.names if alias.name == "patch" and alias.asname)',
        "            pass",
        "c_wider_patch_forms",
    ),
    (
        "scan patches in test files only",
        "hits = find_patch_hits(tree, touched)",
        "hits = find_patch_hits(tree, touched) if is_test_file(path) else []",
        "c_helper_and_conftest_patches",
    ),
    ("ignore implicit initializers", "via.add(initializer)", "pass", "c_implicit_initializers"),
    (
        "skip relative imports with one dot",
        "            module = from_import_module(node, package)",
        "            module = from_import_module(node, package) if node.level != 1 else None",
        "c_relative_same_package",
    ),
    ("allow empty selections", "    if not selected:\n", "    if False:\n", "c_empty_selection"),
    (
        "validate only the entire node suffix",
        "or any(not part.strip() for part in node_parts)",
        'or (node_parts and not "::".join(node_parts))',
        "c_malformed_node_ids",
    ),
    (
        "check control characters only in the test path",
        "or any(ord(character) < 32 or ord(character) == 127 for character in line)",
        "or any(ord(character) < 32 or ord(character) == 127 for character in file)",
        "c_control_characters",
    ),
    ("hide selections absent at tip", '        print(f"NOT-AT-TIP {path}")', "        pass", "c_not_at_tip"),
    ("scan symlinks like ordinary files", 'mode == b"120000"', 'mode == b"100000"', "c_symlink"),
    (
        "refuse symlinks only under tests",
        'mode == b"120000"',
        'mode == b"120000" and path.startswith("tests/")',
        "c_source_initializer_symlink",
    ),
    ("refuse only Python symlinks", 'mode == b"120000"', 'mode == b"120000" and path.endswith(".py")', "c_test_directory_symlink"),
    ("count helpers as test files", "if not any(is_test_file(path) for path in paths):", "if not paths:", "c_no_test_files"),
    (
        "count only top-level test classes",
        'elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):',
        'elif isinstance(tree, ast.Module) and isinstance(node, ast.ClassDef) and node.name.startswith("Test"):',
        "c_nested_test_classes",
    ),
    ("collect without marker filters", "[*command, *marker_args, *paths]", "[*command, *paths]", "c_collect"),
    (
        "hide booked importers",
        "for path in sorted(entries):",
        "for path in sorted(missing | also_patches.keys()):",
        "c_booked_importers_printed",
    ),
    ("drop re-exports", "reexports[path] = reexport_hits", "pass", "c_reexport"),
    (
        "stop after the first re-export link",
        "            follow(start, next_module, next_symbol, seen | {key}, line)",
        "            pass",
        "c_reexport_chain",
    ),
    (
        "keep only the last re-export binding",
        "        names = defaultdict(set)\n        for module, aliases, line in statements:",
        "        class LastBinding(set):\n"
        "            def add(self, binding):\n"
        "                self.clear()\n"
        "                super().add(binding)\n\n"
        "        names = defaultdict(LastBinding)\n"
        "        for module, aliases, line in statements:",
        "c_reexport_multiple_bindings",
    ),
    (
        "count only the final re-export module",
        "        origins[start].add(module)\n        if symbol is None or symbol not in bindings.get(module, {}):\n            return",
        "        if symbol is None or symbol not in bindings.get(module, {}):\n            origins[start].add(module)\n            return",
        "c_reexport_intermediate_package",
    ),
    (
        "every re-export is touched",
        "touched.intersection(origins.get((module, alias.name), ()))",
        "origins.get((module, alias.name), ())",
        "c_untouched_name",
    ),
    (
        "package-exec changes the exit code",
        "    return int(bool(missing_direct or missing_patch_targets or missing_blocking or legs_over_cap))",
        "    return int(bool(missing_direct or missing_patch_targets or missing_package_exec or legs_over_cap))",
        "c_package_exec_information",
    ),
    (
        "bind aliased module imports only",
        "                    names[name].add((alias.name if alias.asname else name, None, line))",
        "                    if alias.asname:\n                        names[name].add((alias.name, None, line))",
        "c_unaliased_module_reexports",
    ),
    (
        "ignore star imports in package initializers",
        '                undecidable[package].add((node.lineno, "star import"))',
        "                pass",
        "c_star_initializer",
    ),
    (
        "ignore assignment re-exports",
        '                    undecidable[package].add((stmt.lineno, "re-export by assignment"))',
        "                    pass",
        "c_assignment_reexport",
    ),
    (
        "flag assignments that reference any imported name",
        "                if isinstance(value, ast.Name) and value.id in names:",
        "                if stmt.value is not None and any(\n"
        "                    isinstance(part, ast.Name) and part.id in names for part in ast.walk(stmt.value)\n"
        "                ):",
        "c_assignment_call_is_not_reexport",
    ),
    (
        "allow unbound lazy imports",
        "                        unbound_lazy[path].add((module, alias.name))",
        "                        pass",
        "c_lazy_exports",
    ),
    (
        "flag existing submodules as unbound lazy names",
        ' and f"{module}.{alias.name}" not in tip_modules:',
        ":",
        "c_lazy_submodules",
    ),
    (
        "resolve shadowing submodules as ordinary imports",
        '                        undecidable[package].add((line, f"shadowing submodule {submodule}"))\n                        continue',
        "                        pass",
        "c_shadowing_submodule",
    ),
    (
        "keep cycle origins without marking the package undecidable",
        '            undecidable[package].add((line, f"re-export {name} hits {reason}"))',
        '            if reason != "cycle":\n                undecidable[package].add((line, f"re-export {name} hits {reason}"))',
        "c_reexport_cycle",
    ),
    ("follow 21 re-export steps", "len(seen) >= 20", "len(seen) >= 21", "c_reexport_step_limit"),
    (
        "ignore undecidable packages beyond the first initializer",
        "            pending.extend((importer, cause) for importer in importers[package])",
        "            pass",
        "c_star_initializer",
    ),
    (
        "require recorded reach for undecidable packages",
        "    pending = [(package, package) for package in undecidable]",
        "    pending = [(package, package) for package in undecidable if reached[package] or package in touched]",
        "c_undecidable_without_touch_route",
    ),
    (
        "promote only routes to side effects",
        "        if causes or any(executing[package] & side_effects for package in route_packages):",
        "        if any(executing[package] & side_effects for package in route_packages):",
        "c_star_initializer",
    ),
    (
        "disable package-exec promotion",
        '            blocking[path] = "BLOCKING" + "".join(f" (undecidable {cause})" for cause in sorted(causes)) + " "',
        "            pass",
        "c_package_exec_side_effect",
    ),
    (
        "treat every change as a definition",
        "nodes[len(other.get(identity, ())) :] if not is_definition\n",
        "nodes[len(other.get(identity, ())) :] if False\n",
        "c_package_exec_side_effect",
    ),
    (
        "match decorators by bare name",
        "            return self.resolve_name(decorator.id, class_bindings, class_names)",
        '            return next((origin for origin in PURE_DECORATORS if origin.rsplit(".", 1)[-1] == decorator.id), None)',
        "c_side_effect_local_final",
    ),
    (
        "ignore rebinding after import",
        "                self.module_bindings[name] = None if name in self.module_bindings else origin",
        "                self.module_bindings.setdefault(name, origin)",
        "c_side_effect_rebound_import",
    ),
    (
        "treat assignment from a call as a side effect",
        "            return all(is_name_target(target) for target in stmt.targets)",
        "            return (\n"
        "                not (isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Call))\n"
        "                and all(is_name_target(target) for target in stmt.targets)\n"
        "            )",
        "c_side_effect_call_assignment",
    ),
    (
        "treat subscript targets as definitions",
        "    if isinstance(target, ast.Name):",
        "    if isinstance(target, (ast.Name, ast.Subscript)):",
        "c_side_effect_subscript",
    ),
    (
        "skip class bodies",
        '                return pure and body_is_pure and all(keyword.arg != "metaclass" for keyword in stmt.keywords)',
        '                return pure and all(keyword.arg != "metaclass" for keyword in stmt.keywords)',
        "c_side_effect_class_body",
    ),
    (
        "accept property accessors on any name",
        '            if decorator.attr in {"setter", "getter", "deleter"} and class_bindings.get(receiver) is PROPERTY_MEMBER:',
        '            if decorator.attr in {"setter", "getter", "deleter"}:',
        "c_side_effect_fake_setter",
    ),
    (
        "compare statement locations",
        "statements[ast.dump(stmt), origins].append((stmt, is_definition))",
        "statements[ast.dump(stmt, include_attributes=True), origins].append((stmt, is_definition))",
        "c_side_effect_moved",
    ),
    (
        "compare decorated statements without their origins",
        "statements[ast.dump(stmt), origins].append((stmt, is_definition))",
        "statements[ast.dump(stmt)].append((stmt, is_definition))",
        "c_side_effect_decorator_origin",
    ),
    (
        "leave relative decorator imports unresolved",
        "        module = from_import_module(node, package)\n        for alias in node.names:",
        "        module = node.module if not node.level else None\n        for alias in node.names:",
        "c_side_effect_relative_decorator_origin",
    ),
    (
        "report unresolvable decorators at TIP only",
        "        for line, expression in sorted(unresolved_before | unresolved_after):",
        "        for line, expression in sorted(unresolved_after):",
        "c_side_effect_unresolvable_merge_base",
    ),
    (
        "trust imported decorator receivers after attribute writes",
        '                if isinstance(origin, str) and origin.rpartition(".")[0] in self.written_modules:',
        "                if False:",
        "c_side_effect_written_receiver",
    ),
    (
        "invalidate decorators by written receiver name",
        '                if isinstance(origin, str) and origin.rpartition(".")[0] in self.written_modules:',
        "                callee = decorator.func if isinstance(decorator, ast.Call) else decorator\n"
        "                receiver = callee.value if isinstance(callee, ast.Attribute) else callee\n"
        "                if isinstance(receiver, ast.Name) and any(name == receiver.id for name, _ in self.written_imports):",
        "c_side_effect_written_module",
    ),
    (
        "allow attribute for-targets",
        "        if isinstance(stmt, FOR_STATEMENTS) and not is_name_target(stmt.target):",
        "        if False:",
        "c_side_effect_for_target",
    ),
    (
        "allow decorated definitions in a loop body",
        "        if isinstance(stmt, LOOP_STATEMENTS) and any(\n"
        "            isinstance(node, DECORATED_STATEMENTS) and node.decorator_list for member in stmt.body for node in ast.walk(member)\n"
        "        ):",
        "        if False:",
        "c_side_effect_decorated_loop",
    ),
    (
        "hard-code the runner cap",
        "    return cap, origin",
        "    return 60, origin",
        "c_leg_runner_default",
    ),
    (
        "use the first cap override",
        "                    cap = int(match[1])",
        '                    if origin == "runner default":\n                        cap = int(match[1])',
        "c_leg_last_override",
    ),
    (
        "fold node IDs before counting leg arguments",
        "        count = len(entries)",
        "        count = len(set(entries))",
        "c_leg_node_ids",
    ),
    ("sum all legs for the runner cap", "count = len(entries)", "count = sum(len(items) for _, items in legs)", "c_leg_per_call"),
    ("ignore the cap when there are no source changes", "return 1 if legs_over_cap else 4", "return 4", "c_leg_over_cap_no_source_change"),
    (
        "refuse only malformed bare cap overrides",
        'elif "MAXPATHS" in line:',
        'elif line.startswith("MAXPATHS="):',
        "c_leg_invalid_override",
    ),
    (
        "assume a cap when a runner input is missing",
        "    except (OSError, ValueError, RunnerCapError) as exc:",
        '    except FileNotFoundError:\n        return 40, "runner default"\n    except (OSError, ValueError, RunnerCapError) as exc:',
        "c_leg_missing_runner",
    ),
    (
        "replace undecodable bytes in the runner",
        'runner.read_text(encoding="utf-8")',
        'runner.read_text(encoding="utf-8", errors="replace")',
        "c_leg_non_utf8",
    ),
    (
        "replace undecodable bytes in run.conf",
        'with config.open(encoding="utf-8", newline="\\n") as lines:',
        'with config.open(encoding="utf-8", errors="replace", newline="\\n") as lines:',
        "c_leg_non_utf8",
    ),
    (
        "ignore backlog shapes in the booking exit code",
        "    backlog_incomplete = backlog_count > 0",
        "    backlog_incomplete = False",
        "c_alias_and_star_imports",
    ),
    (
        "count only top-level imports as lazy name bindings",
        "            lazy_bindings[package] = imported_names",
        "            top_level = ast.Module(\n"
        "                body=[stmt for stmt in tree.body if isinstance(stmt, (ast.Import, ast.ImportFrom))], type_ignores=[]\n"
        "            )\n"
        "            lazy_bindings[package] = import_binding_names(import_statements(top_level, relative))",
        "c_backlog_b3_bound_or_submodule",
    ),
    (
        "flag top-level aliases as conditional re-exports",
        "        if inside_block and isinstance(node, (ast.Assign, ast.AnnAssign)):",
        "        if (inside_block or node in tree.body) and isinstance(node, (ast.Assign, ast.AnnAssign)):",
        "c_assignment_reexport",
    ),
    (
        "drop all source graph edges",
        "            source_imports[package] = imported_modules(statements)",
        "            source_imports[package] = set()",
        "c_src_route_one_hop",
    ),
    (
        "drop non-initializer source edges",
        "            source_imports[package] = imported_modules(statements)",
        "            source_imports[package] = imported_modules(statements) if is_initializer else set()",
        "c_src_route_one_hop",
    ),
    (
        "drop source graph edges from the second root",
        "        if source_imports is not None and modules[package][0] == path:",
        "        if source_imports is not None and path.startswith(SOURCE_ROOTS[0]) and modules[package][0] == path:",
        "c_src_route_second_root",
    ),
    (
        "count the terminal module as a hop",
        "        hops = distances[module] - 1",
        "        hops = distances[module]",
        "c_src_route_deeper",
    ),
    (
        "pick the last source carrier",
        "for name in route[:-1] if name in source_imports",
        "for name in reversed(route[:-1]) if name in source_imports",
        "c_src_route_deeper",
    ),
    (
        "expand routed conftests to directory tests",
        "            entries[path] = hops, carrier, route",
        "            entries[path] = hops, carrier, route\n"
        '            if path.endswith("/conftest.py"):\n'
        '                directory = path.rsplit("/", 1)[0] + "/"\n'
        "                for test in test_imports:\n"
        "                    if test.startswith(directory) and is_test_file(test):\n"
        "                        entries[test] = hops, carrier, route",
        "c_src_route_conftest",
    ),
    (
        "suppress the source route size warning",
        "    if len(entries) > SRC_ROUTE_WARN:",
        "    if False:",
        "c_src_route_size",
    ),
    (
        "ignore source route precedence",
        "if path in excluded or module not in parents:",
        "if module not in parents:",
        "c_src_route_precedence",
    ),
    (
        "ignore conftest precedence for source routes",
        "    excluded = direct.keys() | one_hop.keys() | conftests.keys() | patch_targets.keys() | package_exec.keys()",
        "    excluded = direct.keys() | one_hop.keys() | patch_targets.keys() | package_exec.keys()",
        "c_src_route_conftest_precedence",
    ),
    (
        "drop the source route summary field",
        "{src_route_suffix}{suffix}",
        "{suffix}",
        "c_src_route_summary",
    ),
    (
        "treat source siblings as interchangeable",
        "        for dependency in dependencies:\n            importers[dependency].add(module)",
        '        packages = {name.rpartition(".")[0] for name in dependencies & source_imports.keys()}\n'
        "        dependencies.update(\n"
        '            name for name in source_imports.keys() - touched if name.rpartition(".")[0] in packages\n'
        "        )\n"
        "        for dependency in dependencies:\n"
        "            importers[dependency].add(module)",
        "c_src_route_sibling",
    ),
    (
        "source route misses change the exit code",
        "    return int(bool(missing_direct or missing_patch_targets or missing_blocking or legs_over_cap))",
        "    return int(bool(missing_direct or missing_patch_targets or missing_blocking or legs_over_cap or any(src_route_missing)))",
        "c_src_route_report_only",
    ),
]


@pytest.mark.parametrize("name", sorted(CONTROLS))
def test_control_passes_on_the_tool(name, tmp_path):
    ok, detail = CONTROLS[name](TOOL, tmp_path)
    assert ok, detail


@pytest.mark.parametrize("label,old,new,control", MUTANTS, ids=[mutant[0] for mutant in MUTANTS])
def test_mutant_is_caught(label, old, new, control, tmp_path):
    source = TOOL.read_text(encoding="utf-8")
    assert source.count(old) == 1, f"mutation {label!r} must apply exactly once, applies {source.count(old)}x"
    mutant = tmp_path / "booking_check.py"
    mutant.write_text(source.replace(old, new), encoding="utf-8")
    sanity = tmp_path / "sanity"
    sanity.mkdir()
    repo = fixture_repo(sanity)
    runner = fixture_runner(sanity)
    leg = write_leg(sanity, "full.txt", (*BOOKED, VIA_HELPER, INTEGRATION, DECOY, UNTOUCHED_NAME, PATCH_DECOY))
    baseline = run(TOOL, *repo, None, legs=(leg,), runner=runner)
    baseline_lines = baseline.stdout.splitlines()
    assert baseline.returncode == 0 and baseline_lines and SUMMARY.fullmatch(legacy_summary(baseline_lines[-1])), outcome(baseline, False)[
        1
    ]

    result = run(mutant, *repo, None, legs=(leg,), runner=runner)
    lines = result.stdout.splitlines()
    clean = (
        result.returncode == baseline.returncode
        and lines
        and SUMMARY.fullmatch(legacy_summary(lines[-1]))
        and not any(error in result.stderr for error in ("Traceback", "SyntaxError"))
    )
    ok, detail = outcome(result, clean)
    assert ok, f"mutant {label!r} failed its sanity call: {detail}"

    work = tmp_path / "work"
    work.mkdir()
    ok, detail = CONTROLS[control](mutant, work)
    assert not any(error in detail for error in ("Traceback", "SyntaxError")), detail
    assert not ok, f"mutant {label!r} survived {control}: {detail}"
