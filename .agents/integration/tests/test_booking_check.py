"""booking_check.py: its controls, and mutants that each control must catch.

Every control builds a repository under tmp_path, runs the tool as a
subprocess and returns (ok, detail). Each mutant must fail its named control.
"""

import subprocess
import sys
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "booking_check.py"
ALPHA = "src/elspeth/core/alpha.py"
OTHER = "src/elspeth/other.py"
MODULE = "elspeth.core.alpha"
DIRECT = "tests/unit/test_direct.py"
ALPHA_TEST = "tests/unit/alpha_test.py"
PKGFORM = "tests/unit/test_pkgform.py"
DECOY = "tests/unit/test_decoy.py"
PATCHER = "tests/unit/test_patcher.py"
PATCH_OBJECT = "tests/unit/test_patch_object.py"
PATCH_DECOY = "tests/unit/test_patch_decoy.py"
HELPER = "tests/helpers/alpha_helper.py"
VIA_HELPER = "tests/unit/test_via_helper.py"
CONFTEST = "tests/integration/conftest.py"
INTEGRATION = "tests/integration/test_int.py"
DIRECT_BOOKED = (DIRECT, ALPHA_TEST, PKGFORM)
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


def fixture_repo(d):
    repo = d / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "--local", "user.name", "Booking Fixture")
    git(repo, "config", "--local", "user.email", "fixture@example.invalid")
    git(repo, "config", "--local", "commit.gpgsign", "false")
    files = {
        ALPHA: "def f():\n    return 1\n",
        "src/elspeth/core/__init__.py": "",
        "src/elspeth/__init__.py": "",
        OTHER: "value = 1\n",
        DIRECT: (
            "from elspeth.core.alpha import f\n\n"
            "def test_direct():\n    assert f()\n\n"
            "class TestAlpha:\n    async def test_method(self):\n        pass\n\n"
            "class Other:\n    def test_ignored(self):\n        pass\n"
        ),
        ALPHA_TEST: "from elspeth.core.alpha import f\n",
        PKGFORM: "from elspeth.core import alpha\n\ndef test_package():\n    assert alpha.f()\n",
        DECOY: 'from elspeth import other\n\nlabel = "alpha elspeth.core.alpha"\n# alpha elspeth.core.alpha\n',
        PATCHER: (
            "from unittest.mock import patch\n\n"
            '@patch("elspeth.core.alpha.f")\n'
            "def test_patch(mock_f):\n    pass\n\n"
            "def test_monkeypatch(monkeypatch):\n"
            '    monkeypatch.setattr("elspeth.core.alpha.g", 1)\n\n'
            "def test_renamed_fixture(mp):\n"
            '    mp.setattr("elspeth.core.alpha.h", 1)\n'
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
            'patch(target="elspeth.core.alpha.f")\n'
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


def run(tool, repo, base, tip, selected=()):
    selection = repo.parent / "selection.txt"
    selection.write_text("".join(f"{entry}\n" for entry in selected), encoding="utf-8")
    return subprocess.run(
        [sys.executable, tool, "--repo", repo, "--base", base, "--tip", tip, "--selection", selection],
        capture_output=True,
        text=True,
    )


def section(out, heading):
    # Indented lines below a heading belong to that list.
    lines = out.splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith(f"{heading}:")), len(lines))
    end = next((i for i in range(start + 1, len(lines)) if not lines[i].startswith("  ")), len(lines))
    return "\n".join(lines[start:end])


def outcome(result, ok):
    return ok, f"exit {result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"


def c_direct(tool, d):
    result = run(tool, *fixture_repo(d))
    direct = section(result.stdout, "DIRECT")
    ast_counts = section(result.stdout, "AST TEST COUNTS")
    ok = f"MISSING {DIRECT} -> {MODULE}" in direct and f"MISSING {ALPHA_TEST} -> {MODULE}" in direct and f"  {DIRECT}: 2" in ast_counts
    return outcome(result, result.returncode == 1 and ok)


def c_from_package(tool, d):
    result = run(tool, *fixture_repo(d))
    ok = f"MISSING {PKGFORM} -> {MODULE}" in section(result.stdout, "DIRECT")
    return outcome(result, result.returncode == 1 and ok)


def c_decoy(tool, d):
    result = run(tool, *fixture_repo(d))
    return outcome(result, result.returncode == 1 and DECOY not in result.stdout)


def c_all_direct_booked(tool, d):
    result = run(tool, *fixture_repo(d), BOOKED)
    direct = section(result.stdout, "DIRECT")
    return outcome(result, result.returncode == 0 and "DIRECT: 3" in direct and "MISSING" not in direct)


def c_package_form_missing(tool, d):
    result = run(tool, *fixture_repo(d), (DIRECT, ALPHA_TEST, PATCHER, PATCH_OBJECT))
    direct = section(result.stdout, "DIRECT")
    ok = f"MISSING {PKGFORM} -> {MODULE}" in direct and DIRECT not in direct
    return outcome(result, result.returncode == 1 and ok)


def c_patch_target(tool, d):
    result = run(tool, *fixture_repo(d), BOOKED)
    patches = section(result.stdout, "PATCH-TARGET")
    ok = (
        "PATCH-TARGET: 2" in patches
        and f"{PATCHER}:3 patches '{MODULE}.f' -> {MODULE}" in patches
        and f"{PATCHER}:8 patches '{MODULE}.g' -> {MODULE}" in patches
        and f"{PATCHER}:11 patches '{MODULE}.h' -> {MODULE}" in patches
        and f"{PATCH_OBJECT}:4 patches '{MODULE}' -> {MODULE}" in patches
        and "MISSING" not in patches
        and PATCHER not in section(result.stdout, "DIRECT")
    )
    return outcome(result, result.returncode == 0 and ok)


def c_patch_decoy(tool, d):
    result = run(tool, *fixture_repo(d), BOOKED)
    return outcome(result, PATCH_DECOY not in result.stdout and result.returncode == 0)


def c_patch_prefix(tool, d):
    result = run(tool, *fixture_repo(d), BOOKED)
    patches = section(result.stdout, "PATCH-TARGET")
    ok = f"{PATCH_DECOY}:7 patches 'elspeth.core.alphabet.x' -> {MODULE}" not in patches
    return outcome(result, ok and result.returncode == 0)


def c_missing_patcher(tool, d):
    result = run(tool, *fixture_repo(d), (*DIRECT_BOOKED, PATCH_OBJECT))
    ok = (
        "MISSING" not in section(result.stdout, "DIRECT")
        and f"MISSING {PATCHER}:" in section(result.stdout, "PATCH-TARGET")
        and f"  {PATCHER}: 3" in section(result.stdout, "AST TEST COUNTS")
        and result.stdout.strip().endswith(", patch-target missing 1")
    )
    return outcome(result, result.returncode == 1 and ok)


def c_direct_also_patches(tool, d):
    repo, base, _ = fixture_repo(d)
    write(
        repo,
        DIRECT,
        "import unittest.mock\nfrom unittest import mock\nfrom elspeth.core.alpha import f\n\n"
        "def test_direct(monkeypatch):\n"
        '    with mock.patch("elspeth.core.alpha"):\n        f()\n'
        '    with unittest.mock.patch("elspeth.core.alpha.f"):\n        f()\n'
        '    monkeypatch.delattr("elspeth.core.alpha.g")\n',
    )
    tip = commit(repo, "add patches to a direct importer")
    result = run(tool, repo, base, tip, (ALPHA_TEST, PKGFORM, PATCHER, PATCH_OBJECT))
    direct = section(result.stdout, "DIRECT")
    ok = (
        f"MISSING {DIRECT} -> {MODULE}" in direct
        and f"{DIRECT}:6 also patches '{MODULE}' -> {MODULE}" in direct
        and f"{DIRECT}:8 also patches '{MODULE}.f' -> {MODULE}" in direct
        and f"{DIRECT}:10 also patches '{MODULE}.g' -> {MODULE}" in direct
        and DIRECT not in section(result.stdout, "PATCH-TARGET")
        and result.stdout.strip().endswith(", patch-target missing 0")
    )
    return outcome(result, result.returncode == 1 and ok)


def c_one_hop(tool, d):
    result = run(tool, *fixture_repo(d), BOOKED)
    route = f"MISSING {VIA_HELPER} -> {HELPER} -> {MODULE}"
    one_hop = section(result.stdout, "ONE-HOP")
    return outcome(result, result.returncode == 0 and route in one_hop and ALPHA_TEST not in one_hop)


def c_conftest(tool, d):
    repo, base, tip = fixture_repo(d)
    uncovered = run(tool, repo, base, tip, BOOKED)
    covered = run(tool, repo, base, tip, (*BOOKED, INTEGRATION))
    route = f"{CONFTEST} -> {MODULE} (governs tests/integration/)"
    missing = section(uncovered.stdout, "CONFTEST")
    booked = section(covered.stdout, "CONFTEST")
    ok = (
        uncovered.returncode == covered.returncode == 0
        and f"MISSING {route}" in missing
        and "conftest governs no selected file" in missing
        and route in booked
        and f"SELECTED {INTEGRATION}" in booked
        and "conftest governs no selected file" not in booked
    )
    return ok, outcome(uncovered, ok)[1] + "\nWith a governed file booked:\n" + outcome(covered, ok)[1]


def c_unparseable(tool, d):
    repo, base, _ = fixture_repo(d)
    bad = "tests/helpers/broken.py"
    write(repo, bad, "def broken(:\n")
    tip = commit(repo, "add invalid Python")
    result = run(tool, repo, base, tip)
    ok = f"UNPARSEABLE {bad}:" in result.stdout and "invalid syntax" in result.stdout
    summary = result.stdout.strip().endswith("unparseable 1, patch-target missing 2")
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
    write(repo, OTHER, "value = 2\n")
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
        PATCHER,
        PATCH_OBJECT,
    )
    result = run(tool, *fixture_repo(d), selected)
    return outcome(result, result.returncode == 0 and "MISSING" not in section(result.stdout, "DIRECT"))


def c_reads_tip_objects(tool, d):
    repo, base, _ = fixture_repo(d)
    write(repo, DECOY, "import elspeth.core.alpha\n")
    tip = commit(repo, "add a tip-only import to the decoy file")
    git(repo, "checkout", "-q", "--detach", base)
    result = run(tool, repo, base, tip, BOOKED)
    ok = f"MISSING {DECOY} -> {MODULE}" in section(result.stdout, "DIRECT")
    return outcome(result, result.returncode == 1 and ok)


def c_relative_import(tool, d):
    repo, base, _ = fixture_repo(d)
    relative = "tests/unit/test_rel.py"
    write(repo, relative, "from ..helpers.alpha_helper import h\n\ndef test_relative():\n    assert h()\n")
    tip = commit(repo, "add a relative import")
    result = run(tool, repo, base, tip, BOOKED)
    route = f"MISSING {relative} -> {HELPER} -> {MODULE}"
    return outcome(result, result.returncode == 0 and route in section(result.stdout, "ONE-HOP"))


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
    )
}

MUTANTS = [
    (
        "drop from-package imports",
        '            names.update(f"{module}.{alias.name}" for alias in node.names if alias.name != "*")',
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
        "    return int(bool(missing_direct or missing_patch_targets))",
        "    return int(bool(missing_direct or missing_patch_targets or missing_one_hop))",
        "c_one_hop",
    ),
    (
        "skip unparseable files silently",
        "            unparseable[path] = str(exc)",
        "            pass",
        "c_unparseable",
    ),
    ("two-dot diff", "{base}...{tip}", "{base}..{tip}", "c_merge_base"),
    ("nothing to check passes", "        return 4", "        return 0", "c_nothing_touched"),
    ("drop relative import resolution", "            if node.level:", "            if False:", "c_relative_import"),
    (
        "search patch targets as text",
        "            hits = find_patch_hits(tree, touched)",
        "            hits = [(1, module, module) for module in sorted(touched) if os.fsencode(module) in source]",
        "c_patch_decoy",
    ),
    (
        "patch-target misses do not change the exit code",
        "    return int(bool(missing_direct or missing_patch_targets))",
        "    return int(bool(missing_direct))",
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
    work = tmp_path / "work"
    work.mkdir()
    ok, detail = CONTROLS[control](mutant, work)
    assert "Traceback (most recent call last):" not in detail, detail
    assert not ok, f"mutant {label!r} survived {control}: {detail}"
