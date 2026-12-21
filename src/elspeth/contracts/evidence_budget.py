"""Check one ordinary transform evidence object before its canonical text is persisted."""

from __future__ import annotations

from typing import Final

from pydantic import JsonValue

from elspeth.contracts.credential_material import (
    DEFAULT_CREDENTIAL_TRAVERSAL_POLICY,
    REDACTED_CREDENTIAL_TEXT,
    find_credential_material,
    is_credential_match,
    is_secret_field,
)
from elspeth.contracts.errors import TransformEvidenceViolation
from elspeth.contracts.hashing import canonical_json

MAX_EVIDENCE_BYTES: Final = 1 << 20
_POLICY = DEFAULT_CREDENTIAL_TRAVERSAL_POLICY


def _scrub_string(text: str) -> str:
    # The general audit scrubber deliberately hides traversal failures behind
    # a redaction sentinel. Use its detector directly to distinguish a match.
    if len(text) > _POLICY.max_string_bytes or len(text.encode("utf-8")) > _POLICY.max_string_bytes:
        raise ValueError
    finding = find_credential_material(text, purpose="conservative")
    if finding is None:
        return text
    if not is_credential_match(finding):
        raise ValueError
    return REDACTED_CREDENTIAL_TEXT


class _OrdinaryEvidence:
    """Detach plain JSON while enforcing the scrubber's inclusive structural limits."""

    def __init__(self) -> None:
        self.nodes = 0
        self.remaining = MAX_EVIDENCE_BYTES

    def _charge_text(self, text: str) -> None:
        # Stop large repeated strings before materializing the full encoding.
        # The definitive check includes all syntax and non-string leaf bytes.
        self.remaining -= len(canonical_json(text).encode("utf-8"))
        if self.remaining < 0:
            raise ValueError

    def visit(self, value: object, depth: int, *, retained: bool) -> JsonValue:
        self.nodes += 1
        if depth > _POLICY.max_depth or self.nodes > _POLICY.max_nodes:
            raise ValueError
        if type(value) is dict:
            if len(value) > _POLICY.max_width:
                raise ValueError
            result: dict[str, JsonValue] = {}
            for key, child in value.items():
                if type(key) is not str:
                    raise ValueError
                name = _scrub_string(key)
                if name in result:
                    raise ValueError
                if retained:
                    self._charge_text(name)
                secret = is_secret_field(key)
                # Even fully redacted subtrees must be structurally valid.
                clean = self.visit(child, depth + 1, retained=retained and not secret)
                result[name] = REDACTED_CREDENTIAL_TEXT if secret else clean
            return result
        if type(value) is list or type(value) is tuple:
            if len(value) > _POLICY.max_width:
                raise ValueError
            return [self.visit(child, depth + 1, retained=retained) for child in value]
        if type(value) is str:
            text = _scrub_string(value)
            if retained:
                self._charge_text(text)
            return text
        if value is None or type(value) is bool:
            return value
        if type(value) is int or type(value) is float:
            canonical_json(value)  # Validate the numeric domain even beneath a secret key.
            return value
        raise ValueError


def checked_evidence_json(evidence: object) -> str:
    """Render an ordinary verdict or context once, with a fresh budget per call.

    Supply a plain dict after the owning producer has separated any independently
    validated complete records. No key grants an exemption here. The returned
    canonical text already includes credential redaction.
    """
    try:
        if type(evidence) is dict:
            text = canonical_json(_OrdinaryEvidence().visit(evidence, 0, retained=True))
            if len(text.encode("utf-8")) <= MAX_EVIDENCE_BYTES:
                return text
    except Exception:
        # Detector and encoder failures may contain the original input.
        pass
    try:
        raise TransformEvidenceViolation("Invalid or over-budget ordinary evidence") from None
    except TransformEvidenceViolation as refusal:
        # This boundary can itself run inside a plugin exception handler.
        refusal.__context__ = None
        raise
