#!/usr/bin/env python3
"""booking_check.py finds tests missing from a booking that import or patch changed modules.

  booking_check.py [--repo PATH] --base REF --tip REF --selection FILE [--collect]

The diff starts at the merge-base. The scan reads Python files under tests/ from
TIP's git objects. Test basenames match test_*.py or *_test.py. The report gives
conftest.py its own category. Import lists count import statements and ignore
dynamic imports such as importlib.import_module(). PATCH-TARGET recognizes
patch(...), X.patch(...), patch.object(...), X.patch.object(...), and
X.setattr(...) or X.delattr(...) for any receiver X. The first positional
argument must be a string constant equal to a touched module or starting with
its name followed by a dot. Computed targets, including f-strings, and strings
outside those call forms are ignored.

--collect runs pytest collection on the missing DIRECT, ONE-HOP and PATCH-TARGET
test files in the tip's working tree. Collection executes test imports and
requires HEAD to match TIP.

Exit 0 if every DIRECT and PATCH-TARGET file is booked, 1 if any is missing,
2 for usage, a bad ref or a bad selection, 3 for an incomplete scan or
collection, and 4 when the diff touches no source Python file.
"""

import argparse
import ast
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict
from fnmatch import fnmatchcase
from pathlib import Path

SOURCE_ROOTS = ("src/", "elspeth-lints/src/")
COLLECTION_MARKERS = (
    ("default", ()),
    ("timing_sensitive", ("-m", "timing_sensitive")),
    ("testcontainer", ("-m", "testcontainer")),
)
COLLECTED = re.compile(r"^(?:=+\s*)?(?:(\d+)(?:/\d+)?|no) tests? collected\b", re.MULTILINE)


class GitError(Exception):
    pass


def git(repo, *args):
    result = subprocess.run(["git", "-C", repo, *args], capture_output=True)
    if result.returncode:
        raise GitError(os.fsdecode(result.stderr).strip() or f"git {args[0]} exited {result.returncode}")
    return result.stdout


def commit(repo, ref):
    try:
        return git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode("ascii").strip()
    except GitError as exc:
        raise ValueError(f"invalid commit ref {ref!r}: {exc}") from exc


def git_paths(repo, *args):
    return {os.fsdecode(path) for path in git(repo, *args).split(b"\0") if path}


def read_selection(path):
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"cannot read selection {path}: {exc}") from exc
    selected = set()
    for number, line in enumerate(lines, 1):
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        file, separator, node = entry.partition("::")
        if (
            not file.startswith("tests/")
            or not file.endswith(".py")
            or any(part in {"", ".", ".."} for part in file.split("/"))
            or "\0" in file
            or (separator and not node)
        ):
            raise ValueError(f"{path}:{number}: expected tests/...py or a pytest node id, found {entry!r}")
        selected.add(file)
    return selected


def module_name(path):
    stem = path.removesuffix(".py").removesuffix("/__init__")
    return stem.replace("/", ".")


def is_test_file(path):
    name = path.rsplit("/", 1)[-1]
    return fnmatchcase(name, "test_*.py") or fnmatchcase(name, "*_test.py")


def touched_sources(repo, base, tip):
    changed = git_paths(repo, "diff", "--name-only", "-z", "--no-renames", "--no-relative", f"{base}...{tip}", "--")
    sources = {
        path: module_name(path[len(root) :]) for path in changed for root in SOURCE_ROOTS if path.startswith(root) and path.endswith(".py")
    }
    if not sources:
        return set(), set()
    roots = [root.rstrip("/") for root in SOURCE_ROOTS]
    present = git_paths(repo, "ls-tree", "-r", "--full-tree", "--name-only", "-z", tip, "--", *roots)
    return {sources[path] for path in sources.keys() & present}, sources.keys() - present


def imported_modules(tree, path):
    package = path.split("/")[:-1]
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                if node.level > len(package):
                    continue
                anchor = ".".join(package[: len(package) - node.level + 1])
                module = f"{anchor}.{module}" if module else anchor
            names.add(module)
            names.update(f"{module}.{alias.name}" for alias in node.names if alias.name != "*")

    # Importing a dotted module also loads its parent packages.
    modules = set()
    for name in names:
        while name:
            modules.add(name)
            name = name.rpartition(".")[0]
    return modules


def find_patch_hits(tree, touched):
    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        target = node.args[0]
        if not isinstance(target, ast.Constant) or not isinstance(target.value, str):
            continue
        callee = node.func
        if isinstance(callee, ast.Name):
            is_patch = callee.id == "patch"
        elif isinstance(callee, ast.Attribute):
            receiver = callee.value
            is_patch = (
                callee.attr == "patch"
                or callee.attr in {"setattr", "delattr"}
                or (
                    callee.attr == "object"
                    and (
                        (isinstance(receiver, ast.Name) and receiver.id == "patch")
                        or (isinstance(receiver, ast.Attribute) and receiver.attr == "patch")
                    )
                )
            )
        else:
            continue
        if is_patch:
            hits.extend(
                (node.lineno, target.value, module) for module in touched if target.value == module or target.value.startswith(module + ".")
            )
    return sorted(hits)


def ast_test_count(tree):
    bodies = [tree.body]
    bodies.extend(node.body for node in tree.body if isinstance(node, ast.ClassDef) and node.name.startswith("Test"))
    return sum(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test") for body in bodies for node in body
    )


def scan_tests(repo, tip, touched):
    paths = git_paths(repo, "ls-tree", "-r", "--full-tree", "--name-only", "-z", tip, "--", "tests/")
    imports, patches, counts, unparseable = {}, {}, {}, {}
    for path in sorted(p for p in paths if p.endswith(".py")):
        source = git(repo, "show", f"{tip}:{path}")
        try:
            tree = ast.parse(source, filename=path)
        except (SyntaxError, ValueError, RecursionError) as exc:
            unparseable[path] = str(exc)
            continue
        imports[path] = imported_modules(tree, path)
        if is_test_file(path):
            hits = find_patch_hits(tree, touched)
            if hits:
                patches[path] = hits
        counts[path] = ast_test_count(tree)
    return imports, patches, counts, unparseable


def find_importers(imports, touched):
    reached = {path: modules & touched for path, modules in imports.items()}
    helpers = defaultdict(list)
    for path, modules in reached.items():
        name = path.rsplit("/", 1)[-1]
        if modules and not is_test_file(path) and name != "conftest.py":
            helpers[module_name(path)].append(path)

    direct, one_hop, conftests = {}, {}, {}
    for path, modules in reached.items():
        name = path.rsplit("/", 1)[-1]
        is_test = is_test_file(path)
        if is_test and modules:
            direct[path] = ", ".join(sorted(modules))
            continue
        if not (is_test or name == "conftest.py"):
            continue
        via = sorted(helper for module in imports[path] & helpers.keys() for helper in helpers[module])
        routes = [", ".join(sorted(modules))] if modules else []
        routes.extend(f"{helper} -> {', '.join(sorted(reached[helper]))}" for helper in via)
        if routes:
            entries = conftests if name == "conftest.py" else one_hop
            entries[path] = " | ".join(routes)
    return direct, one_hop, conftests


def print_areas(paths, missing):
    totals = Counter("/".join(path.split("/")[:2]) for path in paths)
    gaps = Counter("/".join(path.split("/")[:2]) for path in missing)
    for area, total in sorted(totals.items()):
        print(f"  AREA {area}: {total} total, {gaps[area]} missing")


def print_importers(label, entries, selection, *, also_patches=None):
    also_patches = also_patches or {}
    missing = entries.keys() - selection
    print(f"{label}: {len(entries)}")
    for path in sorted(missing | also_patches.keys()):
        status = "MISSING " if path in missing else ""
        print(f"  {status}{path} -> {entries[path]}")
        for line, target, module in also_patches.get(path, ()):
            print(f"    {path}:{line} also patches {target!r} -> {module}")
    print_areas(entries, missing)
    return missing


def print_patch_targets(entries, selection):
    missing = entries.keys() - selection
    print(f"PATCH-TARGET: {len(entries)}")
    for path, hits in sorted(entries.items()):
        status = "MISSING " if path in missing else ""
        for line, target, module in hits:
            print(f"  {status}{path}:{line} patches {target!r} -> {module}")
    print_areas(entries, missing)
    return missing


def print_conftests(conftests, selection):
    print(f"CONFTEST: {len(conftests)}")
    missing = set()
    for path, routes in sorted(conftests.items()):
        directory = path.rsplit("/", 1)[0] + "/"
        governed = sorted(p for p in selection if p.startswith(directory))
        label = "" if governed else "MISSING "
        print(f"  {label}{path} -> {routes} (governs {directory})")
        for selected in governed:
            print(f"    SELECTED {selected}")
        if not governed:
            missing.add(path)
            print("    conftest governs no selected file")
    print_areas(conftests, missing)


def collection_count(output, missing):
    summaries = COLLECTED.findall(output)
    if summaries:
        return int(summaries[-1] or "0")

    # Extra quiet flags can suppress the summary and leave one count per file.
    counts = []
    for line in output.splitlines():
        path, _, count = line.rpartition(": ")
        if path in missing and count.isascii() and count.isdecimal():
            counts.append(int(count))
    return sum(counts) if counts else None


def collect_tests(worktree, missing):
    failed = False
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    command = [sys.executable, "-m", "pytest", "--collect-only", "-q", "-n", "0", "-p", "no:cacheprovider", "--color=no"]
    paths = sorted(missing)
    for label, marker_args in COLLECTION_MARKERS:
        count = 0
        if paths:
            result = subprocess.run(
                [*command, *marker_args, *paths],
                cwd=worktree,
                env=env,
                capture_output=True,
                text=True,
                errors="replace",
            )
            if result.returncode not in (0, 5):
                print(f"COLLECTED {label}: unavailable (pytest exit {result.returncode})")
                failed = True
                continue
            if result.returncode == 0:
                count = collection_count(result.stdout, missing)
                if count is None:
                    print(f"COLLECTED {label}: unavailable (could not read pytest count)")
                    failed = True
                    continue
        print(f"COLLECTED {label}: {count}")
    return failed


def print_summary(direct, one_hop, conftests, unparseable, patch_targets):
    print(
        f"booking_check: direct missing {direct}, one-hop missing {one_hop}, conftest {conftests}, "
        f"unparseable {unparseable}, patch-target missing {patch_targets}"
    )


def check_booking(args):
    selection = read_selection(args.selection)
    repo = args.repo
    git(repo, "rev-parse", "--git-dir")
    base, tip = commit(repo, args.base), commit(repo, args.tip)
    worktree = None
    if args.collect:
        if git(repo, "rev-parse", "--is-inside-work-tree").strip() != b"true" or commit(repo, "HEAD") != tip:
            raise ValueError("--collect requires a working tree with HEAD equal to TIP")
        worktree = Path(os.fsdecode(git(repo, "rev-parse", "--show-toplevel")).rstrip("\n"))
    merge_base = git(repo, "merge-base", base, tip).decode("ascii").strip()
    touched, deleted = touched_sources(repo, base, tip)
    print(f"base: {base}\ntip: {tip}\nmerge-base: {merge_base}")
    print(f"touched modules: {len(touched)}")
    for module in sorted(touched):
        print(f"  {module}")
    for path in sorted(deleted):
        print(f"  DELETED {path}")
    if not touched and not deleted:
        print("no src modules touched: nothing to check")
        print_summary(0, 0, 0, 0, 0)
        return 4

    imports, patches, counts, unparseable = scan_tests(repo, tip, touched)
    for path, error in sorted(unparseable.items()):
        print(f"UNPARSEABLE {path}: {error}")
    direct, one_hop, conftests = find_importers(imports, touched)
    direct_patches = {path: hits for path, hits in patches.items() if path in direct}
    patch_targets = {path: hits for path, hits in patches.items() if path not in direct}
    missing_direct = print_importers("DIRECT", direct, selection, also_patches=direct_patches)
    missing_one_hop = print_importers("ONE-HOP", one_hop, selection)
    print_conftests(conftests, selection)
    missing_patch_targets = print_patch_targets(patch_targets, selection)
    missing = missing_direct | missing_one_hop | missing_patch_targets
    print(f"AST TEST COUNTS: {sum(counts[path] for path in missing)}")
    for path in sorted(missing):
        print(f"  {path}: {counts[path]}")
    if worktree is not None and missing and commit(worktree, "HEAD") != tip:
        raise ValueError("--collect requires a working tree with HEAD equal to TIP")
    collection_failed = worktree is not None and collect_tests(worktree, missing)
    print_summary(len(missing_direct), len(missing_one_hop), len(conftests), len(unparseable), len(missing_patch_targets))
    if unparseable or collection_failed:
        return 3
    return int(bool(missing_direct or missing_patch_targets))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    parser.add_argument("--repo", type=Path, default=Path("."), help="repository (defaults to the current directory's repository)")
    parser.add_argument("--base", required=True)
    parser.add_argument("--tip", required=True)
    parser.add_argument("--selection", type=Path, required=True)
    parser.add_argument("--collect", action="store_true")
    args = parser.parse_args()
    try:
        return check_booking(args)
    except ValueError as exc:
        print(f"booking_check: {exc}", file=sys.stderr)
        return 2
    except (GitError, OSError) as exc:
        print(f"booking_check: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
