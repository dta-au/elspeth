"""No ``error_class`` writer names a failure that did not happen (plan S0 acceptance 1).

``error_class`` is audit evidence. It names either the exception class
actually raised and caught at the writing site, or an ELSPETH-owned rejection
type (``_OWNED_REJECTION_CONSTRUCTORS``) for a rejection the server decided
without raising. It never names a builtin exception that nothing raised.
Before S0 several sites wrote hand labels (``"TypeError"``, ``"ValueError"``,
``"MissingRequiredPaths"``, ``"TimeoutError"``) for failures that raised
nothing of the kind.

The census is an AST walk, not a grep, over ``error_class=`` keywords,
``"error_class":`` dict keys and ``error_class = ...`` assignments under
``src/elspeth/web/composer`` and the session auto-title provider. A string
literal or direct ``Class.__name__`` label must be
backed by an enclosing ``except`` clause or an annotated parameter. A
``type(X).__name__`` label must resolve ``X`` to a caught exception, a
parameter, or an owned rejection constructor (including the proven planner
factory); building a builtin exception only to name it is flagged (Codex
review of S0). Anything else must be on one of the two short, reasoned lists
below.

A second census pins ``redaction._SAFE_ARG_ERROR_CLASSES`` to the classes the
ARG_ERROR producers actually raise, measured by triggering each producer.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from textwrap import dedent

import pytest

from elspeth.core.canonical import canonical_json
from elspeth.web.composer.bounded_json import bounded_json_loads, bounded_tool_arguments
from elspeth.web.composer.redaction import _SAFE_ARG_ERROR_CLASSES
from tests.helpers.tree_gate import iter_gate_files

_COMPOSER = Path(__file__).resolve().parents[4] / "src" / "elspeth" / "web" / "composer"

# Planner-facing labels and redaction echoes that are not audit ``error_class``
# fields, keyed by (file under web/composer, enclosing function, label).
_OUT_OF_SCOPE: dict[tuple[str, str, str], str] = {
    ("pipeline_planner.py", "_compile_candidate_feedback", "ValidationError"): (
        "planner feedback entry label for a closed validation code; sent to the planner, never an audit field"
    ),
    ("pipeline_planner.py", "_compile_planner_feedback", "SchemaValidationError"): (
        "planner feedback entry label for a canonical-schema rejection; sent to the planner, never an audit field"
    ),
    ("pipeline_planner.py", "_assistant_tool_calls_message", "ToolArgumentError"): (
        "closed provider replay placeholder for a call with a retained wire_error; redacts rejected arguments, never an audit field"
    ),
    ("redaction.py", "redact_failure_response", "CancelledError"): (
        "echoes the input only when it already equals CancelledError; otherwise a fixed sentinel"
    ),
}


@dataclass(frozen=True, slots=True)
class _Label:
    path: str
    function: str
    label: str
    backed: bool


def _direct_labels(expression: ast.expr) -> Iterator[str]:
    """Resolve direct class names alongside the string-literal labels."""
    if isinstance(expression, ast.Attribute) and expression.attr == "__name__" and isinstance(expression.value, ast.Name):
        yield expression.value.id
    else:
        yield from _labels(expression)


def _labels(expression: ast.expr) -> Iterator[str]:
    """String labels an ``error_class`` expression can evaluate to."""
    if isinstance(expression, ast.Constant) and isinstance(expression.value, str):
        yield expression.value
    elif isinstance(expression, ast.IfExp):
        yield from _labels(expression.body)
        yield from _labels(expression.orelse)
    elif isinstance(expression, ast.BoolOp):
        for value in expression.values:
            yield from _labels(value)


def _names_class(expression: ast.expr | None, label: str) -> bool:
    if expression is None:
        return False
    text = ast.unparse(expression)
    return text == label or text.endswith(f".{label}")


def _handler_catches(handler: ast.ExceptHandler, label: str) -> bool:
    if handler.type is None:
        return False
    caught = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(_names_class(element, label) for element in caught)


def _parameter_typed(function: ast.AST | None, label: str) -> bool:
    if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    arguments = [*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs]
    return any(_names_class(argument.annotation, label) for argument in arguments)


# ELSPETH-owned rejection types a site may build and record without raising:
# the server decided the rejection, and the class names that owned decision,
# never a builtin failure that did not happen.
_OWNED_REJECTION_CONSTRUCTORS: frozenset[str] = frozenset({"ToolArgumentError", "PipelinePlannerError"})

# ``type(X).__name__`` origins the binding walk cannot resolve on its own,
# keyed by (file under web/composer, enclosing function, ``type(X)`` text).
_REVIEWED_ORIGINS: dict[tuple[str, str, str], str] = {
    ("pipeline_planner.py", "execute_one_discovery", "type(canonicalization_failed)"): (
        "begin_dispatch_or_arg_error returns the exception caught during argument canonicalization in its second slot. "
        "test_noncanonical_discovery_object_is_audited_then_repaired checks the actual class on the recorded planner invocation."
    ),
    ("tool_batch.py", "run_tool_batch", "type(canonicalization_failed)"): (
        "unpacked from begin_dispatch_or_arg_error, which returns the ValueError/TypeError it caught (audit.py)"
    ),
    ("tool_batch.py", "run_tool_batch", "type(offer_refusal)"): (
        "ToolOffer.refusal returns the owned ToolArgumentError it builds (tool_offer.py). "
        "test_loop_refuses_a_registered_tool_that_its_request_did_not_offer checks the recorded class."
    ),
    ("tool_batch.py", "run_tool_batch", "type(first_party_exc)"): (
        "advisor_outcome.original_exc is the exception the advisor dispatch caught"
    ),
}


def _bindings(function: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, list[ast.AST]]:
    """Every node that binds each local name: parameter, handler or assignment value."""
    bound: dict[str, list[ast.AST]] = {}
    for argument in [*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs]:
        bound.setdefault(argument.arg, []).append(argument)
    for node in ast.walk(function):
        if isinstance(node, ast.ExceptHandler) and node.name:
            bound.setdefault(node.name, []).append(node)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    bound.setdefault(target.id, []).append(node.value)
                elif isinstance(target, ast.Tuple):
                    for element in target.elts:
                        if isinstance(element, ast.Name):
                            bound.setdefault(element.id, []).append(target)  # unresolved: needs review
    return bound


def _owned_constructor(call: ast.Call) -> bool:
    return ast.unparse(call.func).rsplit(".", 1)[-1] in _OWNED_REJECTION_CONSTRUCTORS


def _bound_names(node: ast.AST) -> tuple[str, ...]:
    """Static binders, including captures that do not have an ``ast.Name``."""
    match node:
        case ast.Name(id=name, ctx=ast.Store() | ast.Del()) | ast.arg(arg=name):
            return (name,)
        case ast.FunctionDef(name=name) | ast.AsyncFunctionDef(name=name) | ast.ClassDef(name=name):
            return (name,)
        case ast.TypeVar(name=name) | ast.TypeVarTuple(name=name) | ast.ParamSpec(name=name):
            return (name,)
        case ast.ExceptHandler(name=str() as name) | ast.MatchAs(name=str() as name) | ast.MatchStar(name=str() as name):
            return (name,)
        case ast.MatchMapping(rest=str() as name):
            return (name,)
        case ast.Import(names=aliases) | ast.ImportFrom(names=aliases):
            return tuple(alias.asname or alias.name.partition(".")[0] for alias in aliases)
        case ast.Global(names=names) | ast.Nonlocal(names=names):
            # The new proof requires an ordinary local assignment, not a write through a declaration.
            return tuple(names)
    return ()


def _without_docstring(body: list[ast.stmt]) -> list[ast.stmt]:
    match body:
        case [ast.Expr(value=ast.Constant(value=str())), *statements]:
            return statements
    return body


def _calls_name(expression: ast.expr | None, name: str) -> bool:
    return isinstance(expression, ast.Call) and isinstance(expression.func, ast.Name) and expression.func.id == name


@dataclass(frozen=True, slots=True)
class _PlannerErrorEvidence:
    """Narrow static proof for the planner's local concrete exception factory.

    Consider bindings visible from the factory and the evidence site.
    Refuse ambiguous bindings without trying to resolve branch order.
    """

    bindings: dict[str, list[ast.AST]]
    parents: dict[ast.AST, ast.AST]

    def _scope(self, node: ast.AST) -> ast.AST:
        scope = self.parents[node]
        while scope in self.parents and not isinstance(
            scope,
            (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda),
        ):
            scope = self.parents[scope]
        return scope

    def _bindings_in(self, name: str, scopes: set[ast.AST]) -> list[ast.AST]:
        return [node for node in self.bindings.get(name, ()) if self._scope(node) in scopes]

    @classmethod
    def from_module(cls, module: ast.Module) -> _PlannerErrorEvidence | None:
        bindings: dict[str, list[ast.AST]] = {}
        parents: dict[ast.AST, ast.AST] = {}
        protected = {"_planner_error", "PipelinePlannerError", "RuntimeError", "type"}
        for node in ast.walk(module):
            for name in _bound_names(node):
                bindings.setdefault(name, []).append(node)
            parents.update((child, node) for child in ast.iter_child_nodes(node))
            if isinstance(node, (ast.Global, ast.Nonlocal)) and protected.intersection(node.names):
                return None
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.ctx, (ast.Store, ast.Del))
                and (node.attr == "__class__" or (isinstance(node.value, ast.Name) and node.value.id in protected))
            ):
                return None

        evidence = cls(bindings, parents)
        module_scope: set[ast.AST] = {module}
        if any(evidence._bindings_in(name, module_scope) for name in ("*", "RuntimeError", "type")):
            return None
        match evidence._bindings_in("PipelinePlannerError", module_scope):
            case [ast.ClassDef(bases=[ast.Name(id="RuntimeError")], keywords=[], decorator_list=[], type_params=[]) as error_class] if (
                error_class in module.body
            ):
                pass
            case _:
                return None
        match _without_docstring(error_class.body):
            case [ast.FunctionDef(name="__init__", decorator_list=[], type_params=[])]:
                pass
            case _:
                return None
        match evidence._bindings_in("_planner_error", module_scope):
            case [ast.FunctionDef(decorator_list=[], type_params=[]) as factory] if factory in module.body:
                pass
            case _:
                return None
        match _without_docstring(factory.body):
            case [ast.Return(value=returned)] if _calls_name(returned, "PipelinePlannerError"):
                if not evidence._bindings_in("PipelinePlannerError", {factory}) and not any(
                    isinstance(node, (ast.Yield, ast.YieldFrom)) for node in ast.walk(factory)
                ):
                    return evidence
        return None

    def backs(self, origin: ast.expr, function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
        scopes: set[ast.AST] = set()
        scope = self._scope(origin)
        while not isinstance(scope, ast.Module):
            scopes.add(scope)
            scope = self._scope(scope)
        if any(self._bindings_in(name, scopes) for name in ("_planner_error", "type")):
            return False
        if _calls_name(origin, "_planner_error"):
            return True
        if not isinstance(origin, ast.Name):
            return False
        if self._scope(origin) is not function or any(isinstance(node, ast.Nonlocal) for node in self.bindings.get(origin.id, ())):
            return False
        match self._bindings_in(origin.id, {function}):
            case [ast.Name(ctx=ast.Store()) as target]:
                assignment = self.parents[target]
            case _:
                return False
        if not isinstance(assignment, (ast.Assign, ast.AnnAssign)) or not _calls_name(assignment.value, "_planner_error"):
            return False
        if assignment.end_lineno is None or assignment.end_col_offset is None:
            return False
        return (assignment.end_lineno, assignment.end_col_offset) <= (origin.lineno, origin.col_offset)


def _backed_origin(expression: ast.expr, bindings: dict[str, list[ast.AST]], seen: frozenset[str] = frozenset()) -> bool:
    """Whether ``type(expression)`` names a raised class or an owned rejection.

    Backed: a name bound by ``except ... as``, a parameter (an exception handed
    in by a caller), an owned rejection constructor, ``None``, or a
    ``__cause__``/``__context__`` of a backed name. Anything else, including a
    builtin exception built only to be named, is not.
    """
    if isinstance(expression, ast.Call):
        return _owned_constructor(expression)
    if isinstance(expression, ast.Attribute) and expression.attr in {"__cause__", "__context__"}:
        return _backed_origin(expression.value, bindings, seen)
    if not isinstance(expression, ast.Name) or expression.id in seen or expression.id not in bindings:
        return False
    for binding in bindings[expression.id]:
        if isinstance(binding, (ast.ExceptHandler, ast.arg)):
            continue
        if isinstance(binding, ast.Constant) and binding.value is None:
            continue
        if (
            isinstance(binding, ast.expr)
            and not isinstance(binding, ast.Tuple)
            and _backed_origin(binding, bindings, seen | {expression.id})
        ):
            continue
        return False
    return True


def _type_name_origins(expression: ast.expr) -> Iterator[ast.expr]:
    """Each ``X`` in a ``type(X).__name__`` inside an ``error_class`` expression."""
    for node in ast.walk(expression):
        if (
            isinstance(node, ast.Attribute)
            and node.attr == "__name__"
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "type"
            and len(node.value.args) == 1
        ):
            yield node.value.args[0]


def _error_class_labels(relative_path: str, source: str) -> list[_Label]:
    """Every ``error_class`` label or ``type(X)`` origin and whether its site backs it.

    A literal label is backed only when it sits lexically inside an ``except``
    clause that catches that class, or in a function whose parameter is
    annotated with it. Function-wide evidence is deliberately not enough:
    ``run_tool_batch`` is thousands of lines long and catches ``TypeError`` for
    one site only. A ``type(X).__name__`` label is backed when ``X`` resolves to
    a caught exception or an owned rejection. The planner's factory requires
    separate proof of its concrete definition and the value reaching the site.
    """
    module = ast.parse(source)
    planner_error_evidence = _PlannerErrorEvidence.from_module(module) if relative_path == "pipeline_planner.py" else None
    labels: list[_Label] = []
    bindings_by_function: dict[int, dict[str, list[ast.AST]]] = {}

    def visit(node: ast.AST, function: ast.AST | None, function_name: str, handlers: tuple[ast.ExceptHandler, ...]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function, function_name, handlers = node, node.name, ()
        if isinstance(node, ast.ExceptHandler):
            handlers = (*handlers, node)
        expressions: list[ast.expr] = []
        if isinstance(node, ast.keyword) and node.arg == "error_class":
            expressions.append(node.value)
        elif isinstance(node, ast.Dict):
            expressions.extend(
                value
                for key, value in zip(node.keys, node.values, strict=True)
                if isinstance(key, ast.Constant) and key.value == "error_class"
            )
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(target, ast.Name) and target.id == "error_class" for target in targets):
                expressions.append(node.value)
        for expression in expressions:
            for label in _direct_labels(expression):
                if label.startswith("<redacted-"):
                    continue  # a redaction sentinel, not a class name
                backed = any(_handler_catches(handler, label) for handler in handlers) or _parameter_typed(function, label)
                labels.append(_Label(relative_path, function_name, label, backed))
            if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                bindings = bindings_by_function.setdefault(id(function), _bindings(function))
                for origin in _type_name_origins(expression):
                    text = f"type({ast.unparse(origin)})"
                    backed = _backed_origin(origin, bindings) or (
                        planner_error_evidence is not None and planner_error_evidence.backs(origin, function)
                    )
                    labels.append(_Label(relative_path, function_name, text, backed))
        for child in ast.iter_child_nodes(node):
            visit(child, function, function_name, handlers)

    visit(module, None, "<module>", ())
    return labels


def _live_labels() -> list[_Label]:
    labels: list[_Label] = []
    for path in iter_gate_files(_COMPOSER):
        relative = path.relative_to(_COMPOSER)
        labels.extend(_error_class_labels(relative.as_posix(), path.read_text()))
    auto_title = "sessions/_auto_title.py"
    labels.extend(_error_class_labels(auto_title, (_COMPOSER.parent / auto_title).read_text()))
    return labels


def _dishonest(labels: list[_Label]) -> set[tuple[str, str, str]]:
    return {(label.path, label.function, label.label) for label in labels if not label.backed} - set(_OUT_OF_SCOPE) - set(_REVIEWED_ORIGINS)


_PLANNER_FACTORY = dedent("""\
    class PipelinePlannerError(RuntimeError):
        def __init__(self, message):
            super().__init__(message)

    def _planner_error(message) -> PipelinePlannerError:
        return PipelinePlannerError(message)
    """)
_PLANNER_WRITER = dedent("""\
    def enclosing():
        def site(submitted):
            rejection = _planner_error(submitted)
            record(error_class=type(rejection).__name__)
            raise rejection
    """)


class TestErrorClassProducerCensus:
    def test_auto_title_provider_errors_have_caught_origins(self) -> None:
        labels = {label.label for label in _live_labels() if label.path == "sessions/_auto_title.py" and label.backed}
        assert {"type(exc)", "InvalidHTTPHeaderValue", "ProviderTransportEncodingFailure"} <= labels

    def test_instrument_flags_an_unrelated_class_name(self) -> None:
        planted = dedent("""\
            def record():
                try:
                    attempt()
                except ValueError:
                    error_class = TypeError.__name__
            """)
        assert _dishonest(_error_class_labels("sessions/_auto_title.py", planted)) == {("sessions/_auto_title.py", "record", "TypeError")}

    def test_instrument_flags_a_planted_hand_label(self) -> None:
        planted = "def site(audit):\n    return finish_arg_error(audit, error_class='TypeError', error_message='m')\n"
        assert _dishonest(_error_class_labels("planted.py", planted)) == {("planted.py", "site", "TypeError")}

    def test_instrument_flags_a_planted_dict_label_and_assignment(self) -> None:
        planted = "def site():\n    error_class = 'MissingRequiredPaths'\n    return {'error_class': 'TimeoutError'}\n"
        assert _dishonest(_error_class_labels("planted.py", planted)) == {
            ("planted.py", "site", "MissingRequiredPaths"),
            ("planted.py", "site", "TimeoutError"),
        }

    def test_instrument_flags_a_constructed_builtin_exception(self) -> None:
        # Codex review of S0: building a builtin exception only to name it is a
        # hand label in disguise; nothing of that class was raised.
        planted = (
            "def site(audit):\n"
            "    rejection = TypeError('arguments must be an object')\n"
            "    record(error_class=type(rejection).__name__)\n"
            "    record(error_class=type(ValueError()).__name__)\n"
        )
        assert _dishonest(_error_class_labels("planted.py", planted)) == {
            ("planted.py", "site", "type(rejection)"),
            ("planted.py", "site", "type(ValueError())"),
        }

    def test_provider_feedback_cannot_reintroduce_an_unbacked_error_class(self) -> None:
        path = "provider_discovery_response.py"
        planted = "def to_wire(self):\n    return {'error_class': 'ToolArgumentError'}\n"
        assert _dishonest(_error_class_labels(path, planted)) == {(path, "to_wire", "ToolArgumentError")}

    def test_retired_pre_dispatch_helper_has_no_constructor_authority(self) -> None:
        planted = (
            "def site():\n    rejection = _pre_dispatch_argument_error('t', category)\n    record(error_class=type(rejection).__name__)\n"
        )
        assert _dishonest(_error_class_labels("planted.py", planted)) == {("planted.py", "site", "type(rejection)")}

    def test_instrument_accepts_caught_and_owned_rejection_origins(self) -> None:
        honest = (
            "def site(audit, raw):\n"
            "    try:\n"
            "        decode(raw)\n"
            "    except ValueError as exc:\n"
            "        record(error_class=type(exc).__name__)\n"
            "        cause = exc.__cause__\n"
            "        record(error_class=type(cause).__name__)\n"
            "    rejection = ToolArgumentError(argument='a', expected='b', actual_type='c', code='semantic_rule')\n"
            "    record(error_class=type(rejection).__name__)\n"
            "    record(error_class=type(ToolArgumentError(argument='a', expected='b', actual_type='c', code='semantic_rule')).__name__)\n"
        )
        assert _dishonest(_error_class_labels("honest.py", honest)) == set()

    def test_instrument_accepts_only_the_planner_modules_owned_factory(self) -> None:
        source = _PLANNER_FACTORY + _PLANNER_WRITER
        assert _error_class_labels("pipeline_planner.py", source) == [
            _Label("pipeline_planner.py", "site", "type(rejection)", backed=True),
        ]
        assert _dishonest(_error_class_labels("other_module.py", source)) == {("other_module.py", "site", "type(rejection)")}
        assert _dishonest(_error_class_labels("pipeline_planner.py", _PLANNER_WRITER)) == {
            ("pipeline_planner.py", "site", "type(rejection)"),
        }

    def test_unrelated_bindings_do_not_obscure_planner_factory_evidence(self) -> None:
        source = (
            _PLANNER_FACTORY
            + _PLANNER_WRITER
            + "\ndef unrelated(rejection, type, RuntimeError):\n    return rejection, type, RuntimeError\n"
        )
        assert _dishonest(_error_class_labels("pipeline_planner.py", source)) == set()

    @pytest.mark.parametrize(
        ("original", "replacement"),
        [
            pytest.param("return PipelinePlannerError(message)", "return message", id="annotated-user-value"),
            pytest.param("return PipelinePlannerError(message)", "return TypeError(message)", id="builtin-return"),
            pytest.param(
                "return PipelinePlannerError(message)",
                "return message if message else PipelinePlannerError(message)",
                id="conditional-return",
            ),
            pytest.param("def _planner_error(", "@wrapper\ndef _planner_error(", id="decorated-factory"),
            pytest.param("def _planner_error(", "async def _planner_error(", id="async-factory"),
            pytest.param("return PipelinePlannerError(message)", "return PipelinePlannerError((yield message))", id="generator-factory"),
            pytest.param("class PipelinePlannerError", "@wrapper\nclass PipelinePlannerError", id="decorated-class"),
            pytest.param("class PipelinePlannerError", "RuntimeError = supplied\nclass PipelinePlannerError", id="rebound-base"),
            pytest.param("class PipelinePlannerError", "type = supplied\nclass PipelinePlannerError", id="rebound-type"),
            pytest.param(
                "    def __init__",
                "    def __new__(cls, message):\n        return message\n    def __init__",
                id="custom-construction",
            ),
            pytest.param(
                "super().__init__(message)",
                "super().__init__(message)\n        self.__class__ = supplied",
                id="changed-instance-class",
            ),
            pytest.param("def enclosing():", "PipelinePlannerError.__new__ = supplied\ndef enclosing():", id="rebound-construction"),
            pytest.param("def enclosing():", "_planner_error = supplied\ndef enclosing():", id="rebound-module-factory"),
            pytest.param("def enclosing():", "del _planner_error\ndef enclosing():", id="deleted-module-factory"),
            pytest.param("def enclosing():", "from other_module import *\ndef enclosing():", id="unresolved-module-import"),
            pytest.param("def enclosing():", "def enclosing(_planner_error):", id="enclosing-parameter"),
            pytest.param("def site(submitted):", "def site(submitted, *, _planner_error):", id="local-parameter"),
            pytest.param(
                "        rejection =", "        from other_module import factory as _planner_error\n        rejection =", id="local-import"
            ),
            pytest.param(
                "    def site",
                "    match supplied:\n        case {'key': _, **_planner_error}:\n            pass\n    def site",
                id="capture",
            ),
            pytest.param("_planner_error(submitted)", "other_module._planner_error(submitted)", id="qualified-lookalike"),
        ],
    )
    def test_instrument_rejects_unproven_planner_factories(self, original: str, replacement: str) -> None:
        source = _PLANNER_FACTORY + _PLANNER_WRITER
        assert original in source
        mutated = source.replace(original, replacement)
        assert _dishonest(_error_class_labels("pipeline_planner.py", mutated)) == {
            ("pipeline_planner.py", "site", "type(rejection)"),
        }

    @pytest.mark.parametrize(
        ("original", "replacement"),
        [
            pytest.param("record(", "rejection = submitted\n        record(", id="assignment"),
            pytest.param("record(", "(rejection := submitted)\n        record(", id="named-expression"),
            pytest.param("record(", "for rejection in submitted: pass\n        record(", id="loop-target"),
            pytest.param("record(", "from other_module import value as rejection\n        record(", id="local-import"),
            pytest.param("record(", "del rejection\n        record(", id="deletion"),
            pytest.param("rejection =", "global rejection\n        rejection =", id="global-declaration"),
            pytest.param("rejection =", "def unrelated():\n            rejection =", id="different-scope"),
            pytest.param("rejection =", "type = submitted\n        rejection =", id="local-type-shadow"),
            pytest.param("def enclosing():", "def enclosing(type):", id="enclosing-type-shadow"),
            pytest.param(
                "record(",
                "def rebind():\n            nonlocal rejection\n            rejection = submitted\n        record(",
                id="nonlocal-assignment",
            ),
        ],
    )
    def test_instrument_rejects_unproven_planner_factory_values(self, original: str, replacement: str) -> None:
        assert original in _PLANNER_WRITER
        source = _PLANNER_FACTORY + _PLANNER_WRITER.replace(original, replacement)
        assert _dishonest(_error_class_labels("pipeline_planner.py", source)) == {
            ("pipeline_planner.py", "site", "type(rejection)"),
        }

    def test_instrument_accepts_a_caught_class(self) -> None:
        honest = "async def site():\n    try:\n        pass\n    except TimeoutError:\n        error_class = 'TimeoutError'\n"
        assert _dishonest(_error_class_labels("honest.py", honest)) == set()

    def test_instrument_rejects_a_label_outside_the_catching_clause(self) -> None:
        # A long function that catches TypeError at one site must not launder a
        # hand-written "TypeError" at another.
        planted = (
            "def site(raw):\n    try:\n        decode(raw)\n    except TypeError:\n        pass\n    record(error_class='TypeError')\n"
        )
        assert _dishonest(_error_class_labels("planted.py", planted)) == {("planted.py", "site", "TypeError")}

    def test_instrument_sees_the_live_tree(self) -> None:
        # Known positives: the physical LLM-call ``except TimeoutError`` sites in the provider gateway.
        labels = _live_labels()
        assert any(label.path == "provider_gateway.py" and label.label == "TimeoutError" and label.backed for label in labels)

    def test_every_error_class_label_names_a_raised_class(self) -> None:
        assert _dishonest(_live_labels()) == set()

    def test_advisor_transport_label_has_a_caught_origin(self) -> None:
        module = ast.parse((_COMPOSER / "advisor_checkpoint.py").read_text())
        (handler,) = (
            node
            for node in ast.walk(module)
            if isinstance(node, ast.ExceptHandler) and _handler_catches(node, "ProviderTransportEncodingFailure")
        )
        (assignment,) = (
            node
            for node in handler.body
            if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "error_class" for target in node.targets)
        )
        (origin,) = _type_name_origins(assignment.value)
        assert isinstance(origin, ast.Name) and origin.id == handler.name

    def test_out_of_scope_entries_all_still_exist(self) -> None:
        live = {(label.path, label.function, label.label) for label in _live_labels()}
        assert set(_OUT_OF_SCOPE) - live == set()

    def test_reviewed_origins_are_all_live_and_unresolved(self) -> None:
        # A reviewed entry the walk now resolves (or that no longer exists) is stale.
        unresolved = {(label.path, label.function, label.label) for label in _live_labels() if not label.backed}
        assert set(_REVIEWED_ORIGINS) - unresolved == set()

    def test_instrument_sees_type_name_origins_in_the_live_tree(self) -> None:
        # Known positives: the owned pre-dispatch/planner rejections and a caught exception.
        labels = _live_labels()
        assert {"type(not_object)", "type(schema_rejection)"} <= {
            label.label for label in labels if label.path == "tool_batch.py" and label.function == "run_tool_batch" and label.backed
        }
        assert {"type(malformed_usage)", "type(truncated_response)"} <= {
            label.label for label in labels if label.path == "pipeline_planner.py" and label.function == "call_model_body" and label.backed
        }


# ---------------------------------------------------------------------------
# _SAFE_ARG_ERROR_CLASSES: exactly the classes the ARG_ERROR producers raise.
# ---------------------------------------------------------------------------


def _raised_class_name(action: Callable[[], object]) -> str:
    """The exact class a producer raises; the class itself is the measurement."""
    try:
        action()
    except Exception as exc:
        return type(exc).__name__
    raise AssertionError("the producer under measurement did not raise")


def _produced_arg_error_classes() -> set[str]:
    """Trigger every web ARG_ERROR producer with input that can reach it.

    Provider arguments are admitted as ``str`` (``_AdmittedToolFunction``), so
    the wire gate only ever sees text; the canonicalization gate only ever sees
    what ``bounded_json_loads`` decoded. Unreachable classes (``TypeError`` for
    non-text, ``FloatDomainError`` / bare ``CanonicalizationError`` for values
    JSON cannot carry) are therefore not produced, and must not be allowlisted.
    """
    from pydantic import BaseModel, ConfigDict

    from elspeth.contracts.composer_audit import ToolArgumentErrorCategory
    from elspeth.contracts.composer_llm_audit import ToolContractDialect
    from elspeth.web.composer.protocol import ToolArgumentError
    from elspeth.web.composer.tools.wire_projection import decode_wire_arguments

    class _Strict(BaseModel):
        model_config = ConfigDict(extra="forbid")
        value: int

    return {
        # tool_batch wire gate: bounded_json_loads over provider text.
        _raised_class_name(lambda: bounded_json_loads("{", label="a")),
        _raised_class_name(lambda: bounded_json_loads("[" * 2_000 + "]" * 2_000, label="a")),
        _raised_class_name(lambda: bounded_json_loads("[NaN]", label="a")),
        _raised_class_name(lambda: bounded_json_loads("[1e999]", label="a")),
        _raised_class_name(lambda: bounded_tool_arguments('{"a": 1, "a": 2}', label="a")),
        # Canonicalization gate over decoded arguments: a JSON integer outside
        # the canonical domain.
        _raised_class_name(lambda: canonical_json(bounded_json_loads('{"a": 100000000000000000000000}', label="a"))),
        # Wire decode: a malformed set_pipeline envelope.
        _raised_class_name(lambda: decode_wire_arguments("set_pipeline", ToolContractDialect.NONE, {})),
        # Every other gate records a ToolArgumentError it raised or built.
        type(
            ToolArgumentError(
                argument="a", expected="b", actual_type="c", code="semantic_rule", category=ToolArgumentErrorCategory.SEMANTIC_RULE
            )
        ).__name__,
        # The advisor's pydantic model rejection records pydantic's class.
        _raised_class_name(lambda: _Strict.model_validate({"value": "x", "extra": 1})),
    }


def test_safe_arg_error_classes_are_exactly_the_produced_classes() -> None:
    produced = _produced_arg_error_classes()
    assert json.dumps(sorted(produced)) == json.dumps(sorted(_SAFE_ARG_ERROR_CLASSES))


def test_producer_census_detects_a_stale_allowlist_entry() -> None:
    stale = {*_SAFE_ARG_ERROR_CLASSES, "MissingRequiredPaths"}
    assert stale != _produced_arg_error_classes()


def test_non_text_provider_arguments_never_reach_the_wire_gate() -> None:
    """Why ``TypeError`` is not produced: admission refuses non-text arguments first."""
    from types import SimpleNamespace

    from elspeth.web.composer._compose_loop_carriers import UnusableModelResponse
    from elspeth.web.composer.tool_batch import _admit_tool_batch

    text_call = SimpleNamespace(id="call_text", function=SimpleNamespace(name="get_pipeline_state", arguments="{}"))
    assert _admit_tool_batch([text_call]).calls[0].function.arguments == "{}"
    for non_text in (None, b"{}", {"a": 1}):
        call = SimpleNamespace(id="call_non_text", function=SimpleNamespace(name="get_pipeline_state", arguments=non_text))
        with pytest.raises(UnusableModelResponse, match="malformed provider function metadata"):
            _admit_tool_batch([call])
