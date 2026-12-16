"""Fixture vocabulary shared by all synchronous Composer tool planes."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum

import pytest

from elspeth.contracts.composer_audit import ToolArgumentErrorCategory
from elspeth.web.composer.protocol import SchemaViolation, ToolArgumentError
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools._common import ToolContext
from elspeth.web.composer.tools.declarations import ToolEffects


class ToolPath(StrEnum):
    DIRECT = "direct"
    AUDITED = "audited"
    APPROVAL_REPLAY = "approval_replay"
    DISCOVERY = "discovery"


class Admission(StrEnum):
    NOT_REACHED = "not_reached"
    PRECONDITION_REFUSAL = "precondition_refusal"
    MODEL_REJECTED = "model_rejected"
    MODEL_ADMITTED = "model_admitted"


@dataclass(frozen=True, slots=True)
class ArgumentErrorFields:
    """Canonical fields of an observed ToolArgumentError (not constructor input)."""

    argument: str
    expected: str
    actual_type: str
    category: ToolArgumentErrorCategory
    code: str | None = None
    schema_violations: tuple[SchemaViolation, ...] = ()

    @classmethod
    def from_error(cls, error: ToolArgumentError) -> ArgumentErrorFields:
        return cls(error.argument, error.expected, error.actual_type, error.category, error.code, error.schema_violations)


@dataclass(frozen=True, slots=True)
class ExpectedOutcome:
    success: bool
    admission: Admission
    effects: ToolEffects | None
    state_advanced: bool = False
    error_code: str | None = None
    argument_error: ArgumentErrorFields | None = None
    error_message: str | None = None


@dataclass(frozen=True, slots=True)
class PathOutcomes:
    valid: ExpectedOutcome
    invalid: ExpectedOutcome


@dataclass(frozen=True, slots=True)
class ToolParityFixture:
    """Two semantic specimens with independently expected outcomes per public path.

    The factory supplies clean state and context for each attempt. Use
    request.getfixturevalue for normal pytest resources such as tmp_path.
    Effects of None mean the path stopped before obtaining a bound call.
    A precondition refusal produces a bound call with empty effects.
    """

    tool_name: str
    paths: Mapping[ToolPath, PathOutcomes]
    context_factory: Callable[[pytest.FixtureRequest], tuple[CompositionState, ToolContext]]
    valid_arguments: dict[str, object]
    model_invalid_arguments: dict[str, object]
