"""RetrievalProvider protocol and RetrievalError exception."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal, Protocol, runtime_checkable

from elspeth.contracts.audit import NodeStateFailed
from elspeth.contracts.audit_evidence import AuditEvidenceBase
from elspeth.contracts.call_mode import SourceRequestNotSentError
from elspeth.contracts.coordination import WorkerMembershipToken
from elspeth.contracts.errors import AuditIntegrityError, PluginRetryableError
from elspeth.contracts.http_policy import DNSFailureKind, SSRFRefusalKind
from elspeth.contracts.probes import CollectionReadinessResult
from elspeth.contracts.recorded_error import read_node_error
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.core.security.web import NetworkError, SSRFBlockedError, recorded_resolution_refusal
from elspeth.plugins.infrastructure.clients.retrieval.types import RetrievalChunk


class RetrievalError(PluginRetryableError):
    """Base exception for retrieval provider errors.

    Raised by providers for transient failures (retryable=True) to trigger
    engine retry, or for permanent failures (retryable=False) to be caught
    by the transform and converted to TransformResult.error().

    Attributes:
        retryable: Whether the error is transient and should be retried.
        status_code: HTTP status code if applicable (for audit context).
    """

    def __init__(self, message: str, *, retryable: bool, status_code: int | None = None) -> None:
        super().__init__(message, retryable=retryable, status_code=status_code)


class RetrievalNotSentError(RetrievalError, AuditEvidenceBase):
    """A search which failed before it sent a request, so that no call was recorded.

    ``cause`` names the step which failed. The row records it, because a replay
    has no call from which to repeat the failure. Only a DNS failure is retryable:
    the engine records each failed attempt with ``to_audit_dict``. The transform
    records any other cause in the reason of the failed row.
    """

    def __init__(self, message: str, *, cause: SSRFRefusalKind | DNSFailureKind | Literal["token_unavailable"], retryable: bool) -> None:
        super().__init__(message, retryable=retryable)
        self.cause = cause

    @classmethod
    def from_refusal(cls, message: str, refusal: SSRFBlockedError | NetworkError) -> RetrievalNotSentError:
        return cls(message, cause=refusal.kind, retryable=type(refusal) is NetworkError)

    def to_audit_dict(self) -> Mapping[str, str]:
        return {"cause": self.cause}

    @classmethod
    def from_source_row(cls, unsent: SourceRequestNotSentError) -> RetrievalNotSentError:
        """Rebuild the failure which the source row recorded as a failed attempt or as a failed row."""
        state = unsent.state
        recorded: RetrievalNotSentError | None = None
        if type(state) is NodeStateFailed and state.error_json is not None and unsent.recorded_calls == 0:
            details = read_node_error(state.error_json)
            context = details["context"] if "context" in details else None
            if "reason" in details:
                if (
                    details["reason"] == "retrieval_failed"
                    and "error_type" in details
                    and details["error_type"] == cls.__name__
                    and "cause" in details
                    and "error" in details
                ):
                    recorded = cls._from_record(details["cause"], details["error"], retryable=False)
            elif (
                "type" in details
                and details["type"] == cls.__name__
                and type(context) is dict
                and "cause" in context
                and "exception" in details
            ):
                recorded = cls._from_record(context["cause"], details["exception"], retryable=True)
        if recorded is None:
            raise AuditIntegrityError("The source row has neither a search request nor a recorded reason for sending none") from unsent
        return recorded

    @classmethod
    def _from_record(cls, cause: object, message: object, *, retryable: bool) -> RetrievalNotSentError | None:
        if type(message) is not str:
            return None
        if cause == "token_unavailable":
            recorded = cls(message, cause="token_unavailable", retryable=False)
        else:
            refusal = recorded_resolution_refusal(cause, message)
            if refusal is None:
                return None
            recorded = cls.from_refusal(message, refusal)
        return recorded if recorded.retryable is retryable else None


class RetrievalSearcher(Protocol):
    """What the retrieval core needs from a search backend.

    Implementations handle search execution, score normalization, and
    resource lifecycle. The protocol is deliberately minimal — no
    provider-specific query objects leak into the transform. Readiness is
    not part of it: each plugin chooses its own readiness path.
    """

    last_skipped_count: int
    last_skipped_reasons: list[dict[str, Any]]

    def search(
        self,
        query: str,
        top_k: int,
        min_score: float,
        *,
        state_id: str,
        token_id: str | None,
        member_token: WorkerMembershipToken,
        work_item: TokenWorkItem,
    ) -> list[RetrievalChunk]:
        """Execute a search query and return ranked results.

        Args:
            query: The search query text.
            top_k: Maximum number of results to return.
            min_score: Minimum relevance score threshold (0.0-1.0).
            state_id: Per-row audit identity for AuditedHTTPClient scoping.
            token_id: Pipeline token identity for audit correlation.

        Returns:
            List of RetrievalChunk, ordered by descending relevance score.
            May be empty if no results meet the min_score threshold.

        Raises:
            RetrievalError: On search failures (retryable or permanent).
        """
        ...

    def close(self) -> None:
        """Release provider resources (connections, clients)."""
        ...


@runtime_checkable
class RetrievalProvider(RetrievalSearcher, Protocol):
    """A searcher that also answers an on_start readiness check."""

    def check_readiness(self) -> CollectionReadinessResult:
        """Check that the target collection exists and has documents.

        Single-attempt, no retry. Called during on_start() — transient
        failures crash the pipeline startup.
        """
        ...
