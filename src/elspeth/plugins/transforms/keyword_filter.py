"""Keyword filter transform for blocking content matching regex patterns."""

import re
from typing import Any

from pydantic import Field, field_validator

from elspeth.contracts import Determinism
from elspeth.contracts.contexts import TransformContext
from elspeth.contracts.errors import TransformSuccessReason
from elspeth.contracts.plugin_assistance import ComposerHint, PluginAssistance
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.config_base import TransformDataConfig
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.safety_utils import unscanned_value_warning, value_text
from elspeth.plugins.transforms.safety_utils import validate_fields_not_empty as _validate_fields

# ReDoS detection: patterns with nested quantifiers cause catastrophic backtracking
# on adversarial input. E.g., (a+)+ on "aaa...!" is O(2^n).
#
# Known limitations (defense-in-depth, not comprehensive):
#   - Does not detect alternation-based attacks: (a|a)+
#   - Does not detect overlapping character class repetition: [a-z]+[a-z]+
# These gaps are mitigated by _MAX_PATTERN_LENGTH and the fact that patterns
# come from operator-authored settings.yaml, not arbitrary user input.

# Maximum pattern length — long patterns increase backtracking risk
_MAX_PATTERN_LENGTH = 1000


def _brace_quantifier_end(pattern: str, start: int) -> int | None:
    """Return the exclusive end offset for a valid brace quantifier.

    Mirrors ``re``: ``{n}``, ``{n,}``, ``{n,m}``, and — with an empty lower
    bound — ``{,m}`` and ``{,}`` are quantifiers; ``{}`` is a literal.
    """
    if start >= len(pattern) or pattern[start] != "{":
        return None

    i = start + 1
    digits_start = i
    while i < len(pattern) and pattern[i].isdigit():
        i += 1

    if i < len(pattern) and pattern[i] == "}":
        # "{}" (no digits) is a literal brace pair, "{n}" a quantifier.
        return i + 1 if i > digits_start else None

    if i >= len(pattern) or pattern[i] != ",":
        return None
    i += 1

    while i < len(pattern) and pattern[i].isdigit():
        i += 1
    if i < len(pattern) and pattern[i] == "}":
        return i + 1
    return None


def _nested_repetition_detected(pattern: str) -> bool:
    """Detect nested repeated groups with escape and character-class awareness."""
    group_contains_repetition: list[bool] = []
    ignore_quantifier_positions: set[int] = set()
    i = 0

    while i < len(pattern):
        if i in ignore_quantifier_positions:
            i += 1
            continue

        ch = pattern[i]

        if ch == "\\":
            i += 2
            continue

        if ch == "[":
            i += 1
            while i < len(pattern):
                if pattern[i] == "\\":
                    i += 2
                    continue
                if pattern[i] == "]":
                    i += 1
                    break
                i += 1
            continue

        if ch == "(":
            group_contains_repetition.append(False)
            if i + 1 < len(pattern) and pattern[i + 1] == "?":
                ignore_quantifier_positions.add(i + 1)
            i += 1
            continue

        if ch == ")":
            if not group_contains_repetition:
                i += 1
                continue

            closed_group_contains_repetition = group_contains_repetition.pop()
            quantifier_end = None
            if i + 1 < len(pattern):
                next_ch = pattern[i + 1]
                if next_ch in {"+", "*"}:
                    quantifier_end = i + 2
                elif next_ch == "{":
                    quantifier_end = _brace_quantifier_end(pattern, i + 1)

            if quantifier_end is not None and closed_group_contains_repetition:
                return True

            quantified_group = quantifier_end is not None
            if group_contains_repetition and (closed_group_contains_repetition or quantified_group):
                group_contains_repetition[-1] = True

            i = quantifier_end if quantifier_end is not None else i + 1
            continue

        quantifier_end = None
        if ch in {"+", "*"}:
            quantifier_end = i + 1
        elif ch == "{":
            quantifier_end = _brace_quantifier_end(pattern, i)

        if quantifier_end is not None:
            if group_contains_repetition:
                group_contains_repetition[-1] = True
            i = quantifier_end
            continue

        i += 1

    return False


def _validate_regex_safety(pattern: str) -> None:
    """Reject regex patterns with known ReDoS-prone constructs.

    Checks for nested quantifiers (the primary cause of catastrophic
    backtracking) and excessive pattern length.

    Args:
        pattern: Regex pattern string to validate

    Raises:
        ValueError: If pattern contains ReDoS-prone constructs
    """
    if len(pattern) > _MAX_PATTERN_LENGTH:
        raise ValueError(f"Regex pattern exceeds maximum length ({_MAX_PATTERN_LENGTH} chars): {pattern[:50]}...")
    if _nested_repetition_detected(pattern):
        raise ValueError(f"Regex pattern contains nested quantifiers (ReDoS risk): {pattern}")


class KeywordFilterConfig(TransformDataConfig):
    """Configuration for keyword filter transform.

    Requires:
        fields: Field name(s) to scan, or 'all' for all text in the row, also
            inside objects and lists, including the keys inside them. The names of the
            fields themselves are not searched. Numbers, true, false and null are not searched.
        blocked_patterns: Regex patterns that trigger blocking
        schema: Schema configuration for input/output validation
    """

    fields: str | list[str] = Field(
        ...,  # Required, no default
        description=(
            "Field name(s) to scan, or 'all' for all text in the row, also inside objects and lists, "
            "including the keys inside them. The names of the fields themselves are not searched. "
            "Numbers, true, false and null are not searched."
        ),
    )
    blocked_patterns: list[str] = Field(
        ...,  # Required, no default
        description="Regex patterns that trigger blocking",
    )

    @field_validator("fields")
    @classmethod
    def validate_fields_not_empty(cls, v: str | list[str]) -> str | list[str]:
        """Reject empty fields — security transform must scan at least one field."""
        return _validate_fields(v)

    @field_validator("blocked_patterns")
    @classmethod
    def validate_patterns_not_empty(cls, v: list[str]) -> list[str]:
        """Ensure patterns are non-empty, valid regex, and ReDoS-safe."""
        if not v:
            raise ValueError("blocked_patterns cannot be empty")
        for i, pattern in enumerate(v):
            if pattern == "":
                raise ValueError(f"blocked_patterns[{i}] cannot be empty (empty regex matches everything)")
            _validate_regex_safety(pattern)
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"blocked_patterns[{i}] is not a valid regex: {exc}") from exc
        return v


class KeywordFilter(BaseTransform):
    """Filter rows containing blocked content patterns.

    Scans configured fields for regex pattern matches. Rows with matches
    are routed to the on_error sink; rows without matches pass through.

    Config options:
        fields: Field name(s) to scan, or 'all' for all text in the row, also
            inside objects and lists, including the keys inside them (required). The names of the
            fields themselves are not searched. Numbers, true, false and null are not searched.
        blocked_patterns: Regex patterns that trigger blocking (required)
        schema: Schema configuration (required)
        on_error: Sink for blocked rows (required when patterns might match)

    Example YAML:
        transforms:
          - plugin: keyword_filter
            options:
              fields: [message, subject]
              blocked_patterns:
                - "\\\\bpassword\\\\b"
                - "(?i)confidential"
              on_error: quarantine_sink
              schema:
                mode: observed
    """

    name = "keyword_filter"
    declares_all_new_fields = True
    determinism = Determinism.DETERMINISTIC
    plugin_version = "1.0.0"
    source_file_hash: str | None = "sha256:11679d0f329d6eb6"
    config_model = KeywordFilterConfig
    usage_when_to_use: str = (
        "Use for regex content screening when a pattern match must return an error for the node's "
        "on_error route while clean rows continue through on_success."
    )
    usage_when_not_to_use: str = (
        "Not a general expression engine or a silent row dropper: use a gate for arbitrary boolean "
        "routing, or value_transform for calculated fields."
    )
    example_use: str = """transform:
  plugin: keyword_filter
  options:
    fields: [notes]
    blocked_patterns:
      - "(?i)\\\\bsecret\\\\b"
      - "(?i)\\\\bconfidential\\\\b"
    schema:
      mode: observed
"""
    capability_tags: tuple[str, ...] = ("filtering", "regex", "content-screening")
    is_batch_aware = False
    creates_tokens = False
    passes_through_input = True

    @classmethod
    def get_agent_assistance(cls, *, issue_code: str | None = None) -> PluginAssistance | None:
        if issue_code is None:
            return PluginAssistance(
                plugin_name=cls.name,
                issue_code=None,
                summary="Blocks rows whose configured string fields match regex patterns.",
                composer_hints=(
                    ComposerHint(
                        "Set fields to explicit string field names when possible; fields='all' scans all text in the row, "
                        "also inside objects and lists, including the keys inside them. The names of the fields themselves "
                        "are not searched. Numbers, true, false and null are not searched.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "blocked_patterns are regular expressions, so escape literal punctuation and anchors deliberately.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Explicit fields fail closed when missing or non-string; route on_error to quarantine or review.",
                        requires_tools=frozenset(),
                    ),
                    ComposerHint(
                        "Rows without matches pass through unchanged; matched rows return blocked_content errors.",
                        requires_tools=frozenset(),
                    ),
                ),
            )
        return None

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)

        cfg = KeywordFilterConfig.from_dict(config, plugin_name=self.name)
        self._initialize_declared_input_fields(cfg)
        self._fields = cfg.fields
        # Explicitly named scan fields fail the row closed when missing or
        # non-string; "all" mode takes the text of any value, so it makes no
        # static type claim (elspeth-b19dfe41fb). A single named field is
        # declared exactly like a one-element list.
        if isinstance(self._fields, list):
            self.declared_string_input_fields = frozenset(self._fields)
        elif self._fields != "all":
            self.declared_string_input_fields = frozenset({self._fields})
        self._schema_config = cfg.schema_config
        self._output_schema_config = self._build_output_schema_config(cfg.schema_config)

        # Patterns already validated (regex syntax + ReDoS safety) by config validator
        self._compiled_patterns: list[tuple[str, re.Pattern[str]]] = [(pattern, re.compile(pattern)) for pattern in cfg.blocked_patterns]

        self.input_schema, self.output_schema = self._create_schemas(cfg.schema_config, "KeywordFilter")

    @classmethod
    def probe_config(cls) -> dict[str, Any]:
        return {
            "schema": {"mode": "observed"},
            "fields": ["keyword_filter_probe_1"],
            "blocked_patterns": [r"(?!x)x"],
        }

    def forward_invariant_probe_rows(self, probe: PipelineRow) -> list[PipelineRow]:
        return [
            self._augment_invariant_probe_row(
                probe,
                field_name="keyword_filter_probe_1",
                value="safe probe content",
            )
        ]

    def process(
        self,
        row: PipelineRow,
        ctx: TransformContext,
    ) -> TransformResult:
        """Scan configured fields for blocked patterns.

        Args:
            row: Input row data
            ctx: Plugin context

        Returns:
            TransformResult.success(row) if no patterns match
            TransformResult.error(reason) if any pattern matches
        """
        if self._fields == "all":
            return self._process_whole_row(row)

        fields_to_scan = [self._fields] if isinstance(self._fields, str) else self._fields
        for field_name in fields_to_scan:
            # Use PipelineRow access semantics so configured fields can be either
            # original names or normalized names from the contract.
            if field_name not in row:
                return TransformResult.error(
                    {
                        "reason": "missing_scan_field",
                        "field": field_name,
                        "message": f"Configured scan field '{field_name}' not found in row",
                    },
                    retryable=False,
                )

            # Non-string values in explicitly named fields must fail-closed.
            # The operator configured this field for scanning — if the value
            # isn't scannable, the row must be quarantined, not passed through.
            value = row[field_name]
            if not isinstance(value, str):
                return TransformResult.error(
                    {
                        "reason": "non_string_field",
                        "field": field_name,
                        "actual_type": type(value).__name__,
                    },
                    retryable=False,
                )

            blocked = self._blocked(field_name, value)
            if blocked is not None:
                return blocked

        return self._passed(row, [])

    def _process_whole_row(self, row: PipelineRow) -> TransformResult:
        """Scan all text of the row, each text by itself so that no pattern matches across two values."""
        warnings: list[str] = []
        for field_name in row:
            collected = value_text(row[field_name])
            for text in collected.texts:
                blocked = self._blocked(field_name, text, nested=collected.nested)
                if blocked is not None:
                    return blocked
            # Name what was not scanned, so the audit record does not read as
            # a whole-row verdict. The name and the type only, never the value.
            warning = unscanned_value_warning(field_name, collected)
            if warning is not None:
                warnings.append(warning)
        return self._passed(row, warnings)

    def _blocked(self, field_name: str, text: str, *, nested: bool = False) -> TransformResult | None:
        """The error for the first pattern that matches ``text``; None without a match."""
        for pattern_str, compiled_pattern in self._compiled_patterns:
            match = compiled_pattern.search(text)
            if match is None:
                continue
            # Patterns are capped at _MAX_PATTERN_LENGTH at admission. In whole-row
            # mode the field label comes from the row, so bound it for evidence only.
            label = field_name if len(field_name) <= 200 else "<invalid-field>"
            # Only a plain text field has a single start position.
            return TransformResult.error(
                {
                    "reason": "blocked_content",
                    "field": label,
                    "matched_pattern": pattern_str,
                    "match_length": match.end() - match.start(),
                    "message": "The match is in a key or text inside the object or list this field holds",
                }
                if nested
                else {
                    "reason": "blocked_content",
                    "field": label,
                    "matched_pattern": pattern_str,
                    "match_length": match.end() - match.start(),
                    "match_position": match.start(),
                    "field_length": len(text),
                },
                retryable=False,
            )
        return None

    def _passed(self, row: PipelineRow, warnings: list[str]) -> TransformResult:
        """Pass the row through unchanged, under the node's declared contract.

        The ONE stamp writes the operator's declared fields onto it (ADR-050
        Decision 2).
        """
        success_reason: TransformSuccessReason = {"action": "filtered"}
        if warnings:
            success_reason["validation_warnings"] = warnings
        return TransformResult.success(
            PipelineRow(row.to_dict(), self._align_output_contract(self._apply_declared_output_field_contracts(row.contract))),
            success_reason=success_reason,
        )

    def close(self) -> None:
        """Release resources."""
        pass
