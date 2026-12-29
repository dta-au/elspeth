"""Parent-bound audit call session for replay and live verification."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from ipaddress import ip_address
from itertools import batched
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, cast
from urllib.parse import urlsplit

from elspeth.contracts.audit import call_has_limiter_outcome, decode_call_error, validate_call_admission_outcome
from elspeth.contracts.call_data import HTTPCallError
from elspeth.contracts.call_mode import (
    ArchivedCallRequestEvidence,
    ReplayCallEvidence,
    ReplaySSRFRequest,
    SourceCallParentIdentity,
    SourceRequestNotSentError,
    VerificationDecision,
)
from elspeth.contracts.enums import CallStatus, CallType, NodeType, RunMode
from elspeth.contracts.errors import AuditIntegrityError, LimiterWaitExceeded, VerificationMismatchError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.http_header_values import InvalidHTTPHeaderValue
from elspeth.contracts.json_parser import parse_json_strict
from elspeth.contracts.payload_dependencies import PublishedRef
from elspeth.contracts.row_data import CallDataResult, CallDataState
from elspeth.contracts.token_usage import UNKNOWN_TOKEN_USAGE, TokenUsage
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.landscape.execution.operation_payloads import hold_operation_input
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.replay_payload_store import (
    SOURCE_PAGE,
    published_call_refs,
    require_call_payload,
    require_published_ref,
    source_page,
)
from elspeth.core.security.web import SSRFBlockedError, parse_http_target
from elspeth.engine.orchestrator.source_read_verification import canonical_source_read_response, source_read_verification_policy

if TYPE_CHECKING:
    from pydantic import JsonValue

    from elspeth.contracts import SourceProtocol
    from elspeth.contracts.audit import Call, NodeState
    from elspeth.contracts.coordination import CoordinationToken
    from elspeth.core.landscape.factory import RecorderFactory


_FINGERPRINTED_AUTH = re.compile(r"<fingerprint:[0-9a-f]{64}>\Z")


def _retained_error_evidence(call: Call) -> dict[str, JsonValue] | None:
    if call.error_json is None:
        if call.status is CallStatus.ERROR:
            raise AuditIntegrityError(f"Source error call {call.call_id} has no reconstructable error evidence")
        return None
    try:
        return decode_call_error(call.error_json)
    except AuditIntegrityError as exc:
        raise AuditIntegrityError(f"Source call {call.call_id} error evidence is malformed") from exc


def _verification_response(call_type: CallType, response: Mapping[str, Any] | None, *, chat_completion_request: bool = False) -> object:
    """Compare stable response evidence while preserving full raw audit payloads."""
    if response is None:
        return None
    comparable = deep_thaw(response)
    if call_type is CallType.LLM:
        raw = comparable["raw_response"] if "raw_response" in comparable else None
        if type(raw) is dict:
            for key in ("id", "created"):
                if key in raw:
                    del raw[key]
    if call_type in (CallType.HTTP, CallType.HTTP_REDIRECT):
        body = comparable["body"] if "body" in comparable else None
        chat_completion = (
            chat_completion_request
            and call_type is CallType.HTTP
            and type(body) is dict
            and "choices" in body
            and type(body["choices"]) is list
        )
        excluded_headers = {"date", "content-length"} if chat_completion else {"date"}
        headers = comparable["headers"] if "headers" in comparable else None
        if type(headers) is dict:
            comparable["headers"] = {name: value for name, value in headers.items() if name.lower() not in excluded_headers}
        transport = comparable["transport"] if "transport" in comparable else None
        if call_type is CallType.HTTP and type(transport) is dict and "redirect_hops" in transport:
            # The parent retains each response as well as the separate hop
            # record. Apply the same Date policy in both copies.
            hops = transport["redirect_hops"]
            if type(hops) is list:
                for hop in hops:
                    if type(hop) is dict and "response" in hop and type(hop["response"]) is dict:
                        hop["response"] = _verification_response(CallType.HTTP_REDIRECT, hop["response"])
        if type(transport) is dict and "headers" in transport and type(transport["headers"]) is list:
            transport["headers"] = [
                pair
                for pair in transport["headers"]
                if type(pair) is not list or len(pair) != 2 or type(pair[0]) is not str or pair[0].lower() not in excluded_headers
            ]
        if chat_completion and type(body) is dict:
            for key in ("id", "created"):
                if key in body:
                    del body[key]
            if "body_size" in comparable:
                del comparable["body_size"]
            if type(transport) is dict and "body_b64" in transport:
                del transport["body_b64"]
    return comparable


def _require_archived_dns_pin(data: Mapping[str, Any]) -> None:
    resolved_ip = data["resolved_ip"] if "resolved_ip" in data else None
    if type(resolved_ip) is not str or not resolved_ip:
        raise AuditIntegrityError("Source HTTP request lacks an archived DNS pin")
    try:
        ip_address(resolved_ip)
    except ValueError as exc:
        raise AuditIntegrityError("Source HTTP request has an invalid archived DNS pin") from exc


_RefusalKind = Literal["limiter", "header"]


def _mi_non_auth_request(data: Mapping[str, Any], *, before_dns: bool, refusal: _RefusalKind | None = None) -> dict[str, object]:
    """Preserve every HTTP request field except the rotating MI fingerprint."""
    raw_headers = data["headers"] if "headers" in data else None
    if type(raw_headers) not in (dict, MappingProxyType):
        raise AuditIntegrityError("Managed-identity HTTP request has no structured headers")
    raw_headers = cast("Mapping[str, object]", raw_headers)
    auth_names = [name for name in raw_headers if type(name) is str and name.lower() == "authorization"]
    if len(auth_names) > 1:
        raise AuditIntegrityError("Managed-identity HTTP request has ambiguous Authorization headers")
    if refusal is not None and "resolved_ip" in data:
        raise AuditIntegrityError("A refused operation HTTP request cannot contain a DNS pin")
    if refusal == "limiter" and auth_names:
        raise AuditIntegrityError("A pre-token limiter refusal cannot contain dispatch headers")
    # A rejected credential has no fingerprint. A final header check may
    # occur after authentication, in which case the fingerprint is mandatory.
    if not before_dns and (refusal is None or auth_names):
        fingerprint = raw_headers[auth_names[0]] if len(auth_names) == 1 else None
        if type(fingerprint) is not str:
            raise AuditIntegrityError("Managed-identity HTTP request lacks fingerprinted Authorization")
        if _FINGERPRINTED_AUTH.fullmatch(fingerprint) is None:
            raise AuditIntegrityError("Managed-identity HTTP Authorization is not a fingerprint")
    comparison = {key: deep_thaw(value) for key, value in data.items()}
    comparison["headers"] = {name: value for name, value in raw_headers.items() if name not in auth_names}
    if before_dns and "resolved_ip" in comparison:
        del comparison["resolved_ip"]
    return comparison


class AuditedCallModeSession:
    """One run's source-call authority, with no transport of its own.

    An adapter must record each replayed call with ``source_call_id`` returned
    here. In verify mode it first records the live call, then persists the
    comparison verdict through ``verify_call``. A missing or incomplete source
    call never becomes permission to dispatch a live replay call.
    """

    def __init__(
        self,
        factory: RecorderFactory,
        *,
        current_run_id: str,
        source_run_id: str,
        mode: RunMode,
        coordination_token: CoordinationToken,
    ) -> None:
        if mode is RunMode.LIVE:
            raise ValueError("A call-mode session requires replay or verify mode")
        self._factory = factory
        self._current_run_id = current_run_id
        self._source_run_id = source_run_id
        self._mode = mode
        if coordination_token.run_id != current_run_id:
            raise AuditIntegrityError("Call session token does not belong to the current run")
        self._coordination_token = coordination_token
        self._consumed: set[str] = set()
        self._failed_decisions: set[str] = set()
        self._row_mismatches: set[str] = set()
        self._differing_rows: set[str] = set()
        self._verify_admissions: dict[tuple[CallType, str | None, str | None, int | None], str] = {}
        self._mi_verify_admissions: dict[tuple[CallType, str | None, str | None, int], str | None] = {}
        self._unsent_calls: dict[str, _RefusalKind] = {}
        self._mi_preflights: dict[tuple[str | None, str | None, str], str] = {}
        self._operation_mi_preflights: dict[tuple[str, str], str] = {}
        self._source_read_scopes: dict[str, int] = {}
        self._proven: dict[str, tuple[PublishedRef, ...]] = {}
        self._required = self._preflight_source_calls()

    @property
    def mode(self) -> RunMode:
        return self._mode

    @property
    def source_run_id(self) -> str:
        return self._source_run_id

    def _require_call_payload(self, call: Call, *, response: bool) -> None:
        """Reuse the exact archived fields proven at preflight. Each read still
        checks the run's registration, current policy and file integrity.
        """
        store = self._factory.payload_store
        if isinstance(store, RunPayloadStore) and not (
            call.call_id in self._proven and self._proven[call.call_id] == published_call_refs(call, request=True, response=True)
        ):
            require_call_payload(store, self._source_run_id, call, response=response)

    def _archived_request(self, call: Call) -> CallDataResult:
        self._require_call_payload(call, response=False)
        return self._factory.execution.get_call_request_data(call.call_id)

    def _archived_response(self, call: Call) -> CallDataResult:
        self._require_call_payload(call, response=True)
        return self._factory.execution.get_call_response_data(call.call_id)

    def _require_source_policy_operation(self, operation_id: str, *, run_id: str, node_id: str | None = None) -> None:
        operation = self._factory.execution.get_operation(operation_id)
        if operation is None or operation.run_id != run_id or operation.operation_type != "source_load":
            raise AuditIntegrityError("Canonical source read policy operation identity differs")
        if node_id is not None and operation.node_id != node_id:
            raise AuditIntegrityError("Canonical source read policy node identity differs")
        node = self._factory.data_flow.get_node(operation.node_id, run_id)
        if node is None or node.node_type is not NodeType.SOURCE or node.plugin_name != "power_automate":
            raise AuditIntegrityError("Canonical source read policy requires a reviewed source node")
        if operation.input_data_ref is None or operation.input_data_hash is None or self._factory.payload_store is None:
            raise AuditIntegrityError("Canonical source read policy operation evidence is unavailable")
        store = self._factory.payload_store
        if isinstance(store, RunPayloadStore):
            if operation.input_data_ref != operation.input_data_hash:
                raise AuditIntegrityError("Canonical source read policy operation reference differs")
            if run_id == self._source_run_id:
                require_published_ref(
                    store,
                    source_run_id=run_id,
                    owner_table="operations",
                    owner_key=operation_id,
                    field_name="input_data_ref",
                    ref=operation.input_data_ref,
                )
            elif store.authority.active_run:
                # A resumed leader did not store the current operation's input.
                hold_operation_input(store, operation_id=operation_id, ref=operation.input_data_ref)
        content = store.retrieve_bounded(operation.input_data_ref, max_bytes=4096)
        if content is None:
            raise AuditIntegrityError("Canonical source read policy operation evidence is unavailable")
        try:
            metadata, error = parse_json_strict(content.decode("utf-8"))
            if error is not None:
                raise ValueError("invalid metadata")
            metadata_hash = stable_hash(metadata)
        except (ValueError, TypeError, UnicodeError, RecursionError):
            raise AuditIntegrityError("Canonical source read policy operation evidence is invalid") from None
        if (
            type(metadata) is not dict
            or metadata_hash != operation.input_data_hash
            or "source_plugin" not in metadata
            or metadata["source_plugin"] != "power_automate"
            or "source_read_verification_policy" not in metadata
            or metadata["source_read_verification_policy"] != "power-automate-canonical-json-v1"
        ):
            raise AuditIntegrityError("Canonical source read policy operation evidence differs")

    @contextmanager
    def source_read_scope(self, *, source: SourceProtocol, current_operation_id: str) -> Iterator[None]:
        """Bind the fixed response policy to this reviewed source and operation."""
        if self._mode is not RunMode.VERIFY or source_read_verification_policy(source) is None:
            raise AuditIntegrityError("Canonical source verification requires the reviewed builtin source in verify mode")
        if source.node_id is None:
            raise AuditIntegrityError("Canonical source node identity is unassigned")
        self._require_source_policy_operation(current_operation_id, run_id=self._current_run_id, node_id=source.node_id)
        if current_operation_id in self._source_read_scopes:
            raise AuditIntegrityError("Canonical source read policy scope is already active")
        bound = source.config["max_response_body_bytes"] if "max_response_body_bytes" in source.config else 4194304
        if type(bound) is not int or bound <= 0:
            raise AuditIntegrityError("Canonical source read policy response bound is invalid")
        calls = self._factory.execution.list_source_calls_for_current_parent(
            source_run_id=self._source_run_id,
            call_type=CallType.HTTP,
            current_state_id=None,
            current_operation_id=current_operation_id,
        )
        if not calls:
            raise AuditIntegrityError("Canonical source read policy has no archived source reads")
        for call in calls:
            if call.operation_id is None or call.state_id is not None or call.call_id not in self._required:
                raise AuditIntegrityError("Canonical source read policy call parent differs")
            self._require_source_policy_operation(call.operation_id, run_id=self._source_run_id)
            request = self._archived_request(call)
            if request.state is not CallDataState.AVAILABLE or request.data is None or not self._is_source_read(request.data):
                raise AuditIntegrityError("Canonical source read policy requires exact source reads")
            response = self._archived_response(call)
            if response.state is not CallDataState.AVAILABLE:
                raise AuditIntegrityError("Invalid canonical source response archive")
            canonical_source_read_response(response.data, max_body_bytes=bound)
        self._source_read_scopes[current_operation_id] = bound
        try:
            yield
            if {call.call_id for call in calls} - self._consumed:
                raise AuditIntegrityError("Canonical verification has unconsumed source reads")
            if self._failed_decisions:
                raise VerificationMismatchError("Canonical source read results differ from audited run")
        finally:
            del self._source_read_scopes[current_operation_id]

    @staticmethod
    def _is_source_read(request: Mapping[str, Any]) -> bool:
        body = request["json"] if "json" in request else None
        return (
            "method" in request
            and request["method"] == "POST"
            and isinstance(body, Mapping)
            and "protocol" in body
            and body["protocol"] == "elspeth.power-automate.v1"
            and "operation" in body
            and body["operation"] == "read"
            and "hop_number" not in request
            and "redirect_from" not in request
        )

    def _preflight_source_calls(self) -> frozenset[str]:
        """Reject incomplete call archives before any plugin lifecycle hook."""
        calls = self._factory.query.get_all_calls_for_run(self._source_run_id)
        calls.extend(self._factory.execution.get_all_operation_calls_for_run(self._source_run_id))
        store = self._factory.payload_store
        # Only the last claim at a node, and the last start's check of a service, did the work that this run repeats.
        superseded = self._factory.execution.superseded_call_ids(run_id=self._source_run_id)
        required: list[Call] = []
        for call in calls:
            if call.call_id in superseded:
                continue
            if call.operation_id is not None:
                operation = self._factory.execution.get_operation(call.operation_id)
                if operation is None:
                    raise AuditIntegrityError(f"Source operation for call {call.call_id} disappeared")
                if operation.operation_type != "runtime_preflight" and not (
                    self._mode is RunMode.VERIFY and operation.operation_type == "source_load"
                ):
                    continue
            if call.status is CallStatus.SENT:
                raise AuditIntegrityError(f"Source call {call.call_id} is unsettled")
            required.append(call)
        # Each call has at most two archives.
        for page in batched(required, SOURCE_PAGE // 2, strict=False):
            archives: dict[str, tuple[PublishedRef, ...]] = {}
            if isinstance(store, RunPayloadStore):
                archives = {call.call_id: published_call_refs(call, request=True, response=True) for call in page}
            refs = [ref for named in archives.values() for ref in named]
            with source_page(store, source_run_id=self._source_run_id, owner_table="calls", refs=refs):
                for call in page:
                    request = self._factory.execution.get_call_request_data(call.call_id)
                    if request.state is not CallDataState.AVAILABLE:
                        raise AuditIntegrityError(f"Source call {call.call_id} has no complete request archive")
                    response = self._factory.execution.get_call_response_data(call.call_id)
                    if call.status is CallStatus.SUCCESS and response.state is not CallDataState.AVAILABLE:
                        raise AuditIntegrityError(f"Source call {call.call_id} has no complete response archive")
                    if call.status is CallStatus.ERROR and response.state not in (CallDataState.AVAILABLE, CallDataState.NEVER_STORED):
                        raise AuditIntegrityError(f"Source error call {call.call_id} has incomplete response archive")
                    parsed_error = _retained_error_evidence(call)
                    header_refused = (
                        parsed_error is not None
                        and call.call_type is CallType.HTTP
                        and call.operation_id is not None
                        and "type" in parsed_error
                        and parsed_error["type"] == InvalidHTTPHeaderValue.code
                    )
                    if parsed_error is not None and (header_refused or call_has_limiter_outcome(parsed_error)):
                        unsent = validate_call_admission_outcome(
                            call_type=call.call_type,
                            status=call.status,
                            error_data=parsed_error,
                            latency_ms=call.latency_ms,
                            limiter_wait_ms=call.limiter_wait_ms,
                            has_response=response.state is not CallDataState.NEVER_STORED,
                            has_provider_usage=call.call_type is CallType.LLM
                            and any(
                                value is not None
                                for value in (
                                    call.prompt_tokens,
                                    call.completion_tokens,
                                    call.cached_prompt_tokens,
                                    call.reasoning_tokens,
                                    call.returned_model,
                                )
                            ),
                        )
                        if parsed_error["type"] == "InterruptedError":
                            raise AuditIntegrityError(f"Source call {call.call_id} was interrupted during a limiter wait")
                        # Some SDKs have local response metadata (for example zero
                        # attempts). Only an absent response can be a pre-token read.
                        if unsent and response.state is CallDataState.NEVER_STORED:
                            self._unsent_calls[call.call_id] = "header" if header_refused else "limiter"
                    if (
                        parsed_error is not None
                        and call.status is CallStatus.ERROR
                        and call.call_type is CallType.LLM
                        and call.call_id not in self._unsent_calls
                        and (
                            "category" not in parsed_error
                            or type(parsed_error["category"]) is not str
                            or parsed_error["category"]
                            not in {
                                "rate_limit",
                                "content_policy",
                                "context_length",
                                "server",
                                "network",
                                "client",
                                "unknown",
                                "response_processing",
                            }
                        )
                    ):
                        raise AuditIntegrityError(f"Source LLM error call {call.call_id} lacks owned error category")
            self._proven.update(archives)
        return frozenset(call.call_id for call in required)

    def _source_call(
        self,
        *,
        call_type: CallType,
        request_data: Mapping[str, Any],
        current_state_id: str | None,
        current_operation_id: str | None,
        current_call_index: int,
    ) -> Call:
        call = self._factory.execution.find_call_for_current_parent(
            source_run_id=self._source_run_id,
            call_type=call_type,
            request_hash=stable_hash(request_data),
            current_state_id=current_state_id,
            current_operation_id=current_operation_id,
            current_call_index=current_call_index,
        )
        if call is None:
            raise AuditIntegrityError(f"No exact source {call_type.value} call at parent-local index {current_call_index}")
        if call.call_id in self._consumed:
            raise AuditIntegrityError(f"Source call {call.call_id} was already consumed")
        return call

    def replay_call(
        self,
        *,
        call_type: CallType,
        request_data: Mapping[str, Any],
        current_state_id: str | None,
        current_operation_id: str | None,
        current_call_index: int,
    ) -> ReplayCallEvidence:
        if self._mode is not RunMode.REPLAY:
            raise AuditIntegrityError("Replay call requested outside replay mode")
        call = self._source_call(
            call_type=call_type,
            request_data=request_data,
            current_state_id=current_state_id,
            current_operation_id=current_operation_id,
            current_call_index=current_call_index,
        )
        response = self._archived_response(call)
        if call.status is CallStatus.SUCCESS and response.state is not CallDataState.AVAILABLE:
            raise AuditIntegrityError(f"Source call {call.call_id} has no complete retained response")
        if call.status is CallStatus.ERROR and response.state not in (CallDataState.AVAILABLE, CallDataState.NEVER_STORED):
            raise AuditIntegrityError(f"Source error call {call.call_id} has incomplete retained response")
        error_data = _retained_error_evidence(call)
        usage = UNKNOWN_TOKEN_USAGE
        if call_type is CallType.LLM:
            usage = TokenUsage(
                prompt_tokens=call.prompt_tokens,
                completion_tokens=call.completion_tokens,
                cached_prompt_tokens=call.cached_prompt_tokens,
                reasoning_tokens=call.reasoning_tokens,
            )
        evidence = ReplayCallEvidence(
            source_call_id=call.call_id,
            status=call.status,
            response_data=response.data,
            error_data=error_data,
            latency_ms=call.latency_ms,
            limiter_wait_ms=call.limiter_wait_ms,
            token_usage=usage,
        )
        self._consumed.add(call.call_id)
        return evidence

    def replay_ssrf_request(
        self,
        *,
        original_url: str,
        audited_url: str | None = None,
        call_type: CallType,
        current_state_id: str | None,
        current_operation_id: str | None,
    ) -> ReplaySSRFRequest:
        if self._mode not in (RunMode.REPLAY, RunMode.VERIFY):
            raise AuditIntegrityError("Archived DNS pin requires replay or verify mode")
        matches: set[str] = set()
        expected_url = audited_url if audited_url is not None else original_url
        calls = self._factory.execution.list_source_calls_for_current_parent(
            source_run_id=self._source_run_id,
            call_type=call_type,
            current_state_id=current_state_id,
            current_operation_id=current_operation_id,
        )
        for call in calls:
            request = self._archived_request(call)
            if request.state is not CallDataState.AVAILABLE or request.data is None:
                raise AuditIntegrityError(f"Source call {call.call_id} has no retained request for DNS replay")
            if (
                "url" in request.data
                and request.data["url"] == expected_url
                and ("hop_number" not in request.data or request.data["hop_number"] is None)
            ):
                pin = request.data["resolved_ip"] if "resolved_ip" in request.data else None
                if type(pin) is not str or not pin:
                    raise AuditIntegrityError(f"Source call {call.call_id} lacks a DNS pin")
                matches.add(pin)
        if not matches:
            raise self._missing_request("Archived DNS pin is missing", current_state_id=current_state_id, recorded_calls=len(calls))
        if len(matches) != 1:
            raise AuditIntegrityError("Archived DNS pin is ambiguous")
        try:
            target = parse_http_target(original_url)
        except SSRFBlockedError as exc:
            raise AuditIntegrityError(f"Archived DNS URL is invalid ({exc.kind})") from exc
        return ReplaySSRFRequest(
            original_url=original_url,
            resolved_ip=next(iter(matches)),
            host_header=target.host_header,
            port=target.port,
            path=target.path,
            scheme=target.scheme,
            bare_hostname=target.hostname,
        )

    def source_parent_identity(
        self,
        *,
        call_type: CallType,
        current_state_id: str | None,
        current_operation_id: str | None,
    ) -> SourceCallParentIdentity:
        calls = self._factory.execution.list_source_calls_for_current_parent(
            source_run_id=self._source_run_id,
            call_type=call_type,
            current_state_id=current_state_id,
            current_operation_id=current_operation_id,
        )
        parents = {(call.state_id, call.operation_id) for call in calls}
        if len(parents) != 1:
            raise AuditIntegrityError("Source call parent is missing or ambiguous")
        source_state_id, source_operation_id = next(iter(parents))
        if source_state_id is not None:
            state = self._factory.execution.get_node_state(source_state_id)
            if state is None:
                raise AuditIntegrityError("Source call state disappeared")
            return SourceCallParentIdentity(
                source_run_id=self._source_run_id,
                source_node_id=state.node_id,
                source_state_id=source_state_id,
                source_operation_id=None,
                source_token_id=state.token_id,
            )
        if source_operation_id is None:
            raise AuditIntegrityError("Source call has no operation parent")
        operation = self._factory.execution.get_operation(source_operation_id)
        if operation is None:
            raise AuditIntegrityError("Source call operation disappeared")
        return SourceCallParentIdentity(
            source_run_id=self._source_run_id,
            source_node_id=operation.node_id,
            source_state_id=None,
            source_operation_id=source_operation_id,
            source_token_id=None,
        )

    def _missing_request(self, message: str, *, current_state_id: str | None, recorded_calls: int) -> AuditIntegrityError:
        """Give the caller the source row, which may have recorded why it sent nothing."""
        if current_state_id is None:
            return AuditIntegrityError(message)
        return SourceRequestNotSentError(
            message, mode=self._mode, state=self.source_node_state(current_state_id=current_state_id), recorded_calls=recorded_calls
        )

    def source_node_state(self, *, current_state_id: str) -> NodeState:
        """Read a replay or verify row's source state without consulting its calls."""
        source_state_id = self._factory.execution.source_state_id_for_current_state(
            source_run_id=self._source_run_id, current_state_id=current_state_id
        )
        state = self._factory.execution.get_node_state(source_state_id)
        if state is None:
            raise AuditIntegrityError("Matched source row state disappeared")
        return state

    def source_call_count(self, *, call_type: CallType, current_state_id: str) -> int:
        calls = self._factory.execution.list_source_calls_for_current_parent(
            source_run_id=self._source_run_id, call_type=call_type, current_state_id=current_state_id, current_operation_id=None
        )
        return len(calls)

    def source_call_ids(self, *, call_type: CallType, current_state_id: str) -> tuple[str, ...]:
        calls = self._factory.execution.list_source_calls_for_current_parent(
            source_run_id=self._source_run_id, call_type=call_type, current_state_id=current_state_id, current_operation_id=None
        )
        return tuple(call.call_id for call in calls)

    def source_call_repeated(self, source_call_id: str) -> bool:
        return source_call_id in self._consumed

    def row_has_mismatch(self, *, current_state_id: str) -> bool:
        return current_state_id in self._differing_rows or current_state_id in self._row_mismatches

    def record_row_mismatch(self, *, current_state_id: str) -> None:
        if self._mode is not RunMode.VERIFY:
            raise AuditIntegrityError("A row mismatch requires verify mode")
        # Both runs keep the row's node state, which holds the two outcomes.
        # A verify run cannot be resumed, so this count lives as long as the run.
        self._row_mismatches.add(current_state_id)

    def archived_call_request(
        self,
        *,
        call_type: CallType,
        current_state_id: str | None,
        current_operation_id: str | None,
        current_call_index: int,
    ) -> ArchivedCallRequestEvidence:
        call = self._factory.execution.find_call_for_current_parent(
            source_run_id=self._source_run_id,
            call_type=call_type,
            request_hash=None,
            current_state_id=current_state_id,
            current_operation_id=current_operation_id,
            current_call_index=current_call_index,
        )
        if call is None:
            raise AuditIntegrityError("Exact source request is missing")
        request = self._archived_request(call)
        if request.state is not CallDataState.AVAILABLE or request.data is None:
            raise AuditIntegrityError(f"Source request {call.call_id} is unavailable")
        return ArchivedCallRequestEvidence(source_call_id=call.call_id, request_data=request.data)

    def has_source_call(
        self,
        *,
        call_type: CallType,
        request_data: Mapping[str, Any],
        current_state_id: str | None,
        current_operation_id: str | None,
        current_call_index: int,
    ) -> bool:
        if self._mode not in (RunMode.REPLAY, RunMode.VERIFY):
            raise AuditIntegrityError("Source call existence requires replay or verify mode")
        call = self._factory.execution.find_call_for_current_parent(
            source_run_id=self._source_run_id,
            call_type=call_type,
            request_hash=stable_hash(request_data),
            current_state_id=current_state_id,
            current_operation_id=current_operation_id,
            current_call_index=current_call_index,
        )
        return call is not None

    def admit_verify_call(
        self,
        *,
        call_type: CallType,
        request_data: Mapping[str, Any],
        current_state_id: str | None,
        current_operation_id: str | None,
        current_call_index: int | None,
    ) -> str:
        if self._mode is not RunMode.VERIFY:
            raise AuditIntegrityError("Verification admission requested outside verify mode")
        if current_call_index is None:
            request_hash = stable_hash(request_data)
            admitted_ids = set(self._verify_admissions.values())
            candidates = [
                candidate
                for candidate in self._factory.execution.list_source_calls_for_current_parent(
                    source_run_id=self._source_run_id,
                    call_type=call_type,
                    current_state_id=current_state_id,
                    current_operation_id=current_operation_id,
                )
                if candidate.request_hash == request_hash
                and candidate.call_id not in self._consumed
                and candidate.call_id not in admitted_ids
            ]
            if len(candidates) != 1:
                raise AuditIntegrityError("Verification source request is missing or ambiguous before live dispatch")
            call = candidates[0]
        else:
            call = self._source_call(
                call_type=call_type,
                request_data=request_data,
                current_state_id=current_state_id,
                current_operation_id=current_operation_id,
                current_call_index=current_call_index,
            )
        key = (call_type, current_state_id, current_operation_id, current_call_index)
        if key in self._verify_admissions:
            raise AuditIntegrityError("Verification call was already admitted")
        self._verify_admissions[key] = call.call_id
        return call.call_id

    def preflight_verify_request(
        self,
        *,
        call_type: CallType,
        request_data: Mapping[str, Any],
        current_state_id: str | None,
        current_operation_id: str | None,
    ) -> str:
        """Check the semantic request before its nested transport allocates an index."""
        if self._mode is not RunMode.VERIFY:
            raise AuditIntegrityError("Verification preflight requested outside verify mode")
        request_hash = stable_hash(request_data)
        candidates = [
            call
            for call in self._factory.execution.list_source_calls_for_current_parent(
                source_run_id=self._source_run_id,
                call_type=call_type,
                current_state_id=current_state_id,
                current_operation_id=current_operation_id,
            )
            if call.call_id not in self._consumed
        ]
        if call_type is CallType.LLM:
            # Generation retries can have identical requests. The recorded parent-local
            # order distinguishes attempts, including intervening HTTP calls. Never
            # search ahead past a different request or choose between source parents.
            parents = {(call.state_id, call.operation_id) for call in candidates}
            indices = {call.call_index for call in candidates}
            if len(parents) != 1 or len(indices) != len(candidates):
                raise AuditIntegrityError("Verification source request is missing or ambiguous before nested transport")
            candidates = [min(candidates, key=lambda call: call.call_index)]
        matches = [call for call in candidates if call.request_hash == request_hash]
        if len(matches) != 1:
            raise AuditIntegrityError("Verification source request is missing or ambiguous before nested transport")
        candidate = matches[0]
        archived = self._archived_request(candidate)
        if archived.state is not CallDataState.AVAILABLE or archived.data is None:
            raise AuditIntegrityError("Verification source request payload is unavailable before nested transport")
        if stable_hash(archived.data) != request_hash:
            raise AuditIntegrityError("Verification source request payload disagrees with current request")
        return candidate.call_id

    def preflight_verify_http_managed_identity(
        self,
        *,
        request_data: Mapping[str, Any],
        current_state_id: str | None,
        current_operation_id: str | None,
    ) -> ArchivedCallRequestEvidence:
        if self._mode is not RunMode.VERIFY:
            raise AuditIntegrityError("Managed-identity HTTP preflight requires verify mode")
        url = request_data["url"] if "url" in request_data else None
        if type(url) is not str or not url.strip():
            raise AuditIntegrityError("Managed-identity HTTP preflight requires a URL")
        current = _mi_non_auth_request(request_data, before_dns=True)
        candidates: list[ArchivedCallRequestEvidence] = []
        calls = self._factory.execution.list_source_calls_for_current_parent(
            source_run_id=self._source_run_id,
            call_type=CallType.HTTP,
            current_state_id=current_state_id,
            current_operation_id=current_operation_id,
        )
        for call in calls:
            archived = self._archived_request(call)
            if archived.state is not CallDataState.AVAILABLE or archived.data is None:
                raise AuditIntegrityError(f"Source HTTP request {call.call_id} is unavailable")
            _require_archived_dns_pin(archived.data)
            source = _mi_non_auth_request(archived.data, before_dns=False)
            del source["resolved_ip"]
            if source == current:
                candidates.append(ArchivedCallRequestEvidence(source_call_id=call.call_id, request_data=archived.data))
        if not candidates:
            raise self._missing_request(
                "Managed-identity source request is missing before token acquisition",
                current_state_id=current_state_id,
                recorded_calls=len(calls),
            )
        if len(candidates) != 1:
            raise AuditIntegrityError("Managed-identity source request is ambiguous before token acquisition")
        self._mi_preflights[(current_state_id, current_operation_id, url)] = candidates[0].source_call_id
        return candidates[0]

    def preflight_verify_http_request(
        self,
        *,
        request_data: Mapping[str, Any],
        current_state_id: str | None,
        current_operation_id: str | None,
    ) -> ArchivedCallRequestEvidence:
        if self._mode is not RunMode.VERIFY:
            raise AuditIntegrityError("HTTP preflight requires verify mode")
        current = {key: deep_thaw(value) for key, value in request_data.items()}
        if "resolved_ip" in current:
            del current["resolved_ip"]
        candidates: list[ArchivedCallRequestEvidence] = []
        calls = self._factory.execution.list_source_calls_for_current_parent(
            source_run_id=self._source_run_id,
            call_type=CallType.HTTP,
            current_state_id=current_state_id,
            current_operation_id=current_operation_id,
        )
        for call in calls:
            archived = self._archived_request(call)
            if archived.state is not CallDataState.AVAILABLE or archived.data is None:
                raise AuditIntegrityError(f"Source HTTP request {call.call_id} is unavailable")
            _require_archived_dns_pin(archived.data)
            source = {key: deep_thaw(value) for key, value in archived.data.items()}
            del source["resolved_ip"]
            if source == current:
                candidates.append(ArchivedCallRequestEvidence(source_call_id=call.call_id, request_data=archived.data))
        if not candidates:
            raise self._missing_request(
                "HTTP source request is missing before DNS", current_state_id=current_state_id, recorded_calls=len(calls)
            )
        if len(candidates) != 1:
            raise AuditIntegrityError("HTTP source request is ambiguous before DNS")
        return candidates[0]

    def admit_verify_http_managed_identity(
        self,
        *,
        request_data: Mapping[str, Any],
        current_state_id: str | None,
        current_operation_id: str | None,
        current_call_index: int,
        source_call_id: str,
    ) -> str:
        if self._mode is not RunMode.VERIFY:
            raise AuditIntegrityError("Managed-identity HTTP admission requires verify mode")
        source = self.archived_call_request(
            call_type=CallType.HTTP,
            current_state_id=current_state_id,
            current_operation_id=current_operation_id,
            current_call_index=current_call_index,
        )
        if source.source_call_id != source_call_id:
            raise AuditIntegrityError("Managed-identity source call changed after preflight")
        url = request_data["url"] if "url" in request_data else None
        preflight_key = (current_state_id, current_operation_id, url)
        if type(url) is not str or preflight_key not in self._mi_preflights or self._mi_preflights.pop(preflight_key) != source_call_id:
            raise AuditIntegrityError("Managed-identity HTTP call has no pre-token source admission")
        if _mi_non_auth_request(source.request_data, before_dns=False) != _mi_non_auth_request(request_data, before_dns=False):
            raise AuditIntegrityError("Managed-identity HTTP non-auth request fields differ")
        key = (CallType.HTTP, current_state_id, current_operation_id, current_call_index)
        if key in self._verify_admissions:
            raise AuditIntegrityError("Managed-identity HTTP call was already admitted")
        self._verify_admissions[key] = source_call_id
        self._mi_verify_admissions[key] = None
        return source_call_id

    def _archived_refusal(self, call_id: str) -> _RefusalKind | None:
        return self._unsent_calls[call_id] if call_id in self._unsent_calls else None

    def preflight_verify_operation_http_managed_identity(
        self,
        *,
        request_data: Mapping[str, Any],
        current_operation_id: str,
    ) -> ArchivedCallRequestEvidence:
        if self._mode is not RunMode.VERIFY:
            raise AuditIntegrityError("Operation HTTP managed-identity preflight requires verify mode")
        url = request_data["url"] if "url" in request_data else None
        if type(url) is not str or not url.strip():
            raise AuditIntegrityError("Operation HTTP managed-identity preflight requires a URL")
        current = _mi_non_auth_request(request_data, before_dns=True)
        calls = self._factory.execution.list_source_calls_for_current_parent(
            source_run_id=self._source_run_id,
            call_type=CallType.HTTP,
            current_state_id=None,
            current_operation_id=current_operation_id,
        )
        # Dataverse records each throttled GET before resending the same request.
        # Its operation-local indices order those attempts, even when other call
        # types occupy intervening indices. Never choose between operations.
        parents = {call.operation_id for call in calls}
        missing = "Operation HTTP managed-identity request is missing or ambiguous before token acquisition"
        if (
            len(parents) != 1
            or None in parents
            or len({call.call_index for call in calls}) != len(calls)
            or len({call.call_id for call in calls}) != len(calls)
        ):
            raise AuditIntegrityError(missing)

        candidate: ArchivedCallRequestEvidence | None = None
        for call in sorted(calls, key=lambda item: item.call_index):
            archived = self._archived_request(call)
            if archived.state is not CallDataState.AVAILABLE or archived.data is None:
                raise AuditIntegrityError(f"Source operation HTTP request {call.call_id} is unavailable")
            if "resolved_ip" in archived.data:
                raise AuditIntegrityError("Source operation HTTP managed-identity request has unexpected DNS pin")
            source = _mi_non_auth_request(archived.data, before_dns=False, refusal=self._archived_refusal(call.call_id))
            if call.call_id in self._consumed:
                if candidate is not None:
                    raise AuditIntegrityError("Source operation HTTP calls were consumed out of order")
            elif candidate is None:
                if source != current:
                    raise AuditIntegrityError(missing)
                candidate = ArchivedCallRequestEvidence(source_call_id=call.call_id, request_data=archived.data)
        if candidate is None:
            raise AuditIntegrityError(missing)
        self._operation_mi_preflights[(current_operation_id, url)] = candidate.source_call_id
        return candidate

    def admit_verify_operation_http_managed_identity(
        self,
        *,
        request_data: Mapping[str, Any],
        current_operation_id: str,
        current_call_index: int,
        source_call_id: str,
        refusal: LimiterWaitExceeded | HTTPCallError | None = None,
    ) -> str:
        if self._mode is not RunMode.VERIFY:
            raise AuditIntegrityError("Operation HTTP managed-identity admission requires verify mode")
        source = self.archived_call_request(
            call_type=CallType.HTTP,
            current_state_id=None,
            current_operation_id=current_operation_id,
            current_call_index=current_call_index,
        )
        if source.source_call_id != source_call_id:
            raise AuditIntegrityError("Operation HTTP source call changed after preflight")
        url = request_data["url"] if "url" in request_data else None
        preflight_key = (current_operation_id, url)
        if (
            type(url) is not str
            or preflight_key not in self._operation_mi_preflights
            or self._operation_mi_preflights.pop(preflight_key) != source_call_id
        ):
            raise AuditIntegrityError("Operation HTTP call has no pre-token source admission")
        kind: _RefusalKind | None = None
        refusal_hash: str | None = None
        if isinstance(refusal, LimiterWaitExceeded):
            kind = "limiter"
            refusal_hash = stable_hash((request_data, refusal.to_audit_dict()))
        elif type(refusal) is HTTPCallError and refusal == HTTPCallError.invalid_header():
            kind = "header"
            refusal_hash = stable_hash((request_data, refusal.to_dict()))
        elif refusal is not None:
            raise AuditIntegrityError("Invalid operation HTTP admission refusal")
        archived = _mi_non_auth_request(source.request_data, before_dns=False, refusal=self._archived_refusal(source_call_id))
        if archived != _mi_non_auth_request(request_data, before_dns=False, refusal=kind):
            raise AuditIntegrityError("Operation HTTP managed-identity non-auth request fields differ")
        key = (CallType.HTTP, None, current_operation_id, current_call_index)
        if key in self._verify_admissions:
            raise AuditIntegrityError("Operation HTTP managed-identity call was already admitted")
        self._verify_admissions[key] = source_call_id
        # MI ignores the rotating fingerprint across runs. The live request
        # and refusal must still be identical at admission and settlement.
        self._mi_verify_admissions[key] = refusal_hash
        return source_call_id

    def verify_call(
        self,
        *,
        call_type: CallType,
        request_data: Mapping[str, Any],
        current_state_id: str | None,
        current_operation_id: str | None,
        current_call_index: int,
        current_call_id: str,
        live_status: CallStatus,
        live_response_data: Mapping[str, Any] | None,
        live_error_data: Mapping[str, Any] | None,
    ) -> VerificationDecision:
        if self._mode is not RunMode.VERIFY:
            raise AuditIntegrityError("Verification requested outside verify mode")
        if live_status is not CallStatus.SUCCESS and live_status is not CallStatus.ERROR:
            raise AuditIntegrityError("Verification requires a settled live call")
        key = (call_type, current_state_id, current_operation_id, current_call_index)
        admitted_source_call_id = self._verify_admissions.pop(key) if key in self._verify_admissions else None
        if admitted_source_call_id is None:
            parent_key = (call_type, current_state_id, current_operation_id, None)
            admitted_source_call_id = self._verify_admissions.pop(parent_key) if parent_key in self._verify_admissions else None
        if admitted_source_call_id is None:
            raise AuditIntegrityError("Verification call reached settlement without pre-dispatch source admission")
        semantic_mi = key in self._mi_verify_admissions
        if semantic_mi:
            refusal_hash = self._mi_verify_admissions.pop(key)
            if refusal_hash is not None and (
                live_status is not CallStatus.ERROR
                or live_response_data is not None
                or stable_hash((request_data, live_error_data)) != refusal_hash
            ):
                raise AuditIntegrityError("Operation HTTP admission refusal disagrees with the recorded outcome")
        call = self._factory.execution.find_call_for_current_parent(
            source_run_id=self._source_run_id,
            call_type=call_type,
            request_hash=None if semantic_mi else stable_hash(request_data),
            current_state_id=current_state_id,
            current_operation_id=current_operation_id,
            current_call_index=current_call_index,
        )
        if call is not None and call.call_id in self._consumed:
            raise AuditIntegrityError(f"Source call {call.call_id} was already consumed")
        if call is None or call.call_id != admitted_source_call_id:
            raise AuditIntegrityError("Verification source call changed after pre-dispatch admission")
        differences: dict[str, str | dict[str, str]] = {}
        is_match: bool | None = None
        source_response = self._archived_response(call)
        if source_response.state is CallDataState.AVAILABLE:
            recorded_response = source_response.data
        elif source_response.state is CallDataState.NEVER_STORED and call.status is CallStatus.ERROR:
            recorded_response = None
        else:
            recorded_response = None
            differences["source_response"] = source_response.state.value
        recorded_error = _retained_error_evidence(call)
        if not differences:
            if call.status is not live_status:
                differences["status"] = {"source": call.status.value, "current": live_status.value}
            method = request_data["method"] if "method" in request_data else None
            url = request_data["url"] if "url" in request_data else None
            chat_completion_request = (
                call_type is CallType.HTTP and method == "POST" and type(url) is str and urlsplit(url).path.endswith("/chat/completions")
            )
            recorded_comparison = _verification_response(call_type, recorded_response, chat_completion_request=chat_completion_request)
            live_comparison = _verification_response(call_type, live_response_data, chat_completion_request=chat_completion_request)
            canonical_read = (
                call_type is CallType.HTTP
                and current_state_id is None
                and current_operation_id in self._source_read_scopes
                and self._is_source_read(request_data)
            )
            if canonical_read:
                assert current_operation_id is not None
                bound = self._source_read_scopes[current_operation_id]
                recorded_comparison = canonical_source_read_response(recorded_response, max_body_bytes=bound)
                try:
                    live_comparison = canonical_source_read_response(live_response_data, max_body_bytes=bound)
                except AuditIntegrityError:
                    differences["canonical_response"] = "invalid_evidence"
            if "canonical_response" not in differences:
                source_hash = stable_hash(recorded_comparison)
                current_hash = stable_hash(live_comparison)
                if source_hash != current_hash:
                    differences["response_hash"] = {"source": source_hash, "current": current_hash}
            source_error_hash = stable_hash(recorded_error)
            current_error_hash = stable_hash(live_error_data)
            if source_error_hash != current_error_hash:
                differences["error_hash"] = {"source": source_error_hash, "current": current_error_hash}
            is_match = not differences
        self._consumed.add(call.call_id)
        self._factory.execution.record_verification_decision(
            current_run_id=self._current_run_id,
            current_call_id=current_call_id,
            source_run_id=self._source_run_id,
            source_call_id=call.call_id,
            is_match=is_match,
            differences_json=canonical_json(differences),
            coordination_token=self._coordination_token,
        )
        if is_match is not True:
            self._failed_decisions.add(current_call_id)
            if current_state_id is not None:
                self._differing_rows.add(current_state_id)
        return VerificationDecision(
            current_call_id=current_call_id,
            source_call_id=call.call_id,
            is_match=is_match,
            differences=differences,
        )

    def assert_complete(self, *, sink_difference: str | None = None) -> None:
        """Require all audited calls and admissions to settle with successful verification decisions."""
        missing = self._required - self._consumed
        pending_preflights = len(self._mi_preflights) + len(self._operation_mi_preflights)
        if missing or self._verify_admissions or pending_preflights:
            incomplete = (
                f"{self._mode.value} call verification incomplete: {len(missing)} unconsumed source calls, "
                f"{len(self._failed_decisions)} failed decisions, {len(self._verify_admissions)} unsettled admissions, "
                f"{pending_preflights} unsettled managed-identity preflights"
            )
            if sink_difference is None:
                raise AuditIntegrityError(incomplete)
            # A sink mismatch already determined exit 2 before session completion.
            sink_difference = f"{incomplete}. {sink_difference}"
        differences = []
        if self._failed_decisions:
            differences.append(
                f"Verify call results differ from source run: {len(self._failed_decisions)} mismatches. "
                "Fixed response comparison policy: ignore only LLM raw_response.id and raw_response.created; "
                "HTTP/HTTP_REDIRECT Date headers (case-insensitive); "
                "for HTTP POST paths ending /chat/completions with a parsed body.choices array, also ignore "
                "body.id, body.created, Content-Length headers, body_size, and transport.body_b64. "
                "Header exclusions apply to both headers and transport.headers. "
                "All other response fields are compared, including x-request-id, Set-Cookie, cf-ray, rate-limit headers, "
                "and system_fingerprint; a mismatch can reflect metadata drift as well as content changes. "
                "Both complete raw responses remain in the audit trail."
            )
        if self._row_mismatches:
            differences.append(
                f"Verify row outcomes differ from the source run: {len(self._row_mismatches)} rows, "
                f"and {len(self._failed_decisions)} call results. "
                "Compare the node states of these rows in the two runs."
            )
        if sink_difference is not None:
            differences.append(sink_difference + ".")
        if self._mode is RunMode.VERIFY:
            try:
                self._factory.query.verify_deterministic_results(source_run_id=self._source_run_id, current_run_id=self._current_run_id)
            except VerificationMismatchError as exc:
                if not differences:
                    raise
                raise VerificationMismatchError(" ".join([*differences, str(exc)])) from exc
            except AuditIntegrityError as exc:
                if not differences:
                    raise
                raise AuditIntegrityError(" ".join([*differences, str(exc)])) from exc
        if differences:
            raise VerificationMismatchError(" ".join(differences))
