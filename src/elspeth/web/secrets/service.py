"""WebSecretService -- composes user + server stores; ScopedSecretResolver adapts it to WebSecretResolver."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import TYPE_CHECKING

from elspeth.contracts.audit import SecretResolutionOccurrenceKind
from elspeth.contracts.auth import AuthProviderType
from elspeth.contracts.secrets import (
    CreateSecretResult,
    ResolvedSecret,
    ScopedSecretResolverContract,
    SecretInventoryItem,
    SecretScope,
)
from elspeth.core.security.secret_loader import SecretNotFoundError
from elspeth.web.secrets.server_store import ServerSecretStore
from elspeth.web.secrets.user_store import UserSecretStore

if TYPE_CHECKING:
    from elspeth.core.security.secret_audit import SecretAccessRecorder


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

    def declares_ref(
        self,
        user_id: str,
        name: str,
        scope: SecretScope | None,
        *,
        auth_provider_type: AuthProviderType,
    ) -> bool:
        """Decide from owned store declarations, without reading a secret value."""
        if scope == "org":
            raise ValueError("Organization-scoped secret references have no configured store")
        if scope == "user":
            return self._user_secrets_enabled and self._has_user_record(user_id, name, auth_provider_type=auth_provider_type)
        if scope == "server":
            return self._server_store.declares_secret(name)
        return self._has_user_record(user_id, name, auth_provider_type=auth_provider_type) or self._server_store.declares_secret(name)

    # -- Resolution methods ------------------------------------------------

    def list_refs(self, user_id: str, *, auth_provider_type: AuthProviderType) -> list[SecretInventoryItem]:
        """Merge user and server inventories; user scope wins on name clash."""
        user_items = (
            {item.name: item for item in self._user_store.list_secrets(user_id=user_id, auth_provider_type=auth_provider_type)}
            if self._user_secrets_enabled
            else {}
        )
        server_items = {item.name: item for item in self._server_store.list_secrets()}
        merged = {**server_items, **user_items}  # user scope wins
        return sorted(merged.values(), key=lambda x: x.name)

    def has_ref(self, user_id: str, name: str, *, auth_provider_type: AuthProviderType) -> bool:
        """Check whether *name* is resolvable in either scope.

        User scope shadows server scope by name: if the user has stored a
        row for ``name``, that row controls availability even when it is
        currently undecryptable.  This keeps validation aligned with
        list_refs(), where user scope also wins on name clash.
        """
        if self._has_user_record(user_id, name, auth_provider_type=auth_provider_type):
            return self._user_store.has_secret(name, user_id=user_id, auth_provider_type=auth_provider_type)
        return self._server_store.has_secret(name)

    def resolve(self, user_id: str, name: str, *, auth_provider_type: AuthProviderType) -> ResolvedSecret | None:
        """Resolve a secret, trying user scope first then server.

        Genuine absence returns None. Owned store failures propagate so the
        caller can record the closed failure class before aggregating refs.

        TOCTOU note: the fetch sequence below opens a bounded number of
        independent reads (user scope: one record probe + one row fetch;
        server scope: one env read).  A concurrent ``DELETE`` or env-clear
        landing between the probe and the fetch is absorbed into the
        "absent" bucket.
        """
        try:
            if self._has_user_record(user_id, name, auth_provider_type=auth_provider_type):
                value, ref = self._user_store.get_secret(name, user_id=user_id, auth_provider_type=auth_provider_type)
                return ResolvedSecret(name=name, value=value, scope="user", fingerprint=ref.fingerprint)
            if not self._server_store.declares_secret(name):
                return None
            value, ref = self._server_store.get_secret(name)
            return ResolvedSecret(name=name, value=value, scope="server", fingerprint=ref.fingerprint)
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

        Genuine absence returns None and owned store failures propagate. There
        is no fallback between stores; organization scope has no configured
        store and is refused.
        """
        try:
            if scope == "org":
                raise ValueError("Organization-scoped secret references have no configured store")
            if scope == "user":
                if not self._user_secrets_enabled:
                    # Server-only mode: the user scope has no backing store,
                    # exactly like ``org`` — absent by construction.
                    return None
                value, ref = self._user_store.get_secret(name, user_id=user_id, auth_provider_type=auth_provider_type)
                return ResolvedSecret(name=name, value=value, scope="user", fingerprint=ref.fingerprint)
            if not self._server_store.declares_secret(name):
                return None
            value, ref = self._server_store.get_secret(name)
            return ResolvedSecret(name=name, value=value, scope="server", fingerprint=ref.fingerprint)
        except SecretNotFoundError:
            return None

    def check_user_ref_resolvable(
        self,
        user_id: str,
        name: str,
        *,
        auth_provider_type: AuthProviderType,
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
            try:
                self._user_store.get_secret(name, user_id=user_id, auth_provider_type=auth_provider_type)
            except SecretNotFoundError:
                return False
            return True
        if not self._server_store.declares_secret(name):
            return False
        # No user-scope row — check server scope.  A server-scope row
        # with fingerprint key unset will raise FingerprintKeyMissingError
        # (propagates); allowlist / env misses raise SecretNotFoundError
        # (absorbed into False below).
        try:
            self._server_store.get_secret(name)
        except SecretNotFoundError:
            return False
        return True

    def has_ref_scoped(
        self,
        user_id: str,
        name: str,
        scope: SecretScope,
        *,
        auth_provider_type: AuthProviderType,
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
            return self._user_store.has_secret(name, user_id=user_id, auth_provider_type=auth_provider_type)
        if scope == "server":
            return self._server_store.has_secret(name)
        raise ValueError("Organization-scoped secret references have no configured store")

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
        secret_recorder_factory: Callable[[SecretResolutionOccurrenceKind, str | None], AbstractContextManager[SecretAccessRecorder]],
    ) -> None:
        self._service = service
        self._auth_provider_type = auth_provider_type
        self._secret_recorder_factory = secret_recorder_factory

    def list_refs(self, user_id: str) -> list[SecretInventoryItem]:
        return self._service.list_refs(user_id, auth_provider_type=self._auth_provider_type)

    def declares_ref(self, user_id: str, name: str, scope: SecretScope | None) -> bool:
        return self._service.declares_ref(
            user_id,
            name,
            scope,
            auth_provider_type=self._auth_provider_type,
        )

    def access_recorder(
        self,
        occurrence_kind: SecretResolutionOccurrenceKind = "web_validate",
        run_id: str | None = None,
    ) -> AbstractContextManager[SecretAccessRecorder]:
        """Return one request occurrence on the process-owned audit handle."""
        return self._secret_recorder_factory(occurrence_kind, run_id)

    def has_ref(self, user_id: str, name: str) -> bool:
        return self._service.has_ref(user_id, name, auth_provider_type=self._auth_provider_type)

    def has_ref_scoped(self, user_id: str, name: str, scope: SecretScope) -> bool:
        return self._service.has_ref_scoped(user_id, name, scope, auth_provider_type=self._auth_provider_type)

    def resolve(self, user_id: str, name: str) -> ResolvedSecret | None:
        return self._service.resolve(user_id, name, auth_provider_type=self._auth_provider_type)

    def resolve_scoped(self, user_id: str, name: str, scope: SecretScope) -> ResolvedSecret | None:
        return self._service.resolve_scoped(user_id, name, scope, auth_provider_type=self._auth_provider_type)
