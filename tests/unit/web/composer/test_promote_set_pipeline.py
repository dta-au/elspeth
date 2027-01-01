"""ARG_ERROR routing + redaction for ``set_pipeline`` (Task 14 / Wave 3).

Wave 3 sub-task 1/2.  Same discipline as ``test_promote_set_source.py``
(Task 4) and the three Wave 2 promotion tests
(``test_promote_create_blob.py``, ``test_promote_update_blob.py``,
``test_promote_set_source_from_blob.py``).  Rev-2 BLOCKER_A applies:
promoted handlers MUST catch :class:`pydantic.ValidationError` and
re-raise as :class:`ToolArgumentError`.  A bare ``ValidationError``
escaping the handler hits ``service.py:2564`` (→
:class:`ComposerPluginCrashError` → HTTP 500) — wrong disposition for
Tier-3 input.

Tests pin:
  * manifest shape (type-driven),
  * exception-class + ``__cause__`` chain on invalid arguments,
  * ``extra="forbid"`` at every nested level,
  * conditional inline_blob inner-fields (Pydantic structural enforcement
    replaces the deleted ``elspeth-4e79436719 §Bug A`` walker guard),
  * valid dispatch produces a working pipeline (functional smoke),
  * :func:`redact_tool_call_arguments` collapses every Sensitive surface
    (``source.options``, ``source.inline_blob.content``,
    ``nodes[*].options``, ``outputs[*].options``) via the declared
    summarizers, and passes structurally-typed fields
    (``nodes[*].routes``: ``dict[str, str]``; ``nodes[*].trigger``: typed
    sub-model) through verbatim (F3 — see
    ``docs/composer/evidence/composer-phase-2-followup-prompt-F1-F6.md``).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import insert, select
from sqlalchemy.pool import StaticPool

from elspeth.contracts.enums import CreationModality
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.catalog.protocol import CatalogService
from elspeth.web.catalog.schemas import PluginSummary
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.redaction import (
    MANIFEST,
    SetPipelineArgumentsModel,
    redact_tool_call_arguments,
    semantic_redacted_pipeline_arguments_hash,
)
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.composer.tools import build_set_pipeline_candidate
from elspeth.web.composer.tools._common import ToolContext as _ToolContext
from elspeth.web.coordination.sqlite_authority import SQLiteLocalSessionOperationAuthority
from elspeth.web.interpretation_state import INTERPRETATION_REQUIREMENTS_KEY, SOURCE_AUTHORING_KEY
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import blobs_table, chat_messages_table, sessions_table
from elspeth.web.sessions.schema import initialize_session_schema
from tests.fixtures.identities import ensure_test_identity
from tests.helpers.composer_tool_calls import call_declared_tool
from tests.helpers.session_fences import fenced_operation_context
from tests.unit.web.composer.test_output_rejection_contracts import _context
from tests.unit.web.composer.test_tool_path_parity import _execute
from tests.unit.web.composer.tool_parity import ArgumentErrorFields, ParitySurface
from tests.unit.web.composer.tool_parity.sessions import SET_PIPELINE_MODEL_ERROR, pipeline_with_invalid_timeout


@pytest.fixture
def operation_scopes() -> Iterator[ExitStack]:
    """Keep explicitly acquired tool operations alive through each lifecycle."""
    with ExitStack() as scopes:
        yield scopes


def _option_shape_summary(
    *,
    mapping: int = 0,
    sequence: int = 0,
    set_: int = 0,
    scalar: int = 0,
) -> dict[str, object]:
    return {
        "_option_shape": "mapping",
        "entry_count": mapping + sequence + set_ + scalar,
        "value_shape_counts": {
            "mapping": mapping,
            "scalar": scalar,
            "sequence": sequence,
            "set": set_,
        },
    }


def _empty_state() -> CompositionState:
    return CompositionState(
        source=None,
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )


def _mock_catalog() -> MagicMock:
    """Minimal catalog accepting the ``text`` source plugin used by the
    functional smoke test below.  A bare ``MagicMock`` is sufficient — the
    paths exercised here do not consult the catalog's schema registry."""
    catalog = MagicMock(spec=CatalogService)
    catalog.list_sources.return_value = [
        PluginSummary(name=name, description=name, plugin_type="source", config_fields=[]) for name in ("csv", "json", "text")
    ]
    catalog.list_transforms.return_value = [
        PluginSummary(name=name, description=name, plugin_type="transform", config_fields=[])
        for name in ("batch_stats", "field_mapper", "llm", "passthrough", "web_scrape")
    ]
    catalog.list_sinks.return_value = [
        PluginSummary(name=name, description=name, plugin_type="sink", config_fields=[]) for name in ("csv", "json")
    ]
    catalog.get_schema.return_value = {"properties": {}}
    return catalog


def ToolContext(*, catalog: CatalogService, **kwargs: Any) -> _ToolContext:
    """Build the explicit policy context required by promoted handlers."""
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    return _ToolContext(
        catalog=PolicyCatalogView.for_trained_operator(catalog, snapshot),
        plugin_snapshot=snapshot,
        **kwargs,
    )


def _session_engine_with_session() -> tuple[Any, str]:
    """Minimal session DB with one row, matching the Wave 2 helpers."""
    engine = create_session_engine(
        "sqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    initialize_session_schema(engine)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="test-user")
    session_id = str(uuid4())
    now = datetime.now(UTC)
    with engine.begin() as conn:
        conn.execute(
            sessions_table.insert().values(
                id=session_id,
                user_id="test-user",
                auth_provider_type="local",
                title="Test Session",
                created_at=now,
                updated_at=now,
            )
        )
    return engine, session_id


def _session_engine_with_user_message(content: str) -> tuple[Any, str, str]:
    """Minimal session DB seeded with the triggering user message."""
    engine, session_id = _session_engine_with_session()
    user_message_id = str(uuid4())
    now = datetime.now(UTC)
    with engine.begin() as conn:
        conn.execute(
            insert(chat_messages_table).values(
                id=user_message_id,
                session_id=session_id,
                role="user",
                content=content,
                raw_content=None,
                tool_calls=None,
                tool_call_id=None,
                sequence_no=1,
                writer_principal="route_user_message",
                created_at=now,
                composition_state_id=None,
                parent_assistant_id=None,
            )
        )
    return engine, session_id, user_message_id


def _minimal_valid_args() -> dict[str, Any]:
    """The smallest dict that passes :class:`SetPipelineArgumentsModel`.

    Top-level ``required: ["source", "nodes", "edges", "outputs"]``; the
    nested ``source`` requires ``plugin`` + ``on_success``.  Empty lists
    are valid arrays per JSON schema and Pydantic.  ``nodes`` is empty so
    the handler skips per-node validation paths.  ``outputs`` is empty so
    the handler skips per-output validation paths.
    """
    return {
        "source": {"plugin": "text", "on_success": "rows", "on_validation_failure": "discard"},
        "nodes": [],
        "edges": [],
        "outputs": [],
    }


# ---------------------------------------------------------------------------
# Manifest shape pin
# ---------------------------------------------------------------------------


def test_set_pipeline_manifest_entry_is_type_driven() -> None:
    entry = MANIFEST["set_pipeline"]
    assert entry.argument_model is SetPipelineArgumentsModel
    assert entry.policy is None


# ---------------------------------------------------------------------------
# ARG_ERROR routing — bare ValidationError must NOT escape the handler
# ---------------------------------------------------------------------------


class TestPromoteSetPipelineArgErrorRouting:
    @pytest.mark.parametrize("path", [ParitySurface.DIRECT, ParitySurface.AUDITED], ids=("direct", "audited"))
    def test_invalid_arguments_are_refused_before_missing_inline_custody_context(self, path: ParitySurface) -> None:
        state, context = _empty_state(), _context()
        arguments = {
            **pipeline_with_invalid_timeout(),
            "source": {
                "plugin": "text",
                "on_success": "rows",
                "on_validation_failure": "discard",
                "inline_blob": {"filename": "input.txt", "mime_type": "text/plain", "content": "hello"},
            },
            "outputs": [],
        }
        with pytest.raises(ToolArgumentError) as caught:
            _execute("set_pipeline", arguments, path, state, context)
        assert ArgumentErrorFields.from_error(caught.value) == SET_PIPELINE_MODEL_ERROR

        result = _execute("set_pipeline", {**arguments, "nodes": []}, path, state, context)
        assert not result.success
        assert result.updated_state is state
        error = result.validation.errors[0]
        assert (error.error_code, error.message) == (
            "source_binding_context_unavailable",
            "Source 'source': set_pipeline source.inline_blob requires session context.",
        )

    def test_candidate_builder_empty_arguments_raise_tool_argument_error(self) -> None:
        """The decorated candidate boundary directly rejects malformed arguments."""
        arguments: dict[str, Any] = {}

        with pytest.raises(ToolArgumentError) as exc_info:
            build_set_pipeline_candidate(arguments, _empty_state(), ToolContext(catalog=_mock_catalog()))

        assert isinstance(exc_info.value.__cause__, PydanticValidationError)

    def test_empty_arguments_raise_tool_argument_error(self) -> None:
        """A bare ``{}`` is missing all four top-level required fields."""
        with pytest.raises(ToolArgumentError) as exc_info:
            call_declared_tool("set_pipeline", {}, _empty_state(), ToolContext(catalog=_mock_catalog()))
        assert isinstance(exc_info.value.__cause__, PydanticValidationError)

    def test_missing_source_plugin_raises_tool_argument_error(self) -> None:
        """Top-level source.plugin omission is a structured Pydantic failure."""
        args = _minimal_valid_args()
        del args["source"]["plugin"]
        with pytest.raises(ToolArgumentError) as exc_info:
            call_declared_tool("set_pipeline", args, _empty_state(), ToolContext(catalog=_mock_catalog()))
        cause = exc_info.value.__cause__
        assert isinstance(cause, PydanticValidationError)
        # The structured path is preserved on __cause__ for audit, NOT
        # echoed in args[0] (compose-loop leak-prevention discipline).
        assert any(err["loc"] == ("source", "plugin") for err in cause.errors())

    def test_extra_top_level_field_raises_tool_argument_error(self) -> None:
        """extra='forbid' at the top level rejects misrouted argument shapes.

        ``filename`` belongs on ``create_blob``/``update_blob``; supplying
        it at the top level of a ``set_pipeline`` call signals the LLM
        targeted the wrong tool.
        """
        args = _minimal_valid_args()
        args["filename"] = "stray.csv"
        with pytest.raises(ToolArgumentError) as exc_info:
            call_declared_tool("set_pipeline", args, _empty_state(), ToolContext(catalog=_mock_catalog()))
        assert isinstance(exc_info.value.__cause__, PydanticValidationError)

    def test_extra_field_on_source_raises_tool_argument_error(self) -> None:
        """extra='forbid' on nested ``_SetPipelineSourceModel``.

        ``label`` does not appear on the source schema.
        """
        args = _minimal_valid_args()
        args["source"]["label"] = "Source A"
        with pytest.raises(ToolArgumentError) as exc_info:
            call_declared_tool("set_pipeline", args, _empty_state(), ToolContext(catalog=_mock_catalog()))
        assert isinstance(exc_info.value.__cause__, PydanticValidationError)

    def test_partial_inline_blob_raises_with_nested_path(self) -> None:
        """inline_blob present but incomplete surfaces nested required fields.

        Pydantic only walks ``_InlineBlobModel`` when ``source.inline_blob``
        is supplied; the nested required-fields are then structurally
        enforced.  This is the elspeth-4e79436719 §Bug A invariant
        ("conditional inline_blob inner fields"), now expressed via the
        Pydantic optional-Model layout rather than the deleted
        ``_TOOL_REQUIRED_PATHS`` walker's optional_ancestor mechanism.
        """
        args = _minimal_valid_args()
        args["source"]["inline_blob"] = {"filename": "data.csv"}  # missing mime_type + content
        with pytest.raises(ToolArgumentError) as exc_info:
            call_declared_tool("set_pipeline", args, _empty_state(), ToolContext(catalog=_mock_catalog()))
        cause = exc_info.value.__cause__
        assert isinstance(cause, PydanticValidationError)
        missing_locs = {err["loc"] for err in cause.errors() if err["type"] == "missing"}
        assert ("source", "inline_blob", "mime_type") in missing_locs
        assert ("source", "inline_blob", "content") in missing_locs
        # ``filename`` WAS supplied — must not appear in the missing-set.
        assert ("source", "inline_blob", "filename") not in missing_locs

    def test_inline_blob_extra_field_rejected(self) -> None:
        """extra='forbid' on nested ``_InlineBlobModel``."""
        args = _minimal_valid_args()
        args["source"]["inline_blob"] = {
            "filename": "data.csv",
            "mime_type": "text/csv",
            "content": "a,b,c",
            "extra_field": "stray",
        }
        with pytest.raises(ToolArgumentError) as exc_info:
            call_declared_tool("set_pipeline", args, _empty_state(), ToolContext(catalog=_mock_catalog()))
        assert isinstance(exc_info.value.__cause__, PydanticValidationError)

    def test_node_missing_required_input_raises(self) -> None:
        """nodes[*] inner ``required: [id, node_type, input]`` is enforced."""
        args = _minimal_valid_args()
        args["nodes"] = [{"id": "t1", "node_type": "transform"}]  # missing input
        with pytest.raises(ToolArgumentError) as exc_info:
            call_declared_tool("set_pipeline", args, _empty_state(), ToolContext(catalog=_mock_catalog()))
        cause = exc_info.value.__cause__
        assert isinstance(cause, PydanticValidationError)
        assert any(err["loc"] == ("nodes", 0, "input") for err in cause.errors())

    def test_edge_missing_required_to_node_raises(self) -> None:
        """edges[*] inner ``required: [id, from_node, to_node, edge_type]``."""
        args = _minimal_valid_args()
        args["edges"] = [{"id": "e1", "from_node": "a", "edge_type": "on_success"}]
        with pytest.raises(ToolArgumentError) as exc_info:
            call_declared_tool("set_pipeline", args, _empty_state(), ToolContext(catalog=_mock_catalog()))
        cause = exc_info.value.__cause__
        assert isinstance(cause, PydanticValidationError)
        assert any(err["loc"] == ("edges", 0, "to_node") for err in cause.errors())

    def test_edge_unknown_edge_type_raises(self) -> None:
        """edges[*].edge_type is the closed EdgeType vocabulary, not free text.

        A planner-invented type ("flow") must be rejected at argument
        validation: ``Edge.from_dict`` does not re-validate, so an open
        string here commits vocabulary-invalid state that the strict web
        client refuses to decode (elspeth-859e2702dd).
        """
        args = _minimal_valid_args()
        args["edges"] = [{"id": "e1", "from_node": "a", "to_node": "b", "edge_type": "flow"}]
        with pytest.raises(ToolArgumentError) as exc_info:
            call_declared_tool("set_pipeline", args, _empty_state(), ToolContext(catalog=_mock_catalog()))
        cause = exc_info.value.__cause__
        assert isinstance(cause, PydanticValidationError)
        assert any(err["loc"] == ("edges", 0, "edge_type") for err in cause.errors())

    def test_output_missing_required_plugin_raises(self) -> None:
        """outputs[*] inner ``required: [sink_name, plugin]``."""
        args = _minimal_valid_args()
        args["outputs"] = [{"sink_name": "main"}]
        with pytest.raises(ToolArgumentError) as exc_info:
            call_declared_tool("set_pipeline", args, _empty_state(), ToolContext(catalog=_mock_catalog()))
        cause = exc_info.value.__cause__
        assert isinstance(cause, PydanticValidationError)
        assert any(err["loc"] == ("outputs", 0, "plugin") for err in cause.errors())

    def test_valid_arguments_dispatch_normally(self, tmp_path: Path, operation_scopes: ExitStack) -> None:
        """Functional smoke: a valid inline_blob set_pipeline materialises
        the blob and binds it as the source.

        Drives the full inline_blob materialisation path so the
        post-promotion handler reaches the source-wiring + blob-persistence
        seams (versus only the validation gate).  This also exercises the
        ``_prepare_blob_create`` second-caller pathway whose dead
        isinstance guards were removed in this same commit.
        """
        user_message_content = "Use this exact text file:\nhello"
        engine, session_id, user_message_id = _session_engine_with_user_message(user_message_content)
        catalog = _mock_catalog()
        output_path = tmp_path / "outputs" / session_id / "out.csv"

        args = {
            "source": {
                "plugin": "text",
                "on_success": "rows",
                "options": {
                    "column": "text",
                    "schema": {"mode": "flexible", "fields": ["text: str"], "guaranteed_fields": ["text"]},
                },
                "inline_blob": {
                    "filename": "input.txt",
                    "mime_type": "text/plain",
                    "content": "hello",
                },
                "on_validation_failure": "discard",
            },
            "nodes": [],
            "edges": [],
            "outputs": [
                {
                    "sink_name": "rows",
                    "plugin": "csv",
                    "options": {
                        "path": str(output_path),
                        "schema": {"mode": "observed"},
                        "mode": "write",
                        "collision_policy": "auto_increment",
                    },
                    "on_write_failure": "discard",
                }
            ],
        }

        result = call_declared_tool(
            "set_pipeline",
            args,
            _empty_state(),
            ToolContext(
                catalog=catalog,
                data_dir=str(tmp_path),
                session_engine=engine,
                session_id=session_id,
                session_operation_context=operation_scopes.enter_context(fenced_operation_context(engine, session_id)),
                session_operation_authority=SQLiteLocalSessionOperationAuthority(engine),
                user_message_id=user_message_id,
                user_message_content=user_message_content,
            ),
        )
        assert result.success is True
        source = result.updated_state.sources["source"]
        assert source.plugin == "text"
        # The handler resolves blob_ref into source.options authoritatively.
        assert "blob_ref" in source.options
        # Inline content must not leak into the affected/data summary.
        assert "hello" not in str(result.to_dict())

    def test_inline_blob_without_message_or_composer_provenance_fails_closed(self, tmp_path: Path, operation_scopes: ExitStack) -> None:
        """Inline source blobs must not silently persist as verbatim without provenance."""
        engine, session_id = _session_engine_with_session()
        args = {
            "source": {
                "plugin": "text",
                "on_success": "rows",
                "options": {
                    "column": "text",
                    "schema": {"mode": "flexible", "fields": ["text: str"], "guaranteed_fields": ["text"]},
                },
                "inline_blob": {
                    "filename": "input.txt",
                    "mime_type": "text/plain",
                    "content": "generated row",
                },
                "on_validation_failure": "discard",
            },
            "nodes": [],
            "edges": [],
            "outputs": [],
        }

        with pytest.raises(AuditIntegrityError, match="missing: user_message_id"):
            call_declared_tool(
                "set_pipeline",
                args,
                _empty_state(),
                ToolContext(
                    catalog=_mock_catalog(),
                    data_dir=str(tmp_path),
                    session_engine=engine,
                    session_id=session_id,
                    session_operation_context=operation_scopes.enter_context(fenced_operation_context(engine, session_id)),
                    session_operation_authority=SQLiteLocalSessionOperationAuthority(engine),
                ),
            )

        with engine.connect() as conn:
            rows = conn.execute(select(blobs_table).where(blobs_table.c.session_id == session_id)).fetchall()
        assert rows == []

    @pytest.mark.parametrize("missing_user_message_id", [None, "", "   "])
    def test_inline_blob_contained_content_without_message_id_fails_closed(
        self,
        tmp_path: Path,
        missing_user_message_id: str | None,
        operation_scopes: ExitStack,
    ) -> None:
        """Verbatim inline blobs require both message content and message id."""
        engine, session_id = _session_engine_with_session()
        user_message_content = "Use this exact source text:\ngenerated row"
        args = {
            "source": {
                "plugin": "text",
                "on_success": "rows",
                "options": {
                    "column": "text",
                    "schema": {"mode": "flexible", "fields": ["text: str"], "guaranteed_fields": ["text"]},
                },
                "inline_blob": {
                    "filename": "input.txt",
                    "mime_type": "text/plain",
                    "content": "generated row",
                },
                "on_validation_failure": "discard",
            },
            "nodes": [],
            "edges": [],
            "outputs": [],
        }

        # A supplied blank ID fails receipt binding. With None the fixture
        # creates a receipt identity, but the verbatim context still lacks its ID.
        expected = "missing: user_message_id" if missing_user_message_id is None else "Composer effect receipt identity must be nonblank"
        with pytest.raises(AuditIntegrityError, match=expected):
            call_declared_tool(
                "set_pipeline",
                args,
                _empty_state(),
                ToolContext(
                    catalog=_mock_catalog(),
                    data_dir=str(tmp_path),
                    session_engine=engine,
                    session_id=session_id,
                    session_operation_context=operation_scopes.enter_context(fenced_operation_context(engine, session_id)),
                    session_operation_authority=SQLiteLocalSessionOperationAuthority(engine),
                    user_message_id=missing_user_message_id,
                    user_message_content=user_message_content,
                ),
            )

        with engine.connect() as conn:
            rows = conn.execute(select(blobs_table).where(blobs_table.c.session_id == session_id)).fetchall()
        assert rows == []

    def test_non_blob_source_rejects_manual_source_authoring(self) -> None:
        """source_authoring is reserved for blob provenance, not caller options."""
        args = {
            "source": {
                "plugin": "csv",
                "on_success": "rows",
                "options": {
                    "path": "/data/in.csv",
                    "schema": {"mode": "observed"},
                    SOURCE_AUTHORING_KEY: {
                        "modality": CreationModality.LLM_GENERATED.value,
                        "content_hash": "0" * 64,
                        "review_event_id": None,
                        "resolved_kind": None,
                    },
                },
                "on_validation_failure": "discard",
            },
            "nodes": [],
            "edges": [],
            "outputs": [],
        }

        result = call_declared_tool(
            "set_pipeline",
            args,
            _empty_state(),
            ToolContext(catalog=_mock_catalog()),
        )

        assert result.success is False
        assert "source" not in result.updated_state.sources
        assert SOURCE_AUTHORING_KEY in result.validation.errors[0].message

    def test_csv_fixed_schema_accepts_advertised_field_definition_shape(self, tmp_path: Path, operation_scopes: ExitStack) -> None:
        """CSV prevalidation accepts the field shape exposed by plugin JSON Schema."""
        user_message_content = "Use this exact CSV:\nurl\nhttps://example.test\n"
        engine, session_id, user_message_id = _session_engine_with_user_message(user_message_content)
        output_path = tmp_path / "outputs" / session_id / "out.csv"

        args = {
            "source": {
                "plugin": "csv",
                "on_success": "rows",
                "options": {
                    "schema": {
                        "mode": "fixed",
                        "fields": [{"name": "url", "field_type": "str"}],
                    }
                },
                "inline_blob": {
                    "filename": "input.csv",
                    "mime_type": "text/csv",
                    "content": "url\nhttps://example.test\n",
                },
                "on_validation_failure": "discard",
            },
            "nodes": [],
            "edges": [],
            "outputs": [
                {
                    "sink_name": "rows",
                    "plugin": "csv",
                    "options": {
                        "path": str(output_path),
                        "schema": {"mode": "observed"},
                        "mode": "write",
                        "collision_policy": "auto_increment",
                    },
                    "on_write_failure": "discard",
                }
            ],
        }

        result = call_declared_tool(
            "set_pipeline",
            args,
            _empty_state(),
            ToolContext(
                catalog=_mock_catalog(),
                data_dir=str(tmp_path),
                session_engine=engine,
                session_id=session_id,
                session_operation_context=operation_scopes.enter_context(fenced_operation_context(engine, session_id)),
                session_operation_authority=SQLiteLocalSessionOperationAuthority(engine),
                user_message_id=user_message_id,
                user_message_content=user_message_content,
            ),
        )

        assert result.success is True, result.data
        assert result.validation.is_valid is True
        source = result.updated_state.sources["source"]
        assert source.plugin == "csv"
        assert source.options["schema"]["fields"] == ({"name": "url", "field_type": "str"},)

    def test_inline_blob_llm_authored_source_records_authoring_metadata(self, tmp_path: Path, operation_scopes: ExitStack) -> None:
        """LLM-authored inline source blobs must stamp source-level provenance."""
        user_message_content = "Create a tiny generated CSV for the pipeline."
        engine, session_id, user_message_id = _session_engine_with_user_message(user_message_content)
        args = {
            "source": {
                "plugin": "csv",
                "on_success": "rows",
                "options": {"schema": {"mode": "observed"}},
                "inline_blob": {
                    "filename": "generated.csv",
                    "mime_type": "text/csv",
                    "content": "name,score\nada,42\n",
                },
                "on_validation_failure": "discard",
            },
            "nodes": [],
            "edges": [],
            "outputs": [],
        }

        result = call_declared_tool(
            "set_pipeline",
            args,
            _empty_state(),
            ToolContext(
                catalog=_mock_catalog(),
                data_dir=str(tmp_path),
                session_engine=engine,
                session_id=session_id,
                session_operation_context=operation_scopes.enter_context(fenced_operation_context(engine, session_id)),
                session_operation_authority=SQLiteLocalSessionOperationAuthority(engine),
                user_message_id=user_message_id,
                user_message_content=user_message_content,
                composer_model_identifier="openai/gpt-5-mini",
                composer_model_version="gpt-5-mini-2026-05-01",
                composer_provider="openai",
                composer_skill_hash="a" * 64,
                tool_arguments_hash="b" * 64,
            ),
        )

        assert result.success is True, result.data
        assert "source" in result.updated_state.sources
        options = result.updated_state.sources["source"].options
        assert options["blob_ref"] == result.data["inline_blob"]["blob_id"]
        assert SOURCE_AUTHORING_KEY in options
        assert options[SOURCE_AUTHORING_KEY] == {
            "modality": CreationModality.LLM_GENERATED.value,
            "content_hash": result.data["inline_blob"]["content_hash"],
            "review_event_id": None,
            "resolved_kind": None,
        }
        requirements = options[INTERPRETATION_REQUIREMENTS_KEY]
        assert len(requirements) == 1
        assert requirements[0] == {
            "id": "source_review:inline_source_data",
            "kind": "invented_source",
            "user_term": "inline_source_data",
            "status": "pending",
            "draft": "name,score\nada,42\n",
            "event_id": None,
            "accepted_value": None,
            "accepted_artifact_hash": None,
            "resolved_prompt_template_hash": None,
        }
        with engine.connect() as conn:
            row = conn.execute(select(blobs_table).where(blobs_table.c.id == options["blob_ref"])).one()
        assert row.creation_modality == CreationModality.LLM_GENERATED.value

    def test_inline_blob_llm_authored_url_source_records_url_list_review_requirement(
        self, tmp_path: Path, operation_scopes: ExitStack
    ) -> None:
        """Headered URL CSVs get the tutorial-stable invented-source user_term."""
        user_message_content = "Create a generated URL CSV for the pipeline."
        engine, session_id, user_message_id = _session_engine_with_user_message(user_message_content)
        url_csv = "url\nhttps://example.test\nhttps://example.gov.au\n"
        args = {
            "source": {
                "plugin": "csv",
                "on_success": "rows",
                "options": {"schema": {"mode": "observed"}},
                "inline_blob": {
                    "filename": "generated.csv",
                    "mime_type": "text/csv",
                    "content": url_csv,
                },
                "on_validation_failure": "discard",
            },
            "nodes": [],
            "edges": [],
            "outputs": [],
        }

        result = call_declared_tool(
            "set_pipeline",
            args,
            _empty_state(),
            ToolContext(
                catalog=_mock_catalog(),
                data_dir=str(tmp_path),
                session_engine=engine,
                session_id=session_id,
                session_operation_context=operation_scopes.enter_context(fenced_operation_context(engine, session_id)),
                session_operation_authority=SQLiteLocalSessionOperationAuthority(engine),
                user_message_id=user_message_id,
                user_message_content=user_message_content,
                composer_model_identifier="openai/gpt-5-mini",
                composer_model_version="gpt-5-mini-2026-05-01",
                composer_provider="openai",
                composer_skill_hash="a" * 64,
                tool_arguments_hash="b" * 64,
            ),
        )

        assert result.success is True, result.data
        assert "source" in result.updated_state.sources
        requirement = result.updated_state.sources["source"].options[INTERPRETATION_REQUIREMENTS_KEY][0]
        assert requirement["kind"] == "invented_source"
        assert requirement["user_term"] == "inline_source_url_list"
        assert requirement["draft"] == url_csv

    def test_set_pipeline_rejects_unreviewed_drop_of_web_scrape_raw_fields(self) -> None:
        """Dropping web-scrape raw fields is a user-visible pipeline decision."""
        args = {
            "source": {
                "plugin": "csv",
                "on_success": "rows",
                "options": {"path": "/data/urls.csv", "schema": {"mode": "observed"}},
                "on_validation_failure": "discard",
            },
            "nodes": [
                {
                    "id": "fetch_pages",
                    "node_type": "transform",
                    "plugin": "web_scrape",
                    "input": "rows",
                    "on_success": "scraped_rows",
                    "on_error": "discard",
                    "options": {
                        "schema": {"mode": "observed"},
                        "url_field": "url",
                        "content_field": "content",
                        "fingerprint_field": "content_fingerprint",
                        "http": {
                            "abuse_contact": "noreply@dta.gov.au",
                            "scraping_reason": "DTA technical demonstration",
                            "allowed_hosts": "public_only",
                        },
                    },
                },
                {
                    "id": "drop_raw_html",
                    "node_type": "transform",
                    "plugin": "field_mapper",
                    "input": "scraped_rows",
                    "on_success": "clean_rows",
                    "on_error": "discard",
                    "options": {
                        "schema": {"mode": "observed"},
                        "mapping": {"url": "url"},
                        "select_only": True,
                    },
                },
            ],
            "edges": [],
            "outputs": [],
        }

        result = call_declared_tool("set_pipeline", args, _empty_state(), ToolContext(catalog=_mock_catalog()))

        assert result.success is False
        assert "drop_raw_html_fields" in result.validation.errors[0].message
        assert "pipeline_decision" in result.validation.errors[0].message

    @pytest.mark.parametrize("mapper_id", ("drop_raw_html_fields", "reshape_result"))
    @pytest.mark.parametrize("declares_cleanup", (False, True))
    def test_set_pipeline_checks_declared_cleanup_independently_of_mapper_name(self, mapper_id: str, declares_cleanup: bool) -> None:
        """Explicit cleanup claims are checked against the declared scraper fields."""
        args = {
            "source": {
                "plugin": "csv",
                "on_success": "rows",
                "options": {"path": "/data/urls.csv", "schema": {"mode": "observed"}},
                "on_validation_failure": "discard",
            },
            "nodes": [
                {
                    "id": "fetch_pages",
                    "node_type": "transform",
                    "plugin": "web_scrape",
                    "input": "rows",
                    "on_success": "scraped_rows",
                    "on_error": "discard",
                    "options": {
                        "schema": {"mode": "observed"},
                        "url_field": "url",
                        "content_field": "content",
                        "fingerprint_field": "content_fingerprint",
                        "http": {
                            "abuse_contact": "noreply@dta.gov.au",
                            "scraping_reason": "DTA technical demonstration",
                            "allowed_hosts": "public_only",
                        },
                    },
                },
                {
                    "id": mapper_id,
                    "node_type": "transform",
                    "plugin": "field_mapper",
                    "input": "scraped_rows",
                    "on_success": "clean_rows",
                    "on_error": "discard",
                    "options": {
                        "schema": {"mode": "observed"},
                        "mapping": {
                            "url": "url",
                            "content": "content",
                        },
                        "select_only": True,
                    },
                },
            ],
            "edges": [],
            "outputs": [],
        }

        if declares_cleanup:
            args["nodes"][1]["options"][INTERPRETATION_REQUIREMENTS_KEY] = [
                {
                    "kind": "pipeline_decision",
                    "user_term": "drop_raw_html_fields",
                    "draft": "Drop the scraped raw HTML and fingerprint fields before saving the output.",
                }
            ]

        result = call_declared_tool("set_pipeline", args, _empty_state(), ToolContext(catalog=_mock_catalog()))

        assert result.success is not declares_cleanup
        if declares_cleanup:
            assert "preserves raw HTML/fingerprint field" in result.validation.errors[0].message
            assert "content" in result.validation.errors[0].message

    def test_set_pipeline_rejects_malformed_interpretation_requirements_without_crashing(self) -> None:
        """Malformed review metadata is Tier-3 tool input and must be a clean rejection."""
        args = {
            "source": {
                "plugin": "csv",
                "on_success": "rows",
                "options": {"path": "/data/urls.csv", "schema": {"mode": "observed"}},
                "on_validation_failure": "discard",
            },
            "nodes": [
                {
                    "id": "fetch_pages",
                    "node_type": "transform",
                    "plugin": "web_scrape",
                    "input": "rows",
                    "on_success": "scraped_rows",
                    "on_error": "discard",
                    "options": {
                        "schema": {"mode": "observed"},
                        "url_field": "url",
                        "content_field": "html",
                        "fingerprint_field": "page_fingerprint",
                        "http": {
                            "abuse_contact": "noreply@dta.gov.au",
                            "scraping_reason": "DTA technical demonstration",
                            "allowed_hosts": "public_only",
                        },
                    },
                },
                {
                    "id": "drop_raw_html",
                    "node_type": "transform",
                    "plugin": "field_mapper",
                    "input": "scraped_rows",
                    "on_success": "clean_rows",
                    "on_error": "discard",
                    "options": {
                        "schema": {"mode": "observed"},
                        "mapping": {"url": "url"},
                        "select_only": True,
                        INTERPRETATION_REQUIREMENTS_KEY: {
                            "id": "drop_raw_html_review",
                            "kind": "pipeline_decision",
                            "user_term": "drop_raw_html_fields",
                            "status": "pending",
                            "draft": "Drop the scraped raw HTML and fingerprint fields before saving the JSON output.",
                        },
                    },
                },
            ],
            "edges": [],
            "outputs": [],
        }

        result = call_declared_tool("set_pipeline", args, _empty_state(), ToolContext(catalog=_mock_catalog()))

        assert result.success is False
        assert "interpretation_requirements must be a list" in result.validation.errors[0].message

    def test_set_pipeline_rejects_raw_cleanup_review_on_llm_node(self) -> None:
        """A raw-cleanup review must be attached to the field_mapper doing the cleanup."""
        cleanup_requirement = {
            "kind": "pipeline_decision",
            "user_term": "drop_raw_html_fields",
            "draft": "Drop the scraped raw HTML and fingerprint fields before saving the JSON output.",
        }
        args = {
            "source": {
                "plugin": "csv",
                "on_success": "rows",
                "options": {"path": "/data/urls.csv", "schema": {"mode": "observed"}},
                "on_validation_failure": "discard",
            },
            "nodes": [
                {
                    "id": "fetch_pages",
                    "node_type": "transform",
                    "plugin": "web_scrape",
                    "input": "rows",
                    "on_success": "scraped_rows",
                    "on_error": "discard",
                    "options": {
                        "schema": {"mode": "observed"},
                        "url_field": "url",
                        "content_field": "content",
                        "fingerprint_field": "content_fingerprint",
                        "http": {
                            "abuse_contact": "noreply@dta.gov.au",
                            "scraping_reason": "DTA technical demonstration",
                            "allowed_hosts": "public_only",
                        },
                    },
                },
                {
                    "id": "identify_primary_colours",
                    "node_type": "transform",
                    "plugin": "llm",
                    "input": "scraped_rows",
                    "on_success": "coloured_rows",
                    "on_error": "discard",
                    "options": {
                        "provider": "openrouter",
                        "model": "anthropic/claude-haiku-4.5",
                        "api_key": {"secret_ref": "OPENROUTER_API_KEY"},
                        "prompt_template": "Read {{ row.content }}.",
                        "required_input_fields": ["content"],
                        "schema": {"mode": "observed"},
                        INTERPRETATION_REQUIREMENTS_KEY: [cleanup_requirement],
                    },
                },
                {
                    "id": "drop_raw_html",
                    "node_type": "transform",
                    "plugin": "field_mapper",
                    "input": "coloured_rows",
                    "on_success": "clean_rows",
                    "on_error": "discard",
                    "options": {
                        "schema": {"mode": "observed"},
                        "mapping": {"url": "url", "primary_colour_result": "primary_colour_result"},
                        "select_only": True,
                        INTERPRETATION_REQUIREMENTS_KEY: [cleanup_requirement],
                    },
                },
            ],
            "edges": [],
            "outputs": [],
        }

        result = call_declared_tool("set_pipeline", args, _empty_state(), ToolContext(catalog=_mock_catalog()))

        assert result.success is False
        assert "identify_primary_colours" in result.validation.errors[0].message
        assert "must be implemented by a field_mapper" in result.validation.errors[0].message

    def test_existing_llm_blob_url_source_records_url_list_review_requirement(self, tmp_path: Path, operation_scopes: ExitStack) -> None:
        """source.blob_id preserves the same source-review gate as inline_blob."""
        user_message_content = "Create a generated URL CSV for the pipeline."
        engine, session_id, user_message_id = _session_engine_with_user_message(user_message_content)
        url_csv = "url\nhttps://example.test\nhttps://example.gov.au\n"
        context = ToolContext(
            catalog=_mock_catalog(),
            data_dir=str(tmp_path),
            session_engine=engine,
            session_id=session_id,
            session_operation_context=operation_scopes.enter_context(fenced_operation_context(engine, session_id)),
            session_operation_authority=SQLiteLocalSessionOperationAuthority(engine),
            user_message_id=user_message_id,
            user_message_content=user_message_content,
            composer_model_identifier="openai/gpt-5-mini",
            composer_model_version="gpt-5-mini-2026-05-01",
            composer_provider="openai",
            composer_skill_hash="a" * 64,
            tool_arguments_hash="b" * 64,
        )
        create_result = call_declared_tool(
            "create_blob",
            {
                "filename": "generated.csv",
                "mime_type": "text/csv",
                "content": url_csv,
            },
            _empty_state(),
            context,
        )
        assert create_result.success is True, create_result.data
        args = {
            "source": {
                "plugin": "csv",
                "on_success": "rows",
                "options": {"schema": {"mode": "observed"}},
                "blob_id": create_result.data["blob_id"],
                "on_validation_failure": "discard",
            },
            "nodes": [],
            "edges": [],
            "outputs": [],
        }

        result = call_declared_tool("set_pipeline", args, _empty_state(), context)

        assert result.success is True, result.data
        assert "source" in result.updated_state.sources
        options = result.updated_state.sources["source"].options
        assert options[SOURCE_AUTHORING_KEY] == {
            "modality": CreationModality.LLM_GENERATED.value,
            "content_hash": create_result.data["content_hash"],
            "review_event_id": None,
            "resolved_kind": None,
        }
        requirement = options[INTERPRETATION_REQUIREMENTS_KEY][0]
        assert requirement["kind"] == "invented_source"
        assert requirement["user_term"] == "inline_source_url_list"
        assert requirement["draft"] == url_csv

    def test_inline_blob_llm_authored_source_prevalidation_ignores_review_metadata(
        self, tmp_path: Path, operation_scopes: ExitStack
    ) -> None:
        """Plugin prevalidation strips web-only interpretation metadata but preserves it in state."""
        user_message_content = "Create a generated CSV for later source review."
        engine, session_id, user_message_id = _session_engine_with_user_message(user_message_content)
        args = {
            "source": {
                "plugin": "csv",
                "on_success": "rows",
                "options": {
                    "schema": {"mode": "observed"},
                    INTERPRETATION_REQUIREMENTS_KEY: [
                        {
                            "kind": "invented_source",
                            "user_term": "inline_source_url_list",
                            "draft": "url\nhttps://example.test\n",
                        }
                    ],
                },
                "inline_blob": {
                    "filename": "generated.csv",
                    "mime_type": "text/csv",
                    "content": "url\nhttps://example.test\n",
                },
                "on_validation_failure": "discard",
            },
            "nodes": [],
            "edges": [],
            "outputs": [],
        }

        result = call_declared_tool(
            "set_pipeline",
            args,
            _empty_state(),
            ToolContext(
                catalog=_mock_catalog(),
                data_dir=str(tmp_path),
                session_engine=engine,
                session_id=session_id,
                session_operation_context=operation_scopes.enter_context(fenced_operation_context(engine, session_id)),
                session_operation_authority=SQLiteLocalSessionOperationAuthority(engine),
                user_message_id=user_message_id,
                user_message_content=user_message_content,
                composer_model_identifier="openai/gpt-5-mini",
                composer_model_version="gpt-5-mini-2026-05-01",
                composer_provider="openai",
                composer_skill_hash="a" * 64,
                tool_arguments_hash="b" * 64,
            ),
        )

        assert result.success is True, result.data
        assert "source" in result.updated_state.sources
        options = result.updated_state.sources["source"].options
        assert INTERPRETATION_REQUIREMENTS_KEY in options
        assert SOURCE_AUTHORING_KEY in options
        assert len(options[INTERPRETATION_REQUIREMENTS_KEY]) == 1
        assert options[INTERPRETATION_REQUIREMENTS_KEY][0]["user_term"] == "inline_source_url_list"

    def test_llm_node_records_pending_prompt_template_review_requirement(self) -> None:
        """Every LLM prompt template authored by set_pipeline carries a Class 3 gate."""
        args = {
            "source": {
                "plugin": "csv",
                "on_success": "rows",
                "options": {"path": "/data/in.csv", "schema": {"mode": "observed"}},
                "on_validation_failure": "discard",
            },
            "nodes": [
                {
                    "id": "summarise",
                    "node_type": "transform",
                    "plugin": "llm",
                    "input": "rows",
                    "on_success": "out",
                    "on_error": "discard",
                    "options": {
                        "provider": "openrouter",
                        "model": "anthropic/claude-haiku-4.5",
                        "api_key": {"secret_ref": "OPENROUTER_API_KEY"},
                        "prompt_template": "Summarise {{ row.text }}.",
                        "required_input_fields": ["text"],
                        "schema": {"mode": "observed"},
                    },
                }
            ],
            "edges": [],
            "outputs": [],
        }

        result = call_declared_tool("set_pipeline", args, _empty_state(), ToolContext(catalog=_mock_catalog()))

        assert result.success is True, result.data
        node = result.updated_state.nodes[0]
        requirements = node.options[INTERPRETATION_REQUIREMENTS_KEY]
        # set_pipeline routes node options through the composite LLM-review
        # auto-stager — every LLM node with a non-empty ``model`` and
        # ``prompt_template`` acquires both default gates in the same
        # mutation.
        assert len(requirements) == 2
        assert requirements[0] == {
            "id": "prompt_template_review:summarise",
            "kind": "llm_prompt_template",
            "user_term": "llm_prompt_template:summarise",
            "status": "pending",
            "draft": "Summarise {{ row.text }}.",
            "event_id": None,
            "accepted_value": None,
            "accepted_artifact_hash": None,
            "resolved_prompt_template_hash": None,
        }
        assert requirements[1] == {
            "id": "model_choice_review:summarise",
            "kind": "llm_model_choice",
            "user_term": "llm_model_choice:summarise",
            "status": "pending",
            "draft": "anthropic/claude-haiku-4.5",
            "event_id": None,
            "accepted_value": None,
            "accepted_artifact_hash": None,
            "resolved_prompt_template_hash": None,
        }

    def test_omitted_metadata_validates_at_model_layer(self) -> None:
        """``metadata`` is optional at the top level; absent leaves the field None."""
        validated = SetPipelineArgumentsModel.model_validate(_minimal_valid_args())
        assert validated.metadata is None

    def test_omitted_source_options_defaults_to_empty_dict(self) -> None:
        """Mirrors :class:`SetSourceFromBlobArgumentsModel.options` semantics.

        Pin against a future refactor changing ``options`` to
        ``Optional[dict] = None`` (which would produce ``"null"`` in the
        redacted view via the summarizer — divergent from the handler's
        absent-equals-empty runtime semantics).
        """
        validated = SetPipelineArgumentsModel.model_validate(_minimal_valid_args())
        assert validated.source.options == {}


# ---------------------------------------------------------------------------
# Redaction at the persistence boundary
# ---------------------------------------------------------------------------


_CANARY_PATH = "CANARY-SET-PIPELINE-SOURCE-PATH-DO-NOT-LEAK"
_CANARY_NODE_OPT = "CANARY-NODE-OPTIONS-DO-NOT-LEAK"
_CANARY_OUTPUT_OPT = "CANARY-OUTPUT-OPTIONS-DO-NOT-LEAK"
_CANARY_INLINE = "CANARY-INLINE-BLOB-CONTENT-DO-NOT-LEAK"
_CANARY_ROUTES = "CANARY-NODE-ROUTES-DO-NOT-LEAK"
_CANARY_TRIGGER = "CANARY-NODE-TRIGGER-DO-NOT-LEAK"
_CANARY_SOURCE_DSN = "CANARY-SET-PIPELINE-SOURCE-DSN-DO-NOT-LEAK"
_CANARY_SOURCE_API_KEY = "CANARY-SET-PIPELINE-SOURCE-API-KEY-DO-NOT-LEAK"
_CANARY_NODE_SECRET_REF = "CANARY-SET-PIPELINE-NODE-SECRET-REF-DO-NOT-LEAK"
_CANARY_NODE_DSN = "CANARY-SET-PIPELINE-NODE-DSN-DO-NOT-LEAK"
_CANARY_OUTPUT_CREDENTIAL = "CANARY-SET-PIPELINE-OUTPUT-CREDENTIAL-DO-NOT-LEAK"
_CANARY_METADATA_NAME = "CANARY-SET-PIPELINE-METADATA-NAME-DO-NOT-LEAK"
_CANARY_METADATA_DESCRIPTION = "CANARY-SET-PIPELINE-METADATA-DESCRIPTION-DO-NOT-LEAK"


def test_set_pipeline_metadata_matches_set_metadata_redaction_contract() -> None:
    """Equivalent metadata mutations must persist one identical safe projection."""
    metadata = {
        "name": _CANARY_METADATA_NAME,
        "description": _CANARY_METADATA_DESCRIPTION,
    }
    pipeline_args = _minimal_valid_args()
    pipeline_args["metadata"] = metadata
    telemetry = NoopRedactionTelemetry()

    pipeline_redacted = redact_tool_call_arguments("set_pipeline", pipeline_args, telemetry=telemetry)
    patch_redacted = redact_tool_call_arguments("set_metadata", {"patch": metadata}, telemetry=telemetry)

    assert pipeline_redacted["metadata"] == patch_redacted["patch"] == "<metadata-patch:description,name>"
    serialized = json.dumps(pipeline_redacted, sort_keys=True)
    assert _CANARY_METADATA_NAME not in serialized
    assert _CANARY_METADATA_DESCRIPTION not in serialized


def test_set_pipeline_redaction_does_not_reintroduce_absent_inline_blob_default() -> None:
    """Sparse audit shapes preserve presence while retaining semantic hash equivalence.

    ``PipelineProposal`` validation materializes ``source.inline_blob=None``
    while the provider-authored proposal may omit the field. The redacted
    authority hash must not change merely because that schema default crossed
    the proposal replay boundary.
    """
    omitted = _minimal_valid_args()
    explicit_null = _minimal_valid_args()
    explicit_null["source"]["inline_blob"] = None

    omitted_redaction = redact_tool_call_arguments(
        "set_pipeline",
        omitted,
        telemetry=NoopRedactionTelemetry(),
    )
    explicit_null_redaction = redact_tool_call_arguments(
        "set_pipeline",
        explicit_null,
        telemetry=NoopRedactionTelemetry(),
    )

    assert "inline_blob" not in omitted_redaction["source"]
    assert explicit_null_redaction["source"]["inline_blob"] is None
    assert omitted_redaction != explicit_null_redaction
    assert semantic_redacted_pipeline_arguments_hash(omitted_redaction) == semantic_redacted_pipeline_arguments_hash(
        explicit_null_redaction
    )


def test_redaction_substitutes_source_options_via_summarizer() -> None:
    """``source.options`` is replaced by the canonical-JSON shape summary
    (:func:`_summarize_set_source_options`).

    Uniformity-with-set_source contract: ``set_pipeline`` shares the
    summarizer with ``set_source`` and ``set_source_from_blob``. The summary
    preserves option shape but replaces scalar values before JSON encoding.
    """
    tel = NoopRedactionTelemetry()
    args = {
        "source": {
            "plugin": "csv",
            "on_success": "rows",
            "options": {"path": _CANARY_PATH, "blob_ref": "abc123"},
            "on_validation_failure": "discard",
        },
        "nodes": [],
        "edges": [],
        "outputs": [],
    }
    redacted = redact_tool_call_arguments("set_pipeline", args, telemetry=tel)
    # Structural keys preserved at the top.
    assert redacted["source"]["plugin"] == "csv"
    assert redacted["source"]["on_success"] == "rows"
    # options collapses to the summarizer's str output.
    assert isinstance(redacted["source"]["options"], str)
    assert json.loads(redacted["source"]["options"]) == _option_shape_summary(scalar=2)
    # The canary path MUST NOT appear anywhere in the redacted output.
    serialized = json.dumps(redacted, sort_keys=True)
    assert _CANARY_PATH not in serialized
    # Telemetry recorded the manifest dispatch with the type-driven shape.
    assert tel.manifest_dispatch_calls == [{"tool_name": "set_pipeline", "shape": "type_driven"}]


def test_redaction_substitutes_inline_blob_content_via_summarizer() -> None:
    """``source.inline_blob.content`` is replaced by ``<inline-blob:N-bytes>``."""
    tel = NoopRedactionTelemetry()
    args = {
        "source": {
            "plugin": "text",
            "on_success": "rows",
            "on_validation_failure": "discard",
            "inline_blob": {
                "filename": "input.txt",
                "mime_type": "text/plain",
                "content": _CANARY_INLINE,
            },
        },
        "nodes": [],
        "edges": [],
        "outputs": [],
    }
    redacted = redact_tool_call_arguments("set_pipeline", args, telemetry=tel)
    inline = redacted["source"]["inline_blob"]
    # filename + mime_type pass through verbatim.
    assert inline["filename"] == "input.txt"
    assert inline["mime_type"] == "text/plain"
    # content collapses to the byte-length summary scalar.
    assert isinstance(inline["content"], str)
    assert inline["content"].startswith("<inline-blob:")
    assert inline["content"].endswith("-bytes>")
    # The canary content MUST NOT appear anywhere.
    serialized = json.dumps(redacted, sort_keys=True)
    assert _CANARY_INLINE not in serialized


def test_redaction_substitutes_nested_node_and_output_dicts() -> None:
    """``nodes[*].options`` and ``outputs[*].options`` are collapsed by the
    shared summarizer; ``nodes[*].routes`` and ``nodes[*].trigger`` pass
    through verbatim under their structural typings (F3).

    Two channels for two surfaces:

    *  ``options`` (both node and output) is typed ``dict[str, Any]`` and
       carries a Sensitive marker — the §4.4.2 adequacy guard's
       inspection-resistant case.  The summarizer collapses the dict to
       a JSON-string preview.

    *  ``routes`` is ``dict[str, str]`` (route-label → sink/connection
       identifier) and ``trigger`` is a typed :class:`_NodeTriggerModel`
       — the §4.4.2 structural-exemption case.  No Sensitive marker is
       needed because the walker descends to closed-list scalars
       (``str``, ``int|None``, ``float|None``, ``str|None``).  The
       redactor returns these fields verbatim — that's the F3 contract.
    """
    tel = NoopRedactionTelemetry()
    # ``_CANARY_TRIGGER`` is parked on ``trigger.condition`` (the only
    # ``str`` slot in the typed sub-model) to give the regression check a
    # value-bearing leaf.  Putting it on ``count`` would require an int
    # canary; ``condition`` keeps the canary as a string.
    args = {
        "source": {"plugin": "csv", "on_success": "rows", "on_validation_failure": "discard"},
        "nodes": [
            {
                "id": "n1",
                "node_type": "transform",
                "input": "rows",
                "options": {"prompt_template": _CANARY_NODE_OPT},
                "routes": {"true": _CANARY_ROUTES},
                "trigger": {"condition": _CANARY_TRIGGER},
            }
        ],
        "edges": [],
        "outputs": [
            {
                "sink_name": "main",
                "plugin": "csv",
                "options": {"path": _CANARY_OUTPUT_OPT},
                "on_write_failure": "discard",
            }
        ],
    }
    redacted = redact_tool_call_arguments("set_pipeline", args, telemetry=tel)
    # ``options`` (Sensitive ``dict[str, Any]``) collapses to a str — the
    # summarizer's canonical-JSON shape output.
    assert isinstance(redacted["nodes"][0]["options"], str)
    assert isinstance(redacted["outputs"][0]["options"], str)
    assert json.loads(redacted["nodes"][0]["options"]) == _option_shape_summary(scalar=1)
    assert json.loads(redacted["outputs"][0]["options"]) == _option_shape_summary(scalar=1)
    # ``routes`` and ``trigger`` pass through with their original shapes
    # — structurally exempt under §4.4.2 (closed-list scalar element types).
    assert redacted["nodes"][0]["routes"] == {"true": _CANARY_ROUTES}
    # The sparse projection retains the supplied condition without adding
    # absent count or timeout fields from model defaults.
    assert redacted["nodes"][0]["trigger"] == {"condition": _CANARY_TRIGGER}
    # Option canaries are removed by the shared option summarizer. Routes and
    # triggers remain typed Python containers and keep their structural scalar
    # values under the F3 contract.
    serialized = json.dumps(redacted, sort_keys=True)
    assert _CANARY_NODE_OPT not in serialized
    assert _CANARY_OUTPUT_OPT not in serialized
    assert serialized.count(_CANARY_ROUTES) == 1
    assert serialized.count(_CANARY_TRIGGER) == 1


def test_redaction_redacts_sensitive_set_pipeline_option_values_inside_summaries() -> None:
    """Source, node, and output option values do not appear in audit redaction."""
    tel = NoopRedactionTelemetry()
    args = {
        "source": {
            "plugin": "csv",
            "on_success": "rows",
            "on_validation_failure": "discard",
            "options": {
                "path": _CANARY_PATH,
                "dsn": _CANARY_SOURCE_DSN,
                "api_key": _CANARY_SOURCE_API_KEY,
            },
        },
        "nodes": [
            {
                "id": "classify",
                "node_type": "transform",
                "input": "rows",
                "plugin": "llm",
                "options": {
                    "api_key": {"secret_ref": _CANARY_NODE_SECRET_REF},
                    "prompt_template": _CANARY_NODE_OPT,
                    "connection_string": _CANARY_NODE_DSN,
                },
            }
        ],
        "edges": [],
        "outputs": [
            {
                "sink_name": "classified",
                "plugin": "json",
                "options": {
                    "path": _CANARY_OUTPUT_OPT,
                    "credential": _CANARY_OUTPUT_CREDENTIAL,
                },
                "on_write_failure": "discard",
            }
        ],
    }

    redacted = redact_tool_call_arguments("set_pipeline", args, telemetry=tel)

    assert json.loads(redacted["source"]["options"]) == _option_shape_summary(scalar=3)
    assert json.loads(redacted["nodes"][0]["options"]) == _option_shape_summary(mapping=1, scalar=2)
    assert json.loads(redacted["outputs"][0]["options"]) == _option_shape_summary(scalar=2)
    serialized = json.dumps(redacted, sort_keys=True)
    for canary in (
        _CANARY_PATH,
        _CANARY_SOURCE_DSN,
        _CANARY_SOURCE_API_KEY,
        _CANARY_NODE_SECRET_REF,
        _CANARY_NODE_OPT,
        _CANARY_NODE_DSN,
        _CANARY_OUTPUT_OPT,
        _CANARY_OUTPUT_CREDENTIAL,
    ):
        assert canary not in serialized
    assert tel.manifest_dispatch_calls == [{"tool_name": "set_pipeline", "shape": "type_driven"}]


# ---------------------------------------------------------------------------
# TSV-delimiter parity on the inline_blob bind path (bug elspeth-da09ed23d4)
# ---------------------------------------------------------------------------


class TestSetPipelineInlineBlobTsvDelimiter:
    """The inline_blob bind branch must derive a tab delimiter for a ``.tsv``
    inline blob, mirroring ``set_source_from_blob`` and ``inspect_blob_content``.

    ``_MIME_TO_SOURCE`` is mime-keyed only, so without the filename-derived
    delimiter a tab-separated inline blob binds the csv plugin with the comma
    default and parses as one column at runtime.
    """

    def _set_pipeline_with_inline_csv_blob(
        self,
        *,
        operation_scopes: ExitStack,
        filename: str,
        content: str,
        tmp_path: Path,
        extra_source_options: dict[str, Any] | None = None,
    ) -> Any:
        # Embed the blob content verbatim in the user message so the inline
        # blob is classified VERBATIM (operator-supplied), avoiding the
        # LLM-authored provenance requirement for this delimiter-path test.
        user_message_content = f"Use this tabular file:\n{content}"
        engine, session_id, user_message_id = _session_engine_with_user_message(user_message_content)
        catalog = _mock_catalog()
        source_options: dict[str, Any] = {"schema": {"mode": "observed"}}
        if extra_source_options:
            source_options.update(extra_source_options)
        args = {
            "source": {
                "plugin": "csv",
                "on_success": "rows",
                "options": source_options,
                "inline_blob": {
                    "filename": filename,
                    "mime_type": "text/csv",
                    "content": content,
                },
                "on_validation_failure": "discard",
            },
            "nodes": [],
            "edges": [],
            "outputs": [
                {
                    "sink_name": "rows",
                    "plugin": "csv",
                    "options": {
                        "path": str(tmp_path / "outputs" / session_id / "out.csv"),
                        "schema": {"mode": "observed"},
                        "mode": "write",
                        "collision_policy": "auto_increment",
                    },
                    "on_write_failure": "discard",
                }
            ],
        }
        return call_declared_tool(
            "set_pipeline",
            args,
            _empty_state(),
            ToolContext(
                catalog=catalog,
                data_dir=str(tmp_path),
                session_engine=engine,
                session_id=session_id,
                session_operation_context=operation_scopes.enter_context(fenced_operation_context(engine, session_id)),
                session_operation_authority=SQLiteLocalSessionOperationAuthority(engine),
                user_message_id=user_message_id,
                user_message_content=user_message_content,
            ),
        )

    def test_tsv_inline_blob_binds_csv_source_with_tab_delimiter(self, tmp_path: Path, operation_scopes: ExitStack) -> None:
        result = self._set_pipeline_with_inline_csv_blob(
            operation_scopes=operation_scopes,
            filename="rows.tsv",
            content="a\tb\tc\n1\t2\t3\n",
            tmp_path=tmp_path,
        )
        assert result.success is True, result.to_dict()
        source = result.updated_state.sources["source"]
        assert source.plugin == "csv"
        assert source.options.get("delimiter") == "\t"

    def test_caller_supplied_delimiter_preserved_on_inline_path(self, tmp_path: Path, operation_scopes: ExitStack) -> None:
        result = self._set_pipeline_with_inline_csv_blob(
            operation_scopes=operation_scopes,
            filename="rows.tsv",
            content="a;b;c\n1;2;3\n",
            tmp_path=tmp_path,
            extra_source_options={"delimiter": ";"},
        )
        assert result.success is True, result.to_dict()
        source = result.updated_state.sources["source"]
        assert source.options.get("delimiter") == ";"

    def test_csv_inline_blob_does_not_inject_delimiter(self, tmp_path: Path, operation_scopes: ExitStack) -> None:
        result = self._set_pipeline_with_inline_csv_blob(
            operation_scopes=operation_scopes,
            filename="rows.csv",
            content="a,b,c\n1,2,3\n",
            tmp_path=tmp_path,
        )
        assert result.success is True, result.to_dict()
        source = result.updated_state.sources["source"]
        assert source.options.get("delimiter") is None


# ---------------------------------------------------------------------------
# Queue fan-in through set_pipeline (elspeth-a5b86149d4 / elspeth-6421ffa028).
# set_pipeline validates every queue's intrinsic shape (queue_node_contract_error)
# before assigning the newly built state; pipeline completeness stays validation
# telemetry. The generic persisted transport model _PipelineNodeModel.node_type
# is intentionally a plain ``str`` and must NOT be narrowed to accept queue.
# ---------------------------------------------------------------------------

_QUEUE_NODE_ENTRY: dict[str, Any] = {
    "id": "inbound",
    "node_type": "queue",
    "input": "inbound",
    "options": {"description": "Orders and refunds interleave here"},
}


def _valid_args_with_queue(queue_override: dict[str, Any] | None = None) -> dict[str, Any]:
    """A set_pipeline payload whose ONLY variable is the queue node.

    The source passes real ``_prevalidate_source`` (csv + path + schema) so a
    dispatch failure is attributable to the queue, not the source.
    """
    queue = dict(_QUEUE_NODE_ENTRY)
    if queue_override is not None:
        queue = {**queue, **queue_override}
    return {
        "source": {
            "plugin": "csv",
            "on_success": "inbound",
            "on_validation_failure": "discard",
            "options": {"path": "in.csv", "schema": {"mode": "observed"}},
        },
        "nodes": [queue],
        "edges": [],
        "outputs": [],
    }


class TestSetPipelineQueue:
    def test_pipeline_node_transport_accepts_queue_without_narrowing(self) -> None:
        """The reduced transport model accepts a queue entry; node_type stays ``str``."""
        from elspeth.web.composer.redaction import _PipelineNodeModel

        assert _PipelineNodeModel.model_fields["node_type"].annotation is str
        model = _PipelineNodeModel.model_validate(_QUEUE_NODE_ENTRY)
        assert model.node_type == "queue"

    def test_set_pipeline_arguments_model_accepts_queue_entry(self) -> None:
        args = _minimal_valid_args()
        args["nodes"] = [dict(_QUEUE_NODE_ENTRY)]
        validated = SetPipelineArgumentsModel.model_validate(args)
        assert validated.nodes[0].node_type == "queue"

    def test_set_pipeline_accepts_canonical_queue(self) -> None:
        result = call_declared_tool("set_pipeline", _valid_args_with_queue(), _empty_state(), ToolContext(catalog=_mock_catalog()))
        assert result.success is True, result.to_dict()
        queue = next(n for n in result.updated_state.nodes if n.id == "inbound")
        assert queue.node_type == "queue"
        assert queue.input == "inbound"
        assert queue.plugin is None
        assert queue.on_success is None
        assert queue.on_error is None
        assert dict(queue.options) == {"description": "Orders and refunds interleave here"}

    @pytest.mark.parametrize(
        "override",
        [
            {"input": "elsewhere"},
            {"plugin": "passthrough"},
            {"on_success": "downstream"},
            {"options": {"description": "ok", "priority": "high"}},
            {"options": {"description": 123}},
        ],
    )
    def test_set_pipeline_rejects_malformed_queue_atomically(self, override: dict[str, Any]) -> None:
        state = _empty_state()
        result = call_declared_tool("set_pipeline", _valid_args_with_queue(override), state, ToolContext(catalog=_mock_catalog()))
        assert result.success is False
        # Atomic: the exact prior state/version is untouched.
        assert result.updated_state.version == state.version
        assert result.updated_state.nodes == state.nodes


_ROW_UNION_NODE_ENTRY: dict[str, Any] = {
    "id": "variant_union",
    "node_type": "row_union",
    "plugin": None,
    "input": "control_done",
    "on_success": "unioned_rows",
    "options": {},
    "branches": {
        "control": "control_done",
        "treatment": "treatment_done",
    },
    "timeout_seconds": 30.0,
}


def _valid_args_with_row_union(override: dict[str, Any] | None = None) -> dict[str, Any]:
    node = dict(_ROW_UNION_NODE_ENTRY)
    if override is not None:
        node.update(override)
    return {
        "source": {
            "plugin": "csv",
            "on_success": "control_done",
            "on_validation_failure": "discard",
            "options": {"path": "in.csv", "schema": {"mode": "observed"}},
        },
        "nodes": [node],
        "edges": [],
        "outputs": [],
    }


class TestSetPipelineRowUnion:
    def test_pipeline_node_transport_remains_open_and_accepts_timeout(self) -> None:
        from elspeth.web.composer.redaction import _PipelineNodeModel

        assert _PipelineNodeModel.model_fields["node_type"].annotation is str
        model = _PipelineNodeModel.model_validate(_ROW_UNION_NODE_ENTRY)
        assert model.node_type == "row_union"
        assert model.timeout_seconds == 30.0

    def test_set_pipeline_persists_canonical_row_union(self) -> None:
        result = call_declared_tool(
            "set_pipeline",
            _valid_args_with_row_union(),
            _empty_state(),
            ToolContext(catalog=_mock_catalog()),
        )

        assert result.success is True, result.to_dict()
        union = result.updated_state.nodes[0]
        assert union.node_type == "row_union"
        assert union.timeout_seconds == 30.0
        assert dict(union.branches or {}) == {
            "control": "control_done",
            "treatment": "treatment_done",
        }

    @pytest.mark.parametrize("invalid_timeout", [True, "30"])
    def test_timeout_rejects_non_numeric_tier_3_values_without_mutation(self, invalid_timeout: object) -> None:
        state = _empty_state()

        with pytest.raises(ToolArgumentError):
            call_declared_tool(
                "set_pipeline",
                _valid_args_with_row_union({"timeout_seconds": invalid_timeout}),
                state,
                ToolContext(catalog=_mock_catalog()),
            )

        assert state.version == 1
        assert state.nodes == ()

    @pytest.mark.parametrize("timeout_seconds", [30, 30.5])
    def test_timeout_accepts_actual_int_and_float_values(self, timeout_seconds: int | float) -> None:
        result = call_declared_tool(
            "set_pipeline",
            _valid_args_with_row_union({"timeout_seconds": timeout_seconds}),
            _empty_state(),
            ToolContext(catalog=_mock_catalog()),
        )

        assert result.success is True, result.to_dict()
        assert result.updated_state.nodes[0].timeout_seconds == float(timeout_seconds)

    @pytest.mark.parametrize(
        "node",
        [
            {
                "id": "transform_node",
                "node_type": "transform",
                "plugin": "passthrough",
                "input": "rows",
                "on_success": "transformed",
                "on_error": "discard",
                "options": {"schema": {"mode": "observed"}},
                "timeout_seconds": 30,
            },
            {
                "id": "gate_node",
                "node_type": "gate",
                "on_error": "discard",
                "plugin": None,
                "input": "rows",
                "condition": "True",
                "routes": {"true": "discard", "false": "discard"},
                "timeout_seconds": 30,
            },
            {
                "id": "aggregation_node",
                "node_type": "aggregation",
                "plugin": "batch_stats",
                "input": "rows",
                "on_success": "aggregated",
                "on_error": "discard",
                "options": {"schema": {"mode": "observed"}, "value_field": "value"},
                "timeout_seconds": 30,
            },
            {
                "id": "queue_node",
                "node_type": "queue",
                "plugin": None,
                "input": "queue_node",
                "options": {},
                "timeout_seconds": 30,
            },
        ],
        ids=["transform", "gate", "aggregation", "queue"],
    )
    def test_timeout_rejects_non_barrier_node_types_atomically(self, node: dict[str, Any]) -> None:
        state = _empty_state()
        arguments = {
            "source": {
                "plugin": "csv",
                "on_success": "rows",
                "on_validation_failure": "discard",
                "options": {"path": "in.csv", "schema": {"mode": "observed"}},
            },
            "nodes": [node],
            "edges": [],
            "outputs": [],
        }

        result = call_declared_tool("set_pipeline", arguments, state, ToolContext(catalog=_mock_catalog()))

        assert result.success is False
        assert result.updated_state is state
        assert result.updated_state.version == state.version
        assert "timeout_seconds" in result.validation.errors[0].message

    @pytest.mark.parametrize(
        "override",
        [
            {"plugin": "passthrough"},
            {"input": "not_the_first_branch"},
            {"on_success": None},
            {"branches": {"only": "control_done"}},
        ],
    )
    def test_set_pipeline_rejects_malformed_row_union_atomically(self, override: dict[str, Any]) -> None:
        state = _empty_state()
        result = call_declared_tool(
            "set_pipeline",
            _valid_args_with_row_union(override),
            state,
            ToolContext(catalog=_mock_catalog()),
        )

        assert result.success is False
        assert result.updated_state is state

    @pytest.mark.parametrize("invalid_timeout", [0, -1, float("nan"), float("inf")])
    def test_set_pipeline_rejects_invalid_row_union_timeout_before_mutation(self, invalid_timeout: float) -> None:
        state = _empty_state()

        with pytest.raises(ToolArgumentError):
            call_declared_tool(
                "set_pipeline",
                _valid_args_with_row_union({"timeout_seconds": invalid_timeout}),
                state,
                ToolContext(catalog=_mock_catalog()),
            )

        assert state.version == 1
        assert state.nodes == ()


class TestEchoedServerOwnedMetadata:
    """Echo-tolerant reserved-key gates (elspeth-c67fbbbd83, option ii).

    Session 2e0c8ea3 seq 19: a read-modify-write ``set_pipeline`` echoing the
    server-stamped ``source_authoring`` block was rejected as reserved and cost
    a full planner turn. An EXACT echo of the stored block is now dropped with
    an advisory note; any non-matching value — a single field included — still
    rejects, so the provenance-forgery guard is intact.
    """

    def _bound_blob_state(self, tmp_path: Path, operation_scopes: ExitStack) -> tuple[Any, CompositionState, dict[str, Any]]:
        """Bind an LLM-authored inline CSV, returning (ctx, state, source options)."""
        user_message_content = "Create a tiny generated CSV for the pipeline."
        engine, session_id, user_message_id = _session_engine_with_user_message(user_message_content)
        ctx = ToolContext(
            catalog=_mock_catalog(),
            data_dir=str(tmp_path),
            session_engine=engine,
            session_id=session_id,
            session_operation_context=operation_scopes.enter_context(fenced_operation_context(engine, session_id)),
            session_operation_authority=SQLiteLocalSessionOperationAuthority(engine),
            user_message_id=user_message_id,
            user_message_content=user_message_content,
            composer_model_identifier="openai/gpt-5-mini",
            composer_model_version="gpt-5-mini-2026-05-01",
            composer_provider="openai",
            composer_skill_hash="a" * 64,
            tool_arguments_hash="b" * 64,
        )
        bind = call_declared_tool(
            "set_pipeline",
            {
                "source": {
                    "plugin": "csv",
                    "on_success": "rows",
                    "options": {"schema": {"mode": "observed"}},
                    "inline_blob": {
                        "filename": "generated.csv",
                        "mime_type": "text/csv",
                        "content": "name,score\nada,42\n",
                    },
                    "on_validation_failure": "discard",
                },
                "nodes": [],
                "edges": [],
                "outputs": [],
            },
            _empty_state(),
            ctx,
        )
        assert bind.success is True, bind.data
        options = dict(deep_thaw(bind.updated_state.sources["source"].options))
        return ctx, bind.updated_state, options

    def _echo_args(self, stored_options: dict[str, Any], **option_overrides: Any) -> dict[str, Any]:
        """set_pipeline args echoing the stored source through source.blob_id."""
        echoed = {
            "schema": stored_options["schema"],
            SOURCE_AUTHORING_KEY: stored_options[SOURCE_AUTHORING_KEY],
            INTERPRETATION_REQUIREMENTS_KEY: stored_options[INTERPRETATION_REQUIREMENTS_KEY],
        }
        echoed.update(option_overrides)
        return {
            "source": {
                "plugin": "csv",
                "blob_id": stored_options["blob_ref"],
                "on_success": "rows",
                "options": echoed,
                "on_validation_failure": "discard",
            },
            "nodes": [],
            "edges": [],
            "outputs": [],
        }

    def test_exact_echo_is_accepted_with_an_advisory_note(self, tmp_path: Path, operation_scopes: ExitStack) -> None:
        ctx, state, stored_options = self._bound_blob_state(tmp_path, operation_scopes)

        result = call_declared_tool("set_pipeline", self._echo_args(stored_options), state, ctx)

        assert result.success is True, result.data
        note = result.data["server_owned_metadata_note"]
        assert "source_authoring" in note
        assert "interpretation_requirements" in note
        # The server values survive untouched — the echo neither altered nor
        # duplicated them.
        options = result.updated_state.sources["source"].options
        assert deep_thaw(options[SOURCE_AUTHORING_KEY]) == stored_options[SOURCE_AUTHORING_KEY]
        requirements = deep_thaw(options[INTERPRETATION_REQUIREMENTS_KEY])
        assert len(requirements) == 1
        assert requirements[0]["id"] == "source_review:inline_source_data"
        assert requirements[0]["status"] == "pending"

    @pytest.mark.parametrize(
        "tampered_field, tampered_value",
        [
            ("review_event_id", "forged-event"),
            ("modality", CreationModality.VERBATIM.value),
            ("content_hash", "0" * 64),
            ("resolved_kind", "forged-kind"),
        ],
    )
    def test_echo_differing_in_any_single_field_still_rejects(
        self, tmp_path: Path, tampered_field: str, tampered_value: str, operation_scopes: ExitStack
    ) -> None:
        ctx, state, stored_options = self._bound_blob_state(tmp_path, operation_scopes)
        tampered = {**stored_options[SOURCE_AUTHORING_KEY], tampered_field: tampered_value}

        result = call_declared_tool(
            "set_pipeline",
            self._echo_args(stored_options, **{SOURCE_AUTHORING_KEY: tampered}),
            state,
            ctx,
        )

        assert result.success is False
        assert SOURCE_AUTHORING_KEY in result.validation.errors[0].message

    def test_tampered_requirement_row_still_rejects(self, tmp_path: Path, operation_scopes: ExitStack) -> None:
        """A row claiming resolver-owned resolution the server never wrote
        matches nothing in stored state and keeps the elspeth-4496f61e30
        rejection."""
        ctx, state, stored_options = self._bound_blob_state(tmp_path, operation_scopes)
        forged_resolved = {**stored_options[INTERPRETATION_REQUIREMENTS_KEY][0], "status": "resolved"}

        result = call_declared_tool(
            "set_pipeline",
            self._echo_args(
                stored_options,
                **{
                    SOURCE_AUTHORING_KEY: stored_options[SOURCE_AUTHORING_KEY],
                    INTERPRETATION_REQUIREMENTS_KEY: [forged_resolved],
                },
            ),
            state,
            ctx,
        )

        assert result.success is False
        assert "resolved" in result.validation.errors[0].message

    def test_forged_block_without_a_stored_counterpart_still_rejects(self, tmp_path: Path, operation_scopes: ExitStack) -> None:
        """No stored source at all: nothing can match, so the reserved-key
        rejection is unchanged (the manual-authoring guard's original case)."""
        ctx, _state, stored_options = self._bound_blob_state(tmp_path, operation_scopes)

        result = call_declared_tool(
            "set_pipeline",
            self._echo_args(stored_options),
            _empty_state(),
            ctx,
        )

        assert result.success is False
        assert SOURCE_AUTHORING_KEY in result.validation.errors[0].message
