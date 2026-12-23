"""Find and mark the inline file content of a pipeline draft.

A draft can carry the bytes of a file in an ``inline_blob`` value. Custody
stores the file and puts an id in its place; every copy that is recorded or
shown holds a marker instead. A leaf module, because both the typed argument
forms and custody need it.
"""

from __future__ import annotations

from typing import Final

from pydantic import JsonValue

INLINE_CONTENT_MARKER: Final = "[redacted inline content held for custody]"


def mark_inline_content(document: JsonValue) -> None:
    """Put the marker in place of every ``inline_blob`` value, whatever its shape.

    Works in place on plain JSON. A draft that was never validated is still
    recorded, so the whole value goes and not only its ``content``.
    """
    if type(document) is dict:
        for key, child in document.items():
            if key == "inline_blob":
                document[key] = INLINE_CONTENT_MARKER
            else:
                mark_inline_content(child)
    elif type(document) is list:
        for child in document:
            mark_inline_content(child)


def holds_inline_content(document: JsonValue) -> bool:
    """Find inline content that is left over. A JSON null is an absent binding."""
    if type(document) is dict:
        if "inline_blob" in document and document["inline_blob"] is not None:
            return True
        return any(holds_inline_content(child) for child in document.values())
    if type(document) is list:
        return any(holds_inline_content(child) for child in document)
    return False
