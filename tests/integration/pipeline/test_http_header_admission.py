"""Pre-dispatch header refusals in HTTP and Composer evidence."""

import asyncio
import dataclasses
import json
import logging
import sqlite3
import traceback
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import httpcore
import httpx
import pytest
from openai import APIConnectionError, OpenAIError
from pydantic import SecretStr, ValidationError

from elspeth.contracts import CallStatus, CallType, NodeType
from elspeth.contracts.composer_llm_audit import ComposerLLMCallStatus
from elspeth.contracts.composer_messages import UserMessage
from elspeth.contracts.enums import CallEffect
from elspeth.contracts.events import ExternalCallCompleted, TelemetryEvent
from elspeth.contracts.http_header_values import InvalidHTTPHeaderValue
from elspeth.contracts.known_sent_values import NO_KNOWN_SENT_VALUES
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.payload_ledger.inspection import DiagnosticPayloadStore
from elspeth.core.security.web import SSRFSafeRequest
from elspeth.plugins.infrastructure.clients.deadline import DeadlineBoundTransport
from elspeth.plugins.infrastructure.clients.http import AuditedHTTPClient
from elspeth.web.composer.audit import BufferingRecorder
from elspeth.web.composer.private_diagnostic_facts import capture_failure_facts
from elspeth.web.composer.prompt_guard import prompt_guard_user_scope
from elspeth.web.composer.provider_errors import ProviderTransportEncodingFailure
from elspeth.web.composer.provider_gateway import ProviderGateway
from elspeth.web.composer.provider_quota import ProviderInvocationFamily, ProviderInvocationOwner
from elspeth.web.config import WebSettings
from elspeth.web.required_work import (
    RequiredAuthorityKind,
    RequiredWorkAuthority,
    RequiredWorkBinding,
    RequiredWorkCoordinator,
    RequiredWorkRole,
)
from tests.fixtures.factories import accept_http_response
from tests.fixtures.landscape import leader_coordination_token, register_test_node
from tests.fixtures.quota_service import _quota_service
from tests.fixtures.run_payload_admission import active_run_payload

pytestmark = pytest.mark.usefixtures("clean_provider_environment")


def _assert_clean(error: BaseException, marker: str) -> None:
    assert error.__context__ is error.__cause__ is None
    assert marker not in repr((str(error), error, error.args, vars(error), capture_failure_facts(error).canonical))


@pytest.mark.parametrize("pinned", [False, True])
@pytest.mark.parametrize("suffix", ["é", "\r", " "])
def test_audited_header_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pinned: bool, suffix: str) -> None:
    marker = uuid4().hex
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "synthetic-header-test-fingerprint-key")
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    monkeypatch.setenv("no_proxy", "*")

    def unexpected(self: DeadlineBoundTransport, request: httpx.Request) -> httpx.Response:
        pytest.fail("Unexpected dispatch")

    monkeypatch.setattr(DeadlineBoundTransport, "handle_request", unexpected)
    root = tmp_path / "payloads"
    events: list[TelemetryEvent] = []
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        store = active_run_payload(db, root, "header-run")
        factory = RecorderFactory(db, payload_store=store)
        leader = leader_coordination_token(factory, store.run_id)
        source = register_test_node(factory.data_flow, store.run_id, "source", node_type=NodeType.SOURCE, plugin_name="source")
        execution = factory.execution
        operation = execution.begin_operation(source, "source_load", coordination_token=leader)
        client = AuditedHTTPClient(
            known_sent_values=NO_KNOWN_SENT_VALUES,
            post_effect=CallEffect.CHANGES,
            execution=execution,
            state_id=None,
            operation_id=operation.operation_id,
            run_id=store.run_id,
            telemetry_emit=events.append,
            coordination_token=leader,
            headers={"api-key" if pinned else "X-Test": marker + suffix},
        )
        try:
            with pytest.raises(InvalidHTTPHeaderValue) as caught:
                if pinned:
                    request = SSRFSafeRequest(
                        original_url="https://example.test:8443/raw",
                        resolved_ip="93.184.216.34",
                        host_header="example.test:8443",
                        port=8443,
                        path="/raw",
                        scheme="https",
                        bare_hostname="example.test",
                    )
                    client.request_ssrf_safe("GET", request, response_classifier=accept_http_response)
                else:
                    client.get("https://example.test/raw", response_classifier=accept_http_response)
        finally:
            client.close()
        _assert_clean(caught.value, marker)
        (call,) = execution.get_operation_calls(operation.operation_id)
        assert call.call_type is CallType.HTTP and call.status is CallStatus.ERROR
        assert call.request_ref and call.response_ref is None and call.error_json
        assert json.loads(call.error_json) == {
            "type": "invalid_http_header_value",
            "message": "Outbound HTTP header value rejected.",
            "request_sent": False,
        }
        payload = DiagnosticPayloadStore(db, root, run_id=store.run_id).retrieve(call.request_ref)
        assert payload and events
        if pinned:
            (event,) = events
            assert isinstance(event, ExternalCallCompleted) and event.provider == request.host_header
        assert marker not in repr((dataclasses.asdict(call), payload, events))


def _settings(tmp_path: Path, **overrides: object) -> WebSettings:
    return WebSettings.model_validate(
        {
            "data_dir": tmp_path / "data",
            "composer_max_composition_turns": 15,
            "composer_context_max_prompt_tokens": 200_000,
            "composer_max_discovery_turns": 10,
            "composer_timeout_seconds": 85.0,
            "composer_rate_limit_per_minute": 10,
            "composer_prompt_guard_mode": "debug-when-unconfigured",
            "shareable_link_signing_key": b"\x00" * 32,
            "composer_model": "openai/gpt-5-mini",
            **overrides,
        }
    )


@pytest.mark.parametrize("role", ["composer", "composer_advisor"])
def test_endpoint_key_at_load(tmp_path: Path, role: str) -> None:
    marker = uuid4().hex
    with pytest.raises(InvalidHTTPHeaderValue) as caught:
        _settings(
            tmp_path,
            **{f"{role}_endpoint_base_url": "https://example.test/v1", f"{role}_endpoint_api_key": SecretStr(marker + "é")},
        )
    _assert_clean(caught.value, marker)


@pytest.mark.parametrize("role", ["composer", "composer_advisor"])
def test_blank_endpoint_key_at_load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, role: str) -> None:
    marker = uuid4().hex
    monkeypatch.setenv("OPENROUTER_API_KEY", marker + "é")  # secret-scan: allow-this-line
    field = f"{role}_endpoint_api_key"
    with pytest.raises(ValidationError, match="endpoint key must be nonblank") as caught:
        _settings(
            tmp_path,
            **{f"{role}_model": "openrouter/openai/gpt-4o-mini", f"{role}_endpoint_base_url": "https://example.test/v1", field: ""},
        )
    assert caught.value.errors()[0]["loc"] == (field,)
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert marker not in repr(caught.value)


@pytest.mark.parametrize(
    ("model", "name"),
    [
        ("openrouter/openai/gpt-4o-mini", "OPENROUTER_API_KEY"),
        ("openrouter/openai/gpt-4o-mini", "OR_API_KEY"),
        ("gpt-5-mini", "OPENAI_API_KEY"),
        ("claude-sonnet-4-6", "ANTHROPIC_API_KEY"),
        ("claude-sonnet-4-6", "ANTHROPIC_AUTH_TOKEN"),
        ("azure/example", "AZURE_API_KEY"),
        ("azure/example", "AZURE_OPENAI_API_KEY"),
        ("azure/example", "AZURE_AD_TOKEN"),
        ("azure/example", "OPENAI_API_KEY"),
        ("azure_ai/example", "AZURE_AI_API_KEY"),
        ("azure_ai/example", "AZURE_OPENAI_API_KEY"),
        ("azure_ai/example", "AZURE_API_KEY"),
        ("azure_ai/example", "AZURE_AD_TOKEN"),
        ("bedrock/example", "AWS_BEARER_TOKEN_BEDROCK"),
        ("bedrock/example", "AWS_SESSION_TOKEN"),
        ("bedrock/example", "AWS_SECURITY_TOKEN"),
        ("bedrock/example", "AWS_ACCESS_KEY_ID"),
        ("bedrock/claude_platform/example", "ANTHROPIC_AWS_API_KEY"),
    ],
)
@pytest.mark.parametrize("role", ["composer", "composer_advisor"])
def test_environment_key_at_load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str, name: str, role: str) -> None:
    marker = uuid4().hex
    monkeypatch.setenv(name, marker + "é")
    models = {"composer_model": "test/primary", "composer_advisor_model": "test/advisor", f"{role}_model": model}
    with pytest.raises(InvalidHTTPHeaderValue, match=name) as caught:
        _settings(tmp_path, **models)
    _assert_clean(caught.value, marker)
    _settings(tmp_path, **models, **{f"{role}_endpoint_base_url": "https://example.test/v1", f"{role}_endpoint_api_key": "explicit"})


@pytest.mark.parametrize(
    ("model", "name"),
    [
        ("gpt-5-mini", "OPENAI_ORGANIZATION"),
        ("gpt-5-mini", "OPENAI_ORG_ID"),
        ("gpt-5-mini", "OPENAI_PROJECT_ID"),
        ("gpt-5-mini", "OPENAI_CUSTOM_HEADERS"),
        ("azure/example", "AZURE_OPENAI_AD_TOKEN"),
        ("azure/example", "OPENAI_ORG_ID"),
        ("azure/example", "OPENAI_PROJECT_ID"),
        ("azure/example", "OPENAI_CUSTOM_HEADERS"),
        ("gpt-5-mini", "OPENAI_EXAMPLE"),
        ("azure/example", "AZURE_EXAMPLE"),
        ("azure/example", "OPENAI_EXAMPLE"),
        ("azure_ai/example", "AZURE_EXAMPLE"),
        ("claude-sonnet-4-6", "ANTHROPIC_EXAMPLE"),
        ("openrouter/example", "OPENROUTER_EXAMPLE"),
        ("openrouter/example", "OR_EXAMPLE"),
        ("openrouter/example", "OR_APP_NAME"),
        ("bedrock/example", "AWS_EXAMPLE"),
        ("bedrock/example", "AWS_CONTAINER_AUTHORIZATION_TOKEN"),
        ("bedrock/example", "BEDROCK_EXAMPLE"),
        ("bedrock/example", "BOTO_EXAMPLE"),
        ("bedrock/example", "BOTOCORE_EXAMPLE"),
        ("bedrock/example", "_X_AMZN_TRACE_ID"),
        ("bedrock/claude_platform/example", "ANTHROPIC_AWS_WORKSPACE_ID"),
        ("bedrock/claude_platform/example", "ANTHROPIC_WORKSPACE_ID"),
        ("openai/example", "ACTIONS_ID_TOKEN_REQUEST_TOKEN"),
        ("gpt-5-mini", "LITELLM_EXAMPLE"),
    ],
)
@pytest.mark.parametrize("role", ["composer", "composer_advisor"])
@pytest.mark.parametrize("explicit", [False, True])
def test_environment_header_at_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str, name: str, role: str, explicit: bool
) -> None:
    marker = uuid4().hex
    value = f"X-Test: {marker}é" if name == "OPENAI_CUSTOM_HEADERS" else marker + "é"
    monkeypatch.setenv(name, value)  # secret-scan: allow-this-line
    options = {"composer_model": "test/primary", "composer_advisor_model": "test/advisor", f"{role}_model": model}
    if explicit:
        options[f"{role}_endpoint_base_url"] = "https://example.test/v1"
        options[f"{role}_endpoint_api_key"] = "explicit"  # secret-scan: allow-this-line
    with pytest.raises(InvalidHTTPHeaderValue, match=name) as caught:
        _settings(tmp_path, **options)
    _assert_clean(caught.value, marker)


@pytest.mark.parametrize(
    ("model", "name"),
    [
        ("openai/example", "OPENAI_BASE_URL"),
        ("azure/example", "AZURE_API_BASE"),
        ("azure_ai/example", "AZURE_AI_API_BASE"),
        ("anthropic/example", "ANTHROPIC_BASE_URL"),
        ("openrouter/example", "OPENROUTER_API_BASE"),
        ("bedrock/example", "AWS_CONFIG_FILE"),
        ("bedrock/example", "AWS_WEB_IDENTITY_TOKEN_FILE"),
        ("bedrock/example", "AWS_CA_BUNDLE"),
        ("bedrock/example", "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE"),
        ("azure/example", "AZURE_FEDERATED_TOKEN_FILE"),
        ("azure/example", "AZURE_CLIENT_CERTIFICATE_PATH"),
    ],
)
def test_environment_scope_at_load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str, name: str) -> None:
    monkeypatch.setenv(name, "é")
    monkeypatch.setenv("AZURE_EXAMPLE" if model.startswith("bedrock/") else "AWS_EXAMPLE", "é")
    monkeypatch.setenv("LITELLM_EXAMPLE", "")
    _settings(tmp_path, composer_model=model, composer_advisor_model="test/advisor")


@pytest.mark.parametrize("model", ["openai/gpt-5-mini", "azure/example"])
@pytest.mark.parametrize("bad_line", ["X-Test: {}é", "X-{}é: ok", "X Bad: {}", ": {}", "  : {}"])
def test_custom_headers_at_load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str, bad_line: str) -> None:
    marker = uuid4().hex
    headers = f"X-First: one\n{bad_line.format(marker)}\nX-Last: two"
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", headers)
    with pytest.raises(InvalidHTTPHeaderValue, match="OPENAI_CUSTOM_HEADERS") as caught:
        _settings(tmp_path, composer_model=model, composer_advisor_model="test/advisor")
    _assert_clean(caught.value, marker)


@pytest.mark.parametrize("model", ["openai/gpt-5-mini", "azure/example"])
@pytest.mark.parametrize("headers", [" X-First : one:two \r\nX-Second: three\n", "X-A: é\n X-A : ok", "X-A:\nignored"])
def test_valid_custom_headers_at_load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str, headers: str) -> None:
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", headers)
    _settings(tmp_path, composer_model=model, composer_advisor_model="test/advisor")


def test_environment_admission_in_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.web.composer.provider_config import require_provider_environment

    marker = uuid4().hex
    monkeypatch.setenv("OPENAI_API_KEY", marker + "é")  # secret-scan: allow-this-line
    try:
        raise RuntimeError(marker)
    except RuntimeError:
        with pytest.raises(InvalidHTTPHeaderValue, match="OPENAI_API_KEY") as caught:
            require_provider_environment("openai/test")
    _assert_clean(caught.value, marker)


@pytest.mark.asyncio
@pytest.mark.parametrize("text_only", [False, True])
@pytest.mark.parametrize(
    ("model", "name", "explicit", "sdk_error"),
    [
        ("openai/gpt-5-mini", None, True, None),
        ("openai/gpt-5-mini", "OPENAI_CUSTOM_HEADERS", True, None),
        ("openai/gpt-5-mini", "OPENAI_API_KEY", False, None),
        ("openai/gpt-5-mini", "OPENAI_API_KEY", True, "unicode"),
        ("openai/gpt-5-mini", "OPENAI_EXAMPLE", True, None),
        ("openai/gpt-5-mini", "OPENAI_BASE_URL", False, "cause"),
        ("azure/example", "OPENAI_API_KEY", False, None),
        ("azure/example", "OPENAI_API_KEY", True, "context"),
        ("azure/example", "AZURE_OPENAI_AD_TOKEN", True, None),
        ("azure_ai/example", "AZURE_EXAMPLE", True, None),
        ("anthropic/example", "ANTHROPIC_API_KEY", False, None),
        ("anthropic/example", "ANTHROPIC_API_KEY", True, "httpx"),
        ("anthropic/example", "ANTHROPIC_EXAMPLE", True, None),
        ("anthropic/example", "ANTHROPIC_BASE_URL", False, "group"),
        ("openrouter/example", "OR_APP_NAME", True, None),
        ("bedrock/example", "AWS_SESSION_TOKEN", False, None),
        ("bedrock/example", "AWS_SESSION_TOKEN", True, "httpcore"),
        ("bedrock/claude_platform/example", "ANTHROPIC_AWS_API_KEY", False, None),
        ("bedrock/claude_platform/example", "ANTHROPIC_AWS_API_KEY", True, "argument"),
        ("bedrock/claude_platform/example", "ANTHROPIC_AWS_WORKSPACE_ID", True, None),
        ("bedrock/claude_platform/example", "ANTHROPIC_WORKSPACE_ID", True, None),
        ("openrouter/example", "ACTIONS_ID_TOKEN_REQUEST_TOKEN", True, None),
        ("bedrock/example", "AWS_EXAMPLE", True, None),
        ("bedrock/example", "AWS_CONFIG_FILE", False, "wrapped"),
    ],
)
async def test_gateway_admission_precedes_sdk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    text_only: bool,
    model: str,
    name: str | None,
    explicit: bool,
    sdk_error: str | None,
) -> None:
    import litellm

    entered = False

    async def dispatch(**kwargs: object) -> None:
        nonlocal entered
        entered = True
        assert ("tools" in kwargs) is (not text_only)
        if sdk_error == "unicode":
            raise UnicodeEncodeError("ascii", marker + "é", len(marker), len(marker) + 1, marker)
        if sdk_error == "httpx":
            raise httpx.LocalProtocolError(marker)
        if sdk_error == "httpcore":
            raise httpcore.LocalProtocolError(marker)
        if sdk_error == "argument":
            raise OpenAIError(marker, httpcore.LocalProtocolError(marker))
        if sdk_error == "cause":
            request = httpx.Request("POST", "https://example.test")
            raise APIConnectionError(message=marker, request=request) from httpx.LocalProtocolError(marker)
        if sdk_error == "context":
            try:
                raise httpcore.LocalProtocolError(marker)
            except httpcore.LocalProtocolError:
                raise OpenAIError(marker) from None
        if sdk_error == "group":
            raise ExceptionGroup(marker, [ValueError(marker), httpx.LocalProtocolError(marker)])
        if sdk_error == "wrapped":
            try:
                raise httpcore.LocalProtocolError(marker)
            except httpcore.LocalProtocolError as transport:
                # The wrapper copies the transport text; only the chain links back to the type.
                raise OpenAIError(str(transport)) from None
        pytest.fail("Unexpected provider invocation")

    monkeypatch.setattr(litellm, "acompletion", dispatch)
    marker = uuid4().hex
    settings = _settings(tmp_path, composer_model=model, composer_advisor_model="test/advisor")
    key = "explicit" if explicit else None  # secret-scan: allow-this-line
    if name is None:
        key = marker + "é"  # secret-scan: allow-this-line
    else:
        monkeypatch.setenv(name, f"X-First: one\nX-Test: {marker}é" if name == "OPENAI_CUSTOM_HEADERS" else marker + "é")
    gateway = ProviderGateway(
        model=settings.composer_model,
        settings=settings,
        endpoint_base_url="https://example.test/v1" if explicit else None,
        endpoint_api_key=key,
    )
    engine, authority, service = _quota_service(tmp_path)
    session = authority.create_session_with_initial_fence(
        user_id="alice", title="Header admission", auth_provider_type="local", owner_instance_id="owner", lease_seconds=60
    )
    context = authority.acquire(
        session_id=session.id, operation_kind=SessionOperationKind.COMPOSE, owner_instance_id="owner", lease_seconds=60
    )
    recorder = BufferingRecorder()
    try:
        coordinator = RequiredWorkCoordinator(
            RequiredWorkAuthority(RequiredAuthorityKind.SYNCHRONOUS_COMPOSE, context, invocation_id=str(uuid4()))
        )
        owner = ProviderInvocationOwner(service=service, required_work=RequiredWorkBinding(coordinator, 0, 0, RequiredWorkRole.TURN))
        custody = owner.mint(ProviderInvocationFamily.PRIMARY)
        prompt = "Summarise these rows."
        with prompt_guard_user_scope(prompt), pytest.raises(Exception) as caught:
            if text_only:
                await gateway._call_text_llm_with_audit(
                    [UserMessage(prompt)],
                    timeout=settings.composer_timeout_seconds,
                    recorder=recorder,
                    provider_custody=custody,
                )
            else:
                await gateway._call_llm_with_audit(
                    [UserMessage(prompt)],
                    [{"type": "function", "function": {"name": "get_pipeline_state", "parameters": {"type": "object", "properties": {}}}}],
                    timeout=settings.composer_timeout_seconds,
                    recorder=recorder,
                    provider_custody=custody,
                )
        _assert_clean(caught.value, marker)
        assert entered is (sdk_error is not None)
        assert marker not in "".join(traceback.format_exception(caught.value))
        assert custody.attempt is None
        (call,) = recorder.llm_calls
        assert call.call_id and call.status is ComposerLLMCallStatus.API_ERROR
        if sdk_error is None:
            assert isinstance(caught.value, InvalidHTTPHeaderValue)
            if name is not None:
                from elspeth.core.provider_environment import ProviderEnvironmentHeaderError

                assert isinstance(caught.value, ProviderEnvironmentHeaderError)
                assert caught.value.header_name is None and caught.value.variable == name
            assert call.error_class == "InvalidHTTPHeaderValue"
            assert call.error_message == InvalidHTTPHeaderValue.message
            assert call.private_failure is None and call.private_request is None
        else:
            assert type(caught.value).__name__ == call.error_class == "ProviderTransportEncodingFailure"
            assert caught.value.args == ("Provider request encoding or framing failed.",)
            assert call.error_message == str(caught.value)
            assert call.private_request is not None and call.private_failure is not None
            assert marker not in call.private_failure.canonical
            graph = json.loads(call.private_failure.canonical)
            assert all(set(node) <= {"id", "class", "relation", "omitted_members"} for node in graph["nodes"])
            expected = "UnicodeEncodeError" if sdk_error == "unicode" else "LocalProtocolError"
            assert any(node["class"].endswith("." + expected) for node in graph["nodes"])
            relations = {"wrapped": "context", "context": "context", "cause": "cause", "group": "group_member", "argument": "argument"}
            if sdk_error in relations:
                assert relations[sdk_error] in {edge["relation"] for edge in graph["edges"]}
        assert marker not in repr(call.to_dict())
    finally:
        authority.release(context)
        engine.dispose()
    with closing(sqlite3.connect(tmp_path / "sessions.db")) as connection:
        stored = "\n".join(connection.iterdump())
    assert call.error_class is not None and call.error_class in stored
    assert "chat_messages" in stored and str(session.id) in stored and call.call_id in stored
    assert marker not in stored and marker.encode().hex().upper() not in stored


def _assert_provider_evidence_clean(marker: str, *artifacts: str) -> None:
    for artifact in artifacts:
        assert marker not in artifact
        assert marker.encode().hex() not in artifact.lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("byte", [0x01, 0x7F])
async def test_aiohttp_header_serialization_at_gateway(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    byte: int,
) -> None:
    import aiohttp
    from aiohttp import http_writer
    from aiohttp.client_proto import ResponseHandler

    from elspeth.contracts.http_header_values import is_httpx_header_value

    assert http_writer._serialize_headers is http_writer._c_serialize_headers
    marker = uuid4().hex
    value = f"{marker}{chr(byte)}end"
    assert is_httpx_header_value(value)
    received: list[str] = []

    # Provide the connection only. ClientRequest.send and the writer run unchanged.
    class LocalTransport(asyncio.Transport):
        def is_closing(self) -> bool:
            return False

        def close(self) -> None:
            pass

        def abort(self) -> None:
            pass

    async def connect(connector: aiohttp.TCPConnector, req: aiohttp.ClientRequest, *args: object, **kwargs: object) -> ResponseHandler:
        received.append(req.headers["X-Admission"])
        protocol = ResponseHandler(asyncio.get_running_loop())
        protocol.connection_made(LocalTransport())
        return protocol

    monkeypatch.setattr(aiohttp.TCPConnector, "_create_connection", connect)
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.delenv("DISABLE_AIOHTTP_TRANSPORT", raising=False)
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", f"X-Admission: {value}")
    caplog.set_level(logging.DEBUG)
    log_control = uuid4().hex
    logging.getLogger(__name__).debug("Header serialization control %s", log_control)
    settings = _settings(tmp_path, composer_model="openai/gpt-5-mini", composer_advisor_model="test/advisor")
    gateway = ProviderGateway(
        model=settings.composer_model,
        settings=settings,
        endpoint_base_url="http://127.0.0.1:1/v1",
        endpoint_api_key=uuid4().hex,
    )
    engine, authority, service = _quota_service(tmp_path)
    session = authority.create_session_with_initial_fence(
        user_id="alice", title="Header serialization", auth_provider_type="local", owner_instance_id="owner", lease_seconds=60
    )
    context = authority.acquire(
        session_id=session.id, operation_kind=SessionOperationKind.COMPOSE, owner_instance_id="owner", lease_seconds=60
    )
    recorder = BufferingRecorder()
    try:
        coordinator = RequiredWorkCoordinator(
            RequiredWorkAuthority(RequiredAuthorityKind.SYNCHRONOUS_COMPOSE, context, invocation_id=str(uuid4()))
        )
        owner = ProviderInvocationOwner(service=service, required_work=RequiredWorkBinding(coordinator, 0, 0, RequiredWorkRole.TURN))
        custody = owner.mint(ProviderInvocationFamily.PRIMARY)
        prompt = "Summarise these rows."
        with prompt_guard_user_scope(prompt), pytest.raises(ProviderTransportEncodingFailure) as caught:
            await gateway._call_text_llm_with_audit(
                [UserMessage(prompt)],
                timeout=settings.composer_timeout_seconds,
                recorder=recorder,
                provider_custody=custody,
            )
        assert received == [value]
        _assert_clean(caught.value, marker)
        assert custody.attempt is None
        (call,) = recorder.llm_calls
        assert call.status is ComposerLLMCallStatus.API_ERROR
        assert call.error_class == "ProviderTransportEncodingFailure"
        assert call.error_message == ProviderTransportEncodingFailure.message
        assert caught.value.args == (ProviderTransportEncodingFailure.message,)
        assert call.private_failure is not None and call.private_request is not None
        assert call.private_diagnostics == ()
        nodes = json.loads(call.private_failure.canonical)["nodes"]
        assert all(set(node) <= {"id", "class", "relation", "omitted_members"} for node in nodes)
        assert {"InternalServerError", "OpenAIError", "APIConnectionError", "ValueError"} <= {
            node["class"].rsplit(".", 1)[-1] for node in nodes
        }
    finally:
        authority.release(context)
        engine.dispose()
    with closing(sqlite3.connect(tmp_path / "sessions.db")) as connection:
        stored = "\n".join(connection.iterdump())
    assert call.call_id is not None and call.call_id in stored
    assert call.error_class is not None and call.error_class in stored
    output = capsys.readouterr()
    with pytest.raises(AssertionError):
        _assert_provider_evidence_clean(log_control, caplog.text)
    _assert_provider_evidence_clean(
        marker,
        repr(call.to_dict()),
        call.private_failure.canonical,
        repr(call.private_request.canonical),
        stored,
        "".join(traceback.format_exception(caught.value)),
        output.out,
        output.err,
        caplog.text,
        *(repr(vars(record)) for record in caplog.records),
    )
    for sample in (repr({"header": value}), f"logged {value}", value.encode().hex().upper()):
        with pytest.raises(AssertionError):
            _assert_provider_evidence_clean(marker, sample)


def test_provider_header_failure_is_recognised_by_type_only() -> None:
    from elspeth.web.composer.provider_gateway import _provider_header_failure

    text = "Illegal header value; 'ascii' codec can't encode; LocalProtocolError; UnicodeEncodeError"
    assert not _provider_header_failure(OpenAIError(text))
    assert not _provider_header_failure(ValueError(text))
    try:
        raise httpcore.LocalProtocolError("transport")
    except httpcore.LocalProtocolError as transport:
        wrapped = OpenAIError(str(transport))
        wrapped.__context__ = transport
    assert _provider_header_failure(wrapped)
    assert _provider_header_failure(OpenAIError(httpx.LocalProtocolError("transport")))


def test_transport_graph_keeps_only_types_and_relations() -> None:
    transport = httpcore.LocalProtocolError("private protocol detail")
    wrapper = RuntimeError("private wrapper detail", transport)
    wrapper.add_note("private note")
    wrapper.__cause__ = transport
    transport.__context__ = wrapper
    graph = json.loads(capture_failure_facts(wrapper, types_only=True).canonical)
    assert graph["nodes"] == [
        {"id": 0, "class": "builtins.RuntimeError", "relation": "exception"},
        {"id": 1, "class": "httpcore.LocalProtocolError", "relation": "cause"},
    ]
    assert graph["edges"] == [
        {"from": 0, "to": 1, "relation": "cause", "disposition": "captured"},
        {"from": 1, "to": 0, "relation": "context", "disposition": "cycle"},
        {"from": 0, "to": 1, "relation": "argument", "disposition": "shared"},
    ]
    assert graph["termination"] == "cycle"
    assert "private" not in json.dumps(graph)
