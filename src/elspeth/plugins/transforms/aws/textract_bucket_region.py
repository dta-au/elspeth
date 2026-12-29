"""Audited S3 HeadBucket proof that a Textract document bucket is co-regional."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast

import structlog

import elspeth.contracts.errors as contract_errors
from elspeth.contracts import CallStatus, CallType, RunMode
from elspeth.contracts.call_data import RawCallPayload
from elspeth.contracts.call_mode import CallModeSession, ReplayCallEvidence
from elspeth.contracts.coordination import WorkerMembershipToken
from elspeth.contracts.enums import CallEffect
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.events import ExternalCallCompleted
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.contracts.trust_boundary import trust_boundary
from elspeth.core.canonical import stable_hash
from elspeth.plugins.infrastructure.clients.base import AuditedClientBase, CallTiming, TelemetryEmitCallback
from elspeth.plugins.transforms.aws.replay_sdk import require_replay_fields
from elspeth.plugins.transforms.aws.textract_client import _observed_send_attempts, _record_send_attempt, _reset_send_attempts
from elspeth.plugins.transforms.aws.textract_regions import is_supported_textract_region

if TYPE_CHECKING:
    from elspeth.contracts.audit_protocols import CallRecorder

logger = structlog.get_logger(__name__)

_MAX_ERROR_CODE_LENGTH = 128
_RETRYABLE_SERVICE_CODES = frozenset({"InternalError", "ServiceUnavailable", "SlowDown", "Throttling"})

S3_HEAD_BUCKET_CONNECT_TIMEOUT_SECONDS = 10
S3_HEAD_BUCKET_READ_TIMEOUT_SECONDS = 30
S3_HEAD_BUCKET_TOTAL_MAX_ATTEMPTS = 3
S3_HEAD_BUCKET_SDK_ALLOWANCE_SECONDS = S3_HEAD_BUCKET_TOTAL_MAX_ATTEMPTS * (
    S3_HEAD_BUCKET_CONNECT_TIMEOUT_SECONDS + S3_HEAD_BUCKET_READ_TIMEOUT_SECONDS
)

BucketRegionProofSource = Literal["response_field", "response_header", "error_header"]
BucketRegionCacheStatus = Literal["live", "cached"]


@dataclass(frozen=True, slots=True)
class BucketRegionProof:
    region: str
    source: BucketRegionProofSource
    http_status: int
    provider_code: str | None = None


@dataclass(frozen=True, slots=True)
class BucketRegionVerification:
    region: str
    source: BucketRegionProofSource
    http_status: int
    cache_status: BucketRegionCacheStatus
    flight_id: str
    provider_code: str | None = None


class BucketRegionUnverifiedError(RuntimeError):
    """Sanitized HeadBucket outcome that did not prove one supported region."""

    def __init__(
        self,
        *,
        code: str,
        retryable: bool,
        http_status: int | None = None,
        inherited: bool = False,
        flight_id: str | None = None,
        attempts: int = 1,
    ) -> None:
        super().__init__("Amazon S3 bucket region is unverified")
        self.code = code
        self.retryable = retryable
        self.http_status = http_status
        self.attempts = attempts
        # True when a single-flight follower re-raises the leader's outcome:
        # the HeadBucket call that produced it was recorded on another row's
        # state, not this one.
        self.inherited = inherited
        self.flight_id = flight_id


class S3HeadBucketSDKClient(Protocol):
    def head_bucket(self, **kwargs: Any) -> object: ...

    def close(self) -> None: ...


def build_s3_head_bucket_sdk_client(
    *,
    region: str,
    aws_access_key_id: str | None,
    aws_secret_access_key: str | None,
    aws_session_token: str | None,
) -> S3HeadBucketSDKClient:
    """Build the shared HeadBucket client with exact Textract credential/retry posture."""
    import boto3
    from botocore.config import Config

    kwargs: dict[str, Any] = {
        "region_name": region,
        "config": Config(
            connect_timeout=S3_HEAD_BUCKET_CONNECT_TIMEOUT_SECONDS,
            read_timeout=S3_HEAD_BUCKET_READ_TIMEOUT_SECONDS,
            retries={"mode": "standard", "total_max_attempts": S3_HEAD_BUCKET_TOTAL_MAX_ATTEMPTS},
        ),
    }
    if aws_access_key_id is not None:
        if aws_secret_access_key is None:
            raise ValueError("explicit AWS access and secret credentials must be provided together")
        kwargs["aws_access_key_id"] = aws_access_key_id
        kwargs["aws_secret_access_key"] = aws_secret_access_key
        if aws_session_token is not None:
            kwargs["aws_session_token"] = aws_session_token
    client = boto3.client("s3", **kwargs)
    client.meta.events.register("before-send.s3", _record_send_attempt)
    return cast("S3HeadBucketSDKClient", client)


@trust_boundary(
    tier=3,
    source="AWS S3 HeadBucket success response envelope (externally derived)",
    source_param="value",
    suppresses=("R5",),
    invariant="raises BucketRegionUnverifiedError(code=malformed_response) unless value is a Mapping whose every key is a str; never coerces or defaults",
    test_ref="tests/unit/plugins/transforms/aws/test_textract_bucket_region.py::test_strict_mapping_boundary_rejects_non_mapping_and_non_string_keys",
    test_fingerprint="d3e4bcf0ca70e18f6deb702c941b04f09e8824bb4e993569b9ae4a94dcd78273",
)
def _strict_mapping(value: object) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or not all(type(key) is str for key in value):
        raise BucketRegionUnverifiedError(code="malformed_response", retryable=False)
    return value


def _strict_region(value: object) -> str | None:
    return value if type(value) is str and is_supported_textract_region(value) else None


@trust_boundary(
    tier=3,
    source="AWS S3 HeadBucket ResponseMetadata member, from a success response or a ClientError envelope (externally derived)",
    source_param="value",
    suppresses=("R1", "R5"),
    invariant=(
        "returns (http_status, headers, attempts). Invalid metadata yields (None, {}, 1). Invalid headers yield "
        "(None, {}, attempts). An out-of-range status or retry count yields None or a single attempt. Never raises."
    ),
    non_raising=True,
)
def _metadata(value: object) -> tuple[int | None, Mapping[str, Any], int]:
    """Read status, headers and attempt count from a ResponseMetadata member.

    Non-raising so that both the success path (which then rejects any status
    other than 200) and the ClientError path (which degrades to an unknown
    status) share one parse of the same vendor shape.
    """
    if not isinstance(value, Mapping) or not all(type(key) is str for key in value):
        return None, {}, 1
    raw_retries = value.get("RetryAttempts", 0)
    attempts = raw_retries + 1 if type(raw_retries) is int and 0 <= raw_retries <= 10 else 1
    raw_headers = value.get("HTTPHeaders", {})
    if not isinstance(raw_headers, Mapping) or not all(type(key) is str for key in raw_headers):
        return None, {}, attempts
    raw_status = value.get("HTTPStatusCode")
    status = raw_status if type(raw_status) is int and 100 <= raw_status <= 599 else None
    return status, raw_headers, attempts


@trust_boundary(
    tier=3,
    source="AWS S3 HeadBucket success response (externally derived)",
    source_param="raw_response",
    suppresses=("R1",),
    invariant="raises BucketRegionUnverifiedError unless response is mapping with status 200, ResponseMetadata, and valid region from 'BucketRegion' field or 'x-amz-bucket-region' header; never silently defaults",
    test_ref="tests/unit/plugins/transforms/aws/test_textract_bucket_region.py::test_success_response_rejects_missing_disagreeing_or_malformed_region",
    test_fingerprint="9d8d3401193fd635da8538592dfb1766fc52e7c5d420ef8a63b3e40797dd4775",
)
def _success_proof(raw_response: object) -> tuple[BucketRegionProof, int]:
    response = _strict_mapping(raw_response)
    status, headers, attempts = _metadata(response.get("ResponseMetadata", {}))
    if status != 200:
        raise BucketRegionUnverifiedError(code="malformed_response", retryable=False, http_status=status, attempts=attempts)
    field_present = "BucketRegion" in response
    header_present = "x-amz-bucket-region" in headers
    field_region = _strict_region(response.get("BucketRegion")) if field_present else None
    header_region = _strict_region(headers.get("x-amz-bucket-region")) if header_present else None
    if field_present and field_region is None:
        raise BucketRegionUnverifiedError(code="malformed_region", retryable=False, http_status=status, attempts=attempts)
    if header_present and header_region is None:
        raise BucketRegionUnverifiedError(code="malformed_region", retryable=False, http_status=status, attempts=attempts)
    if field_region is not None and header_region is not None and field_region != header_region:
        raise BucketRegionUnverifiedError(code="region_disagreement", retryable=False, http_status=status, attempts=attempts)
    if field_region is not None:
        return BucketRegionProof(field_region, "response_field", status), attempts
    if header_region is not None:
        return BucketRegionProof(header_region, "response_header", status), attempts
    raise BucketRegionUnverifiedError(code="missing_region", retryable=False, http_status=status, attempts=attempts)


def _safe_provider_code(value: object) -> str:
    if (
        type(value) is str
        and 0 < len(value) <= _MAX_ERROR_CODE_LENGTH
        and all(character.isascii() and (character.isalnum() or character in "._-") for character in value)
    ):
        return value
    return "unknown"


@trust_boundary(
    tier=3,
    source="botocore exception raised by an S3 HeadBucket call (externally derived)",
    source_param="error",
    suppresses=("R1", "R5"),
    invariant=(
        "returns (proof, failure, attempts) for every botocore exception: a region proof only when a 301/403 envelope "
        "carries a supported x-amz-bucket-region header, otherwise a sanitized BucketRegionUnverifiedError; an "
        "unrecognised exception class or a malformed envelope classifies as a non-retryable unknown code and never raises"
    ),
    non_raising=True,
)
def _provider_outcome(error: Exception, *, observed_attempts: int) -> tuple[BucketRegionProof | None, BucketRegionUnverifiedError, int]:
    """Classify one botocore exception into a proof-or-failure outcome.

    The exception's ``response`` envelope is vendor data: every member is read
    once, bounded, and re-asserted before it becomes part of the audit record.
    """
    from botocore.exceptions import ClientError, HTTPClientError
    from botocore.exceptions import ConnectionError as BotocoreConnectionError

    # botocore's standard retry mode retries exactly these two families
    # (TransientRetryableChecker); the before-send hook observed every attempt.
    if isinstance(error, (BotocoreConnectionError, HTTPClientError)):
        failure = BucketRegionUnverifiedError(code="transport_error", retryable=True)
        return None, failure, observed_attempts
    if not isinstance(error, ClientError):
        failure = BucketRegionUnverifiedError(code="botocore_error", retryable=False)
        return None, failure, observed_attempts

    response = error.response
    raw_error = response.get("Error")
    raw_code = raw_error.get("Code") if isinstance(raw_error, Mapping) else None
    code = _safe_provider_code(raw_code)
    status, headers, attempts = _metadata(response.get("ResponseMetadata", {}))
    if status in {301, 403}:
        region = _strict_region(headers.get("x-amz-bucket-region"))
        if region is not None:
            proof = BucketRegionProof(region=region, source="error_header", http_status=status, provider_code=code)
            return proof, BucketRegionUnverifiedError(code=code, retryable=False, http_status=status), attempts
    retryable = code in _RETRYABLE_SERVICE_CODES or status == 429 or (status is not None and 500 <= status <= 599)
    return None, BucketRegionUnverifiedError(code=code, retryable=retryable, http_status=status), attempts


def _provider_exception_types() -> tuple[type[Exception], ...]:
    from botocore.exceptions import BotoCoreError, ClientError

    return (BotoCoreError, ClientError)


class HeadBucketClient(AuditedClientBase):
    """Row-scoped audited adapter for one shared S3 HeadBucket SDK client."""

    def __init__(
        self,
        execution: CallRecorder,
        state_id: str,
        run_id: str,
        telemetry_emit: TelemetryEmitCallback,
        *,
        region: str,
        sdk_client: S3HeadBucketSDKClient,
        token_id: str | None = None,
        member_token: WorkerMembershipToken,
        work_item: TokenWorkItem,
        call_mode_session: CallModeSession | None = None,
    ) -> None:
        super().__init__(execution, state_id, run_id, telemetry_emit, token_id=token_id, member_token=member_token, work_item=work_item)
        self._region = region
        self._sdk_client = sdk_client
        self._call_mode_session = call_mode_session

    def _emit(
        self,
        *,
        status: CallStatus,
        timing: CallTiming,
        response_status: str,
        attempts: int,
        http_status: int | None,
        proof_source: BucketRegionProofSource | None,
        provider_code: str | None,
        observed_region: str | None,
    ) -> None:
        telemetry_request = RawCallPayload({"operation": "head_bucket_region", "configured_region": self._region})
        telemetry_response = RawCallPayload(
            {
                "operation": "head_bucket_region",
                "status": response_status,
                "configured_region": self._region,
                "observed_region": observed_region,
                "attempts": attempts,
                "http_status": http_status,
                "proof_source": proof_source,
                "provider_code": provider_code,
            }
        )
        try:
            self._telemetry_emit(
                ExternalCallCompleted(
                    timestamp=datetime.now(UTC),
                    run_id=self._run_id,
                    call_type=CallType.HTTP,
                    provider="aws-s3",
                    status=status,
                    latency_ms=timing.latency_ms,
                    limiter_wait_ms=timing.limiter_wait_ms,
                    state_id=self._telemetry_state_id(),
                    token_id=self._telemetry_token_id(),
                    request_hash=stable_hash(telemetry_request.to_dict()),
                    response_hash=stable_hash(telemetry_response.to_dict()),
                    request_payload=telemetry_request,
                    response_payload=telemetry_response,
                    token_usage=None,
                )
            )
        except contract_errors.TIER_1_ERRORS:
            raise
        except (TypeError, AttributeError, KeyError, NameError):
            raise
        except Exception as error:
            logger.warning(
                "telemetry_emit_failed",
                error_type=type(error).__name__,
                run_id=self._run_id,
                state_id=self._telemetry_state_id(),
                call_type="aws_s3_head_bucket",
                exc_info=True,
            )

    def _request_payload(self, bucket: str, audit_identity: Mapping[str, str] | None) -> RawCallPayload:
        # ``audit_identity`` substitutes the operator-safe location identity
        # (e.g. {"profile": alias}) for the literal bucket in the persisted
        # call record; the SDK request itself always uses the real bucket.
        location_identity: Mapping[str, str | None] = {"bucket": bucket} if audit_identity is None else dict(audit_identity)
        return RawCallPayload({"operation": "head_bucket_region", "configured_region": self._region, **location_identity})

    def source_made_head_bucket_call(self, bucket: str, *, audit_identity: Mapping[str, str] | None = None) -> bool:
        """Replay only: whether this row's source state led the bucket's HeadBucket single-flight.

        Which row leads is a thread race in the source run. A leader's
        HeadBucket call is always the first call its row state records
        (index 0); a follower or cache hit records none. The archive therefore
        names the source leader exactly, independent of replay timing.
        """
        session = self._call_mode_session
        if session is None or session.mode is not RunMode.REPLAY:
            raise contract_errors.FrameworkBugError("HeadBucket source-leader lookup is replay-only")
        return session.has_source_call(
            call_type=CallType.HTTP,
            request_data=self._request_payload(bucket, audit_identity).to_dict(),
            current_state_id=self._state_id,
            current_operation_id=self._operation_id,
            current_call_index=0,
        )

    def verify_bucket_region(self, bucket: str, *, audit_identity: Mapping[str, str] | None = None) -> BucketRegionProof:
        call_index = self._next_call_index()
        request_payload = self._request_payload(bucket, audit_identity)
        session = self._call_mode_session
        replay_evidence: ReplayCallEvidence | None = None
        if session is not None and session.mode is RunMode.REPLAY:
            replay_evidence = session.replay_call(
                call_type=CallType.HTTP,
                request_data=request_payload.to_dict(),
                current_state_id=self._state_id,
                current_operation_id=self._operation_id,
                current_call_index=call_index,
            )
            retained = require_replay_fields(
                replay_evidence.response_data,
                fields=("operation", "attempts", "http_status", "status"),
                source_call_id=replay_evidence.source_call_id,
            ).data
            if retained["operation"] != "head_bucket_region":
                raise AuditIntegrityError(f"S3 replay call {replay_evidence.source_call_id} has no region proof")
            attempts = retained["attempts"]
            replayed_http_status = retained["http_status"]
            if type(attempts) is not int or attempts < 1 or (replayed_http_status is not None and type(replayed_http_status) is not int):
                raise AuditIntegrityError(f"S3 replay call {replay_evidence.source_call_id} has invalid response metadata")
            if replay_evidence.status is CallStatus.SUCCESS:
                retained = require_replay_fields(
                    retained,
                    fields=("observed_region", "proof_source", "provider_code"),
                    source_call_id=replay_evidence.source_call_id,
                ).data
                region = retained["observed_region"]
                source = retained["proof_source"]
                code = retained["provider_code"]
                if (
                    retained["status"] != "verified"
                    or type(region) is not str
                    or not is_supported_textract_region(region)
                    or source not in ("response_field", "response_header", "error_header")
                    or type(replayed_http_status) is not int
                    or (code is not None and type(code) is not str)
                    or replay_evidence.error_data is not None
                ):
                    raise AuditIntegrityError(f"S3 replay call {replay_evidence.source_call_id} has incomplete region proof")
                replayed_proof = BucketRegionProof(region=region, source=source, http_status=replayed_http_status, provider_code=code)
                replayed_error = None
            elif replay_evidence.status is CallStatus.ERROR:
                error = require_replay_fields(
                    replay_evidence.error_data,
                    fields=("type", "code", "retryable"),
                    source_call_id=replay_evidence.source_call_id,
                ).data
                if (
                    retained["status"] != "unverified"
                    or error["type"] != "bucket_region_unverified"
                    or type(error["code"]) is not str
                    or type(error["retryable"]) is not bool
                ):
                    raise AuditIntegrityError(f"S3 replay call {replay_evidence.source_call_id} has incomplete region failure")
                replayed_proof = None
                replayed_error = BucketRegionUnverifiedError(
                    code=error["code"],
                    retryable=error["retryable"],
                    http_status=replayed_http_status,
                )
            else:
                raise AuditIntegrityError(f"S3 replay call {replay_evidence.source_call_id} has invalid status")
            # The validated evidence follows the same recording and telemetry
            # path below, with no SDK construction or dispatch.
            return self._finish_replay_bucket(
                call_index=call_index,
                request_payload=request_payload,
                evidence=replay_evidence,
                proof=replayed_proof,
                terminal_error=replayed_error,
            )
        if session is not None and session.mode is RunMode.VERIFY:
            session.admit_verify_call(
                call_type=CallType.HTTP,
                request_data=request_payload.to_dict(),
                current_state_id=self._state_id,
                current_operation_id=self._operation_id,
                current_call_index=call_index,
            )
        timing = CallTiming()
        proof: BucketRegionProof | None = None
        terminal_error: BucketRegionUnverifiedError | None = None
        attempts = 1
        _reset_send_attempts()
        pending = None
        try:
            send = self._sdk_client.head_bucket
            pending = self._begin_call(
                call_index=call_index, call_type=CallType.HTTP, request_data=request_payload, effect_class=CallEffect.READS
            )
            with timing.provider_call():
                raw_response = send(Bucket=bucket)
            proof, attempts = _success_proof(raw_response)
        except BucketRegionUnverifiedError as error:
            attempts = error.attempts
            terminal_error = error
        except _provider_exception_types() as error:
            proof, terminal_error, attempts = _provider_outcome(error, observed_attempts=_observed_send_attempts())

        http_status: int | None
        if proof is not None:
            status = CallStatus.SUCCESS
            response_status = "verified"
            response_payload = RawCallPayload(
                {
                    "operation": "head_bucket_region",
                    "status": response_status,
                    "observed_region": proof.region,
                    "proof_source": proof.source,
                    "provider_code": proof.provider_code,
                    "http_status": proof.http_status,
                    "attempts": attempts,
                }
            )
            error_payload = None
            http_status = proof.http_status
            proof_source = proof.source
            provider_code = proof.provider_code
            observed_region = proof.region
        else:
            assert terminal_error is not None
            status = CallStatus.ERROR
            response_status = "unverified"
            http_status = terminal_error.http_status
            response_payload = RawCallPayload(
                {
                    "operation": "head_bucket_region",
                    "status": response_status,
                    "http_status": http_status,
                    "attempts": attempts,
                }
            )
            error_payload = RawCallPayload(
                {"type": "bucket_region_unverified", "code": terminal_error.code, "retryable": terminal_error.retryable}
            )
            proof_source = None
            provider_code = terminal_error.code
            observed_region = None
        call = self._record_call(
            pending=pending,
            effect_class=CallEffect.READS,
            call_index=call_index,
            call_type=CallType.HTTP,
            status=status,
            request_data=request_payload,
            response_data=response_payload,
            error=error_payload,
            latency_ms=timing.latency_ms,
        )
        if session is not None and session.mode is RunMode.VERIFY:
            session.verify_call(
                call_type=CallType.HTTP,
                request_data=request_payload.to_dict(),
                current_state_id=self._state_id,
                current_operation_id=self._operation_id,
                current_call_index=call_index,
                current_call_id=call.call_id,
                live_status=status,
                live_response_data=response_payload.to_dict(),
                live_error_data=None if error_payload is None else error_payload.to_dict(),
            )
        self._emit(
            status=status,
            timing=timing,
            response_status=response_status,
            attempts=attempts,
            http_status=http_status,
            proof_source=proof_source,
            provider_code=provider_code,
            observed_region=observed_region,
        )
        if terminal_error is not None and proof is None:
            raise terminal_error
        assert proof is not None
        return proof

    def _finish_replay_bucket(
        self,
        *,
        call_index: int,
        request_payload: RawCallPayload,
        evidence: ReplayCallEvidence,
        proof: BucketRegionProof | None,
        terminal_error: BucketRegionUnverifiedError | None,
    ) -> BucketRegionProof:
        retained = evidence.response_data
        if retained is None:
            raise AuditIntegrityError(f"S3 replay call {evidence.source_call_id} lost its response")
        response_payload = RawCallPayload(retained)
        error_payload = None if evidence.error_data is None else RawCallPayload(evidence.error_data)
        timing = CallTiming(latency_ms=evidence.latency_ms, limiter_wait_ms=evidence.limiter_wait_ms)
        self._record_call(
            effect_class=CallEffect.READS,
            call_index=call_index,
            call_type=CallType.HTTP,
            status=evidence.status,
            request_data=request_payload,
            response_data=response_payload,
            error=error_payload,
            latency_ms=timing.latency_ms,
            limiter_wait_ms=timing.limiter_wait_ms,
            source_call_id=evidence.source_call_id,
        )
        self._emit(
            status=evidence.status,
            timing=timing,
            response_status=retained["status"],
            attempts=retained["attempts"],
            http_status=retained["http_status"],
            proof_source=None if proof is None else proof.source,
            provider_code=(terminal_error.code if terminal_error is not None else proof.provider_code if proof is not None else None),
            observed_region=None if proof is None else proof.region,
        )
        if terminal_error is not None:
            raise terminal_error
        assert proof is not None
        return proof


@dataclass(slots=True)
class _InFlight:
    completed: threading.Event
    flight_id: str
    proof: BucketRegionProof | None = None
    error: BaseException | None = None
    # The leader's sanitized HeadBucket outcome, kept apart from ``error`` so
    # followers can re-raise it as an inherited, marked outcome.
    unverified: BucketRegionUnverifiedError | None = None


class BucketRegionCoordinator:
    """Transform-scoped success cache and single-flight HeadBucket coordinator."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[str, BucketRegionProof]] = {}
        self._in_flight: dict[str, _InFlight] = {}
        # Lookup uses the archived leader; the published identity belongs to
        # this run's leader so the resulting archive can itself be replayed.
        self._replay_outcomes: dict[str, tuple[str, str, BucketRegionProof | BucketRegionUnverifiedError]] = {}
        self._replay_settled = threading.Condition(self._lock)

    def verify_replay(
        self,
        bucket: str,
        replay_verify: Callable[[], BucketRegionProof],
        *,
        source_led: bool,
        flight_id: str,
        current_flight_id: str,
        wait_seconds: float,
    ) -> BucketRegionVerification:
        """Replay the source run's leader/follower decision from the archive, not the clock.

        ``flight_id`` selects the source leader's outcome. ``current_flight_id``
        names this run's leader and is persisted by both leader and followers.
        """
        if not flight_id:
            raise AuditIntegrityError("Replay HeadBucket row lacks a recorded flight binding")
        if source_led:
            try:
                proof = replay_verify()
            except BucketRegionUnverifiedError as error:
                error.flight_id = current_flight_id
                with self._replay_settled:
                    if flight_id in self._replay_outcomes:
                        raise AuditIntegrityError(f"Replay HeadBucket flight {flight_id} has duplicate leaders") from error
                    self._replay_outcomes[flight_id] = (bucket, current_flight_id, error)
                    self._replay_settled.notify_all()
                raise
            with self._replay_settled:
                if flight_id in self._replay_outcomes:
                    raise AuditIntegrityError(f"Replay HeadBucket flight {flight_id} has duplicate leaders")
                self._replay_outcomes[flight_id] = (bucket, current_flight_id, proof)
                self._replay_settled.notify_all()
            return BucketRegionVerification(proof.region, proof.source, proof.http_status, "live", current_flight_id, proof.provider_code)

        deadline = time.monotonic() + wait_seconds
        with self._replay_settled:
            while flight_id not in self._replay_outcomes:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AuditIntegrityError(f"Replay HeadBucket follower found no source leader for flight {flight_id}")
                self._replay_settled.wait(timeout=remaining)
            outcome_bucket, outcome_flight_id, outcome = self._replay_outcomes[flight_id]
            if outcome_bucket != bucket:
                raise AuditIntegrityError(f"Replay HeadBucket flight {flight_id} belongs to another bucket")
            if type(outcome) is BucketRegionProof:
                return BucketRegionVerification(
                    outcome.region, outcome.source, outcome.http_status, "cached", outcome_flight_id, outcome.provider_code
                )
            failure = cast(BucketRegionUnverifiedError, outcome)
        raise BucketRegionUnverifiedError(
            code=failure.code,
            retryable=failure.retryable,
            http_status=failure.http_status,
            inherited=True,
            flight_id=outcome_flight_id,
        ) from failure

    def _fail_flight(
        self,
        bucket: str,
        flight: _InFlight,
        error: BaseException,
        *,
        unverified: BucketRegionUnverifiedError | None,
    ) -> None:
        with self._lock:
            flight.error = error
            flight.unverified = unverified
            # Only the leader inserts and removes its own flight, so an absent
            # entry here is an invariant break, not a race.
            del self._in_flight[bucket]
            flight.completed.set()

    def verify(self, bucket: str, live_verify: Callable[[], BucketRegionProof], *, flight_id: str) -> BucketRegionVerification:
        with self._lock:
            if bucket in self._cache:
                cached_flight_id, cached = self._cache[bucket]
                return BucketRegionVerification(
                    cached.region, cached.source, cached.http_status, "cached", cached_flight_id, cached.provider_code
                )
            leader = bucket not in self._in_flight
            if leader:
                flight = _InFlight(completed=threading.Event(), flight_id=flight_id)
                self._in_flight[bucket] = flight
            else:
                flight = self._in_flight[bucket]

        if leader:
            try:
                proof = live_verify()
            except BucketRegionUnverifiedError as error:
                error.flight_id = flight.flight_id
                self._fail_flight(bucket, flight, error, unverified=error)
                raise
            except BaseException as error:
                self._fail_flight(bucket, flight, error, unverified=None)
                raise
            with self._lock:
                self._cache[bucket] = (flight.flight_id, proof)
                flight.proof = proof
                del self._in_flight[bucket]
                flight.completed.set()
            return BucketRegionVerification(proof.region, proof.source, proof.http_status, "live", flight.flight_id, proof.provider_code)

        flight.completed.wait()
        if flight.unverified is not None:
            # A distinct, marked error per follower: the leader's object is
            # not shared, and the caller can say the outcome was inherited.
            raise BucketRegionUnverifiedError(
                code=flight.unverified.code,
                retryable=flight.unverified.retryable,
                http_status=flight.unverified.http_status,
                inherited=True,
                flight_id=flight.flight_id,
            ) from flight.unverified
        if flight.error is not None:
            raise flight.error
        if flight.proof is None:
            raise RuntimeError("bucket region single-flight completed without an outcome")
        return BucketRegionVerification(
            flight.proof.region,
            flight.proof.source,
            flight.proof.http_status,
            "cached",
            flight.flight_id,
            flight.proof.provider_code,
        )
