"""WebSecretService -- composes user + server stores; ScopedSecretResolver adapts it to WebSecretResolver."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import TYPE_CHECKING

import structlog

from elspeth.contracts.audit import SecretDeclaration
from elspeth.contracts.auth import AuthProviderType
from elspeth.contracts.secrets import (
    CreateSecretResult,
    FingerprintKeyMissingError,
    ResolvedSecret,
    ScopedSecretResolverContract,
    SecretDecryptionError,
    SecretInventoryItem,
    SecretScope,
)
from elspeth.core.security.secret_loader import SecretNotFoundError
from elspeth.web.secrets.server_store import ServerSecretStore
from elspeth.web.secrets.user_store import UserSecretStore

if TYPE_CHECKING:
    from elspeth.core.security.secret_audit import SecretAccessRecorder

_slog = structlog.get_logger()

# Rate-limit deployment-error breadcrumbs so an unconfigured environment
# remains visible to operators without flooding logs on every secret
# lookup. The resolve path intentionally swallows
# ``FingerprintKeyMissingError`` to preserve its "secret absent"
# contract, so this emission is the operator-visible signal.
_FINGERPRINT_MISSING_LOG_INTERVAL_SECONDS = 60.0
_fingerprint_missing_last_logged_at: float | None = None
_fingerprint_missing_suppressed = 0
_fingerprint_missing_state_lock = threading.Lock()
_SECRET_DECRYPTION_LOG_INTERVAL_SECONDS = 60.0
_secret_decryption_last_logged_at: float | None = None
_secret_decryption_suppressed = 0
_secret_decryption_state_lock = threading.Lock()


def _rate_limit_monotonic() -> float:
    """Return the monotonic clock used by rate-limited secret breadcrumbs."""
    return time.monotonic()


def _log_fingerprint_missing_rate_limited() -> None:
    """Emit a rate-limited breadcrumb when the resolve path swallows
    FingerprintKeyMissingError.

    This is a web-layer deployment-error slog emission, matching the
    precedent set by the app-level ``FingerprintKeyMissingError`` HTTP
    handler in :mod:`elspeth.web.app` (``http_fingerprint_key_missing``).
    The resolve path cannot raise — it supports the pipeline-validation
    aggregation invariant (all misses bucketed into a single
    ``SecretResolutionError``) — so the typed signal is converted into an
    operational breadcrumb instead of a per-request 503.

    Per the logging-telemetry-policy skill §Logging Policy: this is a deployment
    misconfiguration event, not pipeline activity.  The audit trail
    (Landscape) records WHAT the pipeline did; it does not have a slot
    for "server-wide secrets subsystem is misconfigured."  Telemetry
    would be preferred but the web layer does not yet have an
    operational-metric emitter distinct from slog.
    """
    global _fingerprint_missing_last_logged_at, _fingerprint_missing_suppressed

    with _fingerprint_missing_state_lock:
        now_monotonic = _rate_limit_monotonic()
        if (
            _fingerprint_missing_last_logged_at is not None
            and now_monotonic - _fingerprint_missing_last_logged_at < _FINGERPRINT_MISSING_LOG_INTERVAL_SECONDS
        ):
            _fingerprint_missing_suppressed += 1
            return

        suppressed_since_last_emit = _fingerprint_missing_suppressed
        _fingerprint_missing_last_logged_at = now_monotonic
        _fingerprint_missing_suppressed = 0
    _slog.error(
        "secret_resolve_fingerprint_key_missing",
        detail=(
            "ELSPETH_FINGERPRINT_KEY is unset or misconfigured; every "
            "call to WebSecretService.resolve() / resolve_scoped() will "
            "return None until the deployment environment is fixed."
        ),
        emit_interval_seconds=_FINGERPRINT_MISSING_LOG_INTERVAL_SECONDS,
        suppressed_since_last_emit=suppressed_since_last_emit,
    )


def _log_secret_decryption_rate_limited() -> None:
    """Emit a rate-limited breadcrumb when resolve() swallows SecretDecryptionError.

    Mirrors ``_log_fingerprint_missing_rate_limited``: the pipeline-path
    contract still requires ``resolve()`` to collapse unresolvable refs
    into ``None``, but operators need a deployment-visible signal when
    stored secrets have become unreadable after key rotation or corruption.
    """
    global _secret_decryption_last_logged_at, _secret_decryption_suppressed

    with _secret_decryption_state_lock:
        now_monotonic = _rate_limit_monotonic()
        if (
            _secret_decryption_last_logged_at is not None
            and now_monotonic - _secret_decryption_last_logged_at < _SECRET_DECRYPTION_LOG_INTERVAL_SECONDS
        ):
            _secret_decryption_suppressed += 1
            return

        suppressed_since_last_emit = _secret_decryption_suppressed
        _secret_decryption_last_logged_at = now_monotonic
        _secret_decryption_suppressed = 0
    _slog.error(
        "secret_resolve_decryption_failed",
        detail=(
            "A stored web secret exists but cannot be decrypted with the current "
            "server key material; affected calls to WebSecretService.resolve() / "
            "resolve_scoped() will return None until the secret is re-saved or the deployment "
            "key configuration is restored."
        ),
        emit_interval_seconds=_SECRET_DECRYPTION_LOG_INTERVAL_SECONDS,
        suppressed_since_last_emit=suppressed_since_last_emit,
    )


class UserSecretsDisabledError(Exception):
    """A user-scoped secret write was attempted in server-only mode.

    Raised when ``WebSettings.user_secrets_enabled`` is False. The REST
    layer maps it to 403; carries no secret name or value.
    """


class WebSecretService:
    """Chained secret resolution: user -> server.

    All methods require ``auth_provider_type`` to scope user secrets by
    auth provider — the web layer treats (user_id, auth_provider_type) as
    the ownership boundary.  Server secrets are deployment-scoped and do
    not use auth_provider_type.

    Also exposes ``set_user_secret`` / ``delete_user_secret`` for the
    REST API layer.

    Server-only mode (``user_secrets_enabled=False``) removes the user scope
    from every method, not just the write path: stored user rows are neither
    listed nor resolved and never shadow a server secret, so a row saved
    before lockdown cannot keep supplying a credential after it.
    """

    def __init__(self, user_store: UserSecretStore, server_store: ServerSecretStore, *, user_secrets_enabled: bool = True) -> None:
        self._user_store = user_store
        self._server_store = server_store
        self._user_secrets_enabled = user_secrets_enabled

    @property
    def user_secrets_enabled(self) -> bool:
        """False when the deployment runs in locked-down server-only mode."""
        return self._user_secrets_enabled

    def _has_user_record(self, user_id: str, name: str, *, auth_provider_type: AuthProviderType) -> bool:
        """User-scope shadowing probe; always False in server-only mode."""
        if not self._user_secrets_enabled:
            return False
        return self._user_store.has_secret_record(name, user_id=user_id, auth_provider_type=auth_provider_type)

    # -- Resolution methods ------------------------------------------------

    def list_refs(
        self,
        user_id: str,
        *,
        auth_provider_type: AuthProviderType,
        recorder: SecretAccessRecorder | None = None,
    ) -> list[SecretInventoryItem]:
        """Merge user and server inventories; user scope wins on name clash."""
        user_items = (
            {item.name: item for item in self._user_store.list_secrets(user_id=user_id, auth_provider_type=auth_provider_type)}
            if self._user_secrets_enabled
            else {}
        )
        server_items = {item.name: item for item in self._server_store.list_secrets(recorder=recorder)}
        merged = {**server_items, **user_items}  # user scope wins
        return sorted(merged.values(), key=lambda x: x.name)

    def has_ref(
        self,
        user_id: str,
        name: str,
        *,
        auth_provider_type: AuthProviderType,
        recorder: SecretAccessRecorder | None = None,
    ) -> bool:
        """Check whether *name* is resolvable in either scope.

        User scope shadows server scope by name: if the user has stored a
        row for ``name``, that row controls availability even when it is
        currently undecryptable.  This keeps validation aligned with
        list_refs(), where user scope also wins on name clash.
        """
        if self._has_user_record(user_id, name, auth_provider_type=auth_provider_type):
            attempt = None if recorder is None else recorder.begin(SecretDeclaration(env_var_name=name, source="user"))
            available = self._user_store.has_secret(name, user_id=user_id, auth_provider_type=auth_provider_type)
            if attempt is not None:
                if available:
                    attempt.success(source="user")
                else:
                    attempt.failure("invalid_response", source="user")
            return available
        attempt = None if recorder is None else recorder.begin(SecretDeclaration(env_var_name=name, source="env"))
        available = self._server_store.has_secret(name)
        if attempt is not None:
            if available:
                attempt.success(source="env")
            else:
                attempt.failure("not_found", source="env")
        return available

    def resolve(self, user_id: str, name: str, *, auth_provider_type: AuthProviderType) -> ResolvedSecret | None:
        """Resolve a secret, trying user scope first then server.

        Returns None for any condition that makes the ref unresolvable —
        genuine absence, fingerprint-key misconfiguration, or
        decryption failure.  Callers (``resolve_secret_refs`` in
        ``core/secrets.py``) batch all misses into a single
        ``SecretResolutionError`` so a pipeline-validation pass reports
        every bad ref in one round trip.

        The typed exceptions from the stores (``FingerprintKeyMissingError``,
        ``SecretDecryptionError``) are intentionally swallowed **here** to
        preserve that aggregation contract.  Callers that DO want the
        typed signal (e.g., the ``/api/secrets/{name}/validate`` HTTP
        route and the ``set_user_secret`` write path) use
        :meth:`check_user_ref_resolvable` or :meth:`set_user_secret` —
        both of which propagate the typed errors so HTTP handlers can
        map them to 503 / 409 responses.

        TOCTOU note: the fetch sequence below opens a bounded number of
        independent reads (user scope: one record probe + one row fetch;
        server scope: one env read).  A concurrent ``DELETE`` or env-clear
        landing between the probe and the fetch is absorbed into the
        "absent" bucket.
        """
        try:
            # User scope first: the record-existence probe distinguishes
            # "no user-scope row, try server" from "user-scope row exists
            # — its state controls availability (shadowing rule)".  We do
            # NOT call has_secret as a pre-check here because it eats
            # decryption failures as False; the shadowing invariant
            # requires a failing user row to NOT fall through to server.
            if self._has_user_record(user_id, name, auth_provider_type=auth_provider_type):
                value, ref = self._user_store.get_secret(name, user_id=user_id, auth_provider_type=auth_provider_type)
                return ResolvedSecret(name=name, value=value, scope="user", fingerprint=ref.fingerprint)
            # Server fallback — get_secret raises typed errors for each
            # failure class; all are absorbed into "None" below.
            value, ref = self._server_store.get_secret(name)
            return ResolvedSecret(name=name, value=value, scope="server", fingerprint=ref.fingerprint)
        except FingerprintKeyMissingError:
            # Deployment misconfiguration breadcrumb (rate limited) —
            # see ``_log_fingerprint_missing_rate_limited`` docstring.
            # Returning None preserves the pipeline-validation
            # aggregation contract (misses bucketed into a single
            # SecretResolutionError), but without this emission the
            # deployment error would be invisible to operators until
            # they hit the /validate HTTP route or the
            # ``set_user_secret`` write path.
            _log_fingerprint_missing_rate_limited()
            return None
        except SecretDecryptionError:
            _log_secret_decryption_rate_limited()
            return None
        except SecretNotFoundError:
            return None

    def resolve_scoped(
        self,
        user_id: str,
        name: str,
        scope: SecretScope,
        *,
        auth_provider_type: AuthProviderType,
    ) -> ResolvedSecret | None:
        """Resolve from exactly the operator-selected store without shadowing.

        Same miss contract as :meth:`resolve` — every unresolvable condition
        returns None so ``resolve_secret_refs`` (``core/secrets.py``) can
        bucket scoped and unscoped misses into one ``SecretResolutionError``
        — with the same operator-visible split between the conditions:
        ``FingerprintKeyMissingError`` and ``SecretDecryptionError`` each
        emit their own rate-limited breadcrumb
        (:func:`_log_fingerprint_missing_rate_limited`,
        :func:`_log_secret_decryption_rate_limited`); genuine absence
        (``SecretNotFoundError``) emits nothing.  Unlike :meth:`resolve`
        there is no fallback between stores: an undecryptable user row asked
        for as ``scope="user"`` is None even when a server secret of the same
        name exists, and a scope with no backing store (``org``) is absent by
        construction.  Pinned per exception class by
        ``tests/unit/web/secrets/test_service.py::TestResolveScoped``.
        """
        try:
            if scope == "user":
                if not self._user_secrets_enabled:
                    # Server-only mode: the user scope has no backing store,
                    # exactly like ``org`` — absent by construction.
                    return None
                value, ref = self._user_store.get_secret(name, user_id=user_id, auth_provider_type=auth_provider_type)
                return ResolvedSecret(name=name, value=value, scope="user", fingerprint=ref.fingerprint)
            if scope == "server":
                value, ref = self._server_store.get_secret(name)
                return ResolvedSecret(name=name, value=value, scope="server", fingerprint=ref.fingerprint)
            return None
        except FingerprintKeyMissingError:
            _log_fingerprint_missing_rate_limited()
            return None
        except SecretDecryptionError:
            _log_secret_decryption_rate_limited()
            return None
        except SecretNotFoundError:
            return None

    def check_user_ref_resolvable(
        self,
        user_id: str,
        name: str,
        *,
        auth_provider_type: AuthProviderType,
        recorder: SecretAccessRecorder,
    ) -> bool:
        """Typed-error variant of :meth:`has_ref` for the HTTP validate route.

        Returns True if the ref resolves right now, False if genuinely
        absent.  **Propagates** typed store errors so HTTP handlers can
        translate them into actionable status codes rather than reporting
        a silent ``available=False`` that hides the deployment issue:

        Raises
        ------
        FingerprintKeyMissingError
            ``ELSPETH_FINGERPRINT_KEY`` is unset — mapped to 503 by the
            app-level handler.
        SecretDecryptionError
            Row exists but its ciphertext cannot be decrypted (key
            rotation, corruption) — mapped to 409 with re-save guidance.

        Distinct from :meth:`resolve` because the contracts differ:
        ``resolve`` supports the pipeline-path aggregation invariant
        (all misses bucketed into a single ``SecretResolutionError``),
        while this method surfaces per-condition typed signals the HTTP
        layer needs to give an API consumer something to act on.
        """
        if self._has_user_record(user_id, name, auth_provider_type=auth_provider_type):
            # Exercises the full get_secret path so both
            # FingerprintKeyMissingError and SecretDecryptionError can
            # surface.  The plaintext is immediately discarded — this
            # method is security-equivalent to has_ref (no value leak).
            attempt = recorder.begin(SecretDeclaration(env_var_name=name, source="user"))
            try:
                _value, ref = self._user_store.get_secret(name, user_id=user_id, auth_provider_type=auth_provider_type)
            except SecretNotFoundError:
                attempt.failure("not_found", source="user")
                return False
            except Exception:
                attempt.failure("invalid_response", source="user")
                raise
            attempt.success(source="user", fingerprint=ref.fingerprint)
            return True
        # No user-scope row — check server scope.  A server-scope row
        # with fingerprint key unset will raise FingerprintKeyMissingError
        # (propagates); allowlist / env misses raise SecretNotFoundError
        # (absorbed into False below).
        attempt = recorder.begin(SecretDeclaration(env_var_name=name, source="env"))
        try:
            _value, ref = self._server_store.get_secret(name)
        except SecretNotFoundError:
            attempt.failure("not_found", source="env")
            return False
        except Exception:
            attempt.failure("invalid_response", source="env")
            raise
        attempt.success(source="env", fingerprint=ref.fingerprint)
        return True

    def has_ref_scoped(
        self,
        user_id: str,
        name: str,
        scope: SecretScope,
        *,
        auth_provider_type: AuthProviderType,
        recorder: SecretAccessRecorder | None = None,
    ) -> bool:
        """Check whether *name* is resolvable in exactly the selected store.

        Answers from store metadata (``has_secret`` of the selected store);
        the value never leaves the store.  Scope semantics match
        :meth:`resolve_scoped`: no shadowing and no fallback between stores,
        the user scope has no backing store in server-only mode, and a scope
        with no backing store (``org``) is absent by construction.  Returns
        True exactly when :meth:`resolve_scoped` would return a value.
        """
        if scope == "user":
            if not self._user_secrets_enabled:
                return False
            attempt = None if recorder is None else recorder.begin(SecretDeclaration(env_var_name=name, source="user"))
            available = self._user_store.has_secret(name, user_id=user_id, auth_provider_type=auth_provider_type)
            if attempt is not None:
                if available:
                    attempt.success(source="user")
                else:
                    attempt.failure("not_found", source="user")
            return available
        if scope == "server":
            attempt = None if recorder is None else recorder.begin(SecretDeclaration(env_var_name=name, source="env"))
            available = self._server_store.has_secret(name)
            if attempt is not None:
                if available:
                    attempt.success(source="env")
                else:
                    attempt.failure("not_found", source="env")
            return available
        return False

    # -- REST API helpers (not part of WebSecretResolver) --------------------

    def set_user_secret(self, user_id: str, name: str, value: str, *, auth_provider_type: AuthProviderType) -> CreateSecretResult:
        """Create or update a user-scoped secret.

        Returns a ``CreateSecretResult`` describing the persisted state.
        Eager-fingerprint semantics (see :meth:`UserSecretStore.set_secret`)
        guarantee that a successful return implies the secret is both
        persisted AND immediately resolvable — no TOCTOU window against
        a separate ``has_ref`` probe.

        Raises
        ------
        FingerprintKeyMissingError
            Propagated from the store when ``ELSPETH_FINGERPRINT_KEY`` is
            unset.  No row is written.  HTTP handlers map to 503.
        UserSecretsDisabledError
            The deployment runs in server-only mode.  No row is written.
        """
        if not self._user_secrets_enabled:
            raise UserSecretsDisabledError("user-scoped secrets are disabled on this deployment")
        fingerprint = self._user_store.set_secret(name, value=value, user_id=user_id, auth_provider_type=auth_provider_type)
        return CreateSecretResult(
            name=name,
            scope="user",
            fingerprint=fingerprint,
        )

    def delete_user_secret(self, user_id: str, name: str, *, auth_provider_type: AuthProviderType) -> bool:
        """Delete a user-scoped secret. Returns True if deleted.

        Raises ``UserSecretsDisabledError`` in server-only mode: the user
        scope is not served at all, so there is nothing a caller can address.
        """
        if not self._user_secrets_enabled:
            raise UserSecretsDisabledError("user-scoped secrets are disabled on this deployment")
        return self._user_store.delete_secret(name, user_id=user_id, auth_provider_type=auth_provider_type)


class ScopedSecretResolver(ScopedSecretResolverContract):
    """Binds auth_provider_type into the WebSecretResolver protocol.

    The ``WebSecretResolver`` protocol (L0) uses ``(user_id, name)`` as
    the resolution key.  The web layer scopes user secrets by
    ``(user_id, auth_provider_type, name)``.  This adapter bridges the
    gap so ``resolve_secret_refs()`` in L1 can resolve secrets without
    knowing about auth providers — preserving layer boundaries.

    ``auth_provider_type`` comes from ``WebSettings.auth_provider`` and
    is deployment-level (the same for all requests to a given server).
    """

    def __init__(
        self,
        service: WebSecretService,
        auth_provider_type: AuthProviderType,
        *,
        secret_recorder_factory: Callable[[], AbstractContextManager[SecretAccessRecorder]] | None = None,
    ) -> None:
        self._service = service
        self._auth_provider_type = auth_provider_type
        self._secret_recorder_factory = secret_recorder_factory

    def list_refs(self, user_id: str) -> list[SecretInventoryItem]:
        if self._secret_recorder_factory is None:
            return self._service.list_refs(user_id, auth_provider_type=self._auth_provider_type)
        with self._secret_recorder_factory() as recorder:
            return self._service.list_refs(user_id, auth_provider_type=self._auth_provider_type, recorder=recorder)

    def has_ref(self, user_id: str, name: str) -> bool:
        if self._secret_recorder_factory is None:
            return self._service.has_ref(user_id, name, auth_provider_type=self._auth_provider_type)
        with self._secret_recorder_factory() as recorder:
            return self._service.has_ref(user_id, name, auth_provider_type=self._auth_provider_type, recorder=recorder)

    def has_ref_scoped(self, user_id: str, name: str, scope: SecretScope) -> bool:
        if self._secret_recorder_factory is None:
            return self._service.has_ref_scoped(user_id, name, scope, auth_provider_type=self._auth_provider_type)
        with self._secret_recorder_factory() as recorder:
            return self._service.has_ref_scoped(
                user_id,
                name,
                scope,
                auth_provider_type=self._auth_provider_type,
                recorder=recorder,
            )

    def resolve(self, user_id: str, name: str) -> ResolvedSecret | None:
        return self._service.resolve(user_id, name, auth_provider_type=self._auth_provider_type)

    def resolve_scoped(self, user_id: str, name: str, scope: SecretScope) -> ResolvedSecret | None:
        return self._service.resolve_scoped(user_id, name, scope, auth_provider_type=self._auth_provider_type)
