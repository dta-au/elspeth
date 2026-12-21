"""Select one composer hint by its text, never by its position in a card."""

from __future__ import annotations

from collections.abc import Sequence

from elspeth.contracts.plugin_assistance import ComposerHint


def _hint_text(hint: object) -> str:
    if isinstance(hint, ComposerHint):
        return hint.text
    if isinstance(hint, str):
        return hint
    if isinstance(hint, dict) and isinstance(hint.get("text"), str):
        return hint["text"]
    raise TypeError(f"not a composer hint: {hint!r}")


def one_hint[T](hints: Sequence[T], prefix: str) -> T:
    """The single hint whose text starts with ``prefix``.

    Fails when no hint or more than one matches, so a reworded or split hint
    cannot make the caller silently read a different one.
    """
    matches = [hint for hint in hints if _hint_text(hint).startswith(prefix)]
    assert len(matches) == 1, f"{len(matches)} hints start with {prefix!r}"
    return matches[0]
