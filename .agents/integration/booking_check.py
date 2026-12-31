#!/usr/bin/env python3
"""booking_check.py finds tests missing from a booking that import or patch changed modules.

  booking_check.py [--repo PATH] --base REF --tip REF [--selection FILE]
                   [--leg FILE ... --runner PATH] [--collect]

The diff starts at the merge-base. Deleted source files, including the old
side of a rename, are listed separately and their modules still match imports
and patches. The scan reads tests/ and source modules from TIP's git objects.
The stop rule resolves import forms found in source and fails closed on the
unsupported package and loop forms below. Any Git symlink under tests/ or a
source root at TIP or the merge-base is reported as SYMLINK path and exits 3.
Every booking check scans TIP for four backlog shapes and exits 3 if any
are found. BACKLOG-SHAPE lines report the shape ID, path and line.
Test basenames use pytest's default patterns, test_*.py and *_test.py. Other
Python files are helpers, with conftest.py reported separately. Ancestor test-package
__init__.py files count as implicit imports. ONE-HOP and CONFTEST can reach
touched modules through a helper's imports or patches. PACKAGE-EXEC reports
tests that load a source initializer which imports a touched module, possibly
through other source initializers.
A PACKAGE-EXEC route to a touched module with a SIDE-EFFECT change makes the
test BLOCKING. When the diff touches source Python, a test whose imports load
an UNDECIDABLE package shows BLOCKING (undecidable P) even without recorded
reach to a touched module. An explicit from-import of an unbound lazy name
shows BLOCKING (lazy name P.n unbound) when P.n is also absent as a module
at TIP. These two rules also apply to DIRECT and PATCH-TARGET files. Other
PACKAGE-EXEC entries are informational.
SRC-ROUTE reports tests and conftests whose shortest import route to a
touched module passes through another source module. It shows the first
source module on the route as the carrier and counts the intervening modules
as hops. This tier is informational. Conftests are reported once per file.
Only the shortest route is shown. The scan can over-report routes because it
counts TYPE_CHECKING and function-local imports and treats `from pkg import name`
as a dependency on `pkg.name` whenever that module exists, even if `pkg` binds a
different object as `name`. String or dynamic imports (importlib, __import__),
plugin discovery, sys.path changes and data read at run time are outside the scan.
AST counts include nested Test* classes.

SIDE-EFFECT compares top-level statements at the merge-base and TIP as
multisets of AST dumps without locations, paired with resolved decorator
origins in each ref's own file. The checker reports added and removed side
effects and treats statements that only bind names under these rules as
definitions. An unresolvable decorator anywhere in either version of a
changed module is also a side effect, including in a deleted module.

- Imports, type aliases, docstrings, pass and a bare ellipsis are definitions.
- Assignments, including annotated and augmented assignments, are definitions
  when every target is a name or a tuple or list of names. The value can be
  any expression. Deleting plain names is also a definition. Assigning to or
  deleting an attribute or subscript is a side effect.
- A def or async def is a definition if every decorator is pure. A class also
  needs a body containing only definitions and no metaclass= keyword.
- An if, try (including except, else and finally), for, async for or while is
  a definition when every body contains only definitions, recursively. A
  for-target must contain only names. A decorated function or class at any
  depth inside a loop body makes the loop a side effect.

Every other statement is a side effect, including bare calls, other expression
statements, with, assert, raise and match.

Decorator calls are classified by their callee. The pure origins are
dataclasses.dataclass, typing.final, typing_extensions.final, typing.override,
typing_extensions.override, functools.wraps, functools.lru_cache,
functools.cache, functools.cached_property, contextlib.contextmanager,
contextlib.asynccontextmanager, abc.abstractmethod, and the builtins property,
staticmethod and classmethod. The checker resolves imports and their aliases
in the module's own file at the ref being checked. Relative imports resolve
to absolute origins from the file's source package. A module name with multiple
bindings or a non-import binding has no import origin. A star import leaves
module origins uncertain. A bare builtin is available when the name is unbound
throughout the module and the enclosing class. An assignment, including an
augmented assignment, del or for-target that writes an attribute of an
import-bound name anywhere in the file makes decorators from that module
unresolvable, including other aliases and explicit from-imports. Unresolved
decorators and decorators from other origins are side effects.

A method's x.setter, x.getter or x.deleter is pure when x comes from an earlier
method in the same class decorated with pure property, with no intervening
rebinding. Class-local imports can supply decorator origins after the import.
Bindings that might come from a preceding conditional suite are unresolved.

A constructor or other function called while binding a name can itself
register an object, write a file or set an environment variable. The checker
cannot see those effects statically.

RE-EXPORT makes an explicit from-import DIRECT when any module on a re-export
chain is touched. In an initializer, import X and import X.Y bind X to module
X. An aliased import binds the alias to the full module. Explicit from-import
bindings can be followed for up to 20 steps. A star import creates no tracked
bindings. If X.a is a module and X's initializer also binds a by an import from
elsewhere, from X import a is undecidable in the importing initializer.
A cycle or step limit makes the starting package undecidable and keeps the
origins already visited. A top-level assignment whose value is an imported
name or an attribute chain rooted in one also makes the package undecidable.
These cases are reported as UNDECIDABLE P: <construct> at line N. A package
with module-level __getattr__ relies on TYPE_CHECKING imports to mirror its
lazy exports for static resolution. Attribute access such as import P
followed by P.n is ignored.

Patch detection scans every Python file under tests/. It recognizes patch, patch.object,
and patch.multiple, including attribute forms such as mock.patch.object and
aliases imported from unittest.mock or mock. It also recognizes X.setattr and
X.delattr. The first positional argument or target= must be a string constant
equal to a touched module or starting with its name followed by a dot.
Computed targets and dynamic imports are ignored.

Supply a selection or one or more legs. Each file needs at least one entry
after ignoring blanks and comments. Control characters below U+0020 and
U+007F anywhere in an entry are usage errors. Every part of a node ID
separated by :: needs a name. Node IDs book the whole file. The checker does
not verify that the node exists inside it. NOT-AT-TIP is informational because
a booking can run on a trial merge. The selection and legs book their union.
With --leg, --runner is required. Each leg entry counts as one runner path
against that leg's cap. The cap is the last exact MAXPATHS=<digits> line in
the adjacent run.conf. Every line containing MAXPATHS must use that exact
form. Without an override, the checker reads every literal ${MAXPATHS:-N}
in the raw runner text. At least one is required and their values must agree.
Both files must exist and be UTF-8. RUNNER CAP reports the value and origin.

Without --collect the checker writes nothing. --collect requires HEAD to
match TIP and runs pytest collection on missing DIRECT, ONE-HOP and
PATCH-TARGET files. Collection executes test imports and can write whatever
those imports write.

Exit 0 if all blocking files are booked and the legs fit, 1 for a missing
blocking file or an over-cap leg, 2 for usage, a bad ref or a bad selection or
leg file, 3 for a backlog shape at TIP, a symlink under tests/ or a source root,
no test files at TIP, unparseable Python, Git errors, failed collection or an
unknown runner cap, and 4 when only the absence of source Python changes stops
the coverage check.
Mutants cover rules with a one-change regression.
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
SRC_ROUTE_WARN = 200
COLLECTION_MARKERS = (
    ("default", ()),
    ("timing_sensitive", ("-m", "timing_sensitive")),
    ("testcontainer", ("-m", "testcontainer")),
)
COLLECTED = re.compile(r"^(?:=+\s*)?(?:(\d+)(?:/\d+)?|no) tests? collected\b", re.MULTILINE)
RUNNER_DEFAULT = re.compile(r"\$\{MAXPATHS:-([0-9]+)\}")
CAP_OVERRIDE = re.compile(r"MAXPATHS=([0-9]+)")
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
DECORATED_STATEMENTS = (*FUNCTIONS, ast.ClassDef)
FOR_STATEMENTS = (ast.For, ast.AsyncFor)
LOOP_STATEMENTS = (*FOR_STATEMENTS, ast.While)
TRY_STATEMENTS = (ast.Try, getattr(ast, "TryStar", ast.Try))
CONDITIONAL_BLOCKS = (ast.If, *LOOP_STATEMENTS, *TRY_STATEMENTS, ast.With, ast.AsyncWith)
TYPE_ALIAS = getattr(ast, "TypeAlias", ())
MATCH_STATEMENT = getattr(ast, "Match", ())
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
        with path.open(encoding="utf-8", newline="\n") as entries:
            lines = list(entries)
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"cannot read {label} {path}: {exc}") from exc
    selected = []
    for number, line in enumerate(lines, 1):
        line = line.removesuffix("\r\n") if line.endswith("\r\n") else line.removesuffix("\n")
        entry = line.strip()
        if not line.strip(" \t") or entry.startswith("#"):
            continue
        file, *node_parts = entry.split("::")
        if (
            not file.startswith("tests/")
            or not file.endswith(".py")
            or any(part in {"", ".", ".."} for part in file.split("/"))
            or any(ord(character) < 32 or ord(character) == 127 for character in line)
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
        script = runner.read_text(encoding="utf-8")
        cap = None
        origin = "runner default"
        with config.open(encoding="utf-8", newline="\n") as lines:
            for number, line in enumerate(lines, 1):
                line = line.removesuffix("\n")
                if match := CAP_OVERRIDE.fullmatch(line):
                    cap = int(match[1])
                    origin = "run.conf"
                elif "MAXPATHS" in line:
                    raise RunnerCapError(f"{config}:{number}: expected MAXPATHS=<digits>")
        if cap is None:
            defaults = {int(value) for value in RUNNER_DEFAULT.findall(script)}
            if not defaults:
                raise RunnerCapError(f"{runner}: missing ${{MAXPATHS:-N}} default")
            if len(defaults) > 1:
                raise RunnerCapError(f"{runner}: conflicting MAXPATHS defaults")
            cap = defaults.pop()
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


def touched_sources(repo, base, tip, present):
    changed = git_paths(repo, "diff", "--name-only", "-z", "--no-renames", "--no-relative", f"{base}...{tip}", "--")
    sources = {
        path: module_name(path[len(root) :]) for path in changed for root in SOURCE_ROOTS if path.startswith(root) and path.endswith(".py")
    }
    return sources, sources.keys() - present


def tree_modes(repo, rev):
    roots = [root.rstrip("/") for root in SOURCE_ROOTS]
    entries = git(repo, "ls-tree", "-r", "--full-tree", "-z", rev, "--", "tests", *roots)
    modes = {}
    for entry in entries.split(b"\0"):
        if entry:
            metadata, name = entry.split(b"\t", 1)
            modes[os.fsdecode(name)] = metadata.split(b" ", 1)[0]
    return modes


def from_import_module(node, package):
    if not node.level:
        return node.module
    if node.level > len(package):
        return None
    anchor = ".".join(package[: len(package) - node.level + 1])
    return f"{anchor}.{node.module}" if node.module else anchor


def import_statements(tree, path):
    package = path.split("/")[:-1]
    nodes = [node for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))]
    for node in sorted(nodes, key=lambda node: (node.lineno, node.col_offset)):
        if isinstance(node, ast.Import):
            yield None, node.names, node.lineno
        else:
            module = from_import_module(node, package)
            if module is not None:
                yield module, node.names, node.lineno


def imported_modules(statements):
    names = set()
    for module, aliases, _ in statements:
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


def node_bindings(node, package):
    """Yield the names bound directly by a node and their import origins, if known."""
    if isinstance(node, ast.Import):
        for alias in node.names:
            name = alias.asname or alias.name.split(".", 1)[0]
            yield name, alias.name if alias.asname else name
        return
    if isinstance(node, ast.ImportFrom):
        module = from_import_module(node, package)
        for alias in node.names:
            origin = f"{module}.{alias.name}" if module is not None and alias.name != "*" else None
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


def scope_children(node):
    if isinstance(node, TYPE_ALIAS):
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
                yield child


def scope_nodes(node):
    pending = [node]
    while pending:
        member = pending.pop()
        yield member
        pending.extend(reversed(list(scope_children(member))))


def scope_bindings(node, package=()):
    """Yield names bound in this scope and their import origins, if known."""
    for member in scope_nodes(node):
        yield from node_bindings(member, package)


def imported_attribute_writes(tree, package):
    """Yield the possible import origins of written receivers in each Python scope."""

    def scan_body(body, enclosing, parameters=(), *, is_class=False):
        local = defaultdict(set)
        for name in parameters:
            local[name] = set()
        for statement in body:
            for name, origin in scope_bindings(statement, package):
                candidates = local[name]
                if origin is not None:
                    candidates.add(origin)
        bindings = {**enclosing, **local}
        # A class namespace is visible to its body and to headers evaluated there.
        # The bodies of its methods and nested classes inherit the enclosing scope.
        for statement in body:
            yield from visit(statement, bindings, enclosing if is_class else bindings)

    def visit(node, bindings, enclosing):
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)) and isinstance(node.value, ast.Name):
            name = node.value.id
            for origin in bindings.get(name, ()):
                yield name, origin
        for field, value in ast.iter_fields(node):
            if field == "body" and isinstance(node, DECORATED_STATEMENTS):
                parameters = (
                    (arg.arg for arg in ast.iter_child_nodes(node.args) if isinstance(arg, ast.arg)) if isinstance(node, FUNCTIONS) else ()
                )
                yield from scan_body(value, enclosing, parameters, is_class=isinstance(node, ast.ClassDef))
                continue
            children = value if isinstance(value, list) else (value,)
            for child in children:
                if isinstance(child, ast.AST):
                    yield from visit(child, bindings, enclosing)

    yield from scan_body(tree.body, {})


class DefinitionClassifier:
    def __init__(self, tree, package):
        self.package = package
        self.first_statement = next(iter(tree.body), None)
        self.module_bindings = {}
        self.function_names = set()
        self.decorator_origins = {}
        self.written_imports = set(imported_attribute_writes(tree, package))
        self.written_modules = {origin for _, origin in self.written_imports}
        for stmt in tree.body:
            for name, origin in scope_bindings(stmt, package):
                self.module_bindings[name] = None if name in self.module_bindings else origin

    def resolve_name(self, name, class_bindings, class_names):
        if name in class_bindings:
            return class_bindings[name]
        if name in self.function_names or "*" in self.function_names or "*" in class_bindings or "*" in self.module_bindings:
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
        definitions = True
        for index, stmt in enumerate(body):
            is_definition = self.is_definition(stmt, class_names, class_bindings, docstring=docstring and index == 0)
            if not is_definition:
                definitions = False
            if class_bindings is None:
                continue
            is_property = is_definition and isinstance(stmt, FUNCTIONS) and "builtins.property" in self.decorator_origins[stmt]
            for name, origin in scope_bindings(stmt, self.package):
                class_bindings[name] = origin if isinstance(stmt, (ast.Import, ast.ImportFrom)) else None
            if is_property:
                class_bindings[stmt.name] = PROPERTY_MEMBER
        return definitions

    def is_definition(self, stmt, class_names=(), class_bindings=None, *, docstring=False):
        if isinstance(stmt, (ast.Import, ast.ImportFrom, ast.Pass, TYPE_ALIAS)):
            return True
        if isinstance(stmt, (ast.Assign, ast.Delete)):
            return all(is_name_target(target) for target in stmt.targets)
        if isinstance(stmt, (ast.AnnAssign, ast.AugAssign)):
            return is_name_target(stmt.target)
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            return stmt.value.value is Ellipsis or (docstring and isinstance(stmt.value.value, str))
        if isinstance(stmt, DECORATED_STATEMENTS):
            origins = []
            for decorator in stmt.decorator_list:
                origin = self.decorator_origin(decorator, class_bindings or {}, class_names)
                if isinstance(origin, str) and origin.rpartition(".")[0] in self.written_modules:
                    origin = None
                origins.append(origin)
            self.decorator_origins[stmt] = tuple(origins)
            pure = all(origin in PURE_DECORATORS or (origin is PROPERTY_ACCESSOR and isinstance(stmt, FUNCTIONS)) for origin in origins)
            if isinstance(stmt, ast.ClassDef):
                names = {name for member in stmt.body for name, _ in scope_bindings(member)}
                body_is_pure = self.body_is_definitions(stmt.body, names, {}, docstring=True)
                return pure and body_is_pure and all(keyword.arg != "metaclass" for keyword in stmt.keywords)
            # Visit function bodies for the decorator scan. Local names can shadow module origins.
            outer_names = self.function_names
            self.function_names = (
                outer_names
                | {arg.arg for arg in ast.iter_child_nodes(stmt.args) if isinstance(arg, ast.arg)}
                | {name for member in stmt.body for name, _ in scope_bindings(member)}
                | {param.name for param in getattr(stmt, "type_params", ())}
            )
            try:
                self.body_is_definitions(stmt.body, (), None)
            finally:
                self.function_names = outer_names
            return pure
        if isinstance(stmt, (ast.If, *LOOP_STATEMENTS, *TRY_STATEMENTS)):
            return self.compound_is_definition(stmt, class_names, class_bindings)
        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            self.body_is_definitions(stmt.body, class_names, invalidate_bindings(class_bindings, stmt.items))
        elif isinstance(stmt, MATCH_STATEMENT):
            for case in stmt.cases:
                header = (stmt.subject, case.pattern, case.guard)
                self.body_is_definitions(case.body, class_names, invalidate_bindings(class_bindings, header))
        return False

    def compound_is_definition(self, stmt, class_names, class_bindings):
        if isinstance(stmt, TRY_STATEMENTS):
            definitions = self.body_is_definitions(stmt.body, class_names, class_bindings)
            after_body = invalidate_bindings(class_bindings, stmt.body)
            for handler in stmt.handlers:
                local = invalidate_bindings(after_body, (handler.type,)) if handler.type is not None else after_body
                if local is not None and handler.name is not None:
                    local = {**local, handler.name: None}
                if not self.body_is_definitions(handler.body, class_names, local):
                    definitions = False
            before_finally = invalidate_bindings(after_body, (*stmt.handlers, *stmt.orelse))
            else_is_pure = self.body_is_definitions(stmt.orelse, class_names, after_body)
            finally_is_pure = self.body_is_definitions(stmt.finalbody, class_names, before_finally)
            return definitions and else_is_pure and finally_is_pure
        header = (stmt.iter, stmt.target) if isinstance(stmt, FOR_STATEMENTS) else (stmt.test,)
        local = invalidate_bindings(class_bindings, header)
        before_else = local if isinstance(stmt, ast.If) else invalidate_bindings(local, stmt.body)
        body_is_pure = self.body_is_definitions(stmt.body, class_names, local)
        else_is_pure = self.body_is_definitions(stmt.orelse, class_names, before_else)
        if isinstance(stmt, FOR_STATEMENTS) and not is_name_target(stmt.target):
            return False
        if isinstance(stmt, LOOP_STATEMENTS) and any(
            isinstance(node, DECORATED_STATEMENTS) and node.decorator_list for member in stmt.body for node in ast.walk(member)
        ):
            return False
        return body_is_pure and else_is_pure


def invalidate_bindings(class_bindings, nodes):
    """Keep possible class-local names as shadows with unknown origins."""
    if class_bindings is None:
        return None
    return {**class_bindings, **{name: None for node in nodes if node is not None for name, _ in scope_bindings(node)}}


def top_level_statements(tree, package):
    classifier = DefinitionClassifier(tree, package)
    statements = defaultdict(list)
    for stmt in tree.body:
        is_definition = classifier.is_definition(stmt, docstring=stmt is classifier.first_statement)
        origins = tuple(classifier.decorator_origins[node] for node in ast.walk(stmt) if classifier.decorator_origins.get(node))
        statements[ast.dump(stmt), origins].append((stmt, is_definition))
    unresolved = set()
    for node in ast.walk(tree):
        if isinstance(node, DECORATED_STATEMENTS) and node.decorator_list:
            origins = classifier.decorator_origins.get(node, (None,) * len(node.decorator_list))
            unresolved.update(
                (decorator.lineno, ast.unparse(decorator))
                for decorator, origin in zip(node.decorator_list, origins, strict=True)
                if origin is None
            )
    return statements, unresolved


def changed_side_effects(statements, other):
    # Pair equal occurrences in source order and report the remaining copies.
    changed = [
        stmt for identity, nodes in statements.items() for stmt, is_definition in nodes[len(other.get(identity, ())) :] if not is_definition
    ]
    return sorted(changed, key=lambda stmt: (stmt.lineno, stmt.col_offset))


def find_side_effects(repo, merge_base, sources, base_paths, tip_paths, read_tip_tree, unparseable):
    effects = defaultdict(list)
    empty = ast.Module(body=[], type_ignores=[])
    for path, module in sorted(sources.items()):
        base = empty
        if path in base_paths:
            base = parse_python(git(repo, "show", f"{merge_base}:{path}"), f"{path} (merge-base)", unparseable)
        tip = read_tip_tree(path) if path in tip_paths else empty
        if base is None or tip is None:
            continue
        relative = next(path[len(root) :] for root in SOURCE_ROOTS if path.startswith(root))
        package = relative.split("/")[:-1]
        try:
            before, unresolved_before = top_level_statements(base, package)
            after, unresolved_after = top_level_statements(tip, package)
            added = changed_side_effects(after, before)
            removed = changed_side_effects(before, after)
        except RecursionError as exc:
            unparseable[path] = f"cannot compare top-level statements: {exc}"
            continue
        for stmt in (*added, *removed):
            kind = type(stmt).__name__
            if getattr(stmt, "decorator_list", ()):
                kind += " (decorated)"
            effects[module].append((kind, stmt.lineno))
        for line, expression in sorted(unresolved_before | unresolved_after):
            effects[module].append((f"unresolvable decorator {expression}", line))
    return effects


def source_module_index(paths):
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
    return modules


def source_import_names(paths, modules):
    names = set(modules)
    # Tracked directories can also be imported as namespace packages.
    for root in SOURCE_ROOTS:
        for path in paths:
            if path.startswith(root):
                parts = path[len(root) :].split("/")
                names.update(".".join(parts[:depth]) for depth in range(1, len(parts)))
    return names


def class_rebinding_writes(tree):
    for cls in ast.walk(tree):
        if not isinstance(cls, ast.ClassDef):
            continue
        outer_names = set()
        last_binding = {}
        writes = []
        annotation_only = set()
        for stmt in cls.body:
            for node in scope_nodes(stmt):
                if isinstance(node, (ast.Global, ast.Nonlocal)):
                    outer_names.update(node.names)
                if isinstance(node, ast.AnnAssign) and node.value is None:
                    annotation_only.add(node.target)
                if node in annotation_only or (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Del)):
                    continue
                if isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)) and isinstance(node.value, ast.Name):
                    writes.append(node)
                for name, _ in node_bindings(node, ()):
                    position = (node.lineno, node.col_offset)
                    last_binding[name] = max(last_binding.get(name, position), position)
        for write in writes:
            receiver = write.value.id
            if receiver not in outer_names and last_binding.get(receiver, (0, 0)) > (write.lineno, write.col_offset):
                yield write.lineno, f"class-local binding of {receiver} after attribute write"


def conditional_aliases(tree, imported_names):
    pending = [(tree, False)]
    while pending:
        node, inside_block = pending.pop()
        if isinstance(node, DECORATED_STATEMENTS):
            continue
        if inside_block and isinstance(node, (ast.Assign, ast.AnnAssign)):
            value = node.value
            while isinstance(value, ast.Attribute):
                value = value.value
            if isinstance(value, ast.Name) and value.id in imported_names:
                yield node.lineno, f"conditional alias of imported name {value.id}"
        inside_block = inside_block or isinstance(node, CONDITIONAL_BLOCKS)
        pending.extend((child, inside_block) for child in ast.iter_child_nodes(node))


def import_binding_names(statements):
    return {
        alias.asname or (alias.name.split(".", 1)[0] if module is None else alias.name)
        for module, aliases, _ in statements
        for alias in aliases
        if alias.name != "*"
    }


def scan_source_backlog(paths, modules, tip_import_names, read_tip_tree, source_imports):
    hits = []
    lazy_bindings = {}
    initializer_imports = {}
    for path in sorted(paths):
        relative = next(path[len(root) :] for root in SOURCE_ROOTS if path.startswith(root))
        tree = read_tip_tree(path)
        if tree is None:
            continue
        hits.extend(("B1", path, line, detail) for line, detail in class_rebinding_writes(tree))
        is_initializer = relative.endswith("/__init__.py")
        if source_imports is None and not is_initializer:
            continue
        statements = list(import_statements(tree, relative))
        package = module_name(relative)
        if source_imports is not None and modules[package][0] == path:
            source_imports[package] = imported_modules(statements)
        if not is_initializer:
            continue
        initializer_imports[path] = statements
        imported_names = import_binding_names(statements)
        hits.extend(("B2", path, line, detail) for line, detail in conditional_aliases(tree, imported_names))
        if modules[package][0] == path and any(isinstance(node, FUNCTIONS) and node.name == "__getattr__" for node in scope_nodes(tree)):
            lazy_bindings[package] = imported_names

    for path, statements in initializer_imports.items():
        for module, aliases, line in statements:
            if module not in lazy_bindings:
                continue
            for alias in aliases:
                name = alias.name
                if name != "*" and name not in lazy_bindings[module] and f"{module}.{name}" not in tip_import_names:
                    hits.append(("B3", path, line, f"unbound lazy import {module}.{name}"))
    return hits


def scan_source_packages(modules, deleted_modules, read_tip_tree):
    packages, imports, raw_bindings = {}, {}, {}
    undecidable = defaultdict(set)
    lazy_packages = set()
    for package, (path, relative) in modules.items():
        if not relative.endswith("/__init__.py"):
            continue
        tree = read_tip_tree(path)
        if tree is None:
            continue
        statements = list(import_statements(tree, relative))
        packages[package] = path
        imports[package] = imported_modules(statements)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names):
                undecidable[package].add((node.lineno, "star import"))
        names = defaultdict(set)
        for module, aliases, line in statements:
            for alias in aliases:
                if module is None:
                    name = alias.asname or alias.name.split(".", 1)[0]
                    names[name].add((alias.name if alias.asname else name, None, line))
                    continue
                if alias.name != "*":
                    names[alias.asname or alias.name].add((module, alias.name, line))
        raw_bindings[package] = names
        for stmt in tree.body:
            if isinstance(stmt, FUNCTIONS) and stmt.name == "__getattr__":
                lazy_packages.add(package)
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                value = stmt.value
                while isinstance(value, ast.Attribute):
                    value = value.value
                if isinstance(value, ast.Name) and value.id in names:
                    undecidable[package].add((stmt.lineno, "re-export by assignment"))

    # Check the importing package after collecting the possible bindings in all initializers.
    bindings = {}
    for package, raw_names in raw_bindings.items():
        names = defaultdict(set)
        for name, candidates in raw_names.items():
            for module, symbol, line in candidates:
                submodule = f"{module}.{symbol}"
                if symbol is not None and (submodule in modules or submodule in deleted_modules):
                    shadowed = any(
                        bound_module != submodule and (bound_module, bound_symbol) != (module, symbol)
                        for bound_module, bound_symbol, _ in raw_bindings.get(module, {}).get(symbol, ())
                    )
                    if not shadowed:
                        names[name].add((submodule, None, line))
                        continue
                    if submodule in modules:
                        undecidable[package].add((line, f"shadowing submodule {submodule}"))
                        continue
                names[name].add((module, symbol, line))
        bindings[package] = names
    return packages, imports, bindings, undecidable, lazy_packages, modules.keys()


def resolve_reexports(bindings, undecidable):
    origins = defaultdict(set)

    def follow(start, module, symbol, seen, line):
        origins[start].add(module)
        if symbol is None or symbol not in bindings.get(module, {}):
            return
        key = (module, symbol)
        reason = "cycle" if key in seen else "step limit" if len(seen) >= 20 else None
        if reason is not None:
            package, name = start
            undecidable[package].add((line, f"re-export {name} hits {reason}"))
            return
        for next_module, next_symbol, _ in bindings[module][symbol]:
            follow(start, next_module, next_symbol, seen | {key}, line)

    for package, names in bindings.items():
        for name, candidates in names.items():
            start = (package, name)
            origins[start].add(package)
            for module, symbol, line in candidates:
                follow(start, module, symbol, {start}, line)
    return origins


def executing_packages(imports, touched, undecidable):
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
    # Propagate uncertainty even where the touched-module graph has no route.
    blocked_by = defaultdict(set)
    pending = [(package, package) for package in undecidable]
    while pending:
        package, cause = pending.pop()
        if cause not in blocked_by[package]:
            blocked_by[package].add(cause)
            pending.extend((importer, cause) for importer in importers[package])
    return {package: modules for package, modules in reached.items() if modules}, blocked_by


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


def scan_tests(repo, tip, paths, touched, origins, lazy_packages, tip_modules, unparseable, backlog_shapes, tip_import_names):
    imports, patches, counts, reexports = {}, {}, {}, {}
    unbound_lazy = defaultdict(set)
    for path in sorted(paths):
        source = git(repo, "show", f"{tip}:{path}")
        tree = parse_python(source, path, unparseable)
        if tree is None:
            continue
        statements = list(import_statements(tree, path))
        for module, aliases, line in statements:
            if module in tip_import_names and any(alias.name == "*" for alias in aliases):
                backlog_shapes.append(("B4", path, line, f"wildcard import from source module {module}"))
        if not touched:
            continue
        imports[path] = imported_modules(statements)
        if is_test_file(path):
            reexport_hits = set()
            for module, aliases, _ in statements:
                if module is None:
                    continue
                for alias in aliases:
                    if alias.name == "*":
                        continue
                    if module in lazy_packages and (module, alias.name) not in origins and f"{module}.{alias.name}" not in tip_modules:
                        unbound_lazy[path].add((module, alias.name))
                    for origin in touched.intersection(origins.get((module, alias.name), ())):
                        reexport_hits.add((module, alias.name, origin))
            if reexport_hits:
                reexports[path] = reexport_hits
        hits = find_patch_hits(tree, touched)
        if hits:
            patches[path] = hits
        counts[path] = ast_test_count(tree)
    return imports, patches, counts, reexports, unbound_lazy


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


def find_package_exec(imports, packages, executing, blocked_by, direct, patch_targets, side_effects, unbound_lazy):
    entries = {}
    blocking = {}
    for path, modules in imports.items():
        if not is_test_file(path):
            continue
        undecidable_routes = modules & blocked_by.keys()
        lazy_names = unbound_lazy.get(path, ())
        if not (undecidable_routes or lazy_names) and (path in direct or path in patch_targets):
            continue
        route_packages = modules & executing.keys()
        lazy_routes = {package for package, _ in lazy_names}
        if not (route_packages or undecidable_routes or lazy_routes):
            continue
        entries[path] = " | ".join(
            f"{packages[package]} -> {', '.join(sorted(executing[package]))}" if package in executing else packages[package]
            for package in sorted(route_packages | undecidable_routes | lazy_routes)
        )
        causes = {cause for package in undecidable_routes for cause in blocked_by[package]}
        if causes or any(executing[package] & side_effects for package in route_packages):
            blocking[path] = "BLOCKING" + "".join(f" (undecidable {cause})" for cause in sorted(causes)) + " "
        if lazy_names:
            reasons = "".join(f" (lazy name {package}.{name} unbound)" for package, name in sorted(lazy_names))
            blocking[path] = blocking.get(path, "BLOCKING").rstrip() + reasons + " "
    return entries, blocking


def find_source_routes(source_imports, test_imports, test_paths, touched, excluded):
    test_modules = {path: module_name(path) for path in test_paths}
    # Deleted touched modules can still terminate a route.
    nodes = source_imports.keys() | test_modules.values() | touched
    importers = defaultdict(set)
    for module, dependencies in source_imports.items():
        for dependency in dependencies & nodes:
            importers[dependency].add(module)
    for path, module in test_modules.items():
        dependencies = nodes.intersection(test_imports.get(path, ()))
        for parent in PurePosixPath(path).parents:
            initializer = str(parent / "__init__.py")
            if initializer in test_modules:
                dependencies.add(test_modules[initializer])
        for dependency in dependencies:
            importers[dependency].add(module)

    distances = dict.fromkeys(touched, 0)
    parents = {}
    frontier = touched
    while frontier:
        following = set()
        # Each importer is first visited from the smallest parent at this distance.
        for module in sorted(frontier):
            for importer in importers.get(module, ()):
                if importer in distances:
                    continue
                distances[importer] = distances[module] + 1
                parents[importer] = module
                following.add(importer)
        frontier = following

    entries = {}
    for path in test_imports:
        module = test_modules[path]
        if path in excluded or module not in parents:
            continue
        if not (is_test_file(path) or path.endswith("/conftest.py")):
            continue
        hops = distances[module] - 1
        route = []
        while module in parents:
            module = parents[module]
            route.append(module)
        carrier = next((name for name in route[:-1] if name in source_imports), None)
        if carrier is not None:
            entries[path] = hops, carrier, route
    return entries


def print_areas(paths, missing):
    totals = Counter("/".join(path.split("/")[:2]) for path in paths)
    gaps = Counter("/".join(path.split("/")[:2]) for path in missing)
    for area, total in sorted(totals.items()):
        print(f"  AREA {area}: {total} total, {gaps[area]} missing")


def print_importers(label, entries, selection, *, also_patches=None, reexports=None, blocking=None):
    also_patches = also_patches or {}
    reexports = reexports or {}
    blocking = blocking or {}
    missing = entries.keys() - selection
    print(f"{label}: {len(entries)}")
    for path in sorted(entries):
        prefix = blocking.get(path, "")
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


def print_source_routes(entries, selection):
    carriers = Counter(carrier for _, carrier, _ in entries.values())
    tests_by_carrier = Counter()
    missing_tests_by_carrier = Counter()
    missing = set()
    for path, (_, carrier, _) in entries.items():
        if path.endswith("/conftest.py"):
            directory = path.rsplit("/", 1)[0] + "/"
            if not any(booked.startswith(directory) for booked in selection):
                missing.add(path)
        else:
            tests_by_carrier[carrier] += 1
            if path not in selection:
                missing.add(path)
                missing_tests_by_carrier[carrier] += 1

    one_hop = sum(hops == 1 for hops, _, _ in entries.values())
    print(f"SRC-ROUTE: {len(entries)} (hops=1 {one_hop}, deeper {len(entries) - one_hop})")
    for carrier in sorted(carriers, key=lambda name: (-tests_by_carrier[name], name)):
        print(f"  CARRIER {carrier}: {tests_by_carrier[carrier]} tests, {missing_tests_by_carrier[carrier]} missing")
    for path, (hops, carrier, route) in sorted(entries.items()):
        status = "MISSING " if path in missing else ""
        label = "CONFTEST " if path.endswith("/conftest.py") else ""
        print(f"  {status}{label}{path} hops={hops} carrier={carrier} route={' -> '.join([path, *route])}")
    print_areas(entries, missing)
    if len(entries) > SRC_ROUTE_WARN:
        top = sorted(carriers.items(), key=lambda item: (-item[1], item[0]))[:5]
        print(f"SRC-ROUTE SIZE WARNING: {len(entries)} files; carriers: {', '.join(f'{name} {count}' for name, count in top)}")
    missing_one_hop = sum(entries[path][0] == 1 for path in missing)
    return missing_one_hop, len(missing) - missing_one_hop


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


def print_backlog_shapes(hits):
    for shape, path, line, detail in sorted(hits):
        print(f"BACKLOG-SHAPE {shape}: {path}:{line} {detail}")
    return len(hits)


def print_summary(
    direct,
    one_hop,
    conftests,
    unparseable,
    patch_targets,
    package_exec,
    package_exec_blocking,
    legs_over_cap,
    backlog_count,
    src_route_missing=(0, 0),
):
    suffix = f", backlog shapes {backlog_count}" if backlog_count else ""
    src_one_hop, src_deeper = src_route_missing
    src_route_suffix = f", src-route missing {src_one_hop + src_deeper} (hops=1 {src_one_hop}, deeper {src_deeper})"
    print(
        f"booking_check: direct missing {direct}, one-hop missing {one_hop}, conftest {conftests}, "
        f"unparseable {unparseable}, patch-target missing {patch_targets}, package-exec missing {package_exec}, "
        f"package-exec blocking missing {package_exec_blocking}, legs over cap {legs_over_cap}{src_route_suffix}{suffix}"
    )


def check_booking(args):
    runner_error = None
    try:
        selection, legs_over_cap = read_booking(args)
    except RunnerCapError as exc:
        runner_error = exc
        selection, legs_over_cap = set(), 0
    repo = args.repo
    git(repo, "rev-parse", "--git-dir")
    base, tip = commit(repo, args.base), commit(repo, args.tip)
    worktree = None
    if args.collect:
        if git(repo, "rev-parse", "--is-inside-work-tree").strip() != b"true" or commit(repo, "HEAD") != tip:
            raise ValueError("--collect requires a working tree with HEAD equal to TIP")
        worktree = Path(os.fsdecode(git(repo, "rev-parse", "--show-toplevel")).rstrip("\n"))
    merge_base = git(repo, "merge-base", base, tip).decode("ascii").strip()
    base_modes, tip_modes = tree_modes(repo, merge_base), tree_modes(repo, tip)
    symlinks = {path for modes in (base_modes, tip_modes) for path, mode in modes.items() if mode == b"120000"}
    sources, deleted = touched_sources(repo, base, tip, tip_modes.keys())
    tip_files = {path for path, mode in tip_modes.items() if mode in {b"100644", b"100755"}}
    tip_sources = {path for path in tip_files if path.startswith(SOURCE_ROOTS)}
    source_python = {path for path in tip_sources if path.endswith(".py")}
    modules = source_module_index(source_python)
    tip_import_names = source_import_names(tip_modes, modules)
    paths = {path for path in tip_files if path.startswith("tests/") and path.endswith(".py")}
    unparseable = {}

    def parse_tip_tree(path):
        return parse_python(git(repo, "show", f"{tip}:{path}"), path, unparseable)

    cached_tip_tree = cache(parse_tip_tree)

    def read_tip_tree(path):
        if path in sources or path.endswith("/__init__.py"):
            return cached_tip_tree(path)
        return parse_tip_tree(path)

    touched = set(sources.values())
    has_tests = True
    if not any(is_test_file(path) for path in paths):
        has_tests = False
    blocked = bool(symlinks) or runner_error is not None
    coverage_touched = touched if has_tests and not blocked else set()
    source_imports = {module: set() for module in modules} if coverage_touched else None
    backlog_shapes = scan_source_backlog(source_python, modules, tip_import_names, read_tip_tree, source_imports)
    for path in sorted(symlinks):
        print(f"SYMLINK {path}")
    if not blocked:
        print(f"base: {base}\ntip: {tip}\nmerge-base: {merge_base}")
        print(f"touched modules: {len(touched)}")
        for module in sorted(touched):
            print(f"  {module}")
        for path in sorted(deleted):
            print(f"  DELETED {path}")

        effects = find_side_effects(repo, merge_base, sources, base_modes, tip_sources, read_tip_tree, unparseable) if touched else {}
        for module, statements in sorted(effects.items()):
            for kind, line in statements:
                print(f"SIDE-EFFECT {module}: {kind} at line {line}")
        print(f"SIDE-EFFECT MODULES: {len(effects)}")
    for path in sorted(selection - paths if not blocked else ()):
        print(f"NOT-AT-TIP {path}")
    if not blocked:
        if not has_tests:
            print("no test files under tests/ at TIP")
        elif not touched:
            print("no src modules touched: import and patch coverage check skipped")

    origins, lazy_packages, tip_modules = {}, set(), modules.keys()
    if coverage_touched:
        packages, package_imports, bindings, undecidable, lazy_packages, tip_modules = scan_source_packages(
            modules, {sources[path] for path in deleted}, read_tip_tree
        )
        origins = resolve_reexports(bindings, undecidable)
        for package, constructs in sorted(undecidable.items()):
            for line, construct in sorted(constructs):
                print(f"UNDECIDABLE {package}: {construct} at line {line}")
    imports, patches, counts, reexports, unbound_lazy = scan_tests(
        repo, tip, paths, coverage_touched, origins, lazy_packages, tip_modules, unparseable, backlog_shapes, tip_import_names
    )
    backlog_count = print_backlog_shapes(backlog_shapes)
    backlog_incomplete = backlog_count > 0
    if not blocked or backlog_count:
        for path, error in sorted(unparseable.items()):
            print(f"UNPARSEABLE {path}: {error}")
    if not coverage_touched:
        if (has_tests and not blocked) or backlog_count:
            print_summary(0, 0, 0, len(unparseable), 0, 0, 0, legs_over_cap, backlog_count)
        if runner_error is not None:
            raise runner_error
        if blocked or not has_tests or unparseable or backlog_incomplete:
            return 3
        return 1 if legs_over_cap else 4

    direct, one_hop, conftests = find_importers(imports, patches, reexports, touched)
    direct_patches = {path: hits for path, hits in patches.items() if path in direct}
    patch_targets = {path: hits for path, hits in patches.items() if is_test_file(path) and path not in direct}
    executing, blocked_by = executing_packages(package_imports, touched, undecidable)
    package_exec, blocking = find_package_exec(
        imports, packages, executing, blocked_by, direct, patch_targets, effects.keys(), unbound_lazy
    )
    missing_direct = print_importers("DIRECT", direct, selection, also_patches=direct_patches, reexports=reexports)
    missing_one_hop = print_importers("ONE-HOP", one_hop, selection)
    print_conftests(conftests, selection)
    missing_patch_targets = print_patch_targets(patch_targets, selection)
    missing_package_exec = print_importers("PACKAGE-EXEC", package_exec, selection, blocking=blocking)
    missing_blocking = missing_package_exec & blocking.keys()
    excluded = direct.keys() | one_hop.keys() | conftests.keys() | patch_targets.keys() | package_exec.keys()
    source_routes = find_source_routes(source_imports, imports, paths, coverage_touched, excluded)
    src_route_missing = print_source_routes(source_routes, selection)
    missing = missing_direct | missing_one_hop | missing_patch_targets
    print(f"AST TEST COUNTS: {sum(counts[path] for path in missing)}")
    for path in sorted(missing):
        print(f"  {path}: {counts[path]}")
    collection_failed = False
    if worktree is not None:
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
        backlog_count,
        src_route_missing,
    )
    if unparseable or collection_failed or backlog_incomplete:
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
