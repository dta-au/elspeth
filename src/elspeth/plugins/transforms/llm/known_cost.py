"""Display-only static prompt accounting for an instantiated LLM transform.

The count admits an allowlist of template constructs whose emitted text it
understands exactly: literal text, output of a ``row`` value, and
``if``/``elif``/``else`` blocks built from those. A template of only these
has a highest fixed text: the text outside the blocks plus, for each block,
the branch with the most tokens. Any other construct anywhere (a loop, an assignment, a
macro, an include, a computed expression, a ``lookup`` value in the text)
means no maximum exists, so the call counts only its floor, the top-level
literal text that is always sent. The allowlist admits exact Jinja node
classes (``type(...) is``), so a node class added by a future Jinja release
is unknown here, not admitted.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from jinja2 import nodes

from elspeth.contracts.plugin_cost import CostCertainty, CostNote
from elspeth.core.templates import _create_field_extraction_environment, template_loads_name

# Argument-free filters whose output is derived from the value they filter.
_VALUE_FILTERS = frozenset({"capitalize", "length", "lower", "string", "striptags", "title", "tojson", "trim", "upper"})


@dataclass(frozen=True, slots=True)
class StaticPromptParts:
    """The countable text of one prompt template.

    ``floor_text`` is the top-level literal text, always sent. ``highest_text``
    is the fixed text of the longest version, or ``None`` when no maximum
    exists. ``certainty`` is EXACT, PLUS_ROW_DATA, HIGHEST_FIXED or ROUGH; a
    ROUGH template, and only a ROUGH one, has no ``highest_text``.
    """

    floor_text: str
    highest_text: str | None
    certainty: CostCertainty
    caveats: tuple[CostNote, ...]

    def __post_init__(self) -> None:
        if (self.highest_text is None) != (self.certainty is CostCertainty.ROUGH):
            raise ValueError("A template has no maximum exactly when it is counted only as a floor")


def _is_context_value(expression: nodes.Node, root: str) -> bool:
    """A read of the context name ``root``, a field of it, or an allowlisted filter of one.

    Sound only when the template binds no name, which the caller establishes
    by admitting nothing but ``Output`` and ``If`` statements.
    """
    if type(expression) is nodes.Name:
        return expression.name == root and expression.ctx == "load"
    if type(expression) is nodes.Getattr:
        return _is_context_value(expression.node, root)
    if type(expression) is nodes.Getitem:
        key = expression.arg
        return type(key) is nodes.Const and type(key.value) is str and _is_context_value(expression.node, root)
    if type(expression) is nodes.Filter:
        return (
            expression.node is not None
            and expression.name in _VALUE_FILTERS
            and not expression.args
            and not expression.kwargs
            and expression.dyn_args is None
            and expression.dyn_kwargs is None
            and _is_context_value(expression.node, root)
        )
    return False


@dataclass(frozen=True, slots=True)
class _Highest:
    """The longest version's fixed text, and what the walk to it saw."""

    text: str
    branched: bool
    row_emitted: bool


def _highest_text(body: Sequence[nodes.Node], count_tokens: Callable[[str], int]) -> _Highest | None:
    """The fixed text of the longest version of ``body``, or ``None`` if no maximum exists.

    Each ``if`` contributes the branch whose fixed text has the most tokens,
    counted by ``count_tokens``, the counter the call itself is counted with;
    a missing ``else`` is an empty branch. The test expression is not emitted
    text. Branches of separate blocks are chosen independently, so the result
    has at least as many tokens as any version the template can render, and
    may have more than every one. Each branch is counted on its own, so a
    token that spans a branch boundary can make the whole text's count differ
    slightly from the sum of its parts.
    """
    parts: list[str] = []
    branched = False
    row_emitted = False
    for statement in body:
        if type(statement) is nodes.Output:
            for expression in statement.nodes:
                if type(expression) is nodes.TemplateData:
                    parts.append(expression.data)
                elif _is_context_value(expression, "row"):
                    row_emitted = True
                else:
                    # A lookup value, a constant or a computed expression: its
                    # text is not known, so no maximum exists.
                    return None
        elif type(statement) is nodes.If:
            branched = True
            longest = ""
            for branch in (statement.body, *(elif_.body for elif_ in statement.elif_), statement.else_):
                walked = _highest_text(branch, count_tokens)
                if walked is None:
                    return None
                branched = branched or walked.branched
                row_emitted = row_emitted or walked.row_emitted
                if count_tokens(walked.text) > count_tokens(longest):
                    longest = walked.text
            parts.append(longest)
        else:
            return None
    return _Highest(text="".join(parts), branched=branched, row_emitted=row_emitted)


def static_prompt_parts(template: str, *, count_tokens: Callable[[str], int]) -> StaticPromptParts:
    """Return the countable text of a template, its certainty and typed caveats.

    A template of literal text and ``row`` values is EXACT (no row value) or
    PLUS_ROW_DATA. With ``if`` blocks it is HIGHEST_FIXED: the counted text is
    the longest version's fixed text, each branch chosen by ``count_tokens``,
    and a branch emitting a row value adds the row-data caveat. Anything else
    is ROUGH and counts only the floor. ``{% extends %}`` replaces the
    top-level text, so it leaves no floor.
    """
    parsed = _create_field_extraction_environment().parse(template)
    floor: list[str] = []
    variable_text = False
    for statement in parsed.body:
        if type(statement) is not nodes.Output:
            variable_text = True
            continue
        for expression in statement.nodes:
            if type(expression) is nodes.TemplateData:
                floor.append(expression.data)
            elif not (_is_context_value(expression, "row") or _is_context_value(expression, "lookup")):
                variable_text = True
    if parsed.find(nodes.Extends) is not None:
        floor.clear()
    highest = _highest_text(parsed.body, count_tokens)
    if highest is not None:
        # Only Output and If statements: nothing binds a name, so the row
        # values seen in emitted text are the context row.
        caveats = (CostNote.ROW_DATA_SUBSTITUTED,) if highest.row_emitted else ()
        if highest.branched:
            certainty = CostCertainty.HIGHEST_FIXED
        elif highest.row_emitted:
            certainty = CostCertainty.PLUS_ROW_DATA
        else:
            certainty = CostCertainty.EXACT
        return StaticPromptParts(floor_text="".join(floor), highest_text=highest.text, certainty=certainty, caveats=caveats)
    notes: list[CostNote] = []
    if template_loads_name(template, "row"):
        notes.append(CostNote.ROW_DATA_SUBSTITUTED)
    if template_loads_name(template, "lookup"):
        notes.append(CostNote.LOOKUP_VALUES_NOT_COUNTED)
    if variable_text:
        notes.append(CostNote.VARIABLE_TEXT_NOT_COUNTED)
    return StaticPromptParts(floor_text="".join(floor), highest_text=None, certainty=CostCertainty.ROUGH, caveats=tuple(notes))
