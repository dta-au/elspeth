"""Session tool declarations shared by Composer and its MCP transport."""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, TypedDict

from pydantic import BaseModel, ConfigDict, JsonValue


class _SessionToolDefinition(TypedDict):
    name: str
    description: str
    parameters: dict[str, JsonValue]


# Session tool definitions (added on top of filtered composer tools).
SESSION_TOOL_DEFS: tuple[_SessionToolDefinition, ...] = (
    {
        "name": "new_session",
        "description": "Create a new empty composition session. Returns session_id.",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Pipeline name (default: 'Untitled Pipeline').",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": "save_session",
        "description": "Save the current composition state to a session file.",
        "parameters": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Session ID to save to.",
                },
            },
            "required": ["session_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "load_session",
        "description": "Load a previously saved composition session.",
        "parameters": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Session ID to load.",
                },
            },
            "required": ["session_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_sessions",
        "description": "List all saved composition sessions.",
        "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    },
    {
        "name": "delete_session",
        "description": "Delete a saved composition session.",
        "parameters": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Session ID to delete.",
                },
            },
            "required": ["session_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "generate_yaml",
        "description": "Generate ELSPETH pipeline YAML from the current composition state.",
        "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    },
)

SESSION_TOOL_NAMES: frozenset[str] = frozenset(d["name"] for d in SESSION_TOOL_DEFS)


@dataclass(frozen=True, slots=True)
class SessionToolEffect:
    """What a successful call can change: the sessions on disk, and the draft that the server works on."""

    saved_sessions: bool
    draft: bool


SESSION_TOOL_EFFECTS: Final[Mapping[str, SessionToolEffect]] = MappingProxyType(
    {
        "new_session": SessionToolEffect(saved_sessions=True, draft=True),
        "save_session": SessionToolEffect(saved_sessions=True, draft=False),
        "load_session": SessionToolEffect(saved_sessions=False, draft=True),
        "list_sessions": SessionToolEffect(saved_sessions=False, draft=False),
        "delete_session": SessionToolEffect(saved_sessions=True, draft=False),
        "generate_yaml": SessionToolEffect(saved_sessions=False, draft=False),
    }
)


class _SessionToolArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class NoSessionArguments(_SessionToolArguments):
    pass


class NewSessionArguments(_SessionToolArguments):
    name: str = "Untitled Pipeline"


class SessionSelectorArguments(_SessionToolArguments):
    session_id: str


SESSION_TOOL_MODELS: Final[Mapping[str, type[_SessionToolArguments]]] = MappingProxyType(
    {
        "new_session": NewSessionArguments,
        "save_session": SessionSelectorArguments,
        "load_session": SessionSelectorArguments,
        "list_sessions": NoSessionArguments,
        "delete_session": SessionSelectorArguments,
        "generate_yaml": NoSessionArguments,
    }
)
