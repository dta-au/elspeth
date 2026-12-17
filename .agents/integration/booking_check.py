#!/usr/bin/env python3
"""booking_check.py finds tests missing from a booking that import or patch changed modules.

  booking_check.py [--repo PATH] --base REF --tip REF [--selection FILE]
                   [--leg FILE ... --runner PATH] [--collect]

The diff starts at the merge-base. Deleted source files, including the old
side of a rename, are listed separately and their modules still match imports
and patches. The scan reads tests/ and source packages from TIP's git objects.
Test basenames use pytest's default patterns, test_*.py and *_test.py. Other
Python files are helpers, with conftest.py reported separately. Ancestor test-package
__init__.py files count as implicit imports. ONE-HOP and CONFTEST can reach
touched modules through a helper's imports or patches. PACKAGE-EXEC reports
tests that load a source initializer which imports a touched module, possibly
through other source initializers. It excludes DIRECT and PATCH-TARGET files.
A PACKAGE-EXEC route to a touched module with a SIDE-EFFECT change makes the
test BLOCKING. Other PACKAGE-EXEC entries are informational. AST counts
include nested Test* classes.

SIDE-EFFECT compares top-level statements at the merge-base and TIP as
multisets of AST dumps without locations. It reports added and removed side
effects. The checker treats statements that only bind names under the rules
below as definitions.

- Imports, type aliases, docstrings, pass and a bare ellipsis are definitions.
- Assignments, including annotated and augmented assignments, are definitions
  when every target is a name or a tuple or list of names. The value can be
  any expression. Deleting plain names is also a definition. Assigning to or
  deleting an attribute or subscript is a side effect.
- A def or async def is a definition if every decorator is pure. A class also
  needs a body containing only definitions and no metaclass= keyword.
- An if, try (including except, else and finally), for or while is a
  definition when every body contains only definitions, recursively.

Every other statement is a side effect, including bare calls, other expression
statements, with, assert, raise and match.

Decorator calls are classified by their callee. The pure origins are
dataclasses.dataclass, typing.final, typing_extensions.final, typing.override,
typing_extensions.override, functools.wraps, functools.lru_cache,
functools.cache, functools.cached_property, contextlib.contextmanager,
contextlib.asynccontextmanager, abc.abstractmethod, and the builtins property,
staticmethod and classmethod. The checker resolves imports and their aliases
in the module's own file at the ref being checked. A module name with multiple
bindings or a non-import binding has no import origin. A star import leaves
module origins uncertain. A bare builtin is available when the name is unbound
throughout the module and the enclosing class. Unresolved decorators and
decorators from other origins are side effects.

A method's x.setter, x.getter or x.deleter is pure when x comes from an earlier
method in the same class decorated with pure property, with no intervening
rebinding. Class-local imports can supply decorator origins after the import.
Bindings that might come from a preceding conditional suite are unresolved.

A constructor or other function called while binding a name can itself
register an object, write a file or set an environment variable. The checker
cannot see those effects statically.

RE-EXPORT makes an explicit from-import DIRECT when any module on a re-export
chain is touched. The checker follows every binding of a name, including star
re-exports. Cycles and chains that exceed the 20-step limit are reported as
REEXPORT-CYCLE. The checker ignores module-level __getattr__ lazy exports and
attribute access such as import P followed by P.n.

Patch detection scans every Python file under tests/. It recognizes patch, patch.object,
and patch.multiple, including attribute forms such as mock.patch.object and
aliases imported from unittest.mock or mock. It also recognizes X.setattr and
X.delattr. The first positional argument or target= must be a string constant
equal to a touched module or starting with its name followed by a dot.
Computed targets and dynamic imports are ignored.

Supply a selection or one or more legs. Each file needs at least one entry
after ignoring blanks and comments. Every part of a node ID separated by ::
needs a name. Node IDs book the whole file, and the checker does not verify
that the node exists inside it. NOT-AT-TIP is informational because a booking
can run on a trial merge. Booked files are the union of the selection and legs.
With --leg, --runner is required. Each leg entry counts as one runner path.
The last exact MAXPATHS=<digits> line in run.conf next to the runner overrides
its ${MAXPATHS:-N} default. The checker reads both files as text.

Without --collect the checker writes nothing. --collect requires HEAD to
match TIP and runs pytest collection on missing DIRECT, ONE-HOP and
PATCH-TARGET files. Collection executes test imports and can write whatever
those imports write. Python symlinks under tests/ prevent collection.

Exit 0 if all blocking files are booked and the legs fit, 1 for a missing
blocking file or an over-cap leg, 2 for usage, a bad ref or a bad selection or
leg file, 3 for Python symlinks under tests/ (reported as SYMLINK), no test
files at TIP, unparseable Python, Git errors, failed collection or an unknown
runner cap, and 4 when only the absence of source Python changes stops the scan.
"""

import argparse
import ast
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict
from fnmatch import fnmatchcase
from functools import cache
from pathlib import Path, PurePosixPath

SOURCE_ROOTS = ("src/", "elspeth-lints/src/")
COLLECTION_MARKERS = (
    ("default", ()),
    ("timing_sensitive", ("-m", "timing_sensitive")),
    ("testcontainer", ("-m", "testcontainer")),
)
COLLECTED = re.compile(r"^(?:=+\s*)?(?:(\d+)(?:/\d+)?|no) tests? collected\b", re.MULTILINE)
RUNNER_DEFAULT = re.compile(r"\$\{MAXPATHS:-([0-9]+)\}")
CAP_OVERRIDE = re.compile(r"MAXPATHS=([0-9]+)")
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
TRY_STATEMENTS = (ast.Try, getattr(ast, "TryStar", ast.Try))
TYPE_ALIAS = getattr(ast, "TypeAlias", ())
MATCH_NAME_BINDINGS = tuple(getattr(ast, kind) for kind in ("MatchAs", "MatchStar") if hasattr(ast, kind))
MATCH_MAPPING = getattr(ast, "MatchMapping", ())
BUILTIN_DECORATORS = {"property", "staticmethod", "classmethod"}
PURE_DECORATORS = {
    "dataclasses.dataclass",
    "typing.final",
    "typing_extensions.final",
    "typing.override",
    "typing_extensions.override",
    "functools.wraps",
    "functools.lru_cache",
    "functools.cache",
    "functools.cached_property",
    "contextlib.contextmanager",
    "contextlib.asynccontextmanager",
    "abc.abstractmethod",
    *(f"builtins.{name}" for name in BUILTIN_DECORATORS),
}
PROPERTY_MEMBER = object()
# An accessor can be pure without creating a new property binding for later methods.
PROPERTY_ACCESSOR = object()
# Scan for assignments at shell word boundaries while skipping quoted text and comments.
CONF_TOKENS = re.compile(
    r"""(?:^|(?<=[\s;|&({]))(?P<assignment>"""
    r"""(?:(?:export|readonly|declare|typeset|local)\s+(?:-\w+\s+)*['"])?"""
    r"""MAXPATHS\s*(?:\[[^\]]*\]\s*)?(?:[+*/%&|^:-]|<<|>>)?=)"""
    r"""|(?:^|(?<=[\s;|&()]))\#.*|'[^']*'|"(?:[^"\\]|\\.)*"|\\."""
)


class GitError(Exception):
    pass


class RunnerCapError(Exception):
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


def read_selection(path, label="selection"):
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"cannot read {label} {path}: {exc}") from exc
    selected = []
    for number, line in enumerate(lines, 1):
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        file, *node_parts = entry.split("::")
        if (
            not file.startswith("tests/")
            or not file.endswith(".py")
            or any(part in {"", ".", ".."} for part in file.split("/"))
            or "\0" in file
            or any(not part.strip() for part in node_parts)
        ):
            raise ValueError(f"{path}:{number}: expected tests/...py or a pytest node id, found {entry!r}")
        selected.append(file)
    if not selected:
        raise ValueError(f"{path}: {label} has no entries")
    return selected


def runner_cap(runner):
    config = runner.parent / "run.conf"
    try:
        defaults = {int(value) for value in RUNNER_DEFAULT.findall(runner.read_text(encoding="utf-8"))}
        if not defaults:
            raise RunnerCapError(f"{runner}: missing ${{MAXPATHS:-N}} default")
        if len(defaults) > 1:
            raise RunnerCapError(f"{runner}: conflicting MAXPATHS defaults")
        cap = defaults.pop()
        origin = "runner default"
        with config.open(encoding="utf-8", newline="\n") as lines:
            for number, line in enumerate(lines, 1):
                line = line.removesuffix("\n")
                if match := CAP_OVERRIDE.fullmatch(line):
                    cap = int(match[1])
                    origin = "run.conf"
                elif any(token["assignment"] is not None for token in CONF_TOKENS.finditer(line)):
                    raise RunnerCapError(f"{config}:{number}: expected MAXPATHS=<digits>")
    except (OSError, ValueError, RunnerCapError) as exc:
        raise RunnerCapError(f"cannot determine runner cap: {exc}") from exc
    return cap, origin


def read_booking(args):
    selected = set(read_selection(args.selection)) if args.selection is not None else set()
    if not args.leg:
        return selected, 0
    legs = [(path, read_selection(path, "leg")) for path in args.leg]
    cap, origin = runner_cap(args.runner)
    print(f"RUNNER CAP: {cap} (from {origin})")
    over_cap = 0
    for path, entries in legs:
        selected.update(entries)
        count = len(entries)
        if count > cap:
            print(f"LEG-OVER-CAP {path}: {count} paths > cap {cap}")
            over_cap += 1
    return selected, over_cap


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
        return {}, set(), set()
    present = source_paths(repo, tip)
    return sources, sources.keys() - present, present


def source_paths(repo, rev):
    roots = [root.rstrip("/") for root in SOURCE_ROOTS]
    return git_paths(repo, "ls-tree", "-r", "--full-tree", "--name-only", "-z", rev, "--", *roots)


def import_statements(tree, path):
    package = path.split("/")[:-1]
    nodes = [node for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))]
    for node in sorted(nodes, key=lambda node: (node.lineno, node.col_offset)):
        if isinstance(node, ast.Import):
            yield None, node.names
        else:
            module = node.module or ""
            if node.level:
                if node.level > len(package):
                    continue
                anchor = ".".join(package[: len(package) - node.level + 1])
                module = f"{anchor}.{module}" if module else anchor
            yield module, node.names


def imported_modules(statements):
    names = set()
    for module, aliases in statements:
        if module is None:
            names.update(alias.name for alias in aliases)
        else:
            names.add(module)
            names.update(f"{module}.{alias.name}" for alias in aliases if alias.name != "*")

    # Importing a dotted module also loads its parent packages.
    modules = set()
    for name in names:
        while name:
            modules.add(name)
            name = name.rpartition(".")[0]
    return modules


def parse_python(source, path, unparseable):
    try:
        return ast.parse(source, filename=path)
    except (SyntaxError, ValueError, RecursionError) as exc:
        unparseable[path] = str(exc)
        return None


def is_name_target(target):
    if isinstance(target, ast.Name):
        return True
    return isinstance(target, (ast.Tuple, ast.List)) and all(is_name_target(item) for item in target.elts)


def scope_bindings(node):
    """Yield names bound in this scope and their import origins, if known."""
    if isinstance(node, ast.Import):
        for alias in node.names:
            name = alias.asname or alias.name.split(".", 1)[0]
            yield name, alias.name if alias.asname else name
        return
    if isinstance(node, ast.ImportFrom):
        for alias in node.names:
            origin = f"{node.module}.{alias.name}" if not node.level and alias.name != "*" else None
            yield alias.asname or alias.name, origin
        return
    if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
        yield node.id, None
    if isinstance(node, (*FUNCTIONS, ast.ClassDef)):
        yield node.name, None
    if isinstance(node, (ast.ExceptHandler, *MATCH_NAME_BINDINGS)) and node.name is not None:
        yield node.name, None
    if isinstance(node, MATCH_MAPPING) and node.rest is not None:
        yield node.rest, None
    if isinstance(node, TYPE_ALIAS):
        yield node.name.id, None
        return
    for field, value in ast.iter_fields(node):
        # These bodies own their bindings. Headers still run in this scope.
        if field in {"body", "type_params"} and isinstance(node, (*FUNCTIONS, ast.ClassDef, ast.Lambda)):
            continue
        if field == "target" and isinstance(node, ast.comprehension):
            continue
        children = value if isinstance(value, list) else (value,)
        for child in children:
            if isinstance(child, ast.AST):
                yield from scope_bindings(child)


class DefinitionClassifier:
    def __init__(self, tree):
        self.first_statement = next(iter(tree.body), None)
        self.module_bindings = {}
        for stmt in tree.body:
            for name, origin in scope_bindings(stmt):
                self.module_bindings[name] = None if name in self.module_bindings else origin

    def resolve_name(self, name, class_bindings, class_names):
        if name in class_bindings:
            return class_bindings[name]
        if "*" in class_bindings or "*" in self.module_bindings:
            return None
        if name in self.module_bindings:
            return self.module_bindings[name]
        if name in BUILTIN_DECORATORS and name not in class_names:
            return f"builtins.{name}"
        return None

    def decorator_origin(self, decorator, class_bindings, class_names):
        if isinstance(decorator, ast.Call):
            decorator = decorator.func
        if isinstance(decorator, ast.Name):
            return self.resolve_name(decorator.id, class_bindings, class_names)
        if isinstance(decorator, ast.Attribute) and isinstance(decorator.value, ast.Name):
            receiver = decorator.value.id
            if decorator.attr in {"setter", "getter", "deleter"} and class_bindings.get(receiver) is PROPERTY_MEMBER:
                return PROPERTY_ACCESSOR
            origin = self.resolve_name(receiver, class_bindings, class_names)
            if isinstance(origin, str):
                return f"{origin}.{decorator.attr}"
        return None

    def body_is_definitions(self, body, class_names, class_bindings, *, docstring=False):
        if class_bindings is not None:
            class_bindings = class_bindings.copy()
        for index, stmt in enumerate(body):
            if not self.is_definition(stmt, class_names, class_bindings, docstring=docstring and index == 0):
                return False
            if class_bindings is None:
                continue
            is_property = isinstance(stmt, FUNCTIONS) and any(
                self.decorator_origin(decorator, class_bindings, class_names) == "builtins.property" for decorator in stmt.decorator_list
            )
            for name, origin in scope_bindings(stmt):
                class_bindings[name] = origin if isinstance(stmt, (ast.Import, ast.ImportFrom)) else None
            if is_property:
                class_bindings[stmt.name] = PROPERTY_MEMBER
        return True

    def is_definition(self, stmt, class_names=(), class_bindings=None, *, docstring=False):
        if isinstance(stmt, (ast.Import, ast.ImportFrom, ast.Pass, TYPE_ALIAS)):
            return True
        if isinstance(stmt, (ast.Assign, ast.Delete)):
            return all(is_name_target(target) for target in stmt.targets)
        if isinstance(stmt, (ast.AnnAssign, ast.AugAssign)):
            return is_name_target(stmt.target)
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            return stmt.value.value is Ellipsis or (docstring and isinstance(stmt.value.value, str))
        if isinstance(stmt, (*FUNCTIONS, ast.ClassDef)):
            for decorator in stmt.decorator_list:
                origin = self.decorator_origin(decorator, class_bindings or {}, class_names)
                if origin not in PURE_DECORATORS and not (origin is PROPERTY_ACCESSOR and isinstance(stmt, FUNCTIONS)):
                    return False
            if isinstance(stmt, ast.ClassDef):
                names = {name for member in stmt.body for name, _ in scope_bindings(member)}
                return all(keyword.arg != "metaclass" for keyword in stmt.keywords) and self.body_is_definitions(
                    stmt.body, names, {}, docstring=True
                )
            return True
        if isinstance(stmt, (ast.If, ast.For, ast.While, *TRY_STATEMENTS)):
            return self.compound_is_definition(stmt, class_names, class_bindings)
        return False

    def compound_is_definition(self, stmt, class_names, class_bindings):
        if isinstance(stmt, TRY_STATEMENTS):
            if not self.body_is_definitions(stmt.body, class_names, class_bindings):
                return False
            after_body = invalidate_bindings(class_bindings, stmt.body)
            for handler in stmt.handlers:
                local = invalidate_bindings(after_body, (handler.type,)) if handler.type is not None else after_body
                if local is not None and handler.name is not None:
                    local = {**local, handler.name: None}
                if not self.body_is_definitions(handler.body, class_names, local):
                    return False
            before_finally = invalidate_bindings(after_body, (*stmt.handlers, *stmt.orelse))
            return self.body_is_definitions(stmt.orelse, class_names, after_body) and self.body_is_definitions(
                stmt.finalbody, class_names, before_finally
            )
        header = (stmt.iter, stmt.target) if isinstance(stmt, ast.For) else (stmt.test,)
        local = invalidate_bindings(class_bindings, header)
        before_else = local if isinstance(stmt, ast.If) else invalidate_bindings(local, stmt.body)
        return self.body_is_definitions(stmt.body, class_names, local) and self.body_is_definitions(stmt.orelse, class_names, before_else)


def invalidate_bindings(class_bindings, nodes):
    """Keep possible class-local names as shadows with unknown origins."""
    if class_bindings is None:
        return None
    return {**class_bindings, **{name: None for node in nodes for name, _ in scope_bindings(node)}}


def top_level_statements(tree):
    statements = defaultdict(list)
    for stmt in tree.body:
        statements[ast.dump(stmt)].append(stmt)
    return statements


def changed_side_effects(statements, other, classifier):
    # Pair equal occurrences in source order and report the remaining copies.
    changed = [
        stmt
        for dump, nodes in statements.items()
        for stmt in nodes[len(other.get(dump, ())) :]
        if not classifier.is_definition(stmt, docstring=stmt is classifier.first_statement)
    ]
    return sorted(changed, key=lambda stmt: (stmt.lineno, stmt.col_offset))


def find_side_effects(repo, merge_base, sources, tip_paths, read_tip_tree, unparseable):
    base_paths = source_paths(repo, merge_base)
    effects = defaultdict(list)
    empty = ast.Module(body=[], type_ignores=[])
    for path, module in sorted(sources.items()):
        base = empty
        if path in base_paths:
            base = parse_python(git(repo, "show", f"{merge_base}:{path}"), f"{path} (merge-base)", unparseable)
        tip = read_tip_tree(path) if path in tip_paths else empty
        if base is None or tip is None:
            continue
        try:
            before, after = top_level_statements(base), top_level_statements(tip)
            added = changed_side_effects(after, before, DefinitionClassifier(tip))
            removed = changed_side_effects(before, after, DefinitionClassifier(base))
        except RecursionError as exc:
            unparseable[path] = f"cannot compare top-level statements: {exc}"
            continue
        for stmt in (*added, *removed):
            kind = type(stmt).__name__
            if getattr(stmt, "decorator_list", ()):
                kind += " (decorated)"
            effects[module].append((kind, stmt.lineno))
    return effects


def star_export_names(tree):
    if tree is None:
        return ()
    public = set()
    declared = None
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if not node.name.startswith("_"):
                public.add(node.name)
            continue
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
        else:
            continue
        names = {target.id for target in targets if isinstance(target, ast.Name)}
        public.update(name for name in names if not name.startswith("_"))
        if "__all__" in names:
            value = node.value
            if isinstance(value, (ast.List, ast.Tuple)) and all(
                isinstance(item, ast.Constant) and isinstance(item.value, str) for item in value.elts
            ):
                declared = {item.value for item in value.elts}
            else:
                declared = None
    return public if declared is None else declared


def scan_source_packages(paths, read_tip_tree):
    modules = {}
    # Within a source root, a package takes precedence over a same-named .py file.
    python_paths = sorted(
        (path for path in paths if path.endswith(".py")),
        key=lambda path: (not path.endswith("/__init__.py"), path),
    )
    for root in SOURCE_ROOTS:
        for path in python_paths:
            if path.startswith(root):
                relative = path[len(root) :]
                modules.setdefault(module_name(relative), (path, relative))

    def read_tree(module):
        return read_tip_tree(modules[module][0]) if module in modules else None

    packages, imports, bindings = {}, {}, {}
    for package, (path, relative) in modules.items():
        if not relative.endswith("/__init__.py"):
            continue
        tree = read_tree(package)
        if tree is None:
            continue
        statements = list(import_statements(tree, relative))
        packages[package] = path
        imports[package] = imported_modules(statements)
        names = defaultdict(set)
        for module, aliases in statements:
            for alias in aliases:
                if module is None:
                    if alias.asname:
                        names[alias.asname].add((alias.name, None))
                    continue
                exports = star_export_names(read_tree(module)) if alias.name == "*" else (alias.name,)
                for name in exports:
                    submodule = f"{module}.{name}"
                    binding = (submodule, None) if submodule in modules else (module, name)
                    names[alias.asname or name].add(binding)
        bindings[package] = names
    return packages, imports, bindings


def resolve_reexports(bindings):
    origins, cycles = defaultdict(set), set()

    def follow(start, key, seen):
        if key in seen or len(seen) >= 20:
            cycles.add(start)
            return
        seen = seen | {key}
        for module, symbol in bindings[key[0]][key[1]]:
            if symbol is not None and symbol in bindings.get(module, {}):
                follow(start, (module, symbol), seen)
            else:
                origins[start].add(module)
                origins[start].update(package for package, _ in seen)

    for package, names in bindings.items():
        for name in names:
            start = (package, name)
            follow(start, start, set())
    return origins, cycles


def executing_packages(imports, touched):
    importers = defaultdict(set)
    for package, modules in imports.items():
        for dependency in (modules & imports.keys()) - {package}:
            importers[dependency].add(package)

    # Propagate each touched origin back to the packages that load it.
    reached = {package: modules & touched for package, modules in imports.items()}
    pending = [(package, module) for package, modules in reached.items() for module in modules]
    while pending:
        package, module = pending.pop()
        for importer in importers[package]:
            if module not in reached[importer]:
                reached[importer].add(module)
                pending.append((importer, module))
    return {package: modules for package, modules in reached.items() if modules}


def find_patch_hits(tree, touched):
    patch_names = {"patch"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module in {"unittest.mock", "mock"}:
            patch_names.update(alias.asname for alias in node.names if alias.name == "patch" and alias.asname)

    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        callee = node.func
        if isinstance(callee, ast.Name):
            is_patch = callee.id in patch_names
        elif isinstance(callee, ast.Attribute):
            receiver = callee.value
            is_patch = (
                callee.attr == "patch"
                or callee.attr in {"setattr", "delattr"}
                or (
                    callee.attr in {"object", "multiple"}
                    and (
                        (isinstance(receiver, ast.Name) and receiver.id in patch_names)
                        or (isinstance(receiver, ast.Attribute) and receiver.attr == "patch")
                    )
                )
            )
        else:
            continue
        if not is_patch:
            continue
        targets = node.args[:1] + [keyword.value for keyword in node.keywords if keyword.arg == "target"]
        for target in targets:
            if not isinstance(target, ast.Constant) or not isinstance(target.value, str):
                continue
            hits.extend(
                (node.lineno, target.value, module) for module in touched if target.value == module or target.value.startswith(module + ".")
            )
    return sorted(hits)


def ast_test_count(tree):
    count = 0
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            count += 1
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            count += ast_test_count(node)
    return count


def test_tree_modes(repo, tip):
    entries = git(repo, "ls-tree", "-r", "--full-tree", "-z", tip, "--", "tests/")
    modes = {}
    for entry in entries.split(b"\0"):
        if entry:
            metadata, name = entry.split(b"\t", 1)
            path = os.fsdecode(name)
            if path.endswith(".py"):
                modes[path] = metadata.split(b" ", 1)[0]
    return modes


def scan_tests(repo, tip, paths, touched, origins, unparseable):
    imports, patches, counts, reexports = {}, {}, {}, {}
    for path in sorted(paths):
        source = git(repo, "show", f"{tip}:{path}")
        tree = parse_python(source, path, unparseable)
        if tree is None:
            continue
        statements = list(import_statements(tree, path))
        imports[path] = imported_modules(statements)
        if is_test_file(path):
            reexport_hits = set()
            for module, aliases in statements:
                if module is None:
                    continue
                for alias in aliases:
                    if alias.name == "*":
                        continue
                    for origin in touched.intersection(origins.get((module, alias.name), ())):
                        reexport_hits.add((module, alias.name, origin))
            if reexport_hits:
                reexports[path] = reexport_hits
        hits = find_patch_hits(tree, touched)
        if hits:
            patches[path] = hits
        counts[path] = ast_test_count(tree)
    return imports, patches, counts, reexports


def find_importers(imports, patches, reexports, touched):
    reached = {path: modules & touched for path, modules in imports.items()}
    for path, hits in reexports.items():
        reached[path].update(origin for _, _, origin in hits)
    direct = {path: ", ".join(sorted(modules)) for path, modules in reached.items() if modules and is_test_file(path)}
    for path, hits in patches.items():
        reached[path].update(module for _, _, module in hits)

    helpers = defaultdict(list)
    for path, modules in reached.items():
        name = path.rsplit("/", 1)[-1]
        if modules and not is_test_file(path) and name != "conftest.py":
            helpers[module_name(path)].append(path)

    one_hop, conftests = {}, {}
    for path, modules in reached.items():
        name = path.rsplit("/", 1)[-1]
        is_test = is_test_file(path)
        if path in direct:
            continue
        if not (is_test or name == "conftest.py"):
            continue
        via = {helper for module in imports[path] & helpers.keys() for helper in helpers[module]}
        for parent in PurePosixPath(path).parents:
            initializer = str(parent / "__init__.py")
            if reached.get(initializer):
                via.add(initializer)
        routes = [", ".join(sorted(modules))] if name == "conftest.py" and modules else []
        routes.extend(f"{helper} -> {', '.join(sorted(reached[helper]))}" for helper in sorted(via))
        if routes:
            entries = conftests if name == "conftest.py" else one_hop
            entries[path] = " | ".join(routes)
    return direct, one_hop, conftests


def find_package_exec(imports, packages, executing, direct, patch_targets, side_effects):
    entries = {}
    blocking = set()
    for path, modules in imports.items():
        if not is_test_file(path) or path in direct or path in patch_targets:
            continue
        route_packages = sorted(modules & executing.keys())
        if not route_packages:
            continue
        entries[path] = " | ".join(f"{packages[package]} -> {', '.join(sorted(executing[package]))}" for package in route_packages)
        if any(executing[package] & side_effects for package in route_packages):
            blocking.add(path)
    return entries, blocking


def print_areas(paths, missing):
    totals = Counter("/".join(path.split("/")[:2]) for path in paths)
    gaps = Counter("/".join(path.split("/")[:2]) for path in missing)
    for area, total in sorted(totals.items()):
        print(f"  AREA {area}: {total} total, {gaps[area]} missing")


def print_importers(label, entries, selection, *, also_patches=None, reexports=None, blocking=()):
    also_patches = also_patches or {}
    reexports = reexports or {}
    missing = entries.keys() - selection
    print(f"{label}: {len(entries)}")
    for path in sorted(entries):
        prefix = "BLOCKING " if path in blocking else ""
        status = "MISSING " if path in missing else ""
        print(f"  {prefix}{status}{path} -> {entries[path]}")
        for package, name, origin in sorted(reexports.get(path, ())):
            print(f"    via re-export {package}.{name} -> {origin}")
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


def print_summary(direct, one_hop, conftests, unparseable, patch_targets, package_exec, package_exec_blocking, legs_over_cap):
    print(
        f"booking_check: direct missing {direct}, one-hop missing {one_hop}, conftest {conftests}, "
        f"unparseable {unparseable}, patch-target missing {patch_targets}, package-exec missing {package_exec}, "
        f"package-exec blocking missing {package_exec_blocking}, legs over cap {legs_over_cap}"
    )


def check_booking(args):
    selection, legs_over_cap = read_booking(args)
    repo = args.repo
    git(repo, "rev-parse", "--git-dir")
    base, tip = commit(repo, args.base), commit(repo, args.tip)
    worktree = None
    if args.collect:
        if git(repo, "rev-parse", "--is-inside-work-tree").strip() != b"true" or commit(repo, "HEAD") != tip:
            raise ValueError("--collect requires a working tree with HEAD equal to TIP")
        worktree = Path(os.fsdecode(git(repo, "rev-parse", "--show-toplevel")).rstrip("\n"))
    merge_base = git(repo, "merge-base", base, tip).decode("ascii").strip()
    sources, deleted, tip_sources = touched_sources(repo, base, tip)
    touched = set(sources.values())
    print(f"base: {base}\ntip: {tip}\nmerge-base: {merge_base}")
    print(f"touched modules: {len(touched)}")
    for module in sorted(touched):
        print(f"  {module}")
    for path in sorted(deleted):
        print(f"  DELETED {path}")

    unparseable = {}

    @cache
    def read_tip_tree(path):
        return parse_python(git(repo, "show", f"{tip}:{path}"), path, unparseable)

    effects = find_side_effects(repo, merge_base, sources, tip_sources, read_tip_tree, unparseable) if touched else {}
    for module, statements in sorted(effects.items()):
        for kind, line in statements:
            print(f"SIDE-EFFECT {module}: {kind} at line {line}")
    print(f"SIDE-EFFECT MODULES: {len(effects)}")

    modes = test_tree_modes(repo, tip)
    for path in sorted(selection - modes.keys()):
        print(f"NOT-AT-TIP {path}")
    symlinks = {path for path, mode in modes.items() if mode == b"120000"}
    for path in sorted(symlinks):
        print(f"SYMLINK {path}")
    paths = modes.keys() - symlinks
    if not any(is_test_file(path) for path in paths):
        print("no test files under tests/ at TIP")
        return 3
    if not touched:
        print("no src modules touched: nothing to check")
        print_summary(0, 0, 0, 0, 0, 0, 0, legs_over_cap)
        if symlinks:
            return 3
        return 1 if legs_over_cap else 4

    packages, package_imports, bindings = scan_source_packages(tip_sources, read_tip_tree)
    origins, cycles = resolve_reexports(bindings)
    for package, name in sorted(cycles):
        print(f"REEXPORT-CYCLE {package}.{name}")
    imports, patches, counts, reexports = scan_tests(repo, tip, paths, touched, origins, unparseable)
    for path, error in sorted(unparseable.items()):
        print(f"UNPARSEABLE {path}: {error}")
    direct, one_hop, conftests = find_importers(imports, patches, reexports, touched)
    direct_patches = {path: hits for path, hits in patches.items() if path in direct}
    patch_targets = {path: hits for path, hits in patches.items() if is_test_file(path) and path not in direct}
    executing = executing_packages(package_imports, touched)
    package_exec, blocking = find_package_exec(imports, packages, executing, direct, patch_targets, effects.keys())
    missing_direct = print_importers("DIRECT", direct, selection, also_patches=direct_patches, reexports=reexports)
    missing_one_hop = print_importers("ONE-HOP", one_hop, selection)
    print_conftests(conftests, selection)
    missing_patch_targets = print_patch_targets(patch_targets, selection)
    missing_package_exec = print_importers("PACKAGE-EXEC", package_exec, selection, blocking=blocking)
    missing_blocking = missing_package_exec & blocking
    missing = missing_direct | missing_one_hop | missing_patch_targets
    print(f"AST TEST COUNTS: {sum(counts[path] for path in missing)}")
    for path in sorted(missing):
        print(f"  {path}: {counts[path]}")
    collection_failed = False
    if worktree is not None and not symlinks:
        if missing and commit(worktree, "HEAD") != tip:
            raise ValueError("--collect requires a working tree with HEAD equal to TIP")
        collection_failed = collect_tests(worktree, missing)
    print_summary(
        len(missing_direct),
        len(missing_one_hop),
        len(conftests),
        len(unparseable),
        len(missing_patch_targets),
        len(missing_package_exec),
        len(missing_blocking),
        legs_over_cap,
    )
    if unparseable or symlinks or collection_failed:
        return 3
    return int(bool(missing_direct or missing_patch_targets or missing_blocking or legs_over_cap))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    parser.add_argument("--repo", type=Path, default=Path("."), help="repository (defaults to the current directory's repository)")
    parser.add_argument("--base", required=True)
    parser.add_argument("--tip", required=True)
    parser.add_argument("--selection", type=Path, help="file of booked test paths and node IDs")
    parser.add_argument("--leg", type=Path, action="append", default=[], help="one runner call's test paths and node IDs (repeatable)")
    parser.add_argument("--runner", type=Path, help="runner script (required with --leg)")
    parser.add_argument("--collect", action="store_true")
    args = parser.parse_args()
    if args.selection is None and not args.leg:
        parser.error("at least one of --selection and --leg is required")
    if args.leg and args.runner is None:
        parser.error("--leg requires --runner")
    try:
        return check_booking(args)
    except ValueError as exc:
        print(f"booking_check: {exc}", file=sys.stderr)
        return 2
    except (GitError, OSError, RunnerCapError) as exc:
        print(f"booking_check: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
