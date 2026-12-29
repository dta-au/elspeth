"""Write-time size limit for new inline LLM prompt text."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping

from elspeth.web.composer.state import CompositionState, NodeSpec
from elspeth.web.execution._validation_materialization import llm_prompt_file_scalar_field
from elspeth.web.interpretation_state import structured_prompt_segments

INLINE_PROMPT_MAX_WORDS = 100
INLINE_PROMPT_MAX_CHARACTERS = 1_000

_JINJA_OPEN = re.compile(r"\{[{%#]")
_CLOSERS = {"{{": "}}", "{%": "%}", "{#": "#}"}
_AUTHORED_TOKEN = re.compile(r"[^\W_]", re.UNICODE)
_WHITESPACE = re.compile(r"\s+")


def inline_prompt_counts(value: str) -> tuple[int, int]:
    """Count prose after removing Jinja tags and collapsing whitespace."""
    # Match the first complete tag, including when openers overlap. Once
    # a closer is absent, never search the same suffix for it again.
    missing: set[str] = set()
    parts: list[str] = []
    start = cursor = 0
    while match := _JINJA_OPEN.search(value, cursor):
        closer = _CLOSERS[match.group()]
        if closer not in missing:
            end = value.find(closer, match.end())
            if end != -1:
                parts.append(value[start : match.start()])
                start = cursor = end + len(closer)
                continue
            missing.add(closer)
        cursor = match.start() + 1
    parts.append(value[start:])
    prose = _WHITESPACE.sub(" ", "".join(parts)).strip()
    return sum(bool(_AUTHORED_TOKEN.search(token)) for token in prose.split()), len(prose)


def _prompt_values(node: NodeSpec, *, flattened: bool = False) -> dict[str, str]:
    if node.plugin != "llm":
        return {}
    options = node.options
    values: dict[str, str] = {}
    for name in ("prompt_template", "system_prompt"):
        value = options.get(name)
        if type(value) is str:
            parts = structured_prompt_segments(node) if name == "prompt_template" and not flattened else ()
            values[name] = "".join(authored for _, authored in parts) if parts else value
    queries = options.get("queries")
    if isinstance(queries, (list, tuple)):
        for index, query in enumerate(queries):
            if isinstance(query, Mapping):
                value = query.get("template")
                if type(value) is str:
                    # A file binding addresses a list by position, even for named queries.
                    field = f"queries.{index}.template"
                    if llm_prompt_file_scalar_field(f"node:{node.id}.options.{field}") is not None:
                        values[field] = value
    elif isinstance(queries, Mapping):
        for key, query in queries.items():
            if isinstance(query, Mapping):
                value = query.get("template")
                if type(value) is str:
                    field = f"queries.{key}.template"
                    if llm_prompt_file_scalar_field(f"node:{node.id}.options.{field}") is not None:
                        values[field] = value
    return values


def new_long_inline_prompt(
    prior: CompositionState | None, proposed: CompositionState, *, flattened: bool = False
) -> tuple[str, str, int, int] | None:
    """Check only new authored text. List positions identify file slots, not prompt identity."""
    previous = {node.id: node for node in prior.nodes} if prior is not None else {}
    for node in proposed.nodes:
        old_node = previous.get(node.id)
        if node is old_node or node.plugin != "llm":
            continue
        old_values = _prompt_values(old_node, flattened=flattened) if old_node is not None else {}
        # Renaming or reordering a list query can move its text. Each old
        # occurrence matches at most one unchanged occurrence on this step.
        list_queries = isinstance(node.options.get("queries"), (list, tuple))
        remaining: Counter[str] = Counter()
        if list_queries and old_node is not None and isinstance(old_node.options.get("queries"), (list, tuple)):
            remaining.update(text for key, text in old_values.items() if key.startswith("queries."))
        for field, value in _prompt_values(node, flattened=flattened).items():
            if list_queries and field.startswith("queries."):
                if remaining[value]:
                    remaining[value] -= 1
                    continue
            elif old_values.get(field) == value and old_node is not None:
                was_structured = old_node.options.get("prompt_template_parts") is not None
                is_structured = node.options.get("prompt_template_parts") is not None
                if field != "prompt_template" or was_structured == is_structured:
                    continue
            words, characters = inline_prompt_counts(value)
            if words > INLINE_PROMPT_MAX_WORDS or characters > INLINE_PROMPT_MAX_CHARACTERS:
                return node.id, field, words, characters
    return None


def publication_prompt_refusal(state: CompositionState) -> str | None:
    """Check both the authored draft and what recipients can actually import."""
    excess = new_long_inline_prompt(None, state)
    if excess is None and any("prompt_template_parts" in node.options for node in state.nodes):
        # Public runtime YAML contains only the rendered scalar, with no
        # definition boundaries for the importing author to rely on.
        excess = new_long_inline_prompt(None, state, flattened=True)
    if excess is None:
        return None
    node_id, field, words, characters = excess
    return f"Step {node_id}, exported " + inline_prompt_refusal_message(field, words, characters)


def inline_prompt_refusal_message(field: str, words: int, characters: int) -> str:
    return (
        f"{field} has {words} words and {characters} prose characters; inline prompts allow at most "
        f"{INLINE_PROMPT_MAX_WORDS} words and {INLINE_PROMPT_MAX_CHARACTERS} characters. "
        "Put the complete text in a UTF-8 text file and bind the file to this prompt field."
    )
