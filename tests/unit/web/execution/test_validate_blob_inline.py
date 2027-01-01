"""Validate-time inline blob checks surface structured results, not 500s."""

from __future__ import annotations

import asyncio
import hashlib
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

import pytest
from pydantic import SecretBytes
from sqlalchemy import Engine
from sqlalchemy.pool import StaticPool

from elspeth.contracts.enums import CreationModality
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationKind
from elspeth.core.dag.graph import ExecutionGraph
from elspeth.web.blobs.protocol import BlobNotFoundError, BlobRecord
from elspeth.web.composer import yaml_generator as composer_yaml_generator
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.config import WebSettings
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.coordination.sqlite_authority import SQLiteLocalSessionOperationAuthority
from elspeth.web.execution.progress import ProgressBroadcaster
from elspeth.web.execution.service import ExecutionServiceImpl
from elspeth.web.execution.validation import validate_pipeline_for_trained_operator
from elspeth.web.interpretation_state import INTERPRETATION_REQUIREMENTS_KEY
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.identities import ensure_test_identity
from tests.helpers import execution_custody
from tests.helpers.execution_custody import ExecutionTestCustody
from tests.helpers.secret_audit import PROMPT_KEY_RULE, scoped_secret_service_for_inline_prompt, scoped_secret_service_without_secrets
from tests.helpers.web_sources import graph_source

execution_fixture = execution_custody.execution_fixture


VALID_HASH = "a" * 64
BLOB_ID = UUID("5b7a4e0e-9e4a-4f0b-8d3e-2c0e1f0d3a4b")
_OPERATION_OWNER = "validate-blob-inline-test"
_OPERATION_LEASE_SECONDS = 30


def _state_with_inline_prompt(tmp_path: Path, *, session_id: UUID) -> CompositionState:
    blobs_dir = tmp_path / "blobs" / str(session_id)
    outputs_dir = tmp_path / "outputs" / str(session_id)
    blobs_dir.mkdir(parents=True)
    outputs_dir.mkdir(parents=True)

    return CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="classify_input",
            options={
                "path": str(blobs_dir / "input.csv"),
                "schema": {"mode": "observed"},
            },
            on_validation_failure="discard",
        ),
        nodes=(
            NodeSpec(
                id="classify",
                node_type="transform",
                plugin="llm",
                input="classify_input",
                on_success="results",
                on_error="discard",
                options={
                    "provider": "openrouter",
                    "api_key": {"secret_ref": "OPENROUTER_API_KEY"},
                    "model": "openai/gpt-4o",
                    "prompt_template": {
                        "blob_ref": str(BLOB_ID),
                        "mode": "inline_content",
                        "sha256": VALID_HASH,
                    },
                    "required_input_fields": [],
                    "schema": {"mode": "observed"},
                    # Pre-resolved model-choice review so the
                    # interpretation gate doesn't short-circuit the
                    # validator before the blob-inline check runs. The
                    # auto-stager normally creates a pending requirement
                    # at mutation time; tests that bypass the composer
                    # (constructing NodeSpec directly) must stage the
                    # resolved form themselves.
                    INTERPRETATION_REQUIREMENTS_KEY: [
                        {
                            "id": "model_choice_review:classify",
                            "kind": "llm_model_choice",
                            "user_term": "llm_model_choice:classify",
                            "status": "resolved",
                            "draft": "openai/gpt-4o",
                            "event_id": "model-choice-accepted",
                            "accepted_value": "openai/gpt-4o",
                            "accepted_artifact_hash": None,
                            "resolved_prompt_template_hash": stable_hash("openai/gpt-4o"),
                        }
                    ],
                },
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
        ),
        edges=(),
        outputs=(
            OutputSpec(
                name="results",
                plugin="json",
                options={
                    "path": str(outputs_dir / "results.jsonl"),
                    "format": "jsonl",
                    "schema": {"mode": "observed"},
                },
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(),
        version=1,
    )


def _ready_blob_record(*, session_id: UUID, blob_id: UUID = BLOB_ID, size_bytes: int = 32) -> BlobRecord:
    return BlobRecord(
        id=blob_id,
        session_id=session_id,
        filename="prompt.txt",
        mime_type="text/plain",
        size_bytes=size_bytes,
        content_hash=VALID_HASH,
        storage_path=f"/tmp/{blob_id}_prompt.txt",
        created_at=datetime.now(UTC),
        created_by="user",
        source_description=None,
        status="ready",
        creation_modality=CreationModality.VERBATIM,
        created_from_message_id=None,
        creating_model_identifier=None,
        creating_model_version=None,
        creating_provider=None,
        creating_composer_skill_hash=None,
        creating_arguments_hash=None,
    )


def _state_with_reference_join(
    tmp_path: Path, *, session_id: UUID, reference_format: str, content: str | dict[str, str]
) -> CompositionState:
    state = _state_with_inline_prompt(tmp_path, session_id=session_id)
    source_path = Path(state.sources["source"].options["path"])
    source_path.write_text("product\nhats\n", encoding="utf-8")
    return replace(
        state,
        nodes=(
            replace(
                state.nodes[0],
                id="enrich",
                plugin="reference_join",
                input="classify_input",
                options={
                    "reference_content": content,
                    "reference_format": reference_format,
                    "key_field": "product",
                    "reference_key_name": "sku",
                    "output": {"description": "ref['description']"},
                    "schema": {"mode": "observed"},
                },
            ),
        ),
    )


@pytest.mark.parametrize(
    ("reference_format", "table"),
    [
        ("csv", "sku,description\nhats,A fine hat\n"),
        ("json", '[{"sku":"hats","description":"A fine hat"}]'),
    ],
)
def test_uploaded_reference_table_preflight_matches_inline_text(tmp_path: Path, reference_format: str, table: str) -> None:
    session_id = uuid4()
    direct_state = _state_with_reference_join(tmp_path, session_id=session_id, reference_format=reference_format, content=table)
    direct = validate_pipeline_for_trained_operator(
        direct_state,
        SimpleNamespace(data_dir=tmp_path),
        composer_yaml_generator,
        session_id=str(session_id),
    )
    assert direct.is_valid is True, direct.errors

    encoded = table.encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    marker = {"blob_ref": str(BLOB_ID), "mode": "inline_content", "sha256": digest}
    uploaded_state = replace(
        direct_state,
        nodes=(replace(direct_state.nodes[0], options={**direct_state.nodes[0].options, "reference_content": marker}),),
    )
    record = replace(
        _ready_blob_record(session_id=session_id, size_bytes=len(encoded)),
        filename=f"reference.{reference_format}",
        mime_type="text/csv" if reference_format == "csv" else "application/json",
        content_hash=digest,
    )
    uploaded = validate_pipeline_for_trained_operator(
        uploaded_state,
        SimpleNamespace(data_dir=tmp_path),
        composer_yaml_generator,
        blob_get_metadata=lambda _blob_id: record,
        blob_get_content=lambda _blob_id: (record, encoded),
        session_id=str(session_id),
    )
    assert uploaded.is_valid is True, uploaded.errors


class _BlobMetadataService:
    def __init__(self, record: BlobRecord | None, content: bytes | None = None) -> None:
        self._record = record
        self._content = content
        self.requested_blob_ids: list[UUID] = []
        self.session_operation_contexts: list[SessionOperationContext] = []
        self.read_blob_ids: list[UUID] = []

    async def get_blob(
        self,
        blob_id: UUID,
        *,
        session_operation_context: SessionOperationContext,
    ) -> BlobRecord:
        self.requested_blob_ids.append(blob_id)
        self.session_operation_contexts.append(session_operation_context)
        if self._record is None:
            raise BlobNotFoundError(str(blob_id))
        return self._record

    async def read_blob_content(self, blob_id: UUID, *, session_operation_context: SessionOperationContext) -> bytes:
        self.read_blob_ids.append(blob_id)
        self.session_operation_contexts.append(session_operation_context)
        if self._content is None:
            raise BlobNotFoundError(str(blob_id))
        return self._content


class _UnusedSessionService:
    pass


async def _acquire_blob_read_lease() -> tuple[UUID, SessionOperationLease, Engine]:
    engine = create_session_engine(
        "sqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    try:
        initialize_session_schema(engine)
        with engine.begin() as conn:
            ensure_test_identity(conn, identity_id="user-1")
        authority = SQLiteLocalSessionOperationAuthority(engine)
        session = authority.create_session_with_initial_fence(
            user_id="user-1",
            title="Validate inline blob",
            auth_provider_type="local",
            owner_instance_id=_OPERATION_OWNER,
            lease_seconds=_OPERATION_LEASE_SECONDS,
        )
        lease = await SessionOperationLease.acquire(
            authority,
            session_id=session.id,
            operation_kind=SessionOperationKind.BLOB_READ,
            owner_instance_id=_OPERATION_OWNER,
            lease_seconds=_OPERATION_LEASE_SECONDS,
        )
    except BaseException as primary_error:
        try:
            engine.dispose()
        except BaseException as cleanup_error:
            primary_error.add_note(f"Session engine disposal also failed with {type(cleanup_error).__name__}.")
        raise
    return session.id, lease, engine


async def _close_blob_read_test_resources(
    operation_lease: SessionOperationLease,
    service: ExecutionServiceImpl | None,
    execution_fixture: ExecutionTestCustody,
    engine: Engine,
    primary: BaseException | None,
) -> None:
    # Non-EXECUTE release must finish before selected global draining begins.
    cleanup_errors: list[BaseException] = []
    try:
        await operation_lease.close()
    except BaseException as original:
        cleanup_errors.append(original)
    try:
        if service is not None:
            await execution_fixture.shutdown_service(service)
    except BaseException as original:
        cleanup_errors.append(original)
    try:
        engine.dispose()
    except BaseException as original:
        cleanup_errors.append(original)
    if cleanup_errors:
        originals = ([primary] if primary is not None else []) + cleanup_errors
        if len(originals) == 1:
            raise originals[0]
        raise BaseExceptionGroup("Inline blob test cleanup failed", originals)


def test_validate_returns_structured_violation_for_missing_inline_blob(tmp_path: Path) -> None:
    session_id = uuid4()
    result = validate_pipeline_for_trained_operator(
        _state_with_inline_prompt(tmp_path, session_id=session_id),
        SimpleNamespace(data_dir=tmp_path),
        composer_yaml_generator,
        blob_get_metadata=lambda _blob_id: None,
        session_id=str(session_id),
    )

    assert result.is_valid is False
    blob_check = next(check for check in result.checks if check.name == "blob_inline_refs")
    assert blob_check.passed is False
    assert any(error.error_code == "missing_inline_blob_content" for error in result.errors)
    assert any(error.component_id == "classify" and error.component_type == "transform" for error in result.errors)


def test_validate_blob_inline_failure_has_no_duplicate_check_results(tmp_path: Path) -> None:
    session_id = uuid4()
    result = validate_pipeline_for_trained_operator(
        _state_with_inline_prompt(tmp_path, session_id=session_id),
        SimpleNamespace(data_dir=tmp_path),
        composer_yaml_generator,
        blob_get_metadata=lambda _blob_id: None,
        session_id=str(session_id),
    )

    check_names = [check.name for check in result.checks]
    assert len(check_names) == len(set(check_names))


@patch("elspeth.web.execution.validation.assemble_and_validate_pipeline_config")
@patch("elspeth.web.execution.validation.build_runtime_graph")
@patch("elspeth.web.execution.validation.instantiate_runtime_plugins")
@patch("elspeth.web.execution.validation.load_settings_from_config_dict")
def test_validate_substitutes_ready_inline_blob_marker_before_settings_load(
    mock_load_settings: MagicMock,
    mock_instantiate: MagicMock,
    mock_build_graph: MagicMock,
    mock_assemble: MagicMock,
    tmp_path: Path,
) -> None:
    session_id = uuid4()
    prompt_bytes = b"prompt text"
    prompt_hash = hashlib.sha256(prompt_bytes).hexdigest()
    state = _state_with_inline_prompt(tmp_path, session_id=session_id)
    state = replace(
        state,
        nodes=(
            replace(
                state.nodes[0],
                options={
                    **state.nodes[0].options,
                    "prompt_template": {
                        "blob_ref": str(BLOB_ID),
                        "mode": "inline_content",
                        "sha256": prompt_hash,
                    },
                },
            ),
        ),
    )
    record = replace(_ready_blob_record(session_id=session_id), size_bytes=len(prompt_bytes), content_hash=prompt_hash)

    def load_settings(config_dict: dict[str, Any], *, expand_env_vars: bool = True) -> SimpleNamespace:
        # Web preflight must not expand host ${VAR} placeholders.
        assert expand_env_vars is False
        prompt_template = config_dict["transforms"][0]["options"]["prompt_template"]
        assert prompt_template == "prompt text"
        assert config_dict["transforms"][0]["options"]["api_key"] == "elspeth-preflight-secret-placeholder"
        return SimpleNamespace()

    mock_load_settings.side_effect = load_settings
    # Structural fakes (not mocks): instantiate/build_graph/assemble are all
    # patched, so the bundle and graph are threaded through opaquely — a plain
    # SimpleNamespace is honest and keeps the unspecced-mock debt from growing.
    mock_bundle = SimpleNamespace(
        sources={"source": SimpleNamespace()},
        transforms=(),
        sinks={"results": SimpleNamespace()},
        aggregations={},
    )
    mock_instantiate.return_value = mock_bundle
    # spec=ExecutionGraph keeps auto-method behaviour (validate, edge checks…)
    # while satisfying the unspecced-mock discipline gate.
    mock_graph = MagicMock(spec=ExecutionGraph)
    mock_build_graph.return_value = mock_graph

    result = validate_pipeline_for_trained_operator(
        state,
        SimpleNamespace(data_dir=tmp_path),
        composer_yaml_generator,
        blob_get_metadata=lambda _blob_id: record,
        blob_get_content=lambda _blob_id: (record, prompt_bytes),
        session_id=str(session_id),
    )

    assert result.is_valid is True
    mock_load_settings.assert_called_once()
    mock_instantiate.assert_called_once()
    mock_build_graph.assert_called_once()
    mock_assemble.assert_called_once()


@pytest.mark.asyncio
async def test_execution_service_validate_state_passes_blob_metadata_bridge(
    tmp_path: Path, execution_fixture: ExecutionTestCustody
) -> None:
    session_id, operation_lease, engine = await _acquire_blob_read_lease()
    service: ExecutionServiceImpl | None = None
    try:
        blob_service = _BlobMetadataService(record=None)
        loop = asyncio.get_running_loop()
        service = execution_fixture.bind(
            ExecutionServiceImpl.for_trained_operator(
                loop=loop,
                broadcaster=ProgressBroadcaster(loop),
                settings=WebSettings(
                    data_dir=tmp_path,
                    composer_max_composition_turns=10,
                    composer_context_max_prompt_tokens=200_000,
                    composer_max_discovery_turns=5,
                    composer_timeout_seconds=30.0,
                    composer_rate_limit_per_minute=60,
                    secret_wiring_allowlist=(PROMPT_KEY_RULE,),
                    shareable_link_signing_key=SecretBytes(b"\x00" * 32),
                ),
                session_service=cast(Any, _UnusedSessionService()),
                secret_service=scoped_secret_service_for_inline_prompt(),
                yaml_generator=composer_yaml_generator,
                telemetry=build_sessions_telemetry(),
                blob_service=cast(Any, blob_service),
                execution_lease_release_registry=execution_fixture.registry(execution_fixture.loop),
            )
        )
        result = await service.validate_state(
            _state_with_inline_prompt(tmp_path, session_id=session_id),
            session_operation_context=operation_lease.context,
            user_id="user-1",
            session_id=session_id,
        )
    finally:
        await _close_blob_read_test_resources(operation_lease, service, execution_fixture, engine, sys.exception())

    assert result.is_valid is False
    assert any(error.error_code == "missing_inline_blob_content" for error in result.errors)
    assert blob_service.requested_blob_ids == [BLOB_ID]
    assert blob_service.session_operation_contexts == [operation_lease.context]
    assert blob_service.session_operation_contexts[0] is operation_lease.context
    assert operation_lease.context.operation_kind is SessionOperationKind.BLOB_READ
    assert operation_lease.context.fence.session_id == str(session_id)


@pytest.mark.asyncio
async def test_execution_service_validate_state_treats_cross_session_inline_blob_as_missing(
    tmp_path: Path, execution_fixture: ExecutionTestCustody
) -> None:
    requested_session_id, operation_lease, engine = await _acquire_blob_read_lease()
    service: ExecutionServiceImpl | None = None
    try:
        other_session_id = uuid4()
        blob_service = _BlobMetadataService(record=_ready_blob_record(session_id=other_session_id))
        loop = asyncio.get_running_loop()
        service = execution_fixture.bind(
            ExecutionServiceImpl.for_trained_operator(
                loop=loop,
                broadcaster=ProgressBroadcaster(loop),
                settings=WebSettings(
                    data_dir=tmp_path,
                    composer_max_composition_turns=10,
                    composer_context_max_prompt_tokens=200_000,
                    composer_max_discovery_turns=5,
                    composer_timeout_seconds=30.0,
                    composer_rate_limit_per_minute=60,
                    secret_wiring_allowlist=(PROMPT_KEY_RULE,),
                    shareable_link_signing_key=SecretBytes(b"\x00" * 32),
                ),
                session_service=cast(Any, _UnusedSessionService()),
                secret_service=scoped_secret_service_for_inline_prompt(),
                yaml_generator=composer_yaml_generator,
                telemetry=build_sessions_telemetry(),
                blob_service=cast(Any, blob_service),
                execution_lease_release_registry=execution_fixture.registry(execution_fixture.loop),
            )
        )
        result = await service.validate_state(
            _state_with_inline_prompt(tmp_path, session_id=requested_session_id),
            session_operation_context=operation_lease.context,
            user_id="user-1",
            session_id=requested_session_id,
        )
    finally:
        await _close_blob_read_test_resources(operation_lease, service, execution_fixture, engine, sys.exception())

    assert result.is_valid is False
    assert any(error.error_code == "missing_inline_blob_content" for error in result.errors)
    assert blob_service.requested_blob_ids == [BLOB_ID]
    assert blob_service.session_operation_contexts == [operation_lease.context]
    assert blob_service.session_operation_contexts[0] is operation_lease.context
    assert operation_lease.context.operation_kind is SessionOperationKind.BLOB_READ
    assert operation_lease.context.fence.session_id == str(requested_session_id)


@pytest.mark.asyncio
async def test_execution_service_preflight_reads_uploaded_reference_table_under_its_fence(
    tmp_path: Path, execution_fixture: ExecutionTestCustody
) -> None:
    session_id, operation_lease, engine = await _acquire_blob_read_lease()
    service: ExecutionServiceImpl | None = None
    try:
        table = b"sku,description\nhats,A fine hat\n"
        digest = hashlib.sha256(table).hexdigest()
        record = replace(
            _ready_blob_record(session_id=session_id),
            mime_type="text/csv",
            size_bytes=len(table),
            content_hash=digest,
        )
        blob_service = _BlobMetadataService(record=record, content=table)
        state = _state_with_reference_join(
            tmp_path,
            session_id=session_id,
            reference_format="csv",
            content={"blob_ref": str(BLOB_ID), "mode": "inline_content", "sha256": digest},
        )
        state = state.with_source(SourceSpec(**graph_source("classify_input")))
        loop = asyncio.get_running_loop()
        service = execution_fixture.bind(
            ExecutionServiceImpl.for_trained_operator(
                loop=loop,
                broadcaster=ProgressBroadcaster(loop),
                settings=WebSettings(
                    data_dir=tmp_path,
                    composer_max_composition_turns=10,
                    composer_context_max_prompt_tokens=200_000,
                    composer_max_discovery_turns=5,
                    composer_timeout_seconds=30.0,
                    composer_rate_limit_per_minute=60,
                    shareable_link_signing_key=SecretBytes(b"\x00" * 32),
                ),
                session_service=cast(Any, _UnusedSessionService()),
                secret_service=scoped_secret_service_without_secrets(engine),
                yaml_generator=composer_yaml_generator,
                telemetry=build_sessions_telemetry(),
                blob_service=cast(Any, blob_service),
                execution_lease_release_registry=execution_fixture.registry(execution_fixture.loop),
            )
        )
        result = await service.validate_state(
            state,
            session_operation_context=operation_lease.context,
            user_id="user-1",
            session_id=session_id,
        )
    finally:
        await _close_blob_read_test_resources(operation_lease, service, execution_fixture, engine, sys.exception())

    assert result.is_valid is True, result.errors
    assert blob_service.read_blob_ids == [BLOB_ID]
    assert blob_service.session_operation_contexts == [operation_lease.context] * 3
