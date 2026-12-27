"""Run the handlers whose contracts say no admitted call can fail."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import MISSING, dataclass, fields, replace
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from sqlalchemy.engine import Engine

from elspeth.contracts.composer_effect_receipts import ComposerToolCall
from elspeth.contracts.composer_paths import McpConfiguredRootAuthority
from elspeth.contracts.secrets import WebSecretResolver
from elspeth.contracts.session_operation import SessionOperationContext
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tools._common import ReviewedSourceAuthority, ToolContext
from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME
from elspeth.web.composer.tools.declarations import ToolDeclaration
from elspeth.web.secrets.wiring_policy import SecretWiringPolicy
from elspeth.web.sessions.protocol import SessionOperationAuthority
from tests.unit.web.composer.test_output_rejection_contracts import _context
from tests.unit.web.composer.test_tools import _empty_state
from tests.unit.web.composer.tool_dictionary.drafts import complete, unfinished


@dataclass(frozen=True, slots=True)
class Handler:
    tool: ToolId
    declaration: ToolDeclaration


HANDLERS = (Handler(ToolId("get_expression_grammar"), _DECLARATIONS_BY_NAME["get_expression_grammar"]),)


def _contexts(draft: CompositionState, root: Path) -> Iterator[tuple[str, ToolContext]]:
    """Exercise both legal sets of services. An MCP root excludes Web session custody."""
    empty = _context()
    resolver = Mock(spec=WebSecretResolver)
    resolver.list_refs.return_value = []
    web: dict[str, Any] = {
        "data_dir": str(root),
        "session_engine": Mock(spec=Engine),
        "session_id": "session",
        "session_operation_context": Mock(spec=SessionOperationContext),
        "session_operation_authority": Mock(spec=SessionOperationAuthority),
        "reviewed_source_authority": Mock(spec=ReviewedSourceAuthority),
        "effect_origin": Mock(spec=ComposerToolCall),
    }
    mcp = {"mcp_root_authority": McpConfiguredRootAuthority(root)}
    common: dict[str, Any] = {
        "require_data_dir_for_paths": True,
        "require_explicit_file_sink_policy": True,
        "current_state_id": "revision",
        "secret_service": resolver,
        "secret_wiring_policy": Mock(spec=SecretWiringPolicy),
        "user_id": "user",
        "baseline": draft,
        "baseline_kind": "request_start",
        "current_validation": draft.validate(),
        "runtime_preflight": Mock(spec=CompositionState.validate),
        "structural_preflight": Mock(spec=CompositionState.validate),
        "max_blob_storage_per_session_bytes": 1024,
        "user_message_id": "message",
        "user_message_content": "Read the reference.",
        "composer_model_identifier": "model",
        "composer_model_version": "version",
        "composer_provider": "provider",
        "composer_skill_hash": "a" * 64,
        "tool_arguments_hash": "b" * 64,
        "_interpretation_requirements_are_internal": True,
    }
    optional = [f.name for f in fields(ToolContext) if f.default is not MISSING or f.default_factory is not MISSING]
    assert set(optional) == common.keys() | web.keys() | mcp.keys()
    yield "empty", empty
    for path, values in (("web", common | web), ("mcp", common | mcp)):
        yield path, replace(empty, **values)
        for name in optional:
            if name in values:
                yield f"{path} without {name}", replace(empty, **{key: value for key, value in values.items() if key != name})


def _check_handler(entry: Handler, root: Path) -> None:
    declaration = entry.declaration
    assert declaration.name == entry.tool.value
    for make in (complete, unfinished, _empty_state):
        draft = make()
        for label, context in _contexts(draft, root):
            place = f"{declaration.name}/{make.__name__}/{label}"
            call = declaration.binding.admit(
                declaration.name, ReceivedToolArguments({}), draft, context, default_effects=declaration.default_effects()
            )
            assert call.arguments is not None, place
            result = call.run(draft, context)
            assert result.success is True, f"{place}: handler failed"
            assert all(error.component != "rejected_mutation" for error in result.validation.errors), f"{place}: handler error"


@pytest.mark.parametrize("entry", HANDLERS, ids=[entry.tool.value for entry in HANDLERS])
def test_handler_succeeds(entry: Handler, tmp_path: Path) -> None:
    _check_handler(entry, tmp_path)


def test_a_handler_that_needs_a_service_fails_the_same_check(tmp_path: Path) -> None:
    entry = Handler(ToolId("list_secret_refs"), _DECLARATIONS_BY_NAME["list_secret_refs"])
    assert entry not in HANDLERS
    with pytest.raises(AssertionError, match="list_secret_refs/complete/empty: handler failed"):
        _check_handler(entry, tmp_path)


def test_each_optional_value_is_left_out_alone(tmp_path: Path) -> None:
    contexts = dict(_contexts(complete(), tmp_path))
    for path in ("web", "mcp"):
        full, empty = contexts[path], contexts["empty"]
        assert full != empty
        for field in fields(ToolContext):
            if field.default is MISSING:
                continue
            without = replace(full, **{field.name: field.default})
            if without != full:
                assert contexts[f"{path} without {field.name}"] == without


def handler_node(entry: Handler) -> str:
    test = test_handler_succeeds
    return f"{test.__module__.replace('.', '/')}.py::{test.__name__}[{entry.tool.value}]"
