"""Shared input validation utilities for the web layer.

Unicode visibility checks are used by both auth models (identity validation)
and secret schemas (invisible-value rejection). Secret-name constants and
validation also live here so config loading, request validation, and runtime
secret stores share one contract instead of drifting independently.

Phase 5b (F-34) — the interpretation-event helpers
(``_validate_accepted_value_content``, ``reject_credential_material``) live
in this module rather than a new ``_validation_helpers.py`` so that
``elspeth.web.sessions.schemas`` (request schema validation) and
``elspeth.web.composer.tools`` (tool-boundary validation) share a single
import path with no peer cross-imports between the two consumer modules.
"""

from __future__ import annotations

import re
import unicodedata

from pydantic_core import PydanticCustomError

from elspeth.contracts.credential_material import (
    CREDENTIAL_PATTERNS,
    credential_refusal_copy,
    redact_credential_urls,
)
from elspeth.web.credential_scan import scan_best_effort

# Major Unicode categories that produce visible glyphs.  A string composed
# entirely of characters outside these categories (whitespace, control chars,
# zero-width joiners, format chars, etc.) is "invisible" and rejected.
#
# "M" (Mark/combining) is excluded — combining marks modify a base character
# but a string of only combining marks has no visible base and should be
# rejected.
_VISIBLE_CATEGORIES = frozenset({"L", "N", "P", "S"})

SECRET_NAME_MAX_LENGTH = 256
SECRET_NAME_PATTERN = r"^[A-Za-z][A-Za-z0-9_]*$"
_SECRET_NAME_RE = re.compile(SECRET_NAME_PATTERN)
SERVER_SECRET_RESERVED_PREFIX = "ELSPETH_"
INTERPRETATION_PLACEHOLDER_RE = re.compile(r"\{\{\s*interpretation\s*:\s*([^{}]+?)\s*\}\}")


def has_visible_content(s: str) -> bool:
    """Return True if *s* contains at least one visible character.

    Catches zero-width spaces (U+200B), BOM (U+FEFF), soft hyphens,
    and other invisible characters that ``str.strip()`` does not remove.
    """
    return any(unicodedata.category(c)[0] in _VISIBLE_CATEGORIES for c in s)


def validate_secret_name(name: str, *, field_name: str = "Secret name") -> str:
    """Validate a secret name against the shared web secret contract.

    The contract intentionally matches the existing user-secret API shape:
    a non-empty identifier-style name that fits into audit metadata without
    exceeding the declared schema width.
    """
    if not name:
        raise ValueError(f"{field_name} must not be empty")
    if len(name) > SECRET_NAME_MAX_LENGTH:
        raise ValueError(f"{field_name} must be <= {SECRET_NAME_MAX_LENGTH} characters")
    if _SECRET_NAME_RE.fullmatch(name) is None:
        raise ValueError(f"{field_name} must match {SECRET_NAME_PATTERN}")
    return name


def is_reserved_server_secret_name(name: str) -> bool:
    """Return True when a server-secret name targets ELSPETH internals."""
    return name.startswith(SERVER_SECRET_RESERVED_PREFIX)


# ---------------------------------------------------------------------------
# Phase 5b Task 3 / Task 5 — interpretation-event content validators (F-34)
# ---------------------------------------------------------------------------
#
# These helpers are the boundary-layer guards for two distinct sources of
# untrusted input feeding the interpretation-event audit trail:
#
# * ``amended_value`` — user-typed text submitted via the resolve route.
#   Validated at the schema layer (``InterpretationResolveRequest``).
# * ``user_term`` and ``llm_draft`` — fields drawn from the LLM's tool-call
#   arguments at the ``request_interpretation_review`` tool boundary
#   (Task 5).  Validated as defense-in-depth against prompt-injection
#   payloads embedded in the LLM's draft (F-2).
#
# Both consumers import these helpers from a single module so a future
# audit can confirm the boundary is uniformly enforced.  Tests for
# ``InterpretationResolveRequest`` (Task 3) and the tool boundary
# (Task 5) exercise the same checks.


def reject_credential_material(value: object) -> None:
    """Reject a request value that matches a known credential pattern, with the shared fixed Pydantic error."""
    finding = scan_best_effort(value, surface="web_request_validation")
    if finding is not None:
        detail = credential_refusal_copy(finding, author="user", stopped_before_model=False).detail
        raise PydanticCustomError("credential_material_rejected", detail)


def _redact_sensitive_content(value: str, *, serialized_json: bool = False) -> str:
    """Substitute each known credential format with its named marker.

    This is for egress surfaces that should preserve surrounding diagnostic
    prose. Rejection boundaries should keep using
    :func:`reject_credential_material`.
    """
    redacted = value
    for credential_pattern in CREDENTIAL_PATTERNS:
        if credential_pattern.name != "authorization_bearer" and credential_pattern.marker not in redacted:
            continue
        redacted = credential_pattern.pattern.sub(f"<redacted-sensitive:{credential_pattern.name}>", redacted)
    return redact_credential_urls(redacted, serialized_json=serialized_json)


# Permitted whitespace: horizontal tab (\t), line feed (\n), carriage
# return (\r). All other ASCII control characters (NUL through ETB except
# TAB, then VT, FF, then SI through US, plus DEL) remain rejected.
# Newlines must be permitted because three of the four interpretation
# kinds carry inherently multi-line content: invented_source drafts are
# CSV/JSONL artifacts, llm_prompt_template drafts are templates with
# multi-line instructions, and pipeline_decision drafts are decision
# rationales that span lines. Aggregate schema and artifact limits bound
# content; physical line length is not a validity or resource boundary.
_FORBIDDEN_CONTROL_CHARS_RE: re.Pattern[str] = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _validate_accepted_value_content(value: str) -> None:
    """Validate user/LLM-supplied interpretation-value content.

    Raises ``ValueError`` with an actionable per-condition message on:

    * Jinja-style template metacharacters (``{{`` or ``}}``) — would
      corrupt the placeholder substitution at the consumer.
    * Non-whitespace control characters (NUL, BEL, VT, FF, ESC, DEL,
      etc.). Horizontal tab, line feed, and carriage return are
      explicitly permitted.
    * A known credential format (delegates to
      :func:`reject_credential_material`).

    Applied at two distinct boundaries (defense-in-depth for F-2):

    * Schema layer — ``InterpretationResolveRequest.amended_value``.
    * Tool boundary — ``request_interpretation_review`` against
      ``llm_draft`` for vague_term and pipeline_decision kinds (Task 5).
    """
    if "{{" in value or "}}" in value:
        raise ValueError("accepted_value must not contain template metacharacters {{ or }}")
    if _FORBIDDEN_CONTROL_CHARS_RE.search(value):
        raise ValueError(
            "accepted_value must not contain non-printable control characters (horizontal tab, newline, and carriage return are permitted)"
        )
    reject_credential_material(value)
