"""Match a function against a reviewed outline of its guards, effects and exits.

A whole-body digest says only that a body changed. An outline says which
statements must keep their content, their order and the branch that holds them,
so it still refuses after the digest has been accepted for a new body.

An outline is Python source in which ``...`` elides what was not reviewed:

* as a statement, any run of statements, including none, that can fall through
  to the next statement shown;
* as a positional call argument, any other arguments of that call, those before
  and after it matching from each end;
* as any other expression, that expression.

Everything else must match exactly. Without a ``...`` between them two outline
statements are adjacent, and a branch the source has but the outline omits is a
mismatch. ``effects`` names calls that may occur only as often as the outline
shows them, wherever in the function they are; taking one aside under another
name, or naming it in a string, counts as an occurrence. ``refusals`` lists, in
source order, each ``if`` ending in ``raise`` that the outline elides.

The outline binds what it shows. It does not follow values, so an operand
rebound inside an elided run, or an unlisted call placed there, is left to the
digest of the whole body.
"""

import ast
import textwrap
from collections import Counter

_BLOCKS = ("body", "orelse", "finalbody")


def _elided(node):
    value = node.value if isinstance(node, ast.Expr) else node
    return isinstance(value, ast.Constant) and value.value is Ellipsis


class _Matcher:
    def __init__(self):
        self.matched = 0
        self.furthest = (-1, "")
        self.call = (-1, "")

    def _missing(self, want):
        if self.matched > self.furthest[0]:
            self.furthest = (self.matched, ast.unparse(want).splitlines()[0])
        return False

    @staticmethod
    def _continues(rest, elided):
        """Whether control can still fall through the elided run to what the outline shows next."""
        return not rest or not any(isinstance(statement, (ast.Return, ast.Raise, ast.Break, ast.Continue)) for statement in elided)

    def statements(self, wanted, actual):
        if not wanted:
            return not actual or self._missing(actual[0])
        want, *rest = wanted
        if _elided(want):
            while rest and _elided(rest[0]):
                del rest[0]
            return any(self.statements(rest, actual[start:]) for start in range(len(actual) + 1) if self._continues(rest, actual[:start]))
        if not actual:
            return self._missing(want)
        before = self.matched
        if not self.statement(want, actual[0]):
            return self._missing(want)
        self.matched += 1
        if self.statements(rest, actual[1:]):
            return True
        self.matched = before
        return False

    def statement(self, want, have):
        if type(want) is not type(have):
            return False
        expected, found = dict(ast.iter_fields(want)), dict(ast.iter_fields(have))
        nested = {*_BLOCKS, "handlers"}
        if isinstance(want, (ast.FunctionDef, ast.AsyncFunctionDef)):
            nested |= {"args", "returns"}
        if not all(self.value(expected.get(field), found.get(field)) for field in want._fields if field not in nested):
            return False
        before = self.matched
        for field in _BLOCKS:
            if field in expected and not self.statements(expected[field], found[field]):
                self.matched = before
                return False
        wanted_handlers, handlers = expected.get("handlers", []), found.get("handlers", [])
        if len(wanted_handlers) != len(handlers) or not all(map(self.statement, wanted_handlers, handlers)):
            self.matched = before
            return False
        return True

    def value(self, want, have):
        if isinstance(want, ast.AST):
            if _elided(want):
                return have is not None
            if type(want) is not type(have):
                return False
            if isinstance(want, ast.Call):
                same_callee = self.value(want.func, have.func)
                opened = any(_elided(argument) for argument in want.args)
                if same_callee and (self._open_arguments(want, have) if opened else self._fields(want, have)):
                    return True
                if same_callee and self.matched > self.call[0]:
                    self.call = (self.matched, ast.unparse(want.func))
                return False
            return self._fields(want, have)
        if isinstance(want, list):
            return isinstance(have, list) and len(want) == len(have) and all(map(self.value, want, have))
        return type(want) is type(have) and want == have

    def _fields(self, want, have):
        expected, found = dict(ast.iter_fields(want)), dict(ast.iter_fields(have))
        return all(
            self.value(expected.get(field), found.get(field)) for field in want._fields if field not in {"ctx", "kind", "type_comment"}
        )

    def _open_arguments(self, want, have):
        gap = next(index for index, argument in enumerate(want.args) if _elided(argument))
        leading, trailing = want.args[:gap], want.args[gap + 1 :]
        keywords = {keyword.arg: keyword.value for keyword in have.keywords}
        return (
            len(leading) + len(trailing) <= len(have.args)
            and all(map(self.value, leading, have.args))
            and all(map(self.value, trailing, have.args[len(have.args) - len(trailing) :]))
            and all(keyword.arg in keywords and self.value(keyword.value, keywords[keyword.arg]) for keyword in want.keywords)
        )


def _uses(nodes, name):
    """Count every mention of an effect: called, taken aside, or named in a string."""
    leaf = name.rpartition(".")[2]
    return sum(
        (isinstance(node, ast.Name) and node.id == leaf)
        or (isinstance(node, ast.Attribute) and node.attr == leaf)
        or (isinstance(node, ast.Constant) and node.value == leaf)
        for root in nodes
        for node in ast.walk(root)
    )


def _refusals(nodes):
    """List each ``if`` that ends in ``raise``, in source order."""
    found = []
    for node in nodes:
        if isinstance(node, ast.If) and isinstance(node.body[-1], ast.Raise):
            found.append(ast.unparse(node.test))
        found.extend(_refusals(ast.iter_child_nodes(node)))
    return found


def unshown_refusals(body, wanted):
    """List the refusals of ``body`` that the outline does not show."""
    shown = Counter(_refusals(wanted))
    unshown = []
    for refusal in _refusals(body):
        if shown[refusal]:
            shown[refusal] -= 1
        else:
            unshown.append(refusal)
    return tuple(unshown)


def reviewed_order_failure(function, outline, effects=(), refusals=()):
    """Return what departs from the reviewed outline, or ``None``."""
    wanted = ast.parse(textwrap.dedent(outline)).body
    body = list(function.body)
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
        del body[0]
    matcher = _Matcher()
    if not matcher.statements(wanted, body):
        call = f" (nearest changed call: {matcher.call[1]})" if matcher.call[1] else ""
        return f"{function.name} departs from its reviewed order at: {matcher.furthest[1]}{call}"
    changed = [name for name in effects if _uses(wanted, name) != _uses(body, name)]
    if changed:
        return f"{function.name} has an unreviewed call: {', '.join(changed)}"
    actual = unshown_refusals(body, wanted)
    if actual == tuple(refusals):
        return None
    moved = [*(Counter(refusals) - Counter(actual)), *(Counter(actual) - Counter(refusals))]
    return f"{function.name} has a changed refusal: {moved[0] if moved else 'order'}"
