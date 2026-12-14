"""Session tool declarations shared by Composer and its MCP transport."""

from typing import TypedDict

from pydantic import JsonValue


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
