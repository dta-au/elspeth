"""Tests for catalog API routes via TestClient."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from pydantic import SecretBytes

from elspeth.contracts.enums import Determinism
from elspeth.plugins.infrastructure.discovery import create_dynamic_hookimpl
from elspeth.plugins.infrastructure.manager import PluginManager, get_shared_plugin_manager
from elspeth.plugins.sinks.database_sink import DatabaseSink
from elspeth.plugins.sources.csv_source import CSVSource
from elspeth.plugins.transforms.llm.transform import LLMTransform
from elspeth.plugins.transforms.report_assemble import ReportAssemble
from elspeth.plugins.transforms.value_transform import ValueTransform
from elspeth.web.auth.middleware import get_current_user
from elspeth.web.auth.models import UserIdentity
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.catalog.protocol import PluginKind
from elspeth.web.catalog.routes import catalog_router
from elspeth.web.catalog.service import CatalogServiceImpl
from elspeth.web.composer.tools import _common as tool_common
from elspeth.web.composer.tools._common import ToolContext, _validate_plugin_name
from elspeth.web.config import WebSettings
from elspeth.web.plugin_policy.availability import build_plugin_snapshot
from elspeth.web.plugin_policy.compiler import compile_web_plugin_policy
from elspeth.web.plugin_policy.models import PluginUnavailableReason
from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry, RuntimeWebPluginConfig
from tests.unit.web._sync_asgi_client import SyncASGITestClient as TestClient


@pytest.fixture
def catalog(plugin_manager: PluginManager) -> CatalogServiceImpl:
    return CatalogServiceImpl(plugin_manager)


@pytest.fixture
def client(catalog: CatalogServiceImpl) -> TestClient:
    """TestClient with catalog router mounted."""
    return _build_client(catalog)


def _build_client(
    catalog: CatalogServiceImpl,
    *,
    snapshot_catalog: CatalogServiceImpl | None = None,
    raise_server_exceptions: bool = True,
) -> TestClient:
    app = FastAPI()
    app.state.catalog_service = catalog
    settings = WebSettings(
        composer_max_composition_turns=4,
        composer_context_max_prompt_tokens=200_000,
        composer_planner_max_request_bytes=1_600_000,
        composer_max_discovery_turns=4,
        composer_timeout_seconds=60,
        composer_rate_limit_per_minute=20,
        shareable_link_signing_key=SecretBytes(b"0123456789abcdef0123456789abcdef"),
        llm_profiles={
            "task-role": {
                "provider": "bedrock",
                "model": "bedrock/anthropic.claude-3-haiku-20240307-v1:0",
            }
        },
        default_llm_profile="task-role",
        plugin_allowlist=(
            "transform:value_transform",
            "transform:report_assemble",
            "sink:database",
        ),
    )
    runtime = RuntimeWebPluginConfig.from_settings(settings)
    policy = compile_web_plugin_policy(registry=get_shared_plugin_manager(), settings=runtime)
    profiles = OperatorProfileRegistry(policy=policy, settings=runtime)

    class _Inventory:
        def has_server_ref(self, name: str) -> bool:
            return False

        def has_user_ref(self, principal: str, name: str) -> bool:
            return False

        def has_ref(self, principal: str, name: str) -> bool:
            return False

        def server_generation(self, name: str) -> str | None:
            return None

        def user_generation(self, principal: str, name: str) -> str | None:
            return None

    app.state.web_plugin_policy = policy
    app.state.operator_profile_registry = profiles
    app.state.plugin_snapshot_factory = lambda user: build_plugin_snapshot(
        policy=policy,
        catalog=snapshot_catalog if snapshot_catalog is not None else catalog,
        profiles=profiles,
        principal_scope=f"local:{user.user_id}",
        secret_inventory=_Inventory(),
        generation_key=b"catalog-route-test-key",
    )
    app.dependency_overrides[get_current_user] = lambda: UserIdentity(user_id="alice", username="alice")
    app.include_router(catalog_router, prefix="/api/catalog")
    return TestClient(app, raise_server_exceptions=raise_server_exceptions)


def _catalog_with_malformed_profile_schema() -> CatalogServiceImpl:
    class _MalformedLLM(LLMTransform):
        determinism = Determinism.NON_DETERMINISTIC

        @classmethod
        def get_config_schema(cls) -> dict[str, Any]:
            return {**super().get_config_schema(), "discriminator": []}

    manager = PluginManager()
    manager.register(create_dynamic_hookimpl([_MalformedLLM], "elspeth_get_transforms"))
    return CatalogServiceImpl(manager)


class TestListSources:
    """GET /api/catalog/sources"""

    def test_returns_200(self, client: TestClient) -> None:
        resp = client.get("/api/catalog/sources")
        assert resp.status_code == 200

    def test_returns_json_array(self, client: TestClient) -> None:
        resp = client.get("/api/catalog/sources")
        data = resp.json()
        assert isinstance(data, list)
        assert len(data) > 0

    def test_each_entry_has_required_fields(self, client: TestClient) -> None:
        resp = client.get("/api/catalog/sources")
        for entry in resp.json():
            assert "name" in entry
            assert "description" in entry
            assert "plugin_type" in entry
            assert "config_fields" in entry
            assert entry["plugin_type"] == "source"

    def test_csv_source_present(self, client: TestClient) -> None:
        resp = client.get("/api/catalog/sources")
        names = [e["name"] for e in resp.json()]
        assert "csv" in names

    def test_text_source_present(self, client: TestClient) -> None:
        resp = client.get("/api/catalog/sources")
        names = [e["name"] for e in resp.json()]
        assert "text" in names

    def test_internal_null_source_is_not_listed(self, client: TestClient) -> None:
        resp = client.get("/api/catalog/sources")
        assert resp.status_code == 200
        sources = resp.json()

        assert "null" not in {source["name"] for source in sources}
        assert "source:null" not in {f"{source['plugin_type']}:{source['name']}" for source in sources}

    def test_csv_source_summary_includes_reference_content(self, client: TestClient) -> None:
        """Wire-shape pin: catalog API returns canonical CSV reference content."""
        resp = client.get("/api/catalog/sources")
        assert resp.status_code == 200
        sources = resp.json()
        csv = next(s for s in sources if s["name"] == "csv")
        assert csv["usage_when_to_use"] is not None
        assert "tabular" in csv["capability_tags"]
        # io_read is the kind-default determinism for sources; the catalog
        # suppresses default-derived flags so the strip only shows author
        # decisions. csv inherits the default, so no determinism flag.
        assert "io_read" not in csv["audit_characteristics"]
        assert "coerce" in csv["audit_characteristics"]  # author-declared
        assert "quarantine" in csv["audit_characteristics"]  # author-declared


class TestListTransforms:
    """GET /api/catalog/transforms"""

    def test_returns_200(self, client: TestClient) -> None:
        resp = client.get("/api/catalog/transforms")
        assert resp.status_code == 200

    def test_returns_json_array(self, client: TestClient) -> None:
        resp = client.get("/api/catalog/transforms")
        data = resp.json()
        assert isinstance(data, list)
        assert len(data) > 0

    def test_required_field_mapper_present(self, client: TestClient) -> None:
        resp = client.get("/api/catalog/transforms")
        names = [e["name"] for e in resp.json()]
        assert "field_mapper" in names
        assert "passthrough" not in names

    def test_all_entries_have_transform_type(self, client: TestClient) -> None:
        resp = client.get("/api/catalog/transforms")
        entries = resp.json()
        assert len(entries) > 0, "catalog returned no entries; type assertion would be vacuously true"
        for entry in entries:
            assert entry["plugin_type"] == "transform"


class TestListSinks:
    """GET /api/catalog/sinks"""

    def test_returns_200(self, client: TestClient) -> None:
        resp = client.get("/api/catalog/sinks")
        assert resp.status_code == 200

    def test_csv_sink_present(self, client: TestClient) -> None:
        resp = client.get("/api/catalog/sinks")
        names = [e["name"] for e in resp.json()]
        assert "csv" in names


@pytest.mark.parametrize(
    ("endpoint", "plugin_name", "plugin_cls"),
    (
        ("/api/catalog/sources", "csv", CSVSource),
        ("/api/catalog/transforms", "value_transform", ValueTransform),
        ("/api/catalog/transforms", "report_assemble", ReportAssemble),
        ("/api/catalog/sinks", "database", DatabaseSink),
    ),
)
def test_list_routes_preserve_reference_content(
    client: TestClient,
    endpoint: str,
    plugin_name: str,
    plugin_cls: type[CSVSource] | type[ValueTransform] | type[ReportAssemble] | type[DatabaseSink],
) -> None:
    response = client.get(endpoint)
    assert response.status_code == 200
    summary = next(item for item in response.json() if item["name"] == plugin_name)

    assert summary["usage_when_to_use"] == plugin_cls.usage_when_to_use
    assert summary["usage_when_not_to_use"] == plugin_cls.usage_when_not_to_use
    assert summary["example_use"] == plugin_cls.example_use
    assert summary["capability_tags"] == list(plugin_cls.capability_tags)


class TestGetSchema:
    """GET /api/catalog/{type}/{name}/schema"""

    def test_csv_source_schema_200(self, client: TestClient) -> None:
        resp = client.get("/api/catalog/sources/csv/schema")
        assert resp.status_code == 200
        data = resp.json()
        assert data["name"] == "csv"
        assert data["plugin_type"] == "source"
        assert "json_schema" in data
        assert "properties" in data["json_schema"]

    def test_field_mapper_transform_schema_200(self, client: TestClient) -> None:
        resp = client.get("/api/catalog/transforms/field_mapper/schema")
        assert resp.status_code == 200
        data = resp.json()
        assert data["name"] == "field_mapper"
        assert data["plugin_type"] == "transform"

    def test_csv_sink_schema_200(self, client: TestClient) -> None:
        resp = client.get("/api/catalog/sinks/csv/schema")
        assert resp.status_code == 200

    def test_text_source_schema_200(self, client: TestClient) -> None:
        resp = client.get("/api/catalog/sources/text/schema")
        assert resp.status_code == 200
        data = resp.json()
        assert data["name"] == "text"
        assert data["plugin_type"] == "source"

    def test_disabled_null_source_schema_is_hidden(self, client: TestClient) -> None:
        resp = client.get("/api/catalog/sources/null/schema")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "plugin_not_enabled"
        assert resp.headers["cache-control"] == "private, no-store"
        assert resp.headers["vary"] == "Authorization, Cookie"
        assert resp.headers["x-elspeth-plugin-snapshot"]

    def test_snapshot_listed_unknown_plugin_is_server_error(self, catalog: CatalogServiceImpl) -> None:
        missing_catalog = CatalogServiceImpl(PluginManager())
        with _build_client(missing_catalog, snapshot_catalog=catalog, raise_server_exceptions=False) as client:
            response = client.get("/api/catalog/sources/csv/schema")
        assert response.status_code == 500

    def test_malformed_profile_schema_is_server_error(self, catalog: CatalogServiceImpl) -> None:
        malformed_catalog = _catalog_with_malformed_profile_schema()
        with _build_client(malformed_catalog, snapshot_catalog=catalog, raise_server_exceptions=False) as client:
            response = client.get("/api/catalog/transforms/llm/schema")
        assert response.status_code == 500

    def test_unknown_type_returns_404(self, client: TestClient) -> None:
        resp = client.get("/api/catalog/widgets/csv/schema")
        assert resp.status_code == 404
        assert "Unknown plugin type" in resp.json()["detail"]

    def test_unknown_name_returns_404(self, client: TestClient) -> None:
        resp = client.get("/api/catalog/sources/nonexistent_xyz/schema")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "plugin_not_enabled"

    def test_malformed_name_returns_private_404(self, client: TestClient) -> None:
        resp = client.get("/api/catalog/sources/bad%20name/schema")
        assert resp.status_code == 404
        assert resp.json() == {"detail": "plugin_not_enabled"}
        assert resp.headers["cache-control"] == "private, no-store"
        assert resp.headers["vary"] == "Authorization, Cookie"

    def test_unknown_name_includes_available_list(self, client: TestClient) -> None:
        resp = client.get("/api/catalog/sources/nonexistent_xyz/schema")
        assert "Available:" not in resp.json()["detail"]

    def test_disabled_direct_schema_cannot_enumerate_plugin(self, client: TestClient) -> None:
        response = client.get("/api/catalog/transforms/azure_prompt_shield/schema")
        assert response.status_code == 404
        assert "azure_prompt_shield" not in response.json()["detail"]


@pytest.mark.parametrize(
    ("kind", "path", "name"),
    [("source", "sources", "csv"), ("transform", "transforms", "field_mapper"), ("sink", "sinks", "csv")],
)
def test_catalog_http_projects_all_hint_texts_in_order(
    client: TestClient, catalog: CatalogServiceImpl, kind: PluginKind, path: str, name: str
) -> None:
    owned = catalog.get_schema(kind, name)
    assert owned.composer_hints
    expected = [hint.text for hint in owned.composer_hints]

    listing = client.get(f"/api/catalog/{path}")
    detail = client.get(f"/api/catalog/{path}/{name}/schema")
    assert listing.status_code == detail.status_code == 200
    summary = next(item for item in listing.json() if item["name"] == name)
    assert summary["composer_hints"] == detail.json()["composer_hints"] == expected
    if kind == "source":
        assert any(hint.requires_tools == frozenset({"inspect_source"}) for hint in owned.composer_hints)
    assert owned.model_dump()["composer_hints"] == [hint.to_wire() for hint in owned.composer_hints]


def test_composer_plugin_name_keeps_not_enabled_code(client: TestClient) -> None:
    user = UserIdentity(user_id="alice", username="alice")
    snapshot = client.app.state.plugin_snapshot_factory(user)
    view = PolicyCatalogView(client.app.state.catalog_service, snapshot, client.app.state.operator_profile_registry)
    violation = _validate_plugin_name(ToolContext(catalog=view, plugin_snapshot=snapshot), "source", "null")
    assert violation is not None
    assert violation.error_code is PluginUnavailableReason.NOT_AUTHORIZED


def _composer_catalog_fault(context: ToolContext, plugin_type: PluginKind, name: str) -> BaseException:
    """Run the composer's plugin-name check and return the fault it raised.

    The owned fault type is looked up only once an exception is in flight, so a
    tree where the check answers a catalog fault with a policy verdict fails on
    that verdict, not on the lookup.
    """
    verdict = None
    try:
        verdict = _validate_plugin_name(context, plugin_type, name)
    except tool_common.ComposerCatalogInternalError as fault:
        return fault
    pytest.fail(f"a catalog fault was answered with the policy verdict {verdict!r}; it must fail closed")


def test_composer_plugin_name_refuses_catalog_inconsistency(client: TestClient) -> None:
    user = UserIdentity(user_id="alice", username="alice")
    snapshot = client.app.state.plugin_snapshot_factory(user)
    view = PolicyCatalogView(CatalogServiceImpl(PluginManager()), snapshot, client.app.state.operator_profile_registry)
    fault = _composer_catalog_fault(ToolContext(catalog=view, plugin_snapshot=snapshot), "source", "csv")
    assert type(fault.__cause__) is ValueError


def test_composer_plugin_name_refuses_malformed_profile_schema(client: TestClient) -> None:
    malformed_catalog = _catalog_with_malformed_profile_schema()
    user = UserIdentity(user_id="alice", username="alice")
    snapshot = client.app.state.plugin_snapshot_factory(user)
    view = PolicyCatalogView(malformed_catalog, snapshot, client.app.state.operator_profile_registry)
    fault = _composer_catalog_fault(ToolContext(catalog=view, plugin_snapshot=snapshot), "transform", "llm")
    assert type(fault.__cause__) is ValueError


def test_policy_and_catalog_responses_are_private_and_fingerprinted(client: TestClient) -> None:
    for path in ("/api/catalog/policy", "/api/catalog/sources", "/api/catalog/transforms/llm/schema"):
        response = client.get(path)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "private, no-store"
        assert response.headers["vary"] == "Authorization, Cookie"
        assert response.headers["x-elspeth-plugin-snapshot"]

    policy = client.get("/api/catalog/policy").json()
    assert "snapshot_fingerprint" in policy
    assert "transform:llm" in policy["available_plugin_ids"]
