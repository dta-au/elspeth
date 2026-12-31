"""Run-start rate limit evidence stays independent of pipeline identity."""

import json
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.contracts.config.runtime import RuntimeRateLimitConfig
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json, stable_hash
from elspeth.contracts.rate_limit import RateLimitPolicy
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.core.checkpoint.recovery import NonResumableRunError
from elspeth.core.config import RateLimitSettings, ServiceRateLimit
from elspeth.core.landscape.schema import runs_table
from elspeth.core.payload_ledger.permit import stage_for_permit
from elspeth.core.rate_limit import NoOpLimiter, RateLimitRegistry
from tests.fixtures.landscape import make_factory, make_landscape_db
from tests.fixtures.run_payload_admission import WEB_POLICY


def _registry(settings: RateLimitSettings) -> RateLimitRegistry:
    return RateLimitRegistry(RuntimeRateLimitConfig.from_settings(settings))


def test_run_policy_defaults_disabled_and_absent_preserve_pipeline_hash() -> None:
    config = {"pipeline": "fixed"}
    enabled = _registry(RateLimitSettings())
    disabled = _registry(RateLimitSettings(enabled=False, services={"unused": ServiceRateLimit(limiter_wait_seconds=5.0)}))
    assert isinstance(disabled.get_limiter("unused"), NoOpLimiter)
    assert runs_table.c.rate_limit_policy_json.nullable is False
    with make_landscape_db() as db:
        lifecycle = make_factory(db).run_lifecycle
        for registry in (enabled, disabled, None):
            if registry is None:
                run = lifecycle.begin_run(config, "v1", openrouter_catalog_sha256="0" * 64, openrouter_catalog_source="bundled")
            else:
                run = lifecycle.begin_run(
                    config,
                    "v1",
                    openrouter_catalog_sha256="0" * 64,
                    openrouter_catalog_source="bundled",
                    rate_limit_policy=registry.policy(),
                )
            assert run.config_hash == stable_hash(config)
            assert run.settings_json == canonical_json(config)
            assert run.rate_limit_policy_json == canonical_json(
                {
                    "version": 1,
                    "enabled": registry is enabled,
                    "default_requests_per_minute": 200,
                    "default_limiter_wait_seconds": None,
                    "persistence_enabled": False,
                    "services": [],
                }
            )
            loaded = lifecycle.get_run(run.run_id)
            assert loaded is not None
            assert loaded.rate_limit_policy_json == run.rate_limit_policy_json


def test_configured_policy_records_sources_before_bucket_allocation(tmp_path: Path) -> None:
    registry = _registry(
        RateLimitSettings(
            default_requests_per_minute=273,
            default_limiter_wait_seconds=8.5,
            persistence_path="private-buckets.db",
            services={
                "rate": ServiceRateLimit(requests_per_minute=273),
                "cap": ServiceRateLimit(limiter_wait_seconds=1.25),
                "both": ServiceRateLimit(requests_per_minute=49, limiter_wait_seconds=8.5),
            },
        )
    )
    policy = registry.policy()
    with make_landscape_db() as db:
        lifecycle = make_factory(db).run_lifecycle
        binding = RunStartPermitBinding("policy-run", "permit-1", 1, "a" * 64)
        payload = stage_for_permit(db, root=tmp_path / "payload", permit=binding, policy=WEB_POLICY).admission
        run = lifecycle.begin_run(
            {},
            "v1",
            run_id=binding.run_id,
            run_start_permit=binding,
            payload_admission=payload,
            initiated_by_user_id=WEB_POLICY.read_user_id,
            auth_provider_type=WEB_POLICY.read_auth_provider_type,
            payload_policy=WEB_POLICY,
            openrouter_catalog_sha256="0" * 64,
            openrouter_catalog_source="bundled",
            rate_limit_policy=policy,
        )
        with pytest.raises(NonResumableRunError) as refused:
            lifecycle.begin_run(
                {},
                "v1",
                run_id=binding.run_id,
                run_start_permit=binding,
                payload_admission=payload,
                initiated_by_user_id=WEB_POLICY.read_user_id,
                auth_provider_type=WEB_POLICY.read_auth_provider_type,
                payload_policy=WEB_POLICY,
                openrouter_catalog_sha256="0" * 64,
                openrouter_catalog_source="bundled",
                rate_limit_policy=_registry(RateLimitSettings()).policy(),
            )
        assert refused.value.cause is ResumeRefusalCause.RATE_LIMIT_POLICY_CHANGED
        with db.read_only_connection() as conn:
            stored = conn.execute(select(runs_table.c.rate_limit_policy_json)).scalar_one()
        assert stored == run.rate_limit_policy_json == policy.to_json()
        assert "private-buckets.db" not in stored
        assert RateLimitPolicy.from_json(stored) == policy
        assert policy.persistence_enabled
        assert [
            (s.name, s.requests_per_minute, s.requests_per_minute_source, s.limiter_wait_seconds, s.limiter_wait_seconds_source)
            for s in policy.services
        ] == [
            ("both", 49, "entry", 8.5, "entry"),
            ("cap", 273, "default", 1.25, "entry"),
            ("rate", 273, "entry", 8.5, "default"),
        ]


@pytest.mark.parametrize(
    "field,value",
    [
        ("requests_per_minute", 61),
        ("requests_per_minute", True),
        ("limiter_wait_seconds", -1),
        ("limiter_wait_seconds_source", "entry"),
        ("requests_per_minute_source", "unknown"),
        ("extra", 0),
    ],
)
def test_run_reader_rejects_corrupt_service_resolution(field: str, value: object) -> None:
    policy = _registry(RateLimitSettings(services={"api": ServiceRateLimit()})).policy()
    raw = json.loads(policy.to_json())
    raw["services"][0][field] = value
    with make_landscape_db() as db:
        lifecycle = make_factory(db).run_lifecycle
        run = lifecycle.begin_run(
            {}, "v1", openrouter_catalog_sha256="0" * 64, openrouter_catalog_source="bundled", rate_limit_policy=policy
        )
        with db.write_connection() as conn:
            conn.execute(runs_table.update().where(runs_table.c.run_id == run.run_id).values(rate_limit_policy_json=canonical_json(raw)))
        with pytest.raises(AuditIntegrityError, match="rate_limit_policy_json"):
            lifecycle.get_run(run.run_id)
