"""Tests for WebSecretService -- chained user -> server resolution."""

from __future__ import annotations

import threading
from inspect import Parameter, signature
from unittest.mock import Mock, patch

import pytest
import sqlalchemy as sa

from elspeth.contracts.auth import AuthProviderType
from elspeth.contracts.secrets import (
    CreateSecretResult,
    FingerprintKeyMissingError,
    SecretDecryptionError,
    SecretScope,
)
from elspeth.core.security.secret_loader import SecretNotFoundError
from elspeth.web.secrets.server_store import ServerSecretStore
from elspeth.web.secrets.service import ScopedSecretResolver, UserSecretsDisabledError, WebSecretService
from elspeth.web.secrets.user_store import UserSecretStore
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.schema import initialize_session_schema
from tests.fixtures.identities import ensure_test_identity
from tests.helpers.secret_audit import recorded_scoped_secret_accesses


@pytest.fixture(autouse=True)
def _ensure_fingerprint_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide ELSPETH_FINGERPRINT_KEY — required by _compute_fingerprint()."""
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-service-fp-key")


@pytest.fixture()
def engine() -> sa.engine.Engine:
    """In-memory SQLite engine migrated to head."""
    eng = create_session_engine("sqlite:///:memory:")
    initialize_session_schema(eng)
    with eng.begin() as conn:
        for identity_id in ("user-1", "u1"):
            ensure_test_identity(conn, identity_id=identity_id)
    return eng


@pytest.fixture()
def user_store(engine: sa.engine.Engine) -> UserSecretStore:
    """UserSecretStore backed by in-memory SQLite."""
    return UserSecretStore(engine=engine, master_key="test-master-key-32chars-minimum!")


@pytest.fixture()
def server_store(monkeypatch: pytest.MonkeyPatch) -> ServerSecretStore:
    """ServerSecretStore with TEST_KEY in allowlist."""
    monkeypatch.setenv("TEST_KEY", "env-value")
    return ServerSecretStore(allowlist=("TEST_KEY",))


@pytest.fixture()
def service(user_store: UserSecretStore, server_store: ServerSecretStore) -> WebSecretService:
    return WebSecretService(user_store=user_store, server_store=server_store)


def test_scoped_factory_is_required_for_value_resolution() -> None:
    for method_name in ("list_refs", "has_ref", "has_ref_scoped", "check_user_ref_resolvable"):
        assert "recorder" not in signature(vars(WebSecretService)[method_name]).parameters
    factory = signature(ScopedSecretResolver).parameters["secret_recorder_factory"]
    assert factory.default is Parameter.empty


def test_availability_checks_do_not_open_access_recorder(service: WebSecretService) -> None:
    recorder_factory = Mock(side_effect=AssertionError("availability checks must not open an access recorder"))
    resolver = ScopedSecretResolver(service, "local", secret_recorder_factory=recorder_factory)
    assert resolver.list_refs("user-1")
    assert resolver.has_ref("user-1", "TEST_KEY") is True
    assert resolver.has_ref_scoped("user-1", "TEST_KEY", "server") is True
    recorder_factory.assert_not_called()


class TestResolve:
    def test_user_secret_takes_priority_over_server(
        self,
        service: WebSecretService,
        user_store: UserSecretStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """When the same secret exists in both user and server stores, user wins."""
        monkeypatch.setenv("TEST_KEY", "server-value")
        user_store.set_secret("TEST_KEY", value="user-value", user_id="user-1", auth_provider_type="local")

        result = service.resolve("user-1", "TEST_KEY", auth_provider_type="local")

        assert result is not None
        assert result.value == "user-value"
        assert result.scope == "user"

    def test_server_fallback_when_user_missing(
        self,
        service: WebSecretService,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """When user has no secret, falls back to server store."""
        monkeypatch.setenv("TEST_KEY", "env-value")

        result = service.resolve("user-1", "TEST_KEY", auth_provider_type="local")

        assert result is not None
        assert result.value == "env-value"
        assert result.scope == "server"

    def test_resolve_returns_none_when_missing(self, service: WebSecretService) -> None:
        """Returns None when secret is not in either store."""
        result = service.resolve("user-1", "NONEXISTENT", auth_provider_type="local")

        assert result is None

    def test_has_ref_checks_both_scopes(
        self,
        service: WebSecretService,
        user_store: UserSecretStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """has_ref returns True for secrets in either scope."""
        monkeypatch.setenv("TEST_KEY", "env-value")
        user_store.set_secret("USER_ONLY", value="val", user_id="user-1", auth_provider_type="local")

        # Server scope
        assert service.has_ref("user-1", "TEST_KEY", auth_provider_type="local") is True
        # User scope
        assert service.has_ref("user-1", "USER_ONLY", auth_provider_type="local") is True
        # Neither
        assert service.has_ref("user-1", "NONEXISTENT", auth_provider_type="local") is False


class TestListRefs:
    def test_list_refs_merges_scopes(
        self,
        service: WebSecretService,
        user_store: UserSecretStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """list_refs returns items from both user and server stores."""
        monkeypatch.setenv("TEST_KEY", "env-value")
        user_store.set_secret("MY_SECRET", value="user-val", user_id="user-1", auth_provider_type="local")

        refs = service.list_refs("user-1", auth_provider_type="local")
        names = [r.name for r in refs]

        assert "TEST_KEY" in names
        assert "MY_SECRET" in names

    def test_list_refs_deduplicates_by_name(
        self,
        service: WebSecretService,
        user_store: UserSecretStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """When same name exists in both scopes, user scope wins in listing."""
        monkeypatch.setenv("TEST_KEY", "env-value")
        user_store.set_secret("TEST_KEY", value="user-value", user_id="user-1", auth_provider_type="local")

        refs = service.list_refs("user-1", auth_provider_type="local")
        test_key_items = [r for r in refs if r.name == "TEST_KEY"]

        assert len(test_key_items) == 1
        assert test_key_items[0].scope == "user"


class TestCrud:
    def test_set_and_delete_user_secret(
        self,
        service: WebSecretService,
    ) -> None:
        """CRUD pass-through to user store works correctly."""
        # Set
        service.set_user_secret("user-1", "MY_KEY", "my-value", auth_provider_type="local")

        result = service.resolve("user-1", "MY_KEY", auth_provider_type="local")
        assert result is not None
        assert result.value == "my-value"
        assert result.scope == "user"

        # Delete
        deleted = service.delete_user_secret("user-1", "MY_KEY", auth_provider_type="local")
        assert deleted is True

        # Gone
        result = service.resolve("user-1", "MY_KEY", auth_provider_type="local")
        assert result is None

        # Double delete
        deleted = service.delete_user_secret("user-1", "MY_KEY", auth_provider_type="local")
        assert deleted is False

    def test_set_user_secret_returns_create_result(self, service: WebSecretService) -> None:
        """set_user_secret returns a CreateSecretResult with fingerprint only.

        Eager-fingerprint design: if this call returns (instead of raising
        FingerprintKeyMissingError), the secret is persisted AND immediately
        resolvable — no TOCTOU window against a subsequent has_ref probe.
        """
        result = service.set_user_secret("user-1", "FRESH", "my-value", auth_provider_type="local")

        assert isinstance(result, CreateSecretResult)
        assert result.name == "FRESH"
        assert result.scope == "user"
        assert not hasattr(result, "available")
        assert len(result.fingerprint) == 64
        assert all(c in "0123456789abcdef" for c in result.fingerprint)

    def test_set_user_secret_raises_fingerprint_missing(self, service: WebSecretService, monkeypatch: pytest.MonkeyPatch) -> None:
        """set_user_secret propagates FingerprintKeyMissingError from the store.

        HTTP handlers map this to 503 so API consumers see deployment
        guidance instead of a generic 500.
        """
        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY")
        with pytest.raises(FingerprintKeyMissingError):
            service.set_user_secret("user-1", "FP_GONE", "val", auth_provider_type="local")


class TestCheckUserRefResolvable:
    """check_user_ref_resolvable(): typed-error variant of has_ref for HTTP.

    ``resolve()`` must keep swallowing typed errors so the pipeline-path
    aggregation invariant (``TestHasRefResolveInvariant``) is preserved —
    all misses bucket into a single ``SecretResolutionError``.

    The HTTP ``/api/secrets/{name}/validate`` endpoint needs the opposite:
    surface fingerprint-missing as 503 and decryption-failure as 409 so
    API consumers get actionable status codes.  ``check_user_ref_resolvable``
    is the adapter that provides that separate contract.
    """

    def test_returns_true_for_resolvable_user_secret(self, service: WebSecretService, user_store: UserSecretStore) -> None:
        user_store.set_secret("RESOLVABLE", value="v", user_id="u1", auth_provider_type="local")
        assert service.check_user_ref_resolvable("u1", "RESOLVABLE", auth_provider_type="local") is True

    def test_returns_false_for_absent_ref(self, service: WebSecretService) -> None:
        assert service.check_user_ref_resolvable("u1", "ABSENT", auth_provider_type="local") is False

    def test_returns_true_for_resolvable_server_secret(self, service: WebSecretService, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TEST_KEY", "env-value")
        assert service.check_user_ref_resolvable("u1", "TEST_KEY", auth_provider_type="local") is True

    def test_raises_fingerprint_missing_for_user_scope(
        self,
        service: WebSecretService,
        user_store: UserSecretStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """User-scope row + fingerprint key unset → typed error propagates."""
        user_store.set_secret("FP_USR", value="v", user_id="u1", auth_provider_type="local")
        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY")
        with pytest.raises(FingerprintKeyMissingError):
            service.check_user_ref_resolvable("u1", "FP_USR", auth_provider_type="local")

    def test_raises_fingerprint_missing_for_server_scope(self, service: WebSecretService, monkeypatch: pytest.MonkeyPatch) -> None:
        """Server-scope path also surfaces FingerprintKeyMissingError."""
        monkeypatch.setenv("TEST_KEY", "val")
        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY")
        with pytest.raises(FingerprintKeyMissingError):
            service.check_user_ref_resolvable("u1", "TEST_KEY", auth_provider_type="local")

    def test_raises_decryption_error_on_key_rotation(
        self,
        user_store: UserSecretStore,
        engine: sa.engine.Engine,
    ) -> None:
        """Key rotation surfaces as typed SecretDecryptionError (→ HTTP 409)."""
        user_store.set_secret("ROT", value="v", user_id="u1", auth_provider_type="local")
        rotated = UserSecretStore(engine=engine, master_key="rotated-master-key")
        rotated_service = WebSecretService(user_store=rotated, server_store=ServerSecretStore(()))

        with pytest.raises(SecretDecryptionError):
            rotated_service.check_user_ref_resolvable("u1", "ROT", auth_provider_type="local")

    def test_resolve_still_returns_none_for_absent_row(self, service: WebSecretService) -> None:
        """Contract preserved: resolve() still returns None for genuinely missing refs.

        This is the companion assertion — resolve() must NOT learn the
        typed-error behaviour, because that would break the pipeline-path
        aggregation invariant in TestHasRefResolveInvariant.
        """
        assert service.resolve("u1", "NEVER_EXISTED", auth_provider_type="local") is None

    def test_returns_false_when_user_secret_deleted_between_probe_and_fetch(
        self,
        service: WebSecretService,
        user_store: UserSecretStore,
    ) -> None:
        """Delete race is absence, not an exception, on the typed validate path."""
        user_store.set_secret("RACE", value="v", user_id="u1", auth_provider_type="local")

        original_probe = user_store.has_secret_record

        def has_record_then_delete(*args: object, **kwargs: object) -> bool:
            result = original_probe(*args, **kwargs)  # type: ignore[arg-type]
            user_store.delete_secret("RACE", user_id="u1", auth_provider_type="local")
            return result

        with patch.object(user_store, "has_secret_record", side_effect=has_record_then_delete):
            assert service.check_user_ref_resolvable("u1", "RACE", auth_provider_type="local") is False


class TestServerStore:
    def test_allowlist_restricts_access(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """ServerSecretStore only exposes allowlisted env vars."""
        monkeypatch.setenv("ALLOWED", "yes")
        monkeypatch.setenv("FORBIDDEN", "no")
        store = ServerSecretStore(allowlist=("ALLOWED",))

        value, ref = store.get_secret("ALLOWED")
        assert value == "yes"
        assert ref.source == "env"

        with pytest.raises(SecretNotFoundError):
            store.get_secret("FORBIDDEN")

    def test_missing_env_var_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Allowlisted but unset env var raises SecretNotFoundError."""
        monkeypatch.delenv("MISSING_KEY", raising=False)
        store = ServerSecretStore(allowlist=("MISSING_KEY",))

        with pytest.raises(SecretNotFoundError):
            store.get_secret("MISSING_KEY")

    def test_list_secrets_shows_availability(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """list_secrets shows which allowlisted vars are set vs missing."""
        monkeypatch.setenv("SET_KEY", "val")
        monkeypatch.delenv("UNSET_KEY", raising=False)
        store = ServerSecretStore(allowlist=("SET_KEY", "UNSET_KEY"))

        items = store.list_secrets()
        by_name = {i.name: i for i in items}

        assert by_name["SET_KEY"].available is True
        assert by_name["UNSET_KEY"].available is False
        assert by_name["SET_KEY"].scope == "server"
        assert by_name["SET_KEY"].source_kind == "env"


class TestScopedSecretResolver:
    """ScopedSecretResolver binds auth_provider_type for the protocol."""

    def test_satisfies_protocol(
        self,
        service: WebSecretService,
    ) -> None:
        """ScopedSecretResolver must satisfy WebSecretResolver protocol."""
        from elspeth.contracts.secrets import WebSecretResolver
        from elspeth.web.secrets.service import ScopedSecretResolver

        resolver = ScopedSecretResolver(
            service,
            auth_provider_type="local",
            secret_recorder_factory=recorded_scoped_secret_accesses,
        )
        assert isinstance(resolver, WebSecretResolver)

    def test_binds_auth_provider_for_has_ref(
        self,
        service: WebSecretService,
        user_store: UserSecretStore,
    ) -> None:
        """has_ref through scoped resolver uses the bound auth_provider_type."""
        from elspeth.web.secrets.service import ScopedSecretResolver

        user_store.set_secret("KEY", value="val", user_id="u1", auth_provider_type="oidc")
        oidc_resolver = ScopedSecretResolver(
            service,
            auth_provider_type="oidc",
            secret_recorder_factory=recorded_scoped_secret_accesses,
        )
        local_resolver = ScopedSecretResolver(
            service,
            auth_provider_type="local",
            secret_recorder_factory=recorded_scoped_secret_accesses,
        )

        assert oidc_resolver.has_ref("u1", "KEY") is True
        assert local_resolver.has_ref("u1", "KEY") is False

    def test_binds_auth_provider_for_resolve(
        self,
        service: WebSecretService,
        user_store: UserSecretStore,
    ) -> None:
        """resolve through scoped resolver uses the bound auth_provider_type."""
        from elspeth.web.secrets.service import ScopedSecretResolver

        user_store.set_secret("KEY", value="secret-val", user_id="u1", auth_provider_type="oidc")
        oidc_resolver = ScopedSecretResolver(
            service,
            auth_provider_type="oidc",
            secret_recorder_factory=recorded_scoped_secret_accesses,
        )
        local_resolver = ScopedSecretResolver(
            service,
            auth_provider_type="local",
            secret_recorder_factory=recorded_scoped_secret_accesses,
        )

        result = oidc_resolver.resolve("u1", "KEY")
        assert result is not None
        assert result.value == "secret-val"

        assert local_resolver.resolve("u1", "KEY") is None

    def test_binds_auth_provider_for_list_refs(
        self,
        service: WebSecretService,
        user_store: UserSecretStore,
    ) -> None:
        """list_refs through scoped resolver uses the bound auth_provider_type."""
        from elspeth.web.secrets.service import ScopedSecretResolver

        user_store.set_secret("A", value="v", user_id="u1", auth_provider_type="local")
        user_store.set_secret("B", value="v", user_id="u1", auth_provider_type="oidc")
        local_resolver = ScopedSecretResolver(
            service,
            auth_provider_type="local",
            secret_recorder_factory=recorded_scoped_secret_accesses,
        )

        refs = local_resolver.list_refs("u1")
        user_names = [r.name for r in refs if r.scope == "user"]
        assert "A" in user_names
        assert "B" not in user_names


class TestHasRefResolveInvariant:
    """Contract invariant: has_ref()==True implies resolve()!=None.

    This is the load-bearing contract of the availability/resolvability
    alignment fix.  If has_ref reports available but resolve fails, the
    pipeline will pass validation then fail at execution time.
    """

    def test_user_scope_has_ref_implies_resolve(
        self,
        service: WebSecretService,
        user_store: UserSecretStore,
    ) -> None:
        """has_ref==True for a user secret must mean resolve returns a result."""
        user_store.set_secret("CONTRACT", value="val", user_id="u1", auth_provider_type="local")
        assert service.has_ref("u1", "CONTRACT", auth_provider_type="local") is True
        result = service.resolve("u1", "CONTRACT", auth_provider_type="local")
        assert result is not None
        assert result.value == "val"

    def test_server_scope_has_ref_implies_resolve(
        self,
        service: WebSecretService,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """has_ref==True for a server secret must mean resolve returns a result."""
        monkeypatch.setenv("TEST_KEY", "server-val")
        assert service.has_ref("u1", "TEST_KEY", auth_provider_type="local") is True
        result = service.resolve("u1", "TEST_KEY", auth_provider_type="local")
        assert result is not None
        assert result.value == "server-val"

    def test_missing_fingerprint_key_breaks_both(
        self,
        service: WebSecretService,
        user_store: UserSecretStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """When fingerprint key is missing, has_ref must return False (not True with resolve failing)."""
        user_store.set_secret("KEY", value="val", user_id="u1", auth_provider_type="local")
        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY")
        # has_ref must be False — secret exists but is not resolvable
        assert service.has_ref("u1", "KEY", auth_provider_type="local") is False

    def test_has_ref_false_implies_resolve_none_or_raises(
        self,
        service: WebSecretService,
    ) -> None:
        """has_ref==False for a missing secret must mean resolve returns None."""
        assert service.has_ref("u1", "NONEXISTENT", auth_provider_type="local") is False
        result = service.resolve("u1", "NONEXISTENT", auth_provider_type="local")
        assert result is None

    def test_resolve_returns_none_when_user_secret_exists_but_fingerprint_key_missing(
        self,
        service: WebSecretService,
        user_store: UserSecretStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """resolve() must return None (not crash) when fingerprint key is missing.

        Regression: get_secret() used to raise RuntimeError via
        _compute_fingerprint() — resolve() only caught SecretNotFoundError,
        so the RuntimeError propagated uncaught through the pipeline.
        """
        user_store.set_secret("KEY", value="val", user_id="u1", auth_provider_type="local")
        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY")

        assert service.has_ref("u1", "KEY", auth_provider_type="local") is False
        result = service.resolve("u1", "KEY", auth_provider_type="local")
        assert result is None

    def test_resolve_returns_none_when_server_secret_exists_but_fingerprint_key_missing(
        self,
        service: WebSecretService,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Server-scope resolve() must also return None when fingerprint key is missing."""
        monkeypatch.setenv("TEST_KEY", "env-value")
        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY")

        assert service.has_ref("u1", "TEST_KEY", auth_provider_type="local") is False
        result = service.resolve("u1", "TEST_KEY", auth_provider_type="local")
        assert result is None

    def test_resolve_re_emits_after_rate_limit_window_when_fingerprint_key_missing(
        self,
        service: WebSecretService,
        user_store: UserSecretStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A missing fingerprint key must re-emit after the cooldown window.

        The resolve path still cannot raise, but operators tailing logs
        after the first failure need a periodic breadcrumb that the
        deployment is still unhealthy.
        """
        from elspeth.web.secrets import service as service_module

        user_store.set_secret("KEY", value="val", user_id="u1", auth_provider_type="local")
        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY")
        monkeypatch.setattr(service_module, "_fingerprint_missing_last_logged_at", None)
        monkeypatch.setattr(service_module, "_fingerprint_missing_suppressed", 0)
        monotonic_values = iter((100.0, 100.0, 161.0))
        monkeypatch.setattr(service_module, "_rate_limit_monotonic", lambda: next(monotonic_values))

        with patch.object(service_module, "_slog") as mock_slog:
            service.resolve("u1", "KEY", auth_provider_type="local")
            service.resolve("u1", "KEY", auth_provider_type="local")
            service.resolve("u1", "KEY", auth_provider_type="local")

        assert mock_slog.error.call_count == 2
        args, kwargs = mock_slog.error.call_args_list[0]
        assert args[0] == "secret_resolve_fingerprint_key_missing"
        assert "ELSPETH_FINGERPRINT_KEY" in kwargs["detail"]
        assert kwargs["suppressed_since_last_emit"] == 0

        args, kwargs = mock_slog.error.call_args_list[1]
        assert args[0] == "secret_resolve_fingerprint_key_missing"
        assert kwargs["suppressed_since_last_emit"] == 1

    def test_resolve_suppresses_repeated_logs_within_rate_limit_window(
        self,
        service: WebSecretService,
        user_store: UserSecretStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Repeated misses inside the cooldown window must not flood logs."""
        from elspeth.web.secrets import service as service_module

        user_store.set_secret("KEY", value="val", user_id="u1", auth_provider_type="local")
        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY")
        monkeypatch.setattr(service_module, "_fingerprint_missing_last_logged_at", None)
        monkeypatch.setattr(service_module, "_fingerprint_missing_suppressed", 0)
        monkeypatch.setattr(service_module, "_rate_limit_monotonic", lambda: 100.0)

        with patch.object(service_module, "_slog") as mock_slog:
            service.resolve("u1", "KEY", auth_provider_type="local")
            service.resolve("u1", "KEY", auth_provider_type="local")
            service.resolve("u1", "OTHER", auth_provider_type="local")

        assert mock_slog.error.call_count == 1
        assert service_module._fingerprint_missing_suppressed == 2

    def test_resolve_emits_breadcrumb_only_for_fingerprint_missing_not_generic_miss(
        self,
        service: WebSecretService,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A plain SecretNotFoundError on resolve must NOT fire the
        fingerprint-key breadcrumb.  The breadcrumb is specific to a
        deployment-error class; confusing it with a genuine cache miss
        would cause operators to chase ghost misconfigurations every
        time a pipeline references an unknown secret.
        """
        from elspeth.web.secrets import service as service_module

        # Fingerprint key IS set (the autouse fixture provides it).  The
        # lookup just misses — this is a normal validation condition.
        monkeypatch.setattr(service_module, "_fingerprint_missing_last_logged_at", None)
        monkeypatch.setattr(service_module, "_fingerprint_missing_suppressed", 0)

        with patch.object(service_module, "_slog") as mock_slog:
            result = service.resolve("u1", "NONEXISTENT", auth_provider_type="local")

        assert result is None
        assert mock_slog.error.call_count == 0

    def test_resolve_re_emits_after_rate_limit_window_when_secret_cannot_be_decrypted(
        self,
        engine: sa.engine.Engine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A swallowed SecretDecryptionError must emit a periodic breadcrumb."""
        from elspeth.web.secrets import service as service_module

        writer_store = UserSecretStore(engine=engine, master_key="test-master-key-32chars-minimum!")
        writer_store.set_secret("ROT", value="user-val", user_id="u1", auth_provider_type="local")

        rotated_user_store = UserSecretStore(engine=engine, master_key="rotated-master-key")
        rotated_service = WebSecretService(
            user_store=rotated_user_store,
            server_store=ServerSecretStore(()),
        )

        monkeypatch.setattr(service_module, "_secret_decryption_last_logged_at", None, raising=False)
        monkeypatch.setattr(service_module, "_secret_decryption_suppressed", 0, raising=False)
        monotonic_values = iter((100.0, 100.0, 161.0))
        monkeypatch.setattr(service_module, "_rate_limit_monotonic", lambda: next(monotonic_values))

        with patch.object(service_module, "_slog") as mock_slog:
            assert rotated_service.resolve("u1", "ROT", auth_provider_type="local") is None
            assert rotated_service.resolve("u1", "ROT", auth_provider_type="local") is None
            assert rotated_service.resolve("u1", "ROT", auth_provider_type="local") is None

        assert mock_slog.error.call_count == 2
        args, kwargs = mock_slog.error.call_args_list[0]
        assert args[0] == "secret_resolve_decryption_failed"
        assert "cannot be decrypted" in kwargs["detail"]
        assert kwargs["suppressed_since_last_emit"] == 0

        args, kwargs = mock_slog.error.call_args_list[1]
        assert args[0] == "secret_resolve_decryption_failed"
        assert kwargs["suppressed_since_last_emit"] == 1

    def test_resolve_emits_decryption_breadcrumb_only_for_secret_decryption_error(
        self,
        service: WebSecretService,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A plain SecretNotFoundError must not emit the decryption breadcrumb."""
        from elspeth.web.secrets import service as service_module

        monkeypatch.setattr(service_module, "_secret_decryption_last_logged_at", None, raising=False)
        monkeypatch.setattr(service_module, "_secret_decryption_suppressed", 0, raising=False)

        with patch.object(service_module, "_slog") as mock_slog:
            result = service.resolve("u1", "NONEXISTENT", auth_provider_type="local")

        assert result is None
        assert mock_slog.error.call_count == 0

    def test_fingerprint_missing_breadcrumb_counts_all_suppressed_calls_under_concurrency(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Concurrent suppressed calls must not lose count updates."""
        import time as stdlib_time

        from elspeth.web.secrets import service as service_module

        class _SlowCounter(int):
            _delay_seconds: float

            def __new__(cls, value: int, delay_seconds: float):
                obj = int.__new__(cls, value)
                obj._delay_seconds = delay_seconds
                return obj

            def __add__(self, other: int) -> int:
                stdlib_time.sleep(self._delay_seconds)
                return int(self) + other

        monkeypatch.setattr(service_module, "_fingerprint_missing_last_logged_at", 100.0)
        monkeypatch.setattr(service_module, "_fingerprint_missing_suppressed", _SlowCounter(0, 0.05))
        monkeypatch.setattr(service_module, "_rate_limit_monotonic", lambda: 100.0)

        start = threading.Barrier(6)

        def _worker() -> None:
            start.wait()
            service_module._log_fingerprint_missing_rate_limited()

        with patch.object(service_module, "_slog") as mock_slog:
            threads = [threading.Thread(target=_worker) for _ in range(5)]
            for thread in threads:
                thread.start()
            start.wait()
            for thread in threads:
                thread.join()

        assert mock_slog.error.call_count == 0
        assert service_module._fingerprint_missing_suppressed == 5

    def test_has_ref_returns_false_for_reserved_name_when_user_has_no_row(
        self,
        service: WebSecretService,
    ) -> None:
        """Probing a reserved (ELSPETH_*) name that the user has not stored
        must return False, not propagate SecretNotFoundError.

        Regression: the server store's reserved-name guard used to raise
        inside has_secret(), which turned has_ref()'s boolean composition
        (user OR server) into an uncaught 500 whenever user-scope returned
        False for a reserved name.  The boolean contract is load-bearing
        for /api/secrets/validate, composer wire-secret-ref, and pipeline
        validation's missing_refs walk.
        """
        assert service.has_ref("u1", "ELSPETH_FOO", auth_provider_type="local") is False
        assert service.resolve("u1", "ELSPETH_FOO", auth_provider_type="local") is None

    def test_has_ref_returns_true_when_user_has_reserved_name_row(
        self,
        service: WebSecretService,
        user_store: UserSecretStore,
    ) -> None:
        """User-scope stores have no reserved-prefix guard — a user may
        store 'ELSPETH_FOO' as a user secret.  When they do, has_ref must
        return True (user-scope short-circuits the OR before reaching the
        server store's reserved-name branch).
        """
        user_store.set_secret("ELSPETH_FOO", value="user-val", user_id="u1", auth_provider_type="local")
        assert service.has_ref("u1", "ELSPETH_FOO", auth_provider_type="local") is True
        result = service.resolve("u1", "ELSPETH_FOO", auth_provider_type="local")
        assert result is not None
        assert result.value == "user-val"
        assert result.scope == "user"

    def test_has_ref_reserved_name_invariant_with_missing_fingerprint_key(
        self,
        service: WebSecretService,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Reviewer's specific scenario: reserved-name probe with
        ELSPETH_FINGERPRINT_KEY unset.

        user_store.has_secret returns False early (no fingerprint key),
        the OR falls through to server_store.has_secret, which must
        return False (not raise) for the reserved name.  resolve() also
        returns None under both conditions.
        """
        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY")
        assert service.has_ref("u1", "ELSPETH_FINGERPRINT_KEY", auth_provider_type="local") is False
        assert service.resolve("u1", "ELSPETH_FINGERPRINT_KEY", auth_provider_type="local") is None

    def test_has_ref_reserved_name_with_user_row_but_fingerprint_unset(
        self,
        service: WebSecretService,
        user_store: UserSecretStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Closes the 3x2 matrix corner: user *has* a reserved-name row
        stored, but ELSPETH_FINGERPRINT_KEY becomes unset at probe time.

        user_store.has_secret's fingerprint-key gate fires first
        (returns False regardless of the stored row — audit trail is
        broken without the key).  The OR must then fall through to
        server_store.has_secret, which must return False (not raise)
        for the reserved name.  This locks in that the fingerprint gate
        is independent of the server store's reserved-name branch —
        neither is allowed to shortcut the other into an exception.
        """
        user_store.set_secret(
            "ELSPETH_FOO",
            value="user-val",
            user_id="u1",
            auth_provider_type="local",
        )
        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY")

        assert service.has_ref("u1", "ELSPETH_FOO", auth_provider_type="local") is False
        assert service.resolve("u1", "ELSPETH_FOO", auth_provider_type="local") is None

    def test_resolve_returns_none_when_user_secret_deleted_between_has_and_get(
        self,
        service: WebSecretService,
        user_store: UserSecretStore,
    ) -> None:
        """Regression for the TOCTOU race in WebSecretService.resolve.

        The refactored resolve() opens two independent reads on the user
        path (``has_secret_record`` then ``get_secret``).  A concurrent
        DELETE landing between the two makes ``get_secret`` raise
        ``SecretNotFoundError`` — resolve() must absorb it into ``None``
        so the pipeline-validation ``missing_refs`` walk can aggregate
        the miss instead of the walk itself 500-ing.

        The race window is narrower than the pre-refactor design (which
        called ``has_secret`` first, an extra read that participated in
        the race); this test still pins the "race → None" contract.
        """
        user_store.set_secret("RACE", value="v", user_id="u1", auth_provider_type="local")

        original_probe = user_store.has_secret_record

        def has_record_then_delete(*args: object, **kwargs: object) -> bool:
            result = original_probe(*args, **kwargs)  # type: ignore[arg-type]
            # Simulate a concurrent DELETE /api/secrets/{name} landing
            # inside the TOCTOU window between has_secret_record (which
            # observed the row) and get_secret (which will not).
            user_store.delete_secret("RACE", user_id="u1", auth_provider_type="local")
            return result

        with patch.object(user_store, "has_secret_record", side_effect=has_record_then_delete):
            result = service.resolve("u1", "RACE", auth_provider_type="local")

        assert result is None

    def test_resolve_returns_none_when_server_env_cleared_mid_resolve(
        self,
        service: WebSecretService,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Server-scope env clear must still absorb into None.

        The refactored resolve() calls ``server_store.get_secret``
        directly with no preceding ``has_secret`` probe, so the prior
        LBYL double-read race window is gone.  What remains is the
        simpler invariant: a server secret unavailable at the moment
        ``get_secret`` runs resolves to None rather than propagating a
        500.  Exercised by un-setting the env var BEFORE the call.
        """
        monkeypatch.setenv("TEST_KEY", "server-val")

        # Verify resolve succeeds when env is set.
        assert service.resolve("u1", "TEST_KEY", auth_provider_type="local") is not None

        # Clear env — matches what an "env cleared between reads" race
        # would leave behind by the time the next resolve call runs.
        monkeypatch.delenv("TEST_KEY", raising=False)
        assert service.resolve("u1", "TEST_KEY", auth_provider_type="local") is None

    def test_unresolvable_user_secret_shadows_server_secret_of_same_name(
        self,
        engine: sa.engine.Engine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A broken user-scoped row must not fall through to a server-scoped secret.

        list_refs() lets user scope win on name clashes but is intentionally
        metadata-only; has_ref() and resolve() must keep the same shadowing
        rule when the user copy becomes undecryptable after a web secret_key
        rotation.
        """
        monkeypatch.setenv("TEST_KEY", "server-val")
        writer_store = UserSecretStore(engine=engine, master_key="test-master-key-32chars-minimum!")
        writer_store.set_secret("TEST_KEY", value="user-val", user_id="u1", auth_provider_type="local")

        rotated_user_store = UserSecretStore(engine=engine, master_key="rotated-master-key")
        service = WebSecretService(
            user_store=rotated_user_store,
            server_store=ServerSecretStore(allowlist=("TEST_KEY",)),
        )

        refs = service.list_refs("u1", auth_provider_type="local")
        [item] = [ref for ref in refs if ref.name == "TEST_KEY"]
        assert item.scope == "user"
        assert item.available is True
        assert item.reason is None
        assert service.has_ref("u1", "TEST_KEY", auth_provider_type="local") is False
        assert service.resolve("u1", "TEST_KEY", auth_provider_type="local") is None


class TestResolveScoped:
    """``resolve_scoped`` reads exactly one store and shares ``resolve``'s
    miss contract.

    Every unresolvable condition collapses to ``None`` so that
    ``resolve_secret_refs`` (core/secrets.py) can bucket all misses into one
    ``SecretResolutionError`` — but the three conditions must stay
    distinguishable to an operator: a missing fingerprint key and an
    undecryptable row each emit their own rate-limited breadcrumb
    (``_log_fingerprint_missing_rate_limited`` /
    ``_log_secret_decryption_rate_limited``), while genuine absence emits
    nothing.  None of them may ever surface as a success, and no scope may
    fall through to another store.
    """

    @staticmethod
    def _reset_breadcrumb_state(monkeypatch: pytest.MonkeyPatch) -> None:
        from elspeth.web.secrets import service as service_module

        monkeypatch.setattr(service_module, "_fingerprint_missing_last_logged_at", None)
        monkeypatch.setattr(service_module, "_fingerprint_missing_suppressed", 0)
        monkeypatch.setattr(service_module, "_secret_decryption_last_logged_at", None)
        monkeypatch.setattr(service_module, "_secret_decryption_suppressed", 0)

    def test_each_scope_reads_only_its_own_store(
        self,
        service: WebSecretService,
        user_store: UserSecretStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Same name in both stores: the operator-selected scope decides, no shadowing."""
        monkeypatch.setenv("TEST_KEY", "server-val")
        user_store.set_secret("TEST_KEY", value="user-val", user_id="u1", auth_provider_type="local")

        user_result = service.resolve_scoped("u1", "TEST_KEY", "user", auth_provider_type="local")
        assert user_result is not None
        assert user_result.scope == "user"
        assert user_result.value == "user-val"

        server_result = service.resolve_scoped("u1", "TEST_KEY", "server", auth_provider_type="local")
        assert server_result is not None
        assert server_result.scope == "server"
        assert server_result.value == "server-val"

    def test_scope_mismatch_never_falls_through_to_the_other_store(
        self,
        service: WebSecretService,
        user_store: UserSecretStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A user-only secret asked for as server (and vice versa) is absent, not borrowed."""
        from elspeth.web.secrets import service as service_module

        self._reset_breadcrumb_state(monkeypatch)
        user_store.set_secret("USER_ONLY", value="user-val", user_id="u1", auth_provider_type="local")
        monkeypatch.setenv("TEST_KEY", "server-val")

        with patch.object(service_module, "_slog") as mock_slog:
            assert service.resolve_scoped("u1", "USER_ONLY", "server", auth_provider_type="local") is None
            assert service.resolve_scoped("u1", "TEST_KEY", "user", auth_provider_type="local") is None

        # Absence is absence: no deployment-error breadcrumb for a plain miss.
        assert mock_slog.error.call_count == 0

    def test_org_scope_has_no_store_and_never_resolves(
        self,
        service: WebSecretService,
        user_store: UserSecretStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """``org`` is a declared SecretScope with no backing store: absent in both."""
        from elspeth.web.secrets import service as service_module

        self._reset_breadcrumb_state(monkeypatch)
        monkeypatch.setenv("TEST_KEY", "server-val")
        user_store.set_secret("TEST_KEY", value="user-val", user_id="u1", auth_provider_type="local")

        with patch.object(service_module, "_slog") as mock_slog:
            assert service.resolve_scoped("u1", "TEST_KEY", "org", auth_provider_type="local") is None

        assert mock_slog.error.call_count == 0

    def test_absent_secret_returns_none_with_no_breadcrumb(
        self,
        service: WebSecretService,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """SecretNotFoundError from either store is the honest 'absent' outcome."""
        from elspeth.web.secrets import service as service_module

        self._reset_breadcrumb_state(monkeypatch)

        with patch.object(service_module, "_slog") as mock_slog:
            assert service.resolve_scoped("u1", "NONEXISTENT", "user", auth_provider_type="local") is None
            assert service.resolve_scoped("u1", "NONEXISTENT", "server", auth_provider_type="local") is None

        assert mock_slog.error.call_count == 0

    @pytest.mark.parametrize("scope", ["user", "server"])
    def test_missing_fingerprint_key_returns_none_and_emits_fingerprint_breadcrumb(
        self,
        service: WebSecretService,
        user_store: UserSecretStore,
        monkeypatch: pytest.MonkeyPatch,
        scope: str,
    ) -> None:
        """FingerprintKeyMissingError is recorded distinctly from absence and decryption failure."""
        from elspeth.web.secrets import service as service_module

        self._reset_breadcrumb_state(monkeypatch)
        monkeypatch.setenv("TEST_KEY", "server-val")
        user_store.set_secret("TEST_KEY", value="user-val", user_id="u1", auth_provider_type="local")
        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY")

        with patch.object(service_module, "_slog") as mock_slog:
            result = service.resolve_scoped("u1", "TEST_KEY", scope, auth_provider_type="local")  # type: ignore[arg-type]

        assert result is None
        assert mock_slog.error.call_count == 1
        args, kwargs = mock_slog.error.call_args_list[0]
        assert args[0] == "secret_resolve_fingerprint_key_missing"
        assert "ELSPETH_FINGERPRINT_KEY" in kwargs["detail"]

    def test_undecryptable_user_row_returns_none_and_emits_decryption_breadcrumb(
        self,
        engine: sa.engine.Engine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """SecretDecryptionError is recorded distinctly, and a same-named server secret is NOT substituted."""
        from elspeth.web.secrets import service as service_module

        self._reset_breadcrumb_state(monkeypatch)
        monkeypatch.setenv("TEST_KEY", "server-val")
        writer_store = UserSecretStore(engine=engine, master_key="test-master-key-32chars-minimum!")
        writer_store.set_secret("TEST_KEY", value="user-val", user_id="u1", auth_provider_type="local")

        rotated_service = WebSecretService(
            user_store=UserSecretStore(engine=engine, master_key="rotated-master-key"),
            server_store=ServerSecretStore(allowlist=("TEST_KEY",)),
        )

        with patch.object(service_module, "_slog") as mock_slog:
            result = rotated_service.resolve_scoped("u1", "TEST_KEY", "user", auth_provider_type="local")

        assert result is None
        assert mock_slog.error.call_count == 1
        args, kwargs = mock_slog.error.call_args_list[0]
        assert args[0] == "secret_resolve_decryption_failed"
        assert "cannot be decrypted" in kwargs["detail"]

    def test_binds_auth_provider_for_resolve_scoped(
        self,
        service: WebSecretService,
        user_store: UserSecretStore,
    ) -> None:
        """resolve_scoped through the adapter uses the bound auth_provider_type."""
        from elspeth.web.secrets.service import ScopedSecretResolver

        user_store.set_secret("KEY", value="secret-val", user_id="u1", auth_provider_type="oidc")
        oidc_resolver = ScopedSecretResolver(
            service,
            auth_provider_type="oidc",
            secret_recorder_factory=recorded_scoped_secret_accesses,
        )
        local_resolver = ScopedSecretResolver(
            service,
            auth_provider_type="local",
            secret_recorder_factory=recorded_scoped_secret_accesses,
        )

        result = oidc_resolver.resolve_scoped("u1", "KEY", "user")
        assert result is not None
        assert result.value == "secret-val"
        assert local_resolver.resolve_scoped("u1", "KEY", "user") is None


class TestHasRefScoped:
    """``has_ref_scoped`` answers from store metadata with ``resolve_scoped``'s scope semantics.

    Every case states the expected answer AND that it equals
    ``resolve_scoped(...) is not None`` over the same stores, so the two
    methods cannot drift apart without a case going red.
    """

    @staticmethod
    def _answers(
        service: WebSecretService, name: str, scope: SecretScope, *, auth_provider_type: AuthProviderType = "local"
    ) -> tuple[bool, bool]:
        exists = service.has_ref_scoped("u1", name, scope, auth_provider_type=auth_provider_type)
        resolved = service.resolve_scoped("u1", name, scope, auth_provider_type=auth_provider_type) is not None
        return exists, resolved

    @pytest.mark.parametrize("scope", ["user", "server"])
    def test_each_scope_reads_only_its_own_store(
        self,
        service: WebSecretService,
        user_store: UserSecretStore,
        monkeypatch: pytest.MonkeyPatch,
        scope: SecretScope,
    ) -> None:
        monkeypatch.setenv("TEST_KEY", "server-val")
        user_store.set_secret("TEST_KEY", value="user-val", user_id="u1", auth_provider_type="local")
        user_store.set_secret("USER_ONLY", value="user-val", user_id="u1", auth_provider_type="local")

        assert self._answers(service, "TEST_KEY", scope) == (True, True)
        assert self._answers(service, "USER_ONLY", "user") == (True, True)
        assert self._answers(service, "USER_ONLY", "server") == (False, False)

    def test_server_only_secret_is_absent_in_user_scope(self, service: WebSecretService, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TEST_KEY", "server-val")

        assert self._answers(service, "TEST_KEY", "server") == (True, True)
        assert self._answers(service, "TEST_KEY", "user") == (False, False)

    @pytest.mark.parametrize("scope", ["user", "server", "org"])
    def test_absent_secret_is_absent(self, service: WebSecretService, scope: SecretScope) -> None:
        assert self._answers(service, "NONEXISTENT", scope) == (False, False)

    def test_org_scope_has_no_store(self, service: WebSecretService, user_store: UserSecretStore, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TEST_KEY", "server-val")
        user_store.set_secret("TEST_KEY", value="user-val", user_id="u1", auth_provider_type="local")

        assert self._answers(service, "TEST_KEY", "org") == (False, False)

    @pytest.mark.parametrize("scope", ["user", "server"])
    def test_missing_fingerprint_key_is_absent(
        self,
        service: WebSecretService,
        user_store: UserSecretStore,
        monkeypatch: pytest.MonkeyPatch,
        scope: SecretScope,
    ) -> None:
        monkeypatch.setenv("TEST_KEY", "server-val")
        user_store.set_secret("TEST_KEY", value="user-val", user_id="u1", auth_provider_type="local")
        assert self._answers(service, "TEST_KEY", scope) == (True, True)

        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY")

        assert self._answers(service, "TEST_KEY", scope) == (False, False)

    def test_undecryptable_user_row_is_absent_without_server_fallback(
        self, engine: sa.engine.Engine, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TEST_KEY", "server-val")
        UserSecretStore(engine=engine, master_key="test-master-key-32chars-minimum!").set_secret(
            "TEST_KEY", value="user-val", user_id="u1", auth_provider_type="local"
        )
        rotated = WebSecretService(
            user_store=UserSecretStore(engine=engine, master_key="rotated-master-key"),
            server_store=ServerSecretStore(allowlist=("TEST_KEY",)),
        )

        assert self._answers(rotated, "TEST_KEY", "user") == (False, False)
        assert self._answers(rotated, "TEST_KEY", "server") == (True, True)

    def test_user_scope_is_absent_in_server_only_mode(
        self,
        user_store: UserSecretStore,
        server_store: ServerSecretStore,
    ) -> None:
        user_store.set_secret("USER_ONLY", value="user-val", user_id="u1", auth_provider_type="local")
        enabled = WebSecretService(user_store=user_store, server_store=server_store)
        locked = WebSecretService(user_store=user_store, server_store=server_store, user_secrets_enabled=False)

        assert self._answers(enabled, "USER_ONLY", "user") == (True, True)
        assert self._answers(locked, "USER_ONLY", "user") == (False, False)

    def test_adapter_binds_auth_provider(self, service: WebSecretService, user_store: UserSecretStore) -> None:
        from elspeth.web.secrets.service import ScopedSecretResolver

        user_store.set_secret("KEY", value="secret-val", user_id="u1", auth_provider_type="oidc")

        assert (
            ScopedSecretResolver(
                service,
                auth_provider_type="oidc",
                secret_recorder_factory=recorded_scoped_secret_accesses,
            ).has_ref_scoped("u1", "KEY", "user")
            is True
        )
        assert (
            ScopedSecretResolver(
                service,
                auth_provider_type="local",
                secret_recorder_factory=recorded_scoped_secret_accesses,
            ).has_ref_scoped("u1", "KEY", "user")
            is False
        )


class TestServerOnlyMode:
    """``user_secrets_enabled=False`` removes the user scope from every method.

    Each case stores a real user row first and proves an ENABLED service over
    the same stores sees it (positive control), so a locked-down negative
    cannot pass merely because the row was never written.
    """

    @pytest.fixture()
    def locked(self, user_store: UserSecretStore, server_store: ServerSecretStore) -> WebSecretService:
        return WebSecretService(user_store=user_store, server_store=server_store, user_secrets_enabled=False)

    def test_flag_is_published_and_defaults_to_enabled(self, service: WebSecretService, locked: WebSecretService) -> None:
        assert service.user_secrets_enabled is True
        assert locked.user_secrets_enabled is False

    def test_stored_user_row_is_not_listed(self, service: WebSecretService, locked: WebSecretService, user_store: UserSecretStore) -> None:
        user_store.set_secret("USER_ONLY", value="val", user_id="user-1", auth_provider_type="local")

        assert "USER_ONLY" in {item.name for item in service.list_refs("user-1", auth_provider_type="local")}
        locked_items = locked.list_refs("user-1", auth_provider_type="local")
        assert [(item.name, item.scope) for item in locked_items] == [("TEST_KEY", "server")]

    def test_stored_user_row_does_not_resolve_or_shadow_the_server_secret(
        self,
        service: WebSecretService,
        locked: WebSecretService,
        user_store: UserSecretStore,
    ) -> None:
        user_store.set_secret("TEST_KEY", value="user-value", user_id="user-1", auth_provider_type="local")
        user_store.set_secret("USER_ONLY", value="val", user_id="user-1", auth_provider_type="local")

        enabled = service.resolve("user-1", "TEST_KEY", auth_provider_type="local")
        assert enabled is not None and enabled.scope == "user"

        resolved = locked.resolve("user-1", "TEST_KEY", auth_provider_type="local")
        assert resolved is not None
        assert (resolved.scope, resolved.value) == ("server", "env-value")
        assert locked.resolve("user-1", "USER_ONLY", auth_provider_type="local") is None
        assert locked.has_ref("user-1", "USER_ONLY", auth_provider_type="local") is False
        assert locked.has_ref("user-1", "TEST_KEY", auth_provider_type="local") is True
        assert locked.check_user_ref_resolvable("user-1", "USER_ONLY", auth_provider_type="local") is False
        assert locked.check_user_ref_resolvable("user-1", "TEST_KEY", auth_provider_type="local") is True

    def test_explicit_user_scope_resolution_is_absent(
        self,
        service: WebSecretService,
        locked: WebSecretService,
        user_store: UserSecretStore,
    ) -> None:
        user_store.set_secret("USER_ONLY", value="val", user_id="user-1", auth_provider_type="local")

        assert service.resolve_scoped("user-1", "USER_ONLY", "user", auth_provider_type="local") is not None
        assert locked.resolve_scoped("user-1", "USER_ONLY", "user", auth_provider_type="local") is None
        assert locked.resolve_scoped("user-1", "TEST_KEY", "server", auth_provider_type="local") is not None

    def test_writes_are_refused_without_touching_the_store(self, locked: WebSecretService, user_store: UserSecretStore) -> None:
        user_store.set_secret("EXISTING", value="val", user_id="user-1", auth_provider_type="local")

        with pytest.raises(UserSecretsDisabledError, match="disabled"):
            locked.set_user_secret("user-1", "NEW_KEY", "value", auth_provider_type="local")
        with pytest.raises(UserSecretsDisabledError, match="disabled"):
            locked.delete_user_secret("user-1", "EXISTING", auth_provider_type="local")

        assert user_store.has_secret_record("NEW_KEY", user_id="user-1", auth_provider_type="local") is False
        assert user_store.has_secret_record("EXISTING", user_id="user-1", auth_provider_type="local") is True
