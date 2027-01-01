"""The shape of one group of like tools, and the variant sets its cases run on."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

DIRECT = ("direct.default", "direct.schema-raising", "direct.schema-returning", "direct.audited")
PYTHON = (*DIRECT, "discovery")
WEB = ("web.none", "web.openai_strict")
PLANNER = ("planner.none", "planner.openai_strict")
# The planner's last stage: a senior model gets the same tools once more, and ends where the planner would ask again.
SENIOR = ("senior.none", "senior.openai_strict")
STRICT = ("web.openai_strict", "planner.openai_strict", "senior.openai_strict")
# The paths where a model reads the tool's own schema. Null is there a value like any other.
PLAIN = (*DIRECT, "web.none", "mcp")
# The same call while the user approves each edit first. An edit leaves the draft as it is, and a read is answered.
STAGED = ("staged.none", "staged.openai_strict")
# Every path that calls a write. The discovery executor and the planner refuse one.
CALLS = (*DIRECT, *WEB, "mcp")
COMMON = (*PYTHON, *WEB, "mcp")
FULL = (*PYTHON, *WEB, *PLANNER, *SENIOR, "mcp")

type CaseKey = tuple[str, str]


@dataclass(frozen=True, slots=True)
class CaseGroup:
    """Tools, the raw arguments of their cases, and the variants each case runs on."""

    tools: tuple[str, ...]
    inputs: Mapping[CaseKey, str] = field(default_factory=dict)
    variants: Mapping[CaseKey, tuple[str, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        foreign = {tool for tool, _ in (*self.inputs, *self.variants)} - set(self.tools)
        if foreign or len(self.tools) != len(set(self.tools)):
            raise ValueError(f"case for a tool outside its group: {sorted(foreign)}")
