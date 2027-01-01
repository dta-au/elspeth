"""Safe expression parser for gate conditions.

Uses Python's ast module to parse and evaluate expressions in a restricted
subset of Python. This is NOT eval() - it's a secure whitelist-based parser.

The parser operates in two phases:
1. Parse-time validation: Reject forbidden constructs at construction
2. Evaluation: Safely execute the validated AST against a context namespace

Security model:
- Plugins are system code (trusted), but config expressions could come from
  config files that might be misconfigured or tampered with
- This parser is defense-in-depth - restricting what expressions can do
- A value that an expression makes has a bounded length (``core.expression_growth``)
"""

from __future__ import annotations

import ast
import math
import operator
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

import elspeth.contracts.errors as contract_errors
from elspeth.contracts.trust_boundary import trust_boundary
from elspeth.core.expression_growth import GrowthBudget, growing_literals

if TYPE_CHECKING:
    from elspeth.contracts import PipelineRow


class ExpressionSecurityError(Exception):
    """Raised when expression contains forbidden constructs."""


class ExpressionSyntaxError(Exception):
    """Raised when expression is not valid Python syntax."""


ExpressionEvaluationKind = Literal[
    "missing_key",
    "index_out_of_range",
    "incompatible_types",
    "division_by_zero",
    "arithmetic_overflow",
    "invalid_value",
    "non_finite_result",
    "result_too_large",
    "unexpected_error",
]


class ExpressionEvaluationError(Exception):
    """Raised when expression evaluation fails at runtime.

    This wraps operational errors (KeyError, ZeroDivisionError, TypeError)
    that occur when evaluating expressions against a context. Unlike
    ExpressionSecurityError (rejected at parse time) or ExpressionSyntaxError
    (invalid Python syntax), this occurs when the expression is valid but
    fails during evaluation.

    The message is value-free, so every consumer may record it as audit text
    (value_transform's reason, a gate's failed node state): it names types,
    lengths and what the operator wrote into the expression, never a value
    the row supplied. A lookup key or index computed from the row prints as a
    placeholder (the rule ``templates.py`` applies to a template's lookups),
    and the operand exception is not chained (``from None``): the text of a
    ``KeyError`` or ``int()`` failure is the row value itself. ``kind`` is the
    stable, value-free classification of the failed arm.
    """

    def __init__(self, message: str, *, kind: ExpressionEvaluationKind) -> None:
        super().__init__(message)
        self.kind: ExpressionEvaluationKind = kind


# Allowed comparison operators (immutable to prevent runtime tampering)
_COMPARISON_OPS: MappingProxyType[type[ast.cmpop], Any] = MappingProxyType(
    {
        ast.Eq: operator.eq,
        ast.NotEq: operator.ne,
        ast.Lt: operator.lt,
        ast.LtE: operator.le,
        ast.Gt: operator.gt,
        ast.GtE: operator.ge,
        ast.Is: operator.is_,
        ast.IsNot: operator.is_not,
        ast.In: lambda a, b: a in b,
        ast.NotIn: lambda a, b: a not in b,
    }
)

# Allowed binary operators (immutable to prevent runtime tampering)
_BINARY_OPS: MappingProxyType[type[ast.operator], Any] = MappingProxyType(
    {
        ast.Add: operator.add,
        ast.Sub: operator.sub,
        ast.Mult: operator.mul,
        ast.Div: operator.truediv,
        ast.FloorDiv: operator.floordiv,
        ast.Mod: operator.mod,
    }
)

# The operators that can make a value longer than their operands, and the check
# that runs before each: the value must not exist before it is allowed.
_GROWING_OPS: MappingProxyType[type[ast.operator], Callable[[GrowthBudget, Any, Any], str | None]] = MappingProxyType(
    {
        ast.Add: GrowthBudget.add,
        ast.Mult: GrowthBudget.multiply,
        ast.Mod: GrowthBudget.format,
    }
)

# Allowed unary operators (immutable to prevent runtime tampering)
_UNARY_OPS: MappingProxyType[type[ast.unaryop], Any] = MappingProxyType(
    {
        ast.Not: operator.not_,
        ast.USub: operator.neg,
        ast.UAdd: operator.pos,
    }
)

# Allowed boolean operators (immutable to prevent runtime tampering)
_BOOL_OPS: MappingProxyType[type[ast.boolop], str] = MappingProxyType(
    {
        ast.And: "and",
        ast.Or: "or",
    }
)


def _starts_with(value: object, prefix: object) -> bool:
    """Compare two actual strings without offsets, tuple prefixes or normalization."""
    if type(value) is not str or type(prefix) is not str:
        raise TypeError("starts_with requires two strings")
    return str.startswith(value, prefix)


def _word_count(value: object) -> int:
    """Count whitespace-delimited tokens without exposing a list or coercing data."""
    if type(value) is not str:
        raise TypeError("word_count requires a string")
    return len(str.split(value))


def _numeric_decimal_fraction(value: object) -> Fraction:
    """Represent an already numeric value's decimal spelling, not its binary expansion."""
    if type(value) is int:
        return Fraction(value)
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("decimal_within requires finite numbers")
        return Fraction(str(value))
    raise TypeError("decimal_within requires numbers, excluding booleans")


def _decimal_within(left: object, right: object, tolerance: object) -> bool:
    """Inclusive absolute comparison of decimal spellings, independent of Decimal context."""
    left_value = _numeric_decimal_fraction(left)
    right_value = _numeric_decimal_fraction(right)
    bound = _numeric_decimal_fraction(tolerance)
    if bound < 0:
        raise ValueError("decimal_within requires a nonnegative tolerance")
    return abs(left_value - right_value) <= bound


# Safe built-in functions allowed in expressions (immutable to prevent runtime tampering).
# Only non-coercive operations are permitted. Coercive builtins (str, int, float, bool)
# are forbidden because they silently normalize Tier 2 data in gate expressions,
# masking upstream contract bugs and weakening audit attributability. str→str case
# folding coerces nothing — the no-coercion rule targets TYPE coercion.
#
# The str callables MUST be the unbound str.* descriptors, never lambdas:
# str.lower(5) raises TypeError, which visit_Call wraps into a clean
# ExpressionEvaluationError; a lambda's AttributeError would ride evaluate()'s
# crash-through tuple into the caller unwrapped. Do NOT add str-returning
# entries to _ALWAYS_NUMERIC_BUILTINS. The separate typed scalar helpers expose
# no string methods or intermediate containers; arbitrary split/format/replace
# calls remain forbidden (format is a known sandbox-escape vector).
_SAFE_BUILTINS: MappingProxyType[str, Any] = MappingProxyType(
    {
        "len": len,
        "abs": abs,
        "lower": str.lower,
        "upper": str.upper,
        "strip": str.strip,
        "casefold": str.casefold,
        "starts_with": _starts_with,
        "word_count": _word_count,
        "decimal_within": _decimal_within,
    }
)


_SAFE_CONSTANTS: frozenset[str] = frozenset({"True", "False", "None"})

# Stand in for a subscript key / index the expression computes from the row
# (``row[row['code']]``, ``row['items'][row['i']]``): its value is row data.
# Same wording as templates.py's ``_UNSPELLED_KEY``.
_UNSPELLED_KEY = "<a key the expression does not spell out>"
_UNSPELLED_INDEX = "<an index the expression does not spell out>"

# Allowed builtins whose result is statically guaranteed to be numeric (never
# bool or str). Used by is_provably_non_routable() to reject gate conditions
# that can never produce a route label.
_ALWAYS_NUMERIC_BUILTINS: frozenset[str] = frozenset({"len", "abs", "word_count"})
_ALWAYS_BOOLEAN_BUILTINS: frozenset[str] = frozenset({"starts_with", "decimal_within"})

_SAFE_BUILTIN_ARITIES: MappingProxyType[str, tuple[int, int]] = MappingProxyType(
    {
        "len": (1, 1),
        "abs": (1, 1),
        "lower": (1, 1),
        "upper": (1, 1),
        "strip": (1, 2),
        "casefold": (1, 1),
        "starts_with": (2, 2),
        "word_count": (1, 1),
        "decimal_within": (3, 3),
    }
)


# Expression node types the grammar handles, split by disposition.  Adding a
# new visit_* method to a visitor is NOT sufficient to admit a type — it must
# also appear here.  This prevents brute-force bypass where defining a
# handler silently whitelists a new AST construct.
#
# Allowed constructs: the validator validates their children recursively
# (some arms via generic_visit, the stateful ones via explicit self.visit) and
# _ExpressionEvaluator has a visit_* arm for every one of them (both enforced
# at import time by _assert_visitor_coupling below).
_ALLOWED_EXPR_TYPES: frozenset[type] = frozenset(
    {
        ast.Name,
        ast.Subscript,
        ast.Attribute,
        ast.Call,
        ast.Compare,
        ast.BoolOp,
        ast.BinOp,
        ast.UnaryOp,
        ast.Constant,
        ast.List,
        ast.Dict,
        ast.Tuple,
        ast.Set,
        ast.IfExp,
    }
)

# Explicitly forbidden constructs: the validator's visit_* handler for each
# appends an error.  Slice belongs here — visit_Slice rejects slice syntax —
# even though subscript access itself is allowed.
_FORBIDDEN_EXPR_TYPES: frozenset[type] = frozenset(
    {
        ast.Slice,
        ast.Lambda,
        ast.ListComp,
        ast.DictComp,
        ast.SetComp,
        ast.GeneratorExp,
        ast.Await,
        ast.Yield,
        ast.YieldFrom,
        ast.NamedExpr,
        ast.JoinedStr,
        ast.FormattedValue,
        ast.Starred,
    }
)

# The validator's gate: every expression node type it recognises at all.
_HANDLED_EXPR_TYPES: frozenset[type] = _ALLOWED_EXPR_TYPES | _FORBIDDEN_EXPR_TYPES


class _ExpressionValidator(ast.NodeVisitor):
    """AST visitor that validates expressions for security.

    Raises ExpressionSecurityError if any forbidden construct is found.
    """

    def __init__(self, *, allowed_names: frozenset[str] = frozenset({"row"})) -> None:
        self.errors: list[str] = []
        self._in_call_func: bool = False  # Track if currently visiting a Call's func
        self._allowed_names = allowed_names
        self._allow_allowed_name_reference = 0
        self._allow_safe_builtin_reference = 0

    @trust_boundary(
        tier=3,
        source="one node of the parsed AST of a user-authored pipeline expression — externally authored content",
        source_param="node",
        suppresses=("R5",),
        invariant="returns True only for an ast.Constant carrying None; every other node returns False; never raises",
        non_raising=True,
    )
    def _is_none_constant(self, node: ast.expr) -> bool:
        """Check if node is a None literal.

        Since Python 3.8 the grammar represents ``None`` in source only as
        ``ast.Constant(value=None)`` — there is no ``ast.Name(id="None")``
        form, so no second arm exists here (a dormant Name arm would ADMIT a
        hypothetical future representation instead of rejecting it).
        """
        return isinstance(node, ast.Constant) and node.value is None

    @trust_boundary(
        tier=3,
        source="one expression node of the parsed AST of a user-authored pipeline expression — externally authored content",
        source_param="node",
        suppresses=("R5",),
        invariant=(
            "returns True only for an allowed name, an allowed-name.get call, or a subscript chain "
            "rooted in either; other syntax returns False; call arguments are validated separately by visit_Call; never raises"
        ),
        non_raising=True,
    )
    def _is_allowed_derived(self, node: ast.expr) -> bool:
        """Check if node is an allowed name or derived from allowed name access.

        Handles: row, row['x'], row['x']['y'], row.get('x')['y'],
        and any name in self._allowed_names with subscript chains.
        """
        if isinstance(node, ast.Name) and node.id in self._allowed_names:
            return True
        if isinstance(node, ast.Subscript):
            return self._is_allowed_derived(node.value)
        # row.get(...) calls return row-derived data
        return (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in self._allowed_names
            and node.func.attr == "get"
        )

    def visit_Name(self, node: ast.Name) -> None:
        """Allow only allowed names, boolean/None literals, and safe builtin names."""
        if node.id in _SAFE_CONSTANTS:
            return
        if node.id in _SAFE_BUILTINS:
            if self._allow_safe_builtin_reference > 0:
                return
            self.errors.append(f"Bare builtin name: {node.id!r} (only direct calls are allowed)")
            return
        if node.id in self._allowed_names:
            if self._allow_allowed_name_reference > 0:
                return
            self.errors.append(f"Bare allowed name: {node.id!r} (use {node.id}['field'] or {node.id}.get('field'))")
            return
        self.errors.append(f"Forbidden name: {node.id!r}")

    @trust_boundary(
        tier=3,
        source="one Subscript node of the parsed AST of a user-authored pipeline expression — externally authored content",
        source_param="node",
        suppresses=("R5",),
        invariant="records a validation error in self.errors for slice syntax and non-allowed receivers; never raises on malformed input",
        non_raising=True,
    )
    def visit_Subscript(self, node: ast.Subscript) -> None:
        """Allow subscript access on allowed-name-derived data only."""
        # Reject slice syntax (defense-in-depth, also caught by visit_Slice)
        if isinstance(node.slice, ast.Slice):
            self.errors.append("Slice syntax (e.g., [1:3]) is forbidden")
        # Restrict subscript to allowed-name-derived data
        if not self._is_allowed_derived(node.value):
            self.errors.append(f"Subscript access is only allowed on allowed names; got subscript on {ast.dump(node.value)}")
        self._allow_allowed_name_reference += 1
        try:
            self.visit(node.value)
        finally:
            self._allow_allowed_name_reference -= 1
        self.visit(node.slice)

    def visit_Slice(self, node: ast.Slice) -> None:
        """Reject slice syntax."""
        self.errors.append("Slice syntax (e.g., [1:3]) is forbidden")

    @trust_boundary(
        tier=3,
        source="one Attribute node of the parsed AST of a user-authored pipeline expression — externally authored content",
        source_param="node",
        suppresses=("R5",),
        invariant=(
            "records a validation error in self.errors unless the receiver is a bare allowed name "
            "and the attribute is get in call-function context; visits the receiver; never raises on malformed syntax"
        ),
        non_raising=True,
    )
    def visit_Attribute(self, node: ast.Attribute) -> None:
        """Allow only .get method access on allowed names when called."""
        if isinstance(node.value, ast.Name) and node.value.id in self._allowed_names:
            self._allow_allowed_name_reference += 1
            try:
                self.visit(node.value)
            finally:
                self._allow_allowed_name_reference -= 1
            if node.attr != "get":
                self.errors.append(f"Forbidden attribute: {node.attr!r} (only 'get' is allowed)")
            elif not self._in_call_func:
                # name.get without a call is forbidden - returns method object
                self.errors.append(f"Bare '{node.value.id}.get' is forbidden; use '{node.value.id}.get(key)'")
            return
        self.errors.append(f"Forbidden attribute access: {node.attr!r}")
        self.visit(node.value)

    def visit_Call(self, node: ast.Call) -> None:
        """Allow .get() calls on allowed names and safe builtin calls."""
        # Allow name.get() with exactly 1 argument (for any allowed name)
        if (
            isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in self._allowed_names
            and node.func.attr == "get"
        ):
            caller_name = node.func.value.id
            if len(node.args) != 1:
                self.errors.append(
                    f"{caller_name}.get() requires exactly 1 argument (key only), got {len(node.args)}. "
                    f"Default values are forbidden — they fabricate data the source never provided. "
                    f"Use '{caller_name}.get(key) is not None' to test for field presence."
                )
            if node.keywords:
                self.errors.append(f"{caller_name}.get() does not accept keyword arguments")
            # Visit func with context flag set to allow row.get attribute
            self._in_call_func = True
            try:
                self.visit(node.func)
            finally:
                self._in_call_func = False
            # Visit arguments normally
            for arg in node.args:
                self.visit(arg)
            return

        # Allow safe builtin calls: len(), abs()
        if isinstance(node.func, ast.Name) and node.func.id in _SAFE_BUILTINS:
            if node.keywords:
                self.errors.append(f"{node.func.id}() does not accept keyword arguments")
            minimum, maximum = _SAFE_BUILTIN_ARITIES[node.func.id]
            if not minimum <= len(node.args) <= maximum:
                expected = str(minimum) if minimum == maximum else f"{minimum} or {maximum}"
                self.errors.append(f"{node.func.id}() requires {expected} arguments, got {len(node.args)}")
            # Visit func name (validated by visit_Name)
            self._allow_safe_builtin_reference += 1
            try:
                self.visit(node.func)
            finally:
                self._allow_safe_builtin_reference -= 1
            # Visit arguments normally
            for arg in node.args:
                self.visit(arg)
            return

        self.errors.append(f"Forbidden function call: {ast.dump(node.func)}")
        self.generic_visit(node)

    def visit_Compare(self, node: ast.Compare) -> None:
        """Validate comparison operators."""
        # Build list of all operands for is/is not validation
        all_operands = [node.left, *node.comparators]

        for i, op in enumerate(node.ops):
            if type(op) not in _COMPARISON_OPS:
                self.errors.append(f"Forbidden comparison operator: {type(op).__name__}")
            # Restrict is/is not to None checks only
            elif type(op) in (ast.Is, ast.IsNot):
                left_operand = all_operands[i]
                right_operand = all_operands[i + 1]
                if not (self._is_none_constant(left_operand) or self._is_none_constant(right_operand)):
                    self.errors.append("'is' and 'is not' operators are only allowed for None checks")
        self.generic_visit(node)

    def visit_BoolOp(self, node: ast.BoolOp) -> None:
        """Validate boolean operators (and, or)."""
        if type(node.op) not in _BOOL_OPS:
            self.errors.append(f"Forbidden boolean operator: {type(node.op).__name__}")
        self.generic_visit(node)

    def visit_BinOp(self, node: ast.BinOp) -> None:
        """Validate binary operators."""
        if type(node.op) not in _BINARY_OPS:
            self.errors.append(f"Forbidden binary operator: {type(node.op).__name__}")
        self.generic_visit(node)

    def visit_UnaryOp(self, node: ast.UnaryOp) -> None:
        """Validate unary operators."""
        if type(node.op) not in _UNARY_OPS:
            self.errors.append(f"Forbidden unary operator: {type(node.op).__name__}")
        self.generic_visit(node)

    @trust_boundary(
        tier=3,
        source="one Constant node of the parsed AST of a user-authored pipeline expression — externally authored content",
        source_param="node",
        suppresses=("R5",),
        invariant=(
            "records a validation error in self.errors for non-finite float literals and non-primitive "
            "constant types; permitted literals return silently; never raises on malformed input"
        ),
        non_raising=True,
    )
    def visit_Constant(self, node: ast.Constant) -> None:
        """Allow literals: strings, numbers, booleans, None."""
        if node.value is None:
            return  # None is allowed
        if isinstance(node.value, float) and not math.isfinite(node.value):
            self.errors.append("Non-finite float literal is forbidden in expressions")
            return
        if isinstance(node.value, str | int | float | bool):
            return  # Primitives allowed
        self.errors.append(f"Forbidden constant type: {type(node.value).__name__}")

    def visit_List(self, node: ast.List) -> None:
        """Allow list literals for membership checks."""
        self.generic_visit(node)

    def visit_Dict(self, node: ast.Dict) -> None:
        """Allow dict literals for membership checks, but reject spread syntax."""
        # None keys indicate **spread syntax which we don't support
        for key in node.keys:
            if key is None:
                self.errors.append("Dict spread (**) is forbidden")
        self.generic_visit(node)

    def visit_Tuple(self, node: ast.Tuple) -> None:
        """Allow tuple literals for membership checks."""
        self.generic_visit(node)

    def visit_Set(self, node: ast.Set) -> None:
        """Allow set literals for membership checks."""
        self.generic_visit(node)

    def visit_IfExp(self, node: ast.IfExp) -> None:
        """Allow ternary expressions: x if condition else y."""
        self.generic_visit(node)

    # Explicitly forbidden constructs

    def visit_Lambda(self, node: ast.Lambda) -> None:
        """Lambda expressions are forbidden."""
        self.errors.append("Lambda expressions are forbidden")

    def visit_ListComp(self, node: ast.ListComp) -> None:
        """List comprehensions are forbidden."""
        self.errors.append("List comprehensions are forbidden")

    def visit_DictComp(self, node: ast.DictComp) -> None:
        """Dict comprehensions are forbidden."""
        self.errors.append("Dict comprehensions are forbidden")

    def visit_SetComp(self, node: ast.SetComp) -> None:
        """Set comprehensions are forbidden."""
        self.errors.append("Set comprehensions are forbidden")

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        """Generator expressions are forbidden."""
        self.errors.append("Generator expressions are forbidden")

    def visit_Await(self, node: ast.Await) -> None:
        """Await expressions are forbidden."""
        self.errors.append("Await expressions are forbidden")

    def visit_Yield(self, node: ast.Yield) -> None:
        """Yield expressions are forbidden."""
        self.errors.append("Yield expressions are forbidden")

    def visit_YieldFrom(self, node: ast.YieldFrom) -> None:
        """Yield from expressions are forbidden."""
        self.errors.append("Yield from expressions are forbidden")

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        """Assignment expressions (:=) are forbidden."""
        self.errors.append("Assignment expressions (:=) are forbidden")

    def visit_JoinedStr(self, node: ast.JoinedStr) -> None:
        """F-strings are forbidden."""
        self.errors.append("F-strings are forbidden")

    def visit_FormattedValue(self, node: ast.FormattedValue) -> None:
        """Formatted values (f-string expressions) are forbidden."""
        self.errors.append("F-string expressions are forbidden")

    def visit_Starred(self, node: ast.Starred) -> None:
        """Starred expressions (*x) are forbidden."""
        self.errors.append("Starred expressions (*) are forbidden")

    def visit(self, node: ast.AST) -> None:
        """Dispatch with fail-closed default for unhandled expression nodes.

        Rejects any expression node type not in _HANDLED_EXPR_TYPES,
        regardless of whether a visit_* method exists.  This is
        defense-in-depth: if a future Python version adds a new AST
        expression type, it will be rejected here rather than silently
        passing validation.

        Non-expression AST nodes (operator types like ast.Eq, context
        markers like ast.Load, the wrapper ast.Expression) are allowed
        through because they are structural metadata, not executable
        constructs.
        """
        if isinstance(node, ast.expr) and type(node) not in _HANDLED_EXPR_TYPES:
            self.errors.append(f"Unsupported expression construct: {type(node).__name__}")
            return
        super().visit(node)


# ── Module-level coupling enforcement ─────────────────────────────────
# Every expected type must have a visit_* method, and every visit_* method
# must have a corresponding type entry.  Without this check, adding a type
# without a handler silently falls through to generic_visit — bypassing
# security validation in the validator, and (before _ExpressionEvaluator
# grew its fail-closed visit()) silently evaluating to None.
def _assert_visitor_coupling(visitor_cls: type, expected_type_names: set[str], *, label: str) -> None:
    """Raise TypeError unless visitor_cls's visit_* arms match expected_type_names exactly."""
    visitor_method_names = {name.removeprefix("visit_") for name in vars(visitor_cls) if name.startswith("visit_")}
    missing_handlers = expected_type_names - visitor_method_names
    orphan_visitors = visitor_method_names - expected_type_names
    if missing_handlers or orphan_visitors:
        parts: list[str] = []
        if missing_handlers:
            parts.append(f"types without visit_* handler: {sorted(missing_handlers)}")
        if orphan_visitors:
            parts.append(f"visit_* handlers without type entry: {sorted(orphan_visitors)}")
        raise TypeError(f"{label} handler/type coupling violation: {'; '.join(parts)}")


_assert_visitor_coupling(
    _ExpressionValidator,
    {t.__name__ for t in _HANDLED_EXPR_TYPES},
    label="_ExpressionValidator",
)


class _AllowedNameReadFinder(ast.NodeVisitor):
    """Whether a validated sub-expression reads an allowed name (``row``, a namespace).

    Used to decide whether a subscript key is config text: a key whose
    expression reads no allowed name is determined by what the operator wrote.
    Walks with ``generic_visit`` (a read-only scan over an already-validated
    tree, never an evaluation).
    """

    def __init__(self, allowed_names: frozenset[str]) -> None:
        self._allowed_names = allowed_names
        self.reads_allowed_name = False

    def visit_Name(self, node: ast.Name) -> None:
        if node.id in self._allowed_names:
            self.reads_allowed_name = True


class _ExpressionEvaluator(ast.NodeVisitor):
    """AST visitor that evaluates validated expressions."""

    # Made at the first operation that can make a longer value; reading and comparing never need it.
    _growth: GrowthBudget | None = None

    def __init__(
        self,
        context: dict[str, Any] | PipelineRow,
        *,
        allowed_names: frozenset[str] = frozenset({"row"}),
        single_name_mode: bool = True,
        growing_literals: frozenset[ast.AST],
    ) -> None:
        self._context = context
        self._growing_literals = growing_literals
        self._allowed_names = allowed_names
        # In single-name mode the context IS the value (e.g. row={"x": 5}).
        # In multi-name mode the context is a namespace dict where each
        # allowed name maps to its value (e.g. {"collections": {...}, "env": {...}}).
        self._single_name_mode = single_name_mode

    def _ensure_finite_float(self, value: Any, *, context: str) -> Any:
        """Reject non-finite floats produced inside expression evaluation."""
        if isinstance(value, float) and not math.isfinite(value):
            # repr is one of inf / -inf / nan: a closed category, not a row value.
            raise ExpressionEvaluationError(f"{context} produced non-finite float: {value!r}", kind="non_finite_result")
        return value

    def _budget(self) -> GrowthBudget:
        if self._growth is None:
            self._growth = GrowthBudget()
        return self._growth

    def _refuse_growth(self, node: ast.expr, parts: list[Any]) -> None:
        """Refuse a container literal whose computed parts add up to more than one evaluation may add."""
        refusal = self._budget().join(parts)
        if refusal is not None:
            raise ExpressionEvaluationError(f"the {type(node).__name__} literal {refusal}", kind="result_too_large")

    def visit_Expression(self, node: ast.Expression) -> Any:
        """Evaluate the top-level expression."""
        return self.visit(node.body)

    def visit_Name(self, node: ast.Name) -> Any:
        """Evaluate name references."""
        if node.id in self._allowed_names:
            if self._single_name_mode:
                # Context IS the value (e.g. evaluate({"x": 5}) for row['x'])
                return self._context
            # Namespace mode: look up name in context dict
            return self._context[node.id]
        if node.id == "True":
            return True
        if node.id == "False":
            return False
        if node.id == "None":
            return None
        if node.id in _SAFE_BUILTINS:
            return _SAFE_BUILTINS[node.id]
        # Should not reach here if validation passed
        msg = f"Unknown name: {node.id}"
        raise ExpressionSecurityError(msg)

    def visit_Constant(self, node: ast.Constant) -> Any:
        """Evaluate constants."""
        return self._ensure_finite_float(node.value, context="expression literal")

    def _key_is_spelled_out(self, key_node: ast.expr) -> bool:
        """Whether the expression text alone determines this subscript key.

        A key built only from literals (``row['price']``, ``row['items'][-1]``)
        is config text the operator wrote and is named in the message. A key
        that reads an allowed name (``row[row['code']]``) is computed from the
        row, so its value is row data and is withheld.
        """
        finder = _AllowedNameReadFinder(self._allowed_names)
        finder.visit(key_node)
        return not finder.reads_allowed_name

    def visit_Subscript(self, node: ast.Subscript) -> Any:
        """Evaluate subscript access."""
        value = self.visit(node.value)
        key = self.visit(node.slice)
        spelled_out = self._key_is_spelled_out(node.slice)
        container = type(value).__name__
        try:
            return value[key]
        except KeyError:
            key_text = f"'{key}'" if spelled_out else _UNSPELLED_KEY
            if isinstance(value, dict):
                msg = f"Field {key_text} not found in dict"
            else:
                msg = f"Key {key_text} not found in {container}"
            raise ExpressionEvaluationError(msg, kind="missing_key") from None
        except IndexError:
            # Handle out-of-range index on lists/tuples
            index_text = f"{key}" if spelled_out else _UNSPELLED_INDEX
            msg = f"Index {index_text} out of range for {container} of length {len(value)}"
            raise ExpressionEvaluationError(msg, kind="index_out_of_range") from None
        except TypeError:
            # Handle cases like subscripting None or non-subscriptable types
            key_text = f"'{key}'" if spelled_out else _UNSPELLED_KEY
            msg = f"Cannot access {key_text} (a {type(key).__name__} key) on {container}"
            raise ExpressionEvaluationError(msg, kind="incompatible_types") from None

    def visit_Attribute(self, node: ast.Attribute) -> Any:
        """Evaluate attribute access (only .get on allowed-name values)."""
        value = self.visit(node.value)
        if node.attr == "get":
            if self._single_name_mode and value is self._context:
                # Single-name mode: context is the row/dict itself
                return value.get
            if not self._single_name_mode and isinstance(node.value, ast.Name) and node.value.id in self._allowed_names:
                # Namespace mode: .get() on a top-level allowed name
                return value.get
        msg = f"Forbidden attribute access: {node.attr}"
        raise ExpressionSecurityError(msg)

    def visit_Call(self, node: ast.Call) -> Any:
        """Evaluate function calls (row.get and safe builtins)."""
        if isinstance(node.func, ast.Name) and node.func.id in _SAFE_BUILTIN_ARITIES:
            minimum, maximum = _SAFE_BUILTIN_ARITIES[node.func.id]
            if not minimum <= len(node.args) <= maximum:
                raise ExpressionSecurityError(f"Invalid argument count reached evaluator for {node.func.id}()")
        func = self.visit(node.func)
        args = [self.visit(arg) for arg in node.args]

        # Determine function label for error messages from the AST node
        if isinstance(node.func, ast.Attribute) and node.func.attr == "get":
            func_label = "row.get"
        elif isinstance(node.func, ast.Name):
            func_label = node.func.id
        else:
            func_label = "unknown"

        # Argument TYPES only: the builtins' own messages can quote an argument.
        arg_types = ", ".join(type(arg).__name__ for arg in args)
        try:
            return func(*args)
        except TypeError:
            msg = f"invalid argument to {func_label}(): cannot apply to ({arg_types})"
            raise ExpressionEvaluationError(msg, kind="incompatible_types") from None
        except OverflowError:
            msg = f"{func_label}() evaluation error: arithmetic overflow on ({arg_types})"
            raise ExpressionEvaluationError(msg, kind="arithmetic_overflow") from None
        except ValueError:
            msg = f"{func_label}() evaluation error: invalid value for ({arg_types})"
            raise ExpressionEvaluationError(msg, kind="invalid_value") from None

    def visit_Compare(self, node: ast.Compare) -> Any:
        """Evaluate comparison chains."""
        left = self.visit(node.left)
        for op, comparator in zip(node.ops, node.comparators, strict=True):
            right = self.visit(comparator)
            op_func = _COMPARISON_OPS[type(op)]
            try:
                if not op_func(left, right):
                    return False
            except TypeError:
                op_name = type(op).__name__
                msg = f"type error in comparison ({op_name}): cannot compare {type(left).__name__} and {type(right).__name__}"
                raise ExpressionEvaluationError(msg, kind="incompatible_types") from None
            left = right
        return True

    def visit_BoolOp(self, node: ast.BoolOp) -> Any:
        """Evaluate boolean operations (and, or)."""
        if isinstance(node.op, ast.And):
            for value in node.values:
                result = self.visit(value)
                if not result:
                    return result
            return result
        elif isinstance(node.op, ast.Or):
            for value in node.values:
                result = self.visit(value)
                if result:
                    return result
            return result
        msg = f"Unknown boolean operator: {type(node.op)}"
        raise ExpressionSecurityError(msg)

    def visit_BinOp(self, node: ast.BinOp) -> Any:
        """Evaluate binary operations."""
        left = self.visit(node.left)
        right = self.visit(node.right)
        op_name = type(node.op).__name__
        op_func = _BINARY_OPS[type(node.op)]
        # A number on the left stays a number, except for a whole number times a text or a list.
        if type(node.op) in _GROWING_OPS and type(left) is not float and (type(left) is not int or type(node.op) is ast.Mult):
            refusal = _GROWING_OPS[type(node.op)](self._budget(), left, right)
            if refusal is not None:
                raise ExpressionEvaluationError(f"the result of {op_name} {refusal}", kind="result_too_large")
        try:
            result = op_func(left, right)
        except ZeroDivisionError:
            msg = f"division by zero in {op_name} operation"
            raise ExpressionEvaluationError(msg, kind="division_by_zero") from None
        except TypeError:
            msg = f"type error in {op_name}: cannot apply to {type(left).__name__} and {type(right).__name__}"
            raise ExpressionEvaluationError(msg, kind="incompatible_types") from None
        except KeyError:
            # ``str % mapping`` is the one operator arm that raises KeyError from
            # row data: the format string names a key the mapping lacks. The
            # exception's text is that key (row-derived when the format string
            # or the mapping is), so only the mapping's type is named.
            msg = f"%-format key not found in {type(right).__name__} ({op_name} operation)"
            raise ExpressionEvaluationError(msg, kind="missing_key") from None
        return self._ensure_finite_float(result, context=f"{op_name} operation")

    def visit_UnaryOp(self, node: ast.UnaryOp) -> Any:
        """Evaluate unary operations."""
        operand = self.visit(node.operand)
        op_name = type(node.op).__name__
        op_func = _UNARY_OPS[type(node.op)]
        try:
            result = op_func(operand)
        except TypeError:
            msg = f"type error in unary {op_name}: cannot apply to {type(operand).__name__}"
            raise ExpressionEvaluationError(msg, kind="incompatible_types") from None
        return self._ensure_finite_float(result, context=f"unary {op_name}")

    def visit_List(self, node: ast.List) -> Any:
        """Evaluate list literals."""
        items = [self.visit(elt) for elt in node.elts]
        if node in self._growing_literals:
            self._refuse_growth(node, items)
        return items

    def visit_Dict(self, node: ast.Dict) -> Any:
        """Evaluate dict literals."""
        try:
            keys: list[ast.expr] = []
            for k in node.keys:
                if k is None:
                    raise ExpressionSecurityError("Dict spread (**) reached evaluator — validation bypass detected")
                keys.append(k)
            result = {self.visit(k): self.visit(v) for k, v in zip(keys, node.values, strict=True)}
        except TypeError:
            # Unhashable key type in dict literal
            raise ExpressionEvaluationError("cannot create dict literal: a key is unhashable", kind="incompatible_types") from None
        if node in self._growing_literals:
            self._refuse_growth(node, [part for pair in result.items() for part in pair])
        return result

    def visit_Tuple(self, node: ast.Tuple) -> Any:
        """Evaluate tuple literals."""
        items = [self.visit(elt) for elt in node.elts]
        if node in self._growing_literals:
            self._refuse_growth(node, items)
        return tuple(items)

    def visit_Set(self, node: ast.Set) -> Any:
        """Evaluate set literals."""
        try:
            result = {self.visit(elt) for elt in node.elts}
        except TypeError:
            # Unhashable type in set literal (e.g., {[1]})
            raise ExpressionEvaluationError("cannot create set literal: an element is unhashable", kind="incompatible_types") from None
        if node in self._growing_literals:
            self._refuse_growth(node, list(result))
        return result

    def visit_IfExp(self, node: ast.IfExp) -> Any:
        """Evaluate ternary expressions."""
        if self.visit(node.test):
            return self.visit(node.body)
        return self.visit(node.orelse)

    def visit(self, node: ast.AST) -> Any:
        """Dispatch with a fail-closed guard for uncovered node types.

        Deliberately stricter than the validator's guard: the validator
        generic-visits structural children (ast.Load, operator nodes), so it
        scopes its check to ast.expr.  The evaluator never visits structural
        children — each arm consumes them as attributes (node.ops, node.op,
        contexts) — so ANY node reaching visit() without an arm is a
        framework bug.  Raising here replaces generic_visit's silent None
        return, which would let a gate route on the falsy branch.
        ast.Expression is admitted explicitly: the root wrapper is not an
        ast.expr subclass, so it can never appear in _ALLOWED_EXPR_TYPES.
        """
        node_type = type(node)
        if node_type is not ast.Expression and node_type not in _ALLOWED_EXPR_TYPES:
            raise ExpressionSecurityError(f"Evaluator has no handler for {node_type.__name__} nodes")
        return super().visit(node)


_assert_visitor_coupling(
    _ExpressionEvaluator,
    {t.__name__ for t in _ALLOWED_EXPR_TYPES} | {"Expression"},
    label="_ExpressionEvaluator",
)


@dataclass(frozen=True)
class StaticFieldReads:
    """Statically resolvable top-level field reads of one allowed name.

    ``complete`` is False when the expression reads the name with a key that
    is not a string literal, so ``fields`` understates the true read set.
    """

    fields: frozenset[str]
    complete: bool


class ExpressionParser:
    """Safe expression parser for gate conditions.

    Parses and validates expressions at construction time, then evaluates
    them against a context namespace. Only a restricted subset of Python
    is allowed.

    The set of permitted top-level names is configurable via ``allowed_names``.
    By default only ``"row"`` is allowed (gate conditions on pipeline rows).
    Commencement gates pass ``["collections", "dependency_runs", "env"]``
    for dict-context evaluation.

    Allowed operations:
    - Subscript access: name['field'], name['key1']['key2']
    - Method: name.get('field') (single-arg only — defaults are fabrication)
    - Safe builtins: len(), abs(), lower(), upper(), strip(), casefold(),
      starts_with(), word_count(), decimal_within()
      (case folding is function-call form only — row['x'].lower() stays
      forbidden; attribute access remains closed to name.get)
    - Comparisons: ==, !=, <, >, <=, >=
    - Boolean operators: and, or, not
    - Membership: in, not in
    - Identity: is, is not (for None checks)
    - Literals: strings, numbers, booleans, None
    - List/dict/tuple/set literals for membership checks
    - Ternary expressions: x if condition else y
    - Basic arithmetic: +, -, *, /, //, %

    Forbidden operations:
    - Function calls (except name.get() and safe builtins)
    - Lambda expressions
    - Comprehensions (list, dict, set, generator)
    - Assignment expressions (:=)
    - await, yield
    - f-strings with expressions
    - Attribute access (except name.get)
    - Names not in allowed_names (and not True, False, None)

    Example:
        parser = ExpressionParser("row['confidence'] >= 0.85")
        result = parser.evaluate({"confidence": 0.9})  # Returns True

        parser = ExpressionParser(
            "collections['facts']['count'] > 0",
            allowed_names=["collections"],
        )
        result = parser.evaluate({"collections": {"facts": {"count": 42}}})
    """

    def __init__(self, expression: str, *, allowed_names: list[str] | None = None) -> None:
        """Parse and validate expression at construction time.

        Args:
            expression: The expression string to parse
            allowed_names: Top-level names permitted in the expression.
                Defaults to ["row"] for gate conditions evaluated against
                row data. Commencement gates use ["collections",
                "dependency_runs", "env"] for dict-context evaluation.

        Raises:
            ExpressionSecurityError: If expression contains forbidden constructs
            ExpressionSyntaxError: If expression is not valid Python syntax
        """
        self._expression = expression
        if allowed_names is not None and len(allowed_names) == 0:
            raise ValueError("allowed_names must not be empty")
        self._allowed_names = frozenset(allowed_names) if allowed_names is not None else frozenset({"row"})
        # Single-name mode: default (allowed_names=None) — the caller passes the
        # row value directly as context. This is the standard gate condition path.
        # Namespace mode: caller explicitly passes allowed_names and provides a
        # namespace dict keyed by those names (even if only one name is allowed).
        self._single_name_mode = allowed_names is None

        # Phase 1: Parse the expression
        try:
            self._ast = ast.parse(expression, mode="eval")
        except SyntaxError as e:
            msg = f"Invalid syntax: {e.msg}"
            raise ExpressionSyntaxError(msg) from e
        except RecursionError as exc:
            raise ExpressionSyntaxError("Expression nesting exceeds the parser limit") from exc

        # Bound depth iteratively before validation, classification, or
        # evaluation can recurse over an authored chain of operations.
        pending: list[tuple[ast.AST, int]] = [(self._ast, 0)]
        while pending:
            node, depth = pending.pop()
            if depth > 64:
                raise ExpressionSyntaxError("Expression AST nesting exceeds 64 levels")
            pending.extend((child, depth + 1) for child in ast.iter_child_nodes(node))

        # Phase 2: Validate for security
        validator = _ExpressionValidator(allowed_names=self._allowed_names)
        validator.visit(self._ast)

        if validator.errors:
            msg = "; ".join(validator.errors)
            raise ExpressionSecurityError(msg)
        self._growing_literals = growing_literals(self._ast)

    @property
    def expression(self) -> str:
        """Return the original expression string."""
        return self._expression

    def is_boolean_expression(self) -> bool:
        """Check if the expression statically returns a boolean.

        Returns True if the expression is guaranteed to return a boolean value:
        - Comparison expressions (==, !=, <, >, <=, >=, in, not in, is, is not)
        - Boolean operators (and, or)
        - Unary not
        - Boolean literals (True, False)
        - Direct calls to the Boolean scalar helpers starts_with/decimal_within
        - Ternary expressions where both branches are boolean expressions

        This is used for config validation: boolean expressions must have
        routes labeled "true"/"false", not arbitrary labels like "above"/"below".
        """
        return self._is_boolean_node(self._ast.body)

    @trust_boundary(
        tier=3,
        source="one expression node of the parsed AST of a user-authored pipeline expression — externally authored content",
        source_param="node",
        suppresses=("R5",),
        invariant=(
            "returns True for comparisons, unary not, boolean literals, boolean-only and/or operands, "
            "ternaries with two boolean branches, and direct calls to registered Boolean helpers; "
            "other syntax returns False without evaluation; never raises"
        ),
        non_raising=True,
    )
    def _is_boolean_node(self, node: ast.expr) -> bool:
        """Recursively check if an AST node returns a boolean."""
        # Comparisons always return bool
        if isinstance(node, ast.Compare):
            return True

        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _ALWAYS_BOOLEAN_BUILTINS:
            return True

        # Boolean operators (and, or) only return bool if ALL operands are boolean
        # Python's `x and y` returns y if x is truthy, not necessarily bool
        # So `row.get('label') or 'default'` returns a string, not bool
        if isinstance(node, ast.BoolOp):
            return all(self._is_boolean_node(v) for v in node.values)

        # Unary not always returns bool
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return True

        # Boolean literals
        if isinstance(node, ast.Constant) and isinstance(node.value, bool):
            return True

        # Ternary: boolean if both branches are boolean
        if isinstance(node, ast.IfExp):
            return self._is_boolean_node(node.body) and self._is_boolean_node(node.orelse)

        # Everything else (field access, arithmetic, etc.) is not guaranteed boolean
        return False

    def is_constant_expression(self) -> bool:
        """Check if the expression is a bare literal, so it reads no row data.

        A gate condition that is a literal (``True``, ``False``, a string, a
        number) takes the same branch for every row: it encodes no decision.
        Used for diagnosis — a fan-out advisory and the planner's
        stated-threshold fidelity guard — and NEVER as a security control or a
        blocking gate: the constant-condition fork is ELSPETH's documented
        fan-out idiom (``pipeline_composer.md``, "Dual independent outputs").
        """
        body = self._ast.body
        # Every supported Python represents bare literals as ast.Constant.
        return isinstance(body, ast.Constant)

    def is_provably_non_routable(self) -> bool:
        """Check if the expression's result is statically guaranteed to be neither bool nor str.

        Gate conditions route on a bool result (-> "true"/"false") or a str result
        (-> route label). GateSettings rejects a provably numeric expression
        because every row would take the gate's error route.

        CONSERVATIVE by design: returns True only when there is no way the result is
        bool or str. Ambiguous shapes (string concatenation, str repetition/format,
        field access of unknown type, ternaries) are treated as routable.
        """
        return self._is_non_routable_node(self._ast.body)

    @staticmethod
    def _is_numeric_constant(node: ast.expr) -> bool:
        """True for an int/float/complex literal (bool excluded — bool is routable)."""
        return isinstance(node, ast.Constant) and isinstance(node.value, (int, float, complex)) and not isinstance(node.value, bool)

    def _is_non_routable_node(self, node: ast.expr) -> bool:
        """Recursively check if a node provably returns a non-bool, non-str (numeric) value."""
        # Numeric literal (bool excluded — True/False route to "true"/"false").
        if self._is_numeric_constant(node):
            return True

        # Calls to builtins whose result is always numeric (len, abs).
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _ALWAYS_NUMERIC_BUILTINS:
            return True

        # Unary numeric operators: -x, +x. (Unary `not` returns bool and is handled
        # by is_boolean_expression, so it is intentionally excluded here.)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            return True

        if isinstance(node, ast.BinOp):
            # Operators that str does not support at all → numeric or TypeError, never str.
            if isinstance(node.op, (ast.Sub, ast.Div, ast.FloorDiv)):
                return True
            # Add: `str + number` raises TypeError, so an Add with a numeric-literal
            # operand cannot be string concatenation — it is numeric or an error,
            # never a routable str. (Mult/Mod are left routable: str supports
            # repetition `s * n` and printf-style formatting `fmt % x`.)
            if isinstance(node.op, ast.Add):
                return self._is_numeric_constant(node.left) or self._is_numeric_constant(node.right)

        # Field access, ambiguous ops, ternaries, str-returning calls: routable.
        return False

    def has_string_amplification_risk(self) -> bool:
        """Check if the expression contains a Mult/Mod whose operand can be a string.

        THREAT-001 counterpart to is_provably_non_routable(): str repetition
        (``s * n``) and printf-style formatting (``fmt % x``) allocate output
        linear in their inputs, and the same property that keeps Mult/Mod
        routable exempts them from the non-routable guard. Callers that
        evaluate expressions against untrusted-size data (preview sampling)
        use this to refuse evaluation up front.

        CONSERVATIVE by polarity, not node shape: an operand "can be a
        string" unless ``_is_non_routable_node`` proves it numeric, so
        str-returning Call operands fire the moment such builtins exist in
        ``_SAFE_BUILTINS``.
        """
        return self._node_has_string_amplification(self._ast.body)

    def has_string_concatenation_risk(self) -> bool:
        """Check for addition whose operands are not provably numeric.

        A caller that materializes expression results cannot safely evaluate
        a long chain of string-capable additions: a compact expression can
        repeatedly copy a large input value before any post-evaluation size
        check runs. Numeric-only addition remains available.
        """
        return any(
            isinstance(child, ast.BinOp)
            and isinstance(child.op, ast.Add)
            and (not self._is_non_routable_node(child.left) or not self._is_non_routable_node(child.right))
            for child in ast.walk(self._ast.body)
        )

    def has_eager_container_string_allocation_risk(self) -> bool:
        """Check for string-copying calls retained inside a container literal.

        Container literals evaluate every child before a caller can inspect
        the result size. Repeated case-conversion calls can therefore retain
        many copies of one large input, even when the final expression wraps
        that container in ``len()`` and returns only a small integer.
        """
        string_copying_calls = _SAFE_BUILTINS.keys() - _ALWAYS_NUMERIC_BUILTINS - _ALWAYS_BOOLEAN_BUILTINS
        for child in ast.walk(self._ast.body):
            if not isinstance(child, (ast.List, ast.Tuple, ast.Dict)):
                continue
            if any(
                isinstance(descendant, ast.Call) and isinstance(descendant.func, ast.Name) and descendant.func.id in string_copying_calls
                for descendant in ast.walk(child)
            ):
                return True
        return False

    def has_repeated_string_copying_calls(self) -> bool:
        """Check for multiple case/whitespace calls in one expression.

        Nested calls retain already evaluated arguments while descending into
        siblings, so even without a container literal, N calls can hold N
        copies of one large input before the outer expression returns.
        """
        string_copying_calls = _SAFE_BUILTINS.keys() - _ALWAYS_NUMERIC_BUILTINS - _ALWAYS_BOOLEAN_BUILTINS
        count = 0
        for child in ast.walk(self._ast.body):
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Name) and child.func.id in string_copying_calls:
                count += 1
                if count > 1:
                    return True
        return False

    def _node_has_string_amplification(self, node: ast.expr) -> bool:
        """True if any Mult/Mod BinOp under ``node`` has a can-be-string operand."""
        for child in ast.walk(node):
            if (
                isinstance(child, ast.BinOp)
                and isinstance(child.op, (ast.Mult, ast.Mod))
                and (not self._is_non_routable_node(child.left) or not self._is_non_routable_node(child.right))
            ):
                return True
        return False

    def result_can_be_set(self) -> bool:
        """Check whether a set literal can reach the expression's VALUE.

        A set has no canonical order. Evaluated as a gate condition that is
        harmless (a set only feeds a comparison or a truth test), but a
        consumer that STORES the value — value_transform and reference_join
        write it into the row — would emit an unordered container: the row freezes it and
        thaws it back into a list in hash-seed order, so the emitted value
        and the row's output hash differ between processes for identical
        input. A set literal is the grammar's only set constructor, so
        whether one can be stored is decidable before any row runs.

        A set literal is CONSUMED, and cannot reach the value, when it sits
        under a comparison (``row['x'] in {'a', 'b'}`` is a bool), a function
        call (every callable returns a scalar: ``len({...})`` is an int), a
        unary operator (``not`` is a bool; ``-``/``+`` reject a set), or
        a ternary's TEST. Everywhere else it may pass through: a ternary
        branch, either operand of ``or``/``and`` (a boolean operator returns
        an operand), an arithmetic operand (``{1} - {2}`` is a set), or a
        list, tuple or dict element. Conservative by construction: any node
        shape not listed as consuming is searched.
        """
        return self._set_reaches_value(self._ast.body)

    def value_may_carry_field(self, fields: frozenset[str]) -> bool:
        """Return whether the expression's result can carry text from ``fields``."""

        def access(key: ast.expr) -> bool:
            return key.value in fields if isinstance(key, ast.Constant) and isinstance(key.value, str) else bool(fields)

        def carries(node: ast.expr) -> bool:
            if isinstance(node, (ast.Compare, ast.UnaryOp)):
                return False
            if isinstance(node, ast.IfExp):
                return carries(node.body) or carries(node.orelse)
            if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
                return carries(node.values[-1])
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    return node.func.id not in _ALWAYS_NUMERIC_BUILTINS | _ALWAYS_BOOLEAN_BUILTINS and carries(node.args[0])
                return access(node.args[0])
            if isinstance(node, ast.Subscript):
                return access(node.slice) if isinstance(node.value, ast.Name) and node.value.id == "row" else carries(node.value)
            return any(carries(child) for child in ast.iter_child_nodes(node) if isinstance(child, ast.expr))

        return carries(self._ast.body)

    def _set_reaches_value(self, node: ast.expr) -> bool:
        if isinstance(node, ast.Set):
            return True
        if isinstance(node, (ast.Compare, ast.Call, ast.UnaryOp)):
            return False
        if isinstance(node, ast.IfExp):
            return self._set_reaches_value(node.body) or self._set_reaches_value(node.orelse)
        return any(self._set_reaches_value(child) for child in ast.iter_child_nodes(node) if isinstance(child, ast.expr))

    def mandatory_row_fields(self) -> frozenset[str]:
        """Literal row subscripts evaluated on every successful path."""
        fields: set[str] = set()
        pending: list[ast.AST] = [self._ast.body]
        while pending:
            node = pending.pop()
            match node:
                case ast.IfExp():
                    pending.append(node.test)
                case ast.BoolOp():
                    pending.append(node.values[0])
                case ast.Compare():
                    pending.extend((node.left, node.comparators[0]))
                case ast.Subscript(value=ast.Name(id="row"), slice=ast.Constant(value=str(name))):
                    fields.add(name)
                case _:
                    pending.extend(ast.iter_child_nodes(node))
        return frozenset(fields)

    def static_field_reads(self, name: str = "row") -> StaticFieldReads:
        """Statically enumerate the top-level fields the expression reads from ``name``.

        Walks the validated AST for direct reads of ``name``: subscripts
        (``name['field']``) and presence probes (``name.get('field')``). Only
        string-literal keys are resolvable; any other key shape (a computed
        key, a non-string constant) marks the enumeration incomplete.

        NEVER a security control. Beyond that, note what this result now feeds:
        it is no longer diagnosis-only. ``ValueTransform`` uses it to decide
        which operation targets are CREATED rather than read, and that set is
        subtracted from the derived input model — the one
        ``TransformExecutor`` and ``AggregationExecutor`` ``model_validate(...,
        strict=True)`` every row against. So this is a VALIDATION-RELAXING
        consumer, and the hazard has changed direction with it.

        The old hazard was concluding something from a field's ABSENCE. The
        live hazard is the opposite: a wrongly enumerated PRESENCE. If a field
        is reported read when it is not, nothing breaks; if a target is treated
        as created when the transform actually reads it, a genuine input
        requirement is silently dropped and a contract violation stops being
        caught at the transform boundary. Hence ``complete=False`` must make
        callers ABSTAIN from demoting rather than guess. ValueTransform scopes
        that abstention PER TARGET, and rejects at construction only where both
        conditions hold: the non-literal subscript sits in the target's OWN
        assigning expression, and the schema declares that target required on
        input. Every other target an incomplete enumeration touches is left
        UNPROVEN — neither demoted nor rejected, so it keeps the requirement
        the author declared (elspeth-d6eeb3a71d, elspeth-f6ddcebbe3).
        """
        fields: set[str] = set()
        complete = True
        for node in ast.walk(self._ast):
            if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id == name:
                key = node.slice
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    fields.add(key.value)
                else:
                    complete = False
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == name
            ):
                if len(node.args) == 1 and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                    fields.add(node.args[0].value)
                else:
                    complete = False
        return StaticFieldReads(fields=frozenset(fields), complete=complete)

    def evaluate(self, context: dict[str, Any] | PipelineRow) -> Any:
        """Evaluate expression against context data.

        Args:
            context: Row data dictionary, PipelineRow, or dict namespace
                when using custom allowed_names.

        Returns:
            Result of expression evaluation (typically bool for gate conditions)
        """
        evaluator = _ExpressionEvaluator(
            context,
            allowed_names=self._allowed_names,
            single_name_mode=self._single_name_mode,
            growing_literals=self._growing_literals,
        )
        try:
            return evaluator.visit(self._ast)
        except (ExpressionEvaluationError, ExpressionSecurityError):
            raise
        except contract_errors.TIER_1_ERRORS:
            raise  # Framework bugs must not be wrapped as evaluation errors
        except (TypeError, AttributeError, KeyError, NameError, AssertionError, RecursionError):
            raise  # Programming errors in the evaluator must crash through
        # The expression is config text; the exception's own text can quote an
        # operand (a row value), so only its type is named.
        except OverflowError as exc:
            raise self._unexpected_error(exc, kind="arithmetic_overflow") from None
        except ValueError as exc:
            raise self._unexpected_error(exc, kind="invalid_value") from None
        except Exception as exc:
            raise self._unexpected_error(exc, kind="unexpected_error") from None

    def _unexpected_error(self, exc: Exception, *, kind: ExpressionEvaluationKind) -> ExpressionEvaluationError:
        return ExpressionEvaluationError(
            f"Unexpected error evaluating expression {self._expression!r}: {type(exc).__name__}",
            kind=kind,
        )

    def __repr__(self) -> str:
        return f"ExpressionParser({self._expression!r})"
