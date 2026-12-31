"""Request-bound web authentication audit helpers."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from threading import Lock
from typing import TYPE_CHECKING, Literal, NotRequired, Protocol, Self, TypedDict, cast

import jwt as pyjwt
import structlog
from fastapi import Request
from sqlalchemy.exc import SQLAlchemyError

from elspeth.contracts.auth import (
    AUTH_EVENT_CONSOLE_REQUEST_ID_KEY,
    AUTH_EVENT_ON_BEHALF_OF_KEY,
    AuthAuditEventInput,
    AuthAuditEventType,
    AuthAuditOutcome,
    AuthProviderType,
    IdentityRole,
    RelationshipType,
)
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.landscape.auth_audit_repository import AuthAuditRepository
from elspeth.core.landscape.database import LandscapeDB, SchemaCompatibilityError
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.web.auth.models import AccessPending, AuthenticationError, AuthProviderUnavailable, IdentityDisabled
from elspeth.web.auth.sso import SsoLoginError
from elspeth.web.deployment_contract import resolve_deployment_state_mode
from elspeth.web.schema_probe import postgres_engine_kwargs

if TYPE_CHECKING:
    from elspeth.web.config import WebSettings
    from elspeth.web.coordination.approval_authority import ApprovalRecord, ApprovalSupersession
    from elspeth.web.coordination.identity_authority import PendingIdentitiesPurged
    from elspeth.web.coordination.quota_authority import ContainerQuotaPolicyRow, QuotaExceeded
    from elspeth.web.coordination.quota_policy_authority import QuotaPolicyChange


_slog = structlog.get_logger(__name__)


MAX_AUTH_AUDIT_TEXT_LENGTH = 512
"""Maximum length for caller-controlled auth audit context fields."""


@dataclass(frozen=True, slots=True)
class _CompartmentStampedAuthAudit:
    """Stamp the deployment compartment on every Web auth event write."""

    repository: AuthAuditRepository
    compartment_id: str | None

    def _metadata(self, metadata: Mapping[str, object]) -> dict[str, object]:
        if "compartment_id" in metadata:
            raise AuditIntegrityError("Auth audit callers cannot override the deployment compartment")
        return {**metadata, "compartment_id": self.compartment_id}

    def record_auth_event(
        self,
        *,
        event_type: AuthAuditEventType,
        outcome: AuthAuditOutcome,
        provider: AuthProviderType,
        user_id: str | None,
        username: str | None,
        failure_category: str | None,
        request_id: str | None,
        client_host: str | None,
        user_agent: str | None,
        metadata: Mapping[str, object],
        identity_id: str | None = None,
    ) -> str:
        return self.repository.record_auth_event(
            event_type=event_type,
            outcome=outcome,
            provider=provider,
            user_id=user_id,
            username=username,
            failure_category=failure_category,
            request_id=request_id,
            client_host=client_host,
            user_agent=user_agent,
            metadata=self._metadata(metadata),
            identity_id=identity_id,
        )

    def record_auth_events(self, events: tuple[AuthAuditEventInput, ...]) -> tuple[str, ...]:
        return self.repository.record_auth_events(tuple(replace(event, metadata=self._metadata(event.metadata)) for event in events))

    def record_login_success_and_token_issued(
        self,
        *,
        provider: AuthProviderType,
        user_id: str,
        username: str,
        request_id: str | None,
        client_host: str | None,
        user_agent: str | None,
        login_metadata: Mapping[str, object],
        token_metadata: Mapping[str, object],
        identity_id: str | None = None,
    ) -> tuple[str, str]:
        return self.repository.record_login_success_and_token_issued(
            provider=provider,
            user_id=user_id,
            username=username,
            request_id=request_id,
            client_host=client_host,
            user_agent=user_agent,
            login_metadata=self._metadata(login_metadata),
            token_metadata=self._metadata(token_metadata),
            identity_id=identity_id,
        )

    def record_login_outcome(
        self,
        *,
        outcome: AuthAuditOutcome,
        provider: AuthProviderType,
        user_id: str | None,
        username: str | None,
        failure_category: str | None,
        request_id: str | None,
        client_host: str | None,
        user_agent: str | None,
        metadata: Mapping[str, object],
        identity_id: str | None = None,
    ) -> str:
        return self.repository.record_login_outcome(
            outcome=outcome,
            provider=provider,
            user_id=user_id,
            username=username,
            failure_category=failure_category,
            request_id=request_id,
            client_host=client_host,
            user_agent=user_agent,
            metadata=self._metadata(metadata),
            identity_id=identity_id,
        )

    def record_token_issued(
        self,
        *,
        provider: AuthProviderType,
        user_id: str,
        username: str,
        request_id: str | None,
        client_host: str | None,
        user_agent: str | None,
        metadata: Mapping[str, object],
        identity_id: str | None = None,
    ) -> str:
        return self.repository.record_token_issued(
            provider=provider,
            user_id=user_id,
            username=username,
            request_id=request_id,
            client_host=client_host,
            user_agent=user_agent,
            metadata=self._metadata(metadata),
            identity_id=identity_id,
        )

    def record_auth_failure(
        self,
        *,
        provider: AuthProviderType,
        user_id: str | None,
        username: str | None,
        failure_category: str,
        request_id: str | None,
        client_host: str | None,
        user_agent: str | None,
        metadata: Mapping[str, object],
        identity_id: str | None = None,
    ) -> str:
        return self.repository.record_auth_failure(
            provider=provider,
            user_id=user_id,
            username=username,
            failure_category=failure_category,
            request_id=request_id,
            client_host=client_host,
            user_agent=user_agent,
            metadata=self._metadata(metadata),
            identity_id=identity_id,
        )


class AuthAuditWriter(Protocol):
    """Interface consumed by auth routes for must-fire auth audit writes."""

    def record_login_success_and_token_issued(
        self,
        request: Request,
        *,
        provider: AuthProviderType,
        user_id: str,
        username: str,
        access_token: str,
    ) -> None: ...

    def record_login_success(
        self,
        request: Request,
        *,
        provider: AuthProviderType,
        user_id: str,
        username: str,
        identity_id: str | None = None,
    ) -> None: ...

    def record_login_failure(
        self,
        request: Request,
        *,
        provider: AuthProviderType,
        username: str,
        failure_category: str,
    ) -> None: ...

    def record_token_issued(
        self,
        request: Request,
        *,
        provider: AuthProviderType,
        user_id: str,
        username: str,
        access_token: str,
        issuance_path: str,
        login_request_id: str | None = None,
    ) -> None: ...

    def record_auth_failure(
        self,
        request: Request,
        *,
        provider: AuthProviderType,
        failure_category: str,
        failure_stage: str,
        user_id: str | None,
        username: str | None,
        exception_class: str | None,
        identity_id: str | None = None,
    ) -> None: ...

    # Three members with no ``request``: a self-admitting deployment activates
    # inside the login worker, where there is none to read; a credential
    # deletion retires its identity from whichever surface deleted it; and an
    # R3 rebound disable is the authority's own act, audited separately from
    # the login that tripped it.
    def record_identity_admitted(
        self,
        *,
        provider: AuthProviderType,
        identity_id: str,
        username: str,
        tokens_per_day: int | None,
        storage_bytes: int | None,
    ) -> None: ...

    def record_identity_retired(
        self,
        *,
        provider: AuthProviderType,
        identity_id: str,
        username: str,
        retired_subject: str,
        reason: str,
    ) -> None: ...

    def record_identity_rebound(
        self,
        *,
        provider: AuthProviderType,
        identity_id: str,
        username: str,
        previous_email: str,
        current_email: str,
    ) -> None: ...

    # Two more with no ``request``, both R9: the dormancy re-pend is the
    # authority's own act like the rebound disable, and D34's exemption is
    # the decision NOT to act, which only this trail records at all.
    def record_identity_dormant(
        self,
        *,
        provider: AuthProviderType,
        identity_id: str,
        username: str,
        last_login_at: datetime,
        dormancy_days: int,
    ) -> None: ...

    def record_identity_dormancy_exempted(
        self,
        *,
        provider: AuthProviderType,
        identity_id: str,
        username: str,
        last_login_at: datetime,
        dormancy_days: int,
    ) -> None: ...

    def record_logout(
        self,
        request: Request,
        *,
        provider: AuthProviderType,
        identity_id: str,
        username: str,
    ) -> None: ...

    # Admin mutations (identity sprint step D). ``request`` is optional
    # because the same mutation reaches the trail from three surfaces: the
    # admin routes (a request), the bootstrap seed inside the login worker
    # (none), and the operator CLI (none). Absent means the request columns
    # are NULL, never invented.
    def record_identity_activated(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        identity_id: str,
        username: str,
        actor_identity_id: str | None,
        cause: AdminActivationCause,
        note: str,
        role: IdentityRole | None,
        role_id: str | None,
        retained_roles: tuple[tuple[IdentityRole, str | None], ...],
        tokens_per_day: int | None,
        storage_bytes: int | None,
        on_behalf_of: str | None,
        console_request_id: str | None,
    ) -> None: ...

    def record_identity_enabled(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        identity_id: str,
        username: str,
        actor_identity_id: str,
        note: str,
        on_behalf_of: str | None,
        console_request_id: str | None,
    ) -> None: ...

    def record_identity_disabled(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        identity_id: str,
        username: str,
        actor_identity_id: str,
        reason: str,
        revoked_relationship_ids: tuple[str, ...],
        on_behalf_of: str | None,
        console_request_id: str | None,
    ) -> None: ...

    def record_role_changed(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        identity_id: str,
        username: str | None,
        actor_identity_id: str,
        change: RoleChange,
        role: IdentityRole,
        role_id: str,
        scope: str | None,
        expires_at: datetime | None,
        note: str | None,
        on_behalf_of: str | None,
        console_request_id: str | None,
    ) -> None: ...

    def record_relationship_changed(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        actor_identity_id: str,
        change: RelationshipChange,
        relationship_id: str,
        from_identity_id: str,
        to_identity_id: str,
        relationship_type: RelationshipType,
        note: str | None,
        on_behalf_of: str | None,
        console_request_id: str | None,
    ) -> None: ...

    def record_pending_identities_purged(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        outcome: PendingIdentitiesPurged,
    ) -> None: ...

    # R13/R14 (identity sprint Tasks I1, I2): no ``request``. A quota refusal
    # is decided inside an admission transaction, below every HTTP handler,
    # and the row is written before that transaction commits (R4).
    def record_quota_exceeded(self, outcome: QuotaExceeded) -> None:
        """Write the Landscape ``quota_exceeded`` row for a committed quota refusal."""

    def record_quota_set(self, request: Request | None, *, provider: AuthProviderType, change: QuotaPolicyChange) -> None: ...

    def record_approval_requested(self, request: Request | None, *, provider: AuthProviderType, approval: ApprovalRecord) -> None: ...

    def record_approval_decided(
        self, request: Request | None, *, provider: AuthProviderType, approval: ApprovalRecord, actor_identity_id: str
    ) -> None: ...

    def record_approval_superseded(self, outcome: ApprovalSupersession) -> None: ...

    def record_approval_rejection_with_supersessions(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        approval: ApprovalRecord,
        actor_identity_id: str,
        supersessions: tuple[ApprovalSupersession, ...],
    ) -> None: ...

    def record_review_requested(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        request_id: str,
        session_id: str,
        state_id: str,
        requested_by_identity_id: str,
        reviewer_identity_id: str | None,
        note: str | None,
    ) -> None: ...

    def record_review_request_cancelled(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        request_id: str,
        session_id: str,
        state_id: str,
        requested_by_identity_id: str,
    ) -> None: ...

    def record_review_attested(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        attestation_id: str,
        authorizing_request_id: str,
        session_id: str,
        state_id: str,
        payload_digest: str,
        reviewer_identity_id: str,
        author_identity_id: str,
        verdict: str,
        note: str | None,
    ) -> None: ...

    def record_library_published(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        entry_id: str,
        publisher_identity_id: str,
        actor_identity_id: str,
        payload_digest: str,
        entry_compartment_id: str,
        title: str,
        version: int,
        published_from_session_id: str | None,
    ) -> None: ...

    def record_library_accepted(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        entry_id: str,
        publisher_identity_id: str,
        actor_identity_id: str,
        payload_digest: str,
        entry_compartment_id: str,
        note: str | None,
    ) -> None: ...

    def record_library_rejected(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        entry_id: str,
        publisher_identity_id: str,
        actor_identity_id: str,
        payload_digest: str,
        entry_compartment_id: str,
        note: str | None,
    ) -> None: ...

    def record_library_deprecated(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        entry_id: str,
        publisher_identity_id: str,
        actor_identity_id: str,
        payload_digest: str,
        entry_compartment_id: str,
        note: str | None,
    ) -> None: ...

    def record_library_recalled(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        entry_id: str,
        publisher_identity_id: str,
        actor_identity_id: str,
        payload_digest: str,
        entry_compartment_id: str,
        note: str | None,
    ) -> None: ...


AdminActivationCause = Literal["admin_activation", "pre_provision", "bootstrap"]
"""How an ``identity_activated`` admin row came to be written.

``admin_activation`` is the tick of approval on a pending row;
``pre_provision`` creates the active row before first login; ``bootstrap``
is the first administrator activating themselves (D20), from the seed at
first login or from the operator CLI.
"""

RoleChange = Literal["granted", "revoked"]
RelationshipChange = Literal["asserted", "revoked"]
LibraryCurationEventType = Literal["library_accepted", "library_rejected", "library_deprecated", "library_recalled"]


class AuthAuditOperation(StrEnum):
    LOGIN_SUCCESS_AND_TOKEN_ISSUED = "login_success_and_token_issued"
    LOGIN_SUCCESS = "login_success"
    TOKEN_ISSUED = "token_issued"
    AUTH_FAILURE = "auth_failure"
    LOGIN_FAILURE = "login_failure"
    IDENTITY_RETIRED = "identity_retired"
    # R9's two: the re-pend, and D34's decision not to re-pend. Separate
    # members because this value only ever reaches a log line naming which
    # write failed, and "identity_disabled" for both would make the two
    # indistinguishable in exactly the diagnostic that needs to tell them
    # apart.
    IDENTITY_DORMANT = "identity_dormant"
    IDENTITY_DORMANCY_EXEMPTED = "identity_dormancy_exempted"
    LOGOUT = "logout"
    IDENTITY_ACTIVATED = "identity_activated"
    IDENTITY_ENABLED = "identity_enabled"
    IDENTITY_DISABLED = "identity_disabled"
    ROLE_CHANGED = "role_changed"
    RELATIONSHIP_CHANGED = "relationship_changed"
    PENDING_IDENTITIES_PURGED = "pending_identities_purged"
    QUOTA_EXCEEDED = "quota_exceeded"
    QUOTA_SET = "quota_set"
    APPROVAL_REQUESTED = "approval_requested"
    APPROVAL_DECIDED = "approval_decided"
    REVIEW_REQUESTED = "review_requested"
    REVIEW_REQUEST_CANCELLED = "review_request_cancelled"
    REVIEW_ATTESTED = "review_attested"
    LIBRARY_PUBLISHED = "library_published"
    LIBRARY_CURATED = "library_curated"


def _bounded_text(value: str | None, *, max_length: int = MAX_AUTH_AUDIT_TEXT_LENGTH) -> str | None:
    if value is None:
        return None
    if len(value) <= max_length:
        return value
    return value[:max_length]


def _client_host(request: Request) -> str | None:
    client = request.client
    if client is None:
        return None
    return _bounded_text(client.host, max_length=128)


def _request_id(request: Request) -> str | None:
    request_id: str = request.state.request_id
    return _bounded_text(request_id, max_length=64)


def _optional_header(request: Request, name: str) -> str | None:
    if name not in request.headers:
        return None
    return request.headers[name]


def audit_request_path(request: Request) -> str:
    """Record the matched template or at most two segments before routing."""
    scope = request.scope
    if "route" in scope and scope["route"] is not None:
        return cast(str, scope["route"].path)
    path: str = scope["path"]
    parts = path.split("/", 3)
    if len(parts) < 4:
        return path
    return "/".join(parts[:3]) + "/[unmatched]"


def _request_metadata(request: Request) -> dict[str, object]:
    return {
        "method": request.method,
        "path": audit_request_path(request),
    }


def _issued_token_claims(access_token: str) -> dict[str, object]:
    try:
        decoded = pyjwt.decode(access_token, options={"verify_signature": False})
    except pyjwt.PyJWTError as exc:
        raise AuditIntegrityError("Issued access token could not be decoded for auth audit metadata") from exc
    return cast(dict[str, object], decoded)


def _issued_identity_id(access_token: str) -> str:
    """The identity a just-issued token authorises, read from its own ``sub``.

    Taken from the token rather than threaded down from the provider on
    purpose: the recorder ALREADY decodes this token for ``iat``/``exp``, and
    the value it records must be the one the token actually carries. A value
    passed alongside could disagree with the token — and the row would then
    attribute a session to an identity the session does not name.

    Unverified decode is correct here: the token was minted by this process
    moments ago, and a signature check would only re-prove what we just did.
    """
    claims = _issued_token_claims(access_token)
    if "sub" not in claims:
        raise AuditIntegrityError("Issued access token missing 'sub' claim for auth audit identity")
    subject = claims["sub"]
    if type(subject) is not str or not subject:
        raise AuditIntegrityError("Issued access token 'sub' claim must be a non-empty string")
    return subject


def _required_int_claim(claims: dict[str, object], claim_name: str) -> int:
    if claim_name not in claims:
        raise AuditIntegrityError(f"Issued access token missing {claim_name!r} claim for auth audit metadata")
    value = claims[claim_name]
    if type(value) is not int:
        raise AuditIntegrityError(f"Issued access token {claim_name!r} claim must be int for auth audit metadata")
    return value


def _token_issued_metadata(
    request: Request,
    *,
    access_token: str,
    issuance_path: str,
    login_request_id: str | None = None,
) -> dict[str, object]:
    claims = _issued_token_claims(access_token)
    metadata = _request_metadata(request)
    metadata["issuance_path"] = issuance_path
    metadata["token_type"] = "bearer"
    metadata["issued_at"] = _required_int_claim(claims, "iat")
    metadata["expires_at"] = _required_int_claim(claims, "exp")
    if login_request_id is not None:
        # The SSO walk writes ``login`` at callback and ``token_issued`` at
        # complete — two requests, possibly two replicas. This is the join:
        # the callback's request id, carried on the handoff row and handed
        # back by ``consume``. Absent for the local path, where both rows
        # share one request and ``request_id`` already joins them.
        metadata["login_request_id"] = login_request_id
    return metadata


def classify_authentication_failure(exc: AuthenticationError) -> str:
    """Classify auth errors without storing their external-data-bearing detail."""
    if type(exc) is AuthProviderUnavailable:
        return "provider_unavailable"
    # SSO refusals carry their category ON THE TYPE (sso.py's closed set), so
    # the classifier reads it rather than restating twelve literals here —
    # a second copy would be the message-prefix drift below in another form.
    if isinstance(exc, SsoLoginError):
        return exc.category
    # Admission outcomes are matched by TYPE. They used to be matched on a
    # message prefix, which put the same literal in the raiser and here with
    # nothing binding the two: rewording the message an operator reads would
    # have silently reclassified the event, and the tests — which built the
    # literal themselves — would not have noticed.
    if type(exc) is AccessPending:
        return "access_pending"
    if type(exc) is IdentityDisabled:
        return "identity_disabled"

    detail = exc.detail
    # Admission outcomes come FIRST and are their own categories. A correct
    # password refused at the D12 wall is not a bad credential, and recording
    # it as one poisons both trails an administrator reads: the queue of
    # people waiting for approval, and the one that would show a brute-force
    # attempt. Same for a disabled identity, which is a revocation taking
    # effect, not a failed guess.
    if detail.startswith("Invalid credentials"):
        return "invalid_credentials"
    if detail.startswith("Email verification required"):
        return "email_unverified"
    if detail.startswith("Invalid tenant") or detail.startswith("Missing tenant claim"):
        return "tenant_claim_invalid"
    if detail.startswith("Missing required") or "group overage marker" in detail or detail.startswith("OIDC profile claim"):
        return "claims_invalid"
    if (
        detail.startswith("Invalid token")
        or detail.startswith("Token header")
        or detail.startswith("No matching key")
        or detail.startswith("JWKS key")
    ):
        return "invalid_token"
    if detail.startswith("JWKS document") or detail.startswith("OIDC discovery document"):
        return "provider_metadata_invalid"
    return "authentication_error"


@dataclass
class AuthAuditRecorder:
    """One owned Landscape engine shared by authentication event writes.

    Start before entering identity transactions; close after all users have
    stopped. Individual writes keep their own repository transactions.
    """

    landscape_url: str = field(repr=False)
    landscape_passphrase: str | None = field(repr=False)
    create_tables: bool
    compartment_id: str | None = None
    _db: LandscapeDB | None = field(default=None, init=False, repr=False)
    _lifecycle_lock: Lock = field(default_factory=Lock, init=False, repr=False)
    _closed: bool = field(default=False, init=False, repr=False)

    def start(self) -> LandscapeDB:
        """Initialize once, outside the Sessions write lock, before serving auth."""
        with self._lifecycle_lock:
            if self._closed:
                raise RuntimeError("Auth audit recorder is closed")
            if self._db is None:
                self._db = LandscapeDB.from_url(
                    self.landscape_url,
                    passphrase=self.landscape_passphrase,
                    create_tables=self.create_tables,
                    **postgres_engine_kwargs(self.landscape_url),
                )
            return self._db

    def close(self) -> None:
        """Dispose the owned engine once; a closed recorder cannot reopen it."""
        with self._lifecycle_lock:
            self._closed = True
            if self._db is not None:
                self._db.close()
                self._db = None

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: object) -> None:
        self.close()

    @classmethod
    def from_settings(
        cls,
        settings: WebSettings,
        deployment_state_mode: Literal["sqlite-single", "external-postgresql"] | None = None,
    ) -> AuthAuditRecorder:
        state_mode = deployment_state_mode or resolve_deployment_state_mode(settings)
        if state_mode == "external-postgresql":
            landscape_url = settings.landscape_url
            assert landscape_url is not None
        else:
            landscape_url = settings.get_landscape_url()
        return cls(
            landscape_url=landscape_url,
            landscape_passphrase=settings.landscape_passphrase,
            create_tables=state_mode == "sqlite-single",
            compartment_id=settings.compartment_id,
        )

    def _auth_audit(self, db: LandscapeDB) -> _CompartmentStampedAuthAudit:
        return _CompartmentStampedAuthAudit(RecorderFactory(db).auth_audit, self.compartment_id)

    @contextmanager
    def _open_landscape(self, operation: AuthAuditOperation) -> Iterator[LandscapeDB]:
        try:
            yield self.start()
        except (SchemaCompatibilityError, LandscapeRecordError, SQLAlchemyError, OSError) as exc:
            _slog.error(
                "auth_audit_write_failed",
                operation=operation,
                exception_class=type(exc).__name__,
            )
            raise

    def record_login_success(
        self,
        request: Request,
        *,
        provider: AuthProviderType,
        user_id: str,
        username: str,
        identity_id: str | None = None,
    ) -> None:
        # ``identity_id`` is explicit here because this row is written at the
        # SSO callback, where no token exists yet to derive it from — unlike
        # ``record_token_issued``, which reads it out of the minted token.
        with self._open_landscape(AuthAuditOperation.LOGIN_SUCCESS) as db:
            self._auth_audit(db).record_login_outcome(
                outcome="success",
                provider=provider,
                user_id=user_id,
                username=username,
                failure_category=None,
                request_id=_request_id(request),
                client_host=_client_host(request),
                user_agent=_bounded_text(_optional_header(request, "user-agent")),
                metadata=_request_metadata(request),
                identity_id=identity_id,
            )

    def record_login_success_and_token_issued(
        self,
        request: Request,
        *,
        provider: AuthProviderType,
        user_id: str,
        username: str,
        access_token: str,
    ) -> None:
        """Persist the two required login-success events atomically."""
        with self._open_landscape(AuthAuditOperation.LOGIN_SUCCESS_AND_TOKEN_ISSUED) as db:
            self._auth_audit(db).record_login_success_and_token_issued(
                provider=provider,
                identity_id=_issued_identity_id(access_token),
                user_id=user_id,
                username=username,
                request_id=_request_id(request),
                client_host=_client_host(request),
                user_agent=_bounded_text(_optional_header(request, "user-agent")),
                login_metadata=_request_metadata(request),
                token_metadata=_token_issued_metadata(
                    request,
                    access_token=access_token,
                    issuance_path="login",
                ),
            )

    def record_token_issued(
        self,
        request: Request,
        *,
        provider: AuthProviderType,
        user_id: str,
        username: str,
        access_token: str,
        issuance_path: str,
        login_request_id: str | None = None,
    ) -> None:
        with self._open_landscape(AuthAuditOperation.TOKEN_ISSUED) as db:
            self._auth_audit(db).record_token_issued(
                provider=provider,
                identity_id=_issued_identity_id(access_token),
                user_id=user_id,
                username=username,
                request_id=_request_id(request),
                client_host=_client_host(request),
                user_agent=_bounded_text(_optional_header(request, "user-agent")),
                metadata=_token_issued_metadata(
                    request,
                    access_token=access_token,
                    issuance_path=issuance_path,
                    login_request_id=login_request_id,
                ),
            )

    def record_auth_failure(
        self,
        request: Request,
        *,
        provider: AuthProviderType,
        failure_category: str,
        failure_stage: str,
        user_id: str | None,
        username: str | None,
        exception_class: str | None,
        identity_id: str | None = None,
    ) -> None:
        metadata = _request_metadata(request)
        metadata["failure_stage"] = failure_stage
        metadata["exception_class"] = exception_class
        with self._open_landscape(AuthAuditOperation.AUTH_FAILURE) as db:
            self._auth_audit(db).record_auth_failure(
                provider=provider,
                identity_id=identity_id,
                user_id=user_id,
                username=username,
                failure_category=failure_category,
                request_id=_request_id(request),
                client_host=_client_host(request),
                user_agent=_bounded_text(_optional_header(request, "user-agent")),
                metadata=metadata,
            )

    def record_login_failure(
        self,
        request: Request,
        *,
        provider: AuthProviderType,
        username: str,
        failure_category: str,
    ) -> None:
        with self._open_landscape(AuthAuditOperation.LOGIN_FAILURE) as db:
            self._auth_audit(db).record_login_outcome(
                outcome="failure",
                provider=provider,
                user_id=None,
                username=username,
                failure_category=failure_category,
                request_id=_request_id(request),
                client_host=_client_host(request),
                user_agent=_bounded_text(_optional_header(request, "user-agent")),
                metadata=_request_metadata(request),
            )

    def record_identity_admitted(
        self,
        *,
        provider: AuthProviderType,
        identity_id: str,
        username: str,
        tokens_per_day: int | None,
        storage_bytes: int | None,
    ) -> None:
        """Write the ``identity_activated`` + ``quota_set`` pair for an admission.

        Deliberately NOT request-bound, unlike every method above it. A
        self-admitting deployment activates inside the login worker, which has
        no ``Request`` to read a client host or a request id from; the
        surrounding ``login`` event carries that context and this pair is
        joined to it by ``identity_id``. Inventing request fields here would
        put fabricated provenance in the audit trail.

        Both rows are written under one Landscape open, in the order an
        administrator would read them: the identity was admitted, and this is
        the allowance it was admitted with. An activation whose quota row went
        unaudited would leave the identity's first refusal unexplainable.
        """
        with self._open_landscape(AuthAuditOperation.LOGIN_SUCCESS) as db:
            recorder = self._auth_audit(db)
            recorder.record_auth_event(
                event_type="identity_activated",
                outcome="success",
                provider=provider,
                identity_id=identity_id,
                # The USERNAME, matching every request-bound event. The
                # admission pair used to put the identity_id here, which meant
                # an administrator querying by either value saw half the
                # trail and no query returned a person's complete history.
                user_id=username,
                username=username,
                failure_category=None,
                request_id=None,
                client_host=None,
                user_agent=None,
                metadata={"activated_by": "registration_mode", "actor": "operator"},
            )
            if tokens_per_day is None or storage_bytes is None:
                # NO quota_set row. The caller writes a policy row only when
                # BOTH container defaults are configured, so this container
                # has no quota regime for the identity and there is no
                # allowance to record. Emitting the event anyway would assert
                # an allowance no row records, and point a later quota refusal
                # at corruption rather than at the missing configuration —
                # exactly backwards for whoever has to diagnose it.
                return
            recorder.record_auth_event(
                event_type="quota_set",
                outcome="success",
                provider=provider,
                identity_id=identity_id,
                # The USERNAME, matching every request-bound event. The
                # admission pair used to put the identity_id here, which meant
                # an administrator querying by either value saw half the
                # trail and no query returned a person's complete history.
                user_id=username,
                username=username,
                failure_category=None,
                request_id=None,
                client_host=None,
                user_agent=None,
                metadata={
                    "actor": "operator",
                    "tokens_per_day": tokens_per_day,
                    "storage_bytes": storage_bytes,
                    "source": "container_defaults",
                },
            )

    def record_identity_retired(
        self,
        *,
        provider: AuthProviderType,
        identity_id: str,
        username: str,
        retired_subject: str,
        reason: str,
    ) -> None:
        """Write the ``identity_disabled`` row for a credential-deletion retirement.

        A retirement IS a disable -- the row's ``access_state`` becomes
        ``disabled`` -- plus a rewrite of the ``(provider, subject)`` binding
        so no login can reach the row again; the event type is the disable's
        and the metadata carries what distinguishes it. Not request-bound: the
        deleting surface (the provider's ``delete_user`` or the ``users
        remove`` command) is the OPERATOR and has no request to read, so no
        request fields are invented. Runs inside the authority's transaction,
        so a retirement this trail cannot hold does not commit.
        """
        with self._open_landscape(AuthAuditOperation.IDENTITY_RETIRED) as db:
            self._auth_audit(db).record_auth_event(
                event_type="identity_disabled",
                outcome="success",
                provider=provider,
                identity_id=identity_id,
                user_id=username,
                username=username,
                failure_category=None,
                request_id=None,
                client_host=None,
                user_agent=None,
                metadata={
                    "actor": "operator",
                    "cause": "credential_deleted",
                    "retired_subject": _bounded_text(retired_subject),
                    "reason": _bounded_text(reason),
                },
            )

    def record_identity_rebound(
        self,
        *,
        provider: AuthProviderType,
        identity_id: str,
        username: str,
        previous_email: str,
        current_email: str,
    ) -> None:
        """Write the ``identity_disabled`` row for an R3 rebound disable.

        A rebound IS a disable -- ``access_state`` becomes ``disabled`` with
        ``disable_reason='rebound'`` -- so it takes the disable's event type
        and the metadata carries what distinguishes it from an
        administrator's. The actor is ``system``: no person decided this, and
        naming one would put an administrator's identity on a row they never
        touched.

        Not request-bound. The refused LOGIN writes its own ``auth_failure``
        row carrying the request context and the ``sso_identity_rebound``
        category; this row is the authority's state change, and the two join
        on ``identity_id``. Inventing request columns here would assert the
        disable was decided by whoever happened to trip it.

        BOTH ADDRESSES ARE RECORDED, and that is the point of the row. Which
        address a subject used to resolve to is the whole forensic content of
        a rebound: an administrator deciding whether to re-enable needs to see
        what changed to what. ``identities`` keeps current state and
        ``enable_identity`` rebases the baseline, so this trail is the only
        place the previous address survives at all.

        Runs inside the authority's transaction, so a disable this trail
        cannot hold does not commit.
        """
        with self._open_landscape(AuthAuditOperation.IDENTITY_DISABLED) as db:
            self._auth_audit(db).record_auth_event(
                event_type="identity_disabled",
                outcome="success",
                provider=provider,
                identity_id=identity_id,
                user_id=username,
                username=username,
                failure_category=None,
                request_id=None,
                client_host=None,
                user_agent=None,
                metadata={
                    "actor": "system",
                    "cause": "rebound",
                    "previous_email": _bounded_text(previous_email),
                    "current_email": _bounded_text(current_email),
                },
            )

    def record_identity_dormant(
        self,
        *,
        provider: AuthProviderType,
        identity_id: str,
        username: str,
        last_login_at: datetime,
        dormancy_days: int,
    ) -> None:
        """Write the ``identity_disabled`` row for an R9 dormancy re-pend.

        A re-pend is not a disable of the ``disabled`` kind -- the row lands
        in ``pending`` and an administrator re-admits it through the
        activation route -- but ``identity_disabled`` is the closed
        vocabulary's word for "the system took this identity out of service",
        and ``metadata.cause`` is already what distinguishes a retirement
        (``credential_deleted``) from a rebound (``rebound``). A fourteenth
        event type would cost a Landscape epoch bump and a service stop for a
        discriminator the metadata already carries, so ``state`` names the
        state the row actually reached and no reader has to infer it from the
        event type.

        The actor is ``system``: no person decided this, and naming one would
        put an administrator's identity on a row they never touched.

        Not request-bound, for the reason the rebound row is not. This row is
        the authority's state change; the refused login writes its own
        ``auth_failure`` row carrying the request context and the
        ``sso_access_pending`` category, and the two join on ``identity_id``.

        BOTH NUMBERS ARE RECORDED. ``last_login_at`` is the login the window
        was measured from -- ``identities`` is current state and this very
        transaction overwrites that column, so the moment the identity fell
        silent survives nowhere else -- and ``dormancy_days`` is the window
        in force when it tripped, which an operator who later widens the
        setting needs in order to read the row as anything but an accusation.

        Runs inside the authority's transaction, so a re-pend this trail
        cannot hold does not commit.
        """
        with self._open_landscape(AuthAuditOperation.IDENTITY_DORMANT) as db:
            self._auth_audit(db).record_auth_event(
                event_type="identity_disabled",
                outcome="success",
                provider=provider,
                identity_id=identity_id,
                user_id=username,
                username=username,
                failure_category=None,
                request_id=None,
                client_host=None,
                user_agent=None,
                metadata={
                    "actor": "system",
                    "cause": "dormant",
                    "state": "pending",
                    "last_login_at": last_login_at.isoformat(),
                    "dormancy_days": dormancy_days,
                },
            )

    def record_identity_dormancy_exempted(
        self,
        *,
        provider: AuthProviderType,
        identity_id: str,
        username: str,
        last_login_at: datetime,
        dormancy_days: int,
    ) -> None:
        """Write the row recording D34's last-admin exemption from R9.

        THE OUTCOME IS ``failure`` AND THAT IS THE POINT. The identity was
        dormant past the window and was NOT re-pended, because re-pending the
        last active human administrator walks the container to zero active
        admins by doing nothing and the first-login-only bootstrap seed
        cannot re-fire. The event type is the one the re-pend would have
        written and the outcome column says it did not happen, so a reader
        keying on ``(event_type, outcome)`` -- the pair
        ``ix_auth_events_type_outcome`` exists for -- cannot read this as a
        disable. That is the shape available rather than the shape preferred:
        ``AuthAuditEventType`` is closed and its CHECK is hand-written, so a
        dedicated event type costs a Landscape epoch bump.

        ``failure_category`` follows the auth-audit repository's own rule
        that a business-rule refusal keeps its own category rather than being
        filed as an authorization denial.

        This row is the evidence that the exemption happened. The authority
        invokes it inside its transaction, before advancing last_login_at.
        An audit failure therefore preserves the old timestamp so the next
        login must reconsider and record the exemption.
        """
        with self._open_landscape(AuthAuditOperation.IDENTITY_DORMANCY_EXEMPTED) as db:
            self._auth_audit(db).record_auth_event(
                event_type="identity_disabled",
                outcome="failure",
                provider=provider,
                identity_id=identity_id,
                user_id=username,
                username=username,
                failure_category="dormancy_last_admin_exempt",
                request_id=None,
                client_host=None,
                user_agent=None,
                metadata={
                    "actor": "system",
                    "cause": "dormant",
                    "exemption": "last_active_human_admin",
                    "last_login_at": last_login_at.isoformat(),
                    "dormancy_days": dormancy_days,
                },
            )

    def record_logout(
        self,
        request: Request,
        *,
        provider: AuthProviderType,
        identity_id: str,
        username: str,
    ) -> None:
        """Record logout after the session family's revocation commits."""
        with self._open_landscape(AuthAuditOperation.LOGOUT) as db:
            self._auth_audit(db).record_auth_event(
                event_type="logout",
                outcome="success",
                provider=provider,
                identity_id=identity_id,
                user_id=username,
                username=username,
                failure_category=None,
                request_id=_request_id(request),
                client_host=_client_host(request),
                user_agent=_bounded_text(_optional_header(request, "user-agent")),
                metadata=_request_metadata(request),
            )

    def record_identity_activated(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        identity_id: str,
        username: str,
        actor_identity_id: str | None,
        cause: AdminActivationCause,
        note: str,
        role: IdentityRole | None,
        role_id: str | None,
        retained_roles: tuple[tuple[IdentityRole, str | None], ...],
        tokens_per_day: int | None,
        storage_bytes: int | None,
        on_behalf_of: str | None,
        console_request_id: str | None,
    ) -> None:
        """Write ``identity_activated``, then ``role_granted`` and ``quota_set`` when the activation wrote them.

        One Landscape open, in the order an administrator reads them: the
        identity was admitted, this is the role it was admitted with, and
        this is its allowance. Invoked INSIDE the authority's transaction,
        so an activation this trail cannot hold does not commit.

        ``retained_roles`` NAMES THE ACCESS THE ACTIVATION DID NOT GRANT, and
        it exists because R9 made "no ``role_granted`` row" stop meaning "no
        role". A dormancy re-pend leaves an identity's grants standing, so an
        administrator re-admitting it with ``role="none"`` restores a
        deployment ``admin`` while this method writes only the
        ``identity_activated`` row -- a trail an auditor would read as an
        admission with no authority. The roles go in the metadata of that row
        rather than into ``role_granted`` rows of their own: those assert a
        grant, and each of these already has one from the day it was made.

        EACH ONE CARRIES ITS SCOPE. A deployment-wide ``admin`` and an
        ``admin`` scoped to a single compartment are different authorities --
        only the first satisfies ``_holds_deployment_admin`` -- and a bare
        list of role names cannot tell an auditor which one came back.
        """
        provenance = _admin_provenance(
            request, actor_identity_id=actor_identity_id, on_behalf_of=on_behalf_of, console_request_id=console_request_id
        )
        with self._open_landscape(AuthAuditOperation.IDENTITY_ACTIVATED) as db:
            recorder = self._auth_audit(db)
            recorder.record_auth_event(
                event_type="identity_activated",
                outcome="success",
                provider=provider,
                identity_id=identity_id,
                user_id=username,
                username=username,
                failure_category=None,
                metadata={
                    **provenance.metadata,
                    "cause": cause,
                    "note": _bounded_text(note),
                    # A list of objects, not a joined string: ``canonical_json``
                    # renders it losslessly and a reader querying the trail
                    # should not have to split text to learn whether an
                    # unscoped ``admin`` is in it. Empty for every activation
                    # of a never-activated pending row, which is every
                    # activation there was before R9.
                    "retained_roles": [{"role": role_held, "scope": scope} for role_held, scope in retained_roles],
                },
                **provenance.request_columns,
            )
            if role is not None and role_id is not None:
                recorder.record_auth_event(
                    event_type="role_granted",
                    outcome="success",
                    provider=provider,
                    identity_id=identity_id,
                    user_id=username,
                    username=username,
                    failure_category=None,
                    metadata={**provenance.metadata, "cause": cause, "role": role, "role_id": role_id, "scope": None, "expires_at": None},
                    **provenance.request_columns,
                )
            if tokens_per_day is not None and storage_bytes is not None:
                recorder.record_auth_event(
                    event_type="quota_set",
                    outcome="success",
                    provider=provider,
                    identity_id=identity_id,
                    user_id=username,
                    username=username,
                    failure_category=None,
                    metadata={
                        **provenance.metadata,
                        "tokens_per_day": tokens_per_day,
                        "storage_bytes": storage_bytes,
                        "source": "container_defaults",
                    },
                    **provenance.request_columns,
                )

    def record_identity_enabled(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        identity_id: str,
        username: str,
        actor_identity_id: str,
        note: str,
        on_behalf_of: str | None,
        console_request_id: str | None,
    ) -> None:
        provenance = _admin_provenance(
            request, actor_identity_id=actor_identity_id, on_behalf_of=on_behalf_of, console_request_id=console_request_id
        )
        with self._open_landscape(AuthAuditOperation.IDENTITY_ENABLED) as db:
            self._auth_audit(db).record_auth_event(
                event_type="identity_enabled",
                outcome="success",
                provider=provider,
                identity_id=identity_id,
                user_id=username,
                username=username,
                failure_category=None,
                metadata={**provenance.metadata, "note": _bounded_text(note)},
                **provenance.request_columns,
            )

    def record_identity_disabled(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        identity_id: str,
        username: str,
        actor_identity_id: str,
        reason: str,
        revoked_relationship_ids: tuple[str, ...],
        on_behalf_of: str | None,
        console_request_id: str | None,
    ) -> None:
        """The administrative disable; ``record_identity_retired`` is the credential-deletion form of the same event."""
        provenance = _admin_provenance(
            request, actor_identity_id=actor_identity_id, on_behalf_of=on_behalf_of, console_request_id=console_request_id
        )
        with self._open_landscape(AuthAuditOperation.IDENTITY_DISABLED) as db:
            self._auth_audit(db).record_auth_event(
                event_type="identity_disabled",
                outcome="success",
                provider=provider,
                identity_id=identity_id,
                user_id=username,
                username=username,
                failure_category=None,
                metadata={
                    **provenance.metadata,
                    "cause": "admin_disable",
                    "reason": _bounded_text(reason),
                    "revoked_relationship_ids": list(revoked_relationship_ids),
                },
                **provenance.request_columns,
            )

    def record_role_changed(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        identity_id: str,
        username: str | None,
        actor_identity_id: str,
        change: RoleChange,
        role: IdentityRole,
        role_id: str,
        scope: str | None,
        expires_at: datetime | None,
        note: str | None,
        on_behalf_of: str | None,
        console_request_id: str | None,
    ) -> None:
        provenance = _admin_provenance(
            request, actor_identity_id=actor_identity_id, on_behalf_of=on_behalf_of, console_request_id=console_request_id
        )
        with self._open_landscape(AuthAuditOperation.ROLE_CHANGED) as db:
            self._auth_audit(db).record_auth_event(
                event_type="role_granted" if change == "granted" else "role_revoked",
                outcome="success",
                provider=provider,
                identity_id=identity_id,
                user_id=username,
                username=username,
                failure_category=None,
                metadata={
                    **provenance.metadata,
                    "role": role,
                    "role_id": role_id,
                    "scope": scope,
                    "expires_at": None if expires_at is None else expires_at.isoformat(),
                    "note": _bounded_text(note),
                },
                **provenance.request_columns,
            )

    def record_relationship_changed(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        actor_identity_id: str,
        change: RelationshipChange,
        relationship_id: str,
        from_identity_id: str,
        to_identity_id: str,
        relationship_type: RelationshipType,
        note: str | None,
        on_behalf_of: str | None,
        console_request_id: str | None,
    ) -> None:
        """The row is anchored on the overseen identity (``to``); the edge's other end is metadata."""
        provenance = _admin_provenance(
            request, actor_identity_id=actor_identity_id, on_behalf_of=on_behalf_of, console_request_id=console_request_id
        )
        with self._open_landscape(AuthAuditOperation.RELATIONSHIP_CHANGED) as db:
            self._auth_audit(db).record_auth_event(
                event_type="relationship_asserted" if change == "asserted" else "relationship_revoked",
                outcome="success",
                provider=provider,
                identity_id=to_identity_id,
                user_id=None,
                username=None,
                failure_category=None,
                metadata={
                    **provenance.metadata,
                    "relationship_id": relationship_id,
                    "relationship_type": relationship_type,
                    "from_identity_id": from_identity_id,
                    "to_identity_id": to_identity_id,
                    "note": _bounded_text(note),
                },
                **provenance.request_columns,
            )

    def record_pending_identities_purged(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        outcome: PendingIdentitiesPurged,
    ) -> None:
        """Record one bounded batch summary plus one row for every identity actually deleted."""
        provenance = _admin_provenance(
            request,
            actor_identity_id=outcome.actor_identity_id,
            on_behalf_of=outcome.on_behalf_of,
            console_request_id=outcome.console_request_id,
        )
        events = [
            AuthAuditEventInput(
                event_type="pending_identities_purged",
                outcome="success",
                provider=provider,
                identity_id=None,
                user_id=None,
                username=None,
                failure_category=None,
                metadata={
                    **provenance.metadata,
                    "batch_id": outcome.batch_id,
                    "retention_days": outcome.retention_days,
                    "scope": "batch",
                    "deleted_count": len(outcome.identity_ids),
                    "deleted_identity_ids": list(outcome.identity_ids),
                    "has_more": outcome.has_more,
                },
                **provenance.request_columns,
            )
        ]
        events.extend(
            AuthAuditEventInput(
                event_type="pending_identities_purged",
                outcome="success",
                provider=provider,
                identity_id=identity_id,
                user_id=None,
                username=None,
                failure_category=None,
                metadata={
                    **provenance.metadata,
                    "batch_id": outcome.batch_id,
                    "retention_days": outcome.retention_days,
                    "scope": "identity",
                },
                **provenance.request_columns,
            )
            for identity_id in outcome.identity_ids
        )
        with self._open_landscape(AuthAuditOperation.PENDING_IDENTITIES_PURGED) as db:
            self._auth_audit(db).record_auth_events(tuple(events))

    def record_approval_requested(self, request: Request | None, *, provider: AuthProviderType, approval: ApprovalRecord) -> None:
        metadata = _request_metadata(request) if request is not None else {}
        metadata.update(
            {
                "actor": approval.requested_by_identity_id,
                "approval_id": approval.approval_id,
                "session_id": approval.session_id,
                "state_id": approval.state_id,
                "approver_identity_id": approval.approver_identity_id,
                "binding": approval.binding.as_json(),
                "note": _bounded_text(approval.request_note),
            }
        )
        with self._open_landscape(AuthAuditOperation.APPROVAL_REQUESTED) as db:
            self._auth_audit(db).record_auth_event(
                event_type="approval_requested",
                outcome="success",
                provider=provider,
                identity_id=approval.requested_by_identity_id,
                user_id=None,
                username=None,
                failure_category=None,
                request_id=None if request is None else _request_id(request),
                client_host=None if request is None else _client_host(request),
                user_agent=None if request is None else _bounded_text(_optional_header(request, "user-agent")),
                metadata=metadata,
            )

    @staticmethod
    def _approval_decided_input(
        request: Request | None,
        *,
        provider: AuthProviderType,
        approval: ApprovalRecord,
        actor_identity_id: str,
    ) -> AuthAuditEventInput:
        if approval.decision not in ("approved", "rejected", "revoked"):
            raise ValueError("record_approval_decided requires a decision or withdrawal")
        metadata = _request_metadata(request) if request is not None else {}
        metadata.update(
            {
                "actor": actor_identity_id,
                "approval_id": approval.approval_id,
                "session_id": approval.session_id,
                "state_id": approval.state_id,
                "requested_by_identity_id": approval.requested_by_identity_id,
                "approver_identity_id": approval.approver_identity_id,
                "decided_by_identity_id": approval.decided_by_identity_id,
                "decision": approval.decision,
                "note": _bounded_text(approval.decision_note),
            }
        )
        return AuthAuditEventInput(
            event_type="approval_decided",
            outcome="success",
            provider=provider,
            identity_id=actor_identity_id,
            user_id=None,
            username=None,
            failure_category=None,
            request_id=None if request is None else _request_id(request),
            client_host=None if request is None else _client_host(request),
            user_agent=None if request is None else _bounded_text(_optional_header(request, "user-agent")),
            metadata=metadata,
        )

    @staticmethod
    def _approval_superseded_input(outcome: ApprovalSupersession) -> AuthAuditEventInput:
        approval = outcome.approval
        if approval.decision != "superseded":
            raise ValueError("approval supersession audit requires a superseded row")
        return AuthAuditEventInput(
            event_type="approval_decided",
            outcome="success",
            provider=outcome.provider,
            identity_id=outcome.actor_identity_id,
            user_id=None,
            username=None,
            failure_category=None,
            request_id=None,
            client_host=None,
            user_agent=None,
            metadata={
                "actor": outcome.actor_identity_id,
                "approval_id": approval.approval_id,
                "session_id": approval.session_id,
                "state_id": approval.state_id,
                "requested_by_identity_id": approval.requested_by_identity_id,
                "approver_identity_id": approval.approver_identity_id,
                "decision": "superseded",
                "cause": outcome.cause,
                "trigger_approval_id": outcome.trigger_approval_id,
            },
        )

    def record_approval_decided(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        approval: ApprovalRecord,
        actor_identity_id: str,
    ) -> None:
        event = self._approval_decided_input(request, provider=provider, approval=approval, actor_identity_id=actor_identity_id)
        with self._open_landscape(AuthAuditOperation.APPROVAL_DECIDED) as db:
            self._auth_audit(db).record_auth_events((event,))

    def record_approval_superseded(self, outcome: ApprovalSupersession) -> None:
        event = self._approval_superseded_input(outcome)
        with self._open_landscape(AuthAuditOperation.APPROVAL_DECIDED) as db:
            self._auth_audit(db).record_auth_events((event,))

    def record_approval_rejection_with_supersessions(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        approval: ApprovalRecord,
        actor_identity_id: str,
        supersessions: tuple[ApprovalSupersession, ...],
    ) -> None:
        """Commit a rejection and every retired approval as one Landscape batch."""
        if approval.decision != "rejected" or type(supersessions) is not tuple or not supersessions:
            raise ValueError("rejection audit batch requires a rejection and supersessions")
        if any(
            item.cause != "later_rejection"
            or item.trigger_approval_id != approval.approval_id
            or item.approval.session_id != approval.session_id
            or item.approval.state_id != approval.state_id
            or item.actor_identity_id != actor_identity_id
            or item.provider != provider
            for item in supersessions
        ):
            raise AuditIntegrityError("approval retirement audit batch has mismatched custody")
        events = (
            self._approval_decided_input(request, provider=provider, approval=approval, actor_identity_id=actor_identity_id),
            *(self._approval_superseded_input(item) for item in supersessions),
        )
        with self._open_landscape(AuthAuditOperation.APPROVAL_DECIDED) as db:
            self._auth_audit(db).record_auth_events(events)

    def record_quota_set(self, request: Request | None, *, provider: AuthProviderType, change: QuotaPolicyChange) -> None:
        """Record each dimension changed before the Sessions policy transaction commits."""
        provenance = _admin_provenance(
            request,
            actor_identity_id=change.actor_identity_id,
            on_behalf_of=change.on_behalf_of,
            console_request_id=change.console_request_id,
        )
        dimensions = ("tokens", "storage") if change.dimension is None else (change.dimension,)
        with self._open_landscape(AuthAuditOperation.QUOTA_SET) as db:
            recorder = self._auth_audit(db)
            for dimension in dimensions:
                policy = change.policy
                previous = change.previous
                container = change.container_policy
                recorder.record_auth_event(
                    event_type="quota_set",
                    outcome="success",
                    provider=provider,
                    identity_id=change.identity_id,
                    user_id=None,
                    username=None,
                    failure_category=None,
                    metadata={
                        **provenance.metadata,
                        "source": "admin",
                        "action": change.action,
                        "dimension": dimension,
                        "cap": None if policy is None else (policy.tokens_per_day if dimension == "tokens" else policy.storage_bytes),
                        "previous_cap": None
                        if previous is None
                        else (previous.tokens_per_day if dimension == "tokens" else previous.storage_bytes),
                        "ceiling": None
                        if container is None
                        else (container.tokens_per_day if dimension == "tokens" else container.storage_bytes),
                        "usage": change.tokens_used_today if dimension == "tokens" else change.storage_bytes_used,
                        "tokens_per_day": None if policy is None else policy.tokens_per_day,
                        "storage_bytes": None if policy is None else policy.storage_bytes,
                        "policy_id": None if policy is None else policy.policy_id,
                        "revoked_policy_id": None if previous is None else previous.policy_id,
                    },
                    **provenance.request_columns,
                )

    def record_container_quota_set(self, *, provider: AuthProviderType, policy: ContainerQuotaPolicyRow) -> None:
        """Record configured dimensions without inventing absent ceilings."""
        with self._open_landscape(AuthAuditOperation.QUOTA_SET) as db:
            for dimension, cap in (("tokens", policy.tokens_per_day), ("storage", policy.storage_bytes)):
                if cap is None:
                    continue
                self._auth_audit(db).record_auth_event(
                    event_type="quota_set",
                    outcome="success",
                    provider=provider,
                    identity_id=None,
                    user_id=None,
                    username=None,
                    failure_category=None,
                    request_id=None,
                    client_host=None,
                    user_agent=None,
                    metadata={
                        "actor": "config",
                        "source": "config",
                        "scope": "container",
                        "action": "set",
                        "dimension": dimension,
                        "cap": cap,
                        "tokens_per_day": policy.tokens_per_day,
                        "storage_bytes": policy.storage_bytes,
                        "policy_id": policy.policy_id,
                    },
                )

    def record_quota_exceeded(self, outcome: QuotaExceeded) -> None:
        """Write the ``quota_exceeded`` row: dimension, cap, ceiling in force and measured usage (spec :834).

        Anchored on the refused identity. ``user_id``/``username`` stay NULL
        because the refusal is the authority's own act, joined to the person's
        trail by ``identity_id`` exactly as ``record_identity_dormant`` is, and no
        request column is invented for a refusal decided below the handler.
        """
        with self._open_landscape(AuthAuditOperation.QUOTA_EXCEEDED) as db:
            self._auth_audit(db).record_auth_event(
                event_type="quota_exceeded",
                outcome="failure",
                provider=outcome.provider,
                identity_id=outcome.identity_id,
                user_id=None,
                username=None,
                failure_category=f"quota_exceeded_{outcome.dimension}",
                request_id=None,
                client_host=None,
                user_agent=None,
                metadata={
                    "actor": "system",
                    "operation": outcome.operation,
                    **({"scope": outcome.scope, "limit": outcome.limit} if outcome.scope is not None else {}),
                    "dimension": outcome.dimension,
                    "cap": outcome.cap,
                    "ceiling": outcome.ceiling,
                    "usage": outcome.usage,
                    "identity_policy_id": outcome.identity_policy_id,
                    "container_policy_id": outcome.container_policy_id,
                },
            )

    def record_review_requested(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        request_id: str,
        session_id: str,
        state_id: str,
        requested_by_identity_id: str,
        reviewer_identity_id: str | None,
        note: str | None,
    ) -> None:
        provenance = _admin_provenance(request, actor_identity_id=requested_by_identity_id, on_behalf_of=None, console_request_id=None)
        with self._open_landscape(AuthAuditOperation.REVIEW_REQUESTED) as db:
            self._auth_audit(db).record_auth_event(
                event_type="review_requested",
                outcome="success",
                provider=provider,
                identity_id=requested_by_identity_id,
                user_id=None,
                username=None,
                failure_category=None,
                metadata={
                    **provenance.metadata,
                    "request_id": request_id,
                    "session_id": session_id,
                    "state_id": state_id,
                    "reviewer_identity_id": reviewer_identity_id,
                    "note": _bounded_text(note),
                },
                **provenance.request_columns,
            )

    def record_review_request_cancelled(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        request_id: str,
        session_id: str,
        state_id: str,
        requested_by_identity_id: str,
    ) -> None:
        provenance = _admin_provenance(request, actor_identity_id=requested_by_identity_id, on_behalf_of=None, console_request_id=None)
        with self._open_landscape(AuthAuditOperation.REVIEW_REQUEST_CANCELLED) as db:
            self._auth_audit(db).record_auth_event(
                event_type="review_request_cancelled",
                outcome="success",
                provider=provider,
                identity_id=requested_by_identity_id,
                user_id=None,
                username=None,
                failure_category=None,
                metadata={
                    **provenance.metadata,
                    "request_id": request_id,
                    "session_id": session_id,
                    "state_id": state_id,
                },
                **provenance.request_columns,
            )

    def record_review_attested(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        attestation_id: str,
        authorizing_request_id: str,
        session_id: str,
        state_id: str,
        payload_digest: str,
        reviewer_identity_id: str,
        author_identity_id: str,
        verdict: str,
        note: str | None,
    ) -> None:
        provenance = _admin_provenance(request, actor_identity_id=reviewer_identity_id, on_behalf_of=None, console_request_id=None)
        with self._open_landscape(AuthAuditOperation.REVIEW_ATTESTED) as db:
            self._auth_audit(db).record_auth_event(
                event_type="review_attested",
                outcome="success",
                provider=provider,
                identity_id=reviewer_identity_id,
                user_id=None,
                username=None,
                failure_category=None,
                metadata={
                    **provenance.metadata,
                    "attestation_id": attestation_id,
                    "authorizing_request_id": authorizing_request_id,
                    "session_id": session_id,
                    "state_id": state_id,
                    "payload_digest": payload_digest,
                    "author_identity_id": author_identity_id,
                    "verdict": verdict,
                    "note": _bounded_text(note),
                },
                **provenance.request_columns,
            )

    def record_library_published(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        entry_id: str,
        publisher_identity_id: str,
        actor_identity_id: str,
        payload_digest: str,
        entry_compartment_id: str,
        title: str,
        version: int,
        published_from_session_id: str | None,
    ) -> None:
        provenance = _admin_provenance(request, actor_identity_id=actor_identity_id, on_behalf_of=None, console_request_id=None)
        with self._open_landscape(AuthAuditOperation.LIBRARY_PUBLISHED) as db:
            self._auth_audit(db).record_auth_event(
                event_type="library_published",
                outcome="success",
                provider=provider,
                identity_id=publisher_identity_id,
                user_id=None,
                username=None,
                failure_category=None,
                metadata={
                    **provenance.metadata,
                    "entry_id": entry_id,
                    "payload_digest": payload_digest,
                    "entry_compartment_id": entry_compartment_id,
                    "title": _bounded_text(title),
                    "version": version,
                    "published_from_session_id": published_from_session_id,
                },
                **provenance.request_columns,
            )

    def _record_library_curation(
        self,
        request: Request | None,
        *,
        event_type: LibraryCurationEventType,
        provider: AuthProviderType,
        entry_id: str,
        publisher_identity_id: str,
        actor_identity_id: str,
        payload_digest: str,
        entry_compartment_id: str,
        note: str | None,
    ) -> None:
        provenance = _admin_provenance(request, actor_identity_id=actor_identity_id, on_behalf_of=None, console_request_id=None)
        with self._open_landscape(AuthAuditOperation.LIBRARY_CURATED) as db:
            self._auth_audit(db).record_auth_event(
                event_type=event_type,
                outcome="success",
                provider=provider,
                identity_id=publisher_identity_id,
                user_id=None,
                username=None,
                failure_category=None,
                metadata={
                    **provenance.metadata,
                    "entry_id": entry_id,
                    "payload_digest": payload_digest,
                    "entry_compartment_id": entry_compartment_id,
                    "note": _bounded_text(note),
                },
                **provenance.request_columns,
            )

    def record_library_accepted(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        entry_id: str,
        publisher_identity_id: str,
        actor_identity_id: str,
        payload_digest: str,
        entry_compartment_id: str,
        note: str | None,
    ) -> None:
        self._record_library_curation(
            request,
            event_type="library_accepted",
            provider=provider,
            entry_id=entry_id,
            publisher_identity_id=publisher_identity_id,
            actor_identity_id=actor_identity_id,
            payload_digest=payload_digest,
            entry_compartment_id=entry_compartment_id,
            note=note,
        )

    def record_library_rejected(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        entry_id: str,
        publisher_identity_id: str,
        actor_identity_id: str,
        payload_digest: str,
        entry_compartment_id: str,
        note: str | None,
    ) -> None:
        self._record_library_curation(
            request,
            event_type="library_rejected",
            provider=provider,
            entry_id=entry_id,
            publisher_identity_id=publisher_identity_id,
            actor_identity_id=actor_identity_id,
            payload_digest=payload_digest,
            entry_compartment_id=entry_compartment_id,
            note=note,
        )

    def record_library_deprecated(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        entry_id: str,
        publisher_identity_id: str,
        actor_identity_id: str,
        payload_digest: str,
        entry_compartment_id: str,
        note: str | None,
    ) -> None:
        self._record_library_curation(
            request,
            event_type="library_deprecated",
            provider=provider,
            entry_id=entry_id,
            publisher_identity_id=publisher_identity_id,
            actor_identity_id=actor_identity_id,
            payload_digest=payload_digest,
            entry_compartment_id=entry_compartment_id,
            note=note,
        )

    def record_library_recalled(
        self,
        request: Request | None,
        *,
        provider: AuthProviderType,
        entry_id: str,
        publisher_identity_id: str,
        actor_identity_id: str,
        payload_digest: str,
        entry_compartment_id: str,
        note: str | None,
    ) -> None:
        self._record_library_curation(
            request,
            event_type="library_recalled",
            provider=provider,
            entry_id=entry_id,
            publisher_identity_id=publisher_identity_id,
            actor_identity_id=actor_identity_id,
            payload_digest=payload_digest,
            entry_compartment_id=entry_compartment_id,
            note=note,
        )


class _AdminProvenanceMetadata(TypedDict):
    """The metadata every admin-mutation row starts from; the two console keys are the L0-pinned names."""

    actor: str
    on_behalf_of: str | None
    console_request_id: str | None
    method: NotRequired[str]
    path: NotRequired[str]


class _RequestColumns(TypedDict):
    """The three request-derived columns of an ``auth_events`` row, ``None`` when there was no request."""

    request_id: str | None
    client_host: str | None
    user_agent: str | None


@dataclass(frozen=True, slots=True)
class _AdminProvenance:
    """What an admin-mutation row says about who asked, and through which request."""

    metadata: _AdminProvenanceMetadata
    request_columns: _RequestColumns


def _admin_provenance(
    request: Request | None,
    *,
    actor_identity_id: str | None,
    on_behalf_of: str | None,
    console_request_id: str | None,
) -> _AdminProvenance:
    """The provenance every admin mutation row carries.

    ``actor`` is the administrator's identity_id, or ``operator`` for the
    two actor-less paths (bootstrap seed, operator CLI). The two console
    keys are ALWAYS present (L0-pinned), ``None`` for a human acting for
    themselves, so a reader never has to guess whether a missing key meant
    "not a console" or "written before the keys existed".
    """
    actor = "operator" if actor_identity_id is None else actor_identity_id
    if request is None:
        return _AdminProvenance(
            metadata={
                "actor": actor,
                AUTH_EVENT_ON_BEHALF_OF_KEY: _bounded_text(on_behalf_of),
                AUTH_EVENT_CONSOLE_REQUEST_ID_KEY: _bounded_text(console_request_id),
            },
            request_columns={"request_id": None, "client_host": None, "user_agent": None},
        )
    return _AdminProvenance(
        metadata={
            "actor": actor,
            AUTH_EVENT_ON_BEHALF_OF_KEY: _bounded_text(on_behalf_of),
            AUTH_EVENT_CONSOLE_REQUEST_ID_KEY: _bounded_text(console_request_id),
            "method": request.method,
            "path": audit_request_path(request),
        },
        request_columns={
            "request_id": _request_id(request),
            "client_host": _client_host(request),
            "user_agent": _bounded_text(_optional_header(request, "user-agent")),
        },
    )
