# tests/unit/contracts/config/test_runtime_rate_limit.py
"""Tests for RuntimeRateLimitConfig.

Rate-limit-specific tests only. Common tests (frozen, slots, protocol, orphan fields)
are in test_runtime_common.py.
"""

from pathlib import Path
from types import MappingProxyType

import pytest

from elspeth.contracts.config import FIELD_MAPPINGS
from elspeth.contracts.config.runtime import (
    RuntimeRateLimitConfig,
    RuntimeServiceRateLimit,
)
from elspeth.core.config import RateLimitSettings, ServiceRateLimit

# NOTE: Protocol compliance, orphan detection, frozen/slots tests are in test_runtime_common.py


class TestRuntimeRateLimitAllFields:
    """Verify RuntimeRateLimitConfig has all expected fields from Settings."""

    def test_has_all_settings_fields(self) -> None:
        """RuntimeRateLimitConfig must have all RateLimitSettings fields."""
        expected_fields = {
            "enabled",
            "default_requests_per_minute",
            "default_limiter_wait_seconds",
            "persistence_path",
            "services",
        }

        actual_fields = set(RuntimeRateLimitConfig.__dataclass_fields__.keys())

        assert expected_fields == actual_fields, (
            f"RuntimeRateLimitConfig fields mismatch.\nMissing: {expected_fields - actual_fields}\nExtra: {actual_fields - expected_fields}"
        )


class TestRateLimitFieldNameMapping:
    """Verify field name mappings are correct.

    RateLimitSettings uses same field names as RuntimeRateLimitConfig,
    so there should be NO entries in FIELD_MAPPINGS.
    """

    def test_no_field_name_mappings_needed(self) -> None:
        """RateLimitSettings uses same names - no mappings needed."""
        # RateLimitSettings should not have any field mappings
        # because all field names are the same between Settings and Runtime
        mappings: dict[str, str] | MappingProxyType[str, str] = FIELD_MAPPINGS.get("RateLimitSettings", {})

        assert mappings == {}, f"RateLimitSettings should have no field mappings (same names), but found: {mappings}"


class TestRuntimeRateLimitFromSettings:
    """Test from_settings() factory method."""

    def test_independent_service_inheritance(self) -> None:
        settings = RateLimitSettings(
            default_requests_per_minute=137,
            default_limiter_wait_seconds=4.25,
            services={
                "empty": ServiceRateLimit(),
                "cap": ServiceRateLimit(limiter_wait_seconds=1.5),
                "rate": ServiceRateLimit(requests_per_minute=24),
                "both": ServiceRateLimit(requests_per_minute=71, limiter_wait_seconds=9),
            },
        )
        runtime = RuntimeRateLimitConfig.from_settings(settings)
        for name, rate, cap in (("other", 137, 4.25), ("empty", 137, 4.25), ("cap", 137, 1.5), ("rate", 24, 4.25), ("both", 71, 9.0)):
            resolved = runtime.get_service_config(name)
            assert settings.get_service_config(name) == resolved
            assert resolved.requests_per_minute == rate
            assert resolved.limiter_wait_seconds == cap
        assert runtime.services["cap"].requests_per_minute is None
        assert runtime.services["rate"].limiter_wait_seconds is None

    @pytest.mark.parametrize("cap", [0.0, -1.0, float("nan"), float("inf"), float("-inf"), True])
    def test_invalid_wait_caps(self, cap: float) -> None:
        with pytest.raises(ValueError, match="limiter_wait_seconds"):
            ServiceRateLimit(limiter_wait_seconds=cap)
        with pytest.raises(ValueError, match="default_limiter_wait_seconds"):
            RateLimitSettings(default_limiter_wait_seconds=cap)
        with pytest.raises(ValueError, match="limiter_wait_seconds"):
            RuntimeServiceRateLimit(limiter_wait_seconds=cap)
        with pytest.raises(ValueError, match="default_limiter_wait_seconds"):
            RuntimeRateLimitConfig(
                enabled=True, default_requests_per_minute=1, persistence_path=None, services={}, default_limiter_wait_seconds=cap
            )

    def test_from_settings_maps_all_fields(self) -> None:
        """from_settings() must map all Settings fields correctly."""
        # Create settings with non-default values
        services = {"openai": ServiceRateLimit(requests_per_minute=100)}
        settings = RateLimitSettings(
            enabled=False,
            default_requests_per_minute=500,
            persistence_path="rate_limits.db",
            services=services,
        )

        config = RuntimeRateLimitConfig.from_settings(settings)

        # Verify all fields mapped correctly
        assert config.enabled is False, "enabled not mapped correctly"
        assert config.default_requests_per_minute == 500, "default_requests_per_minute not mapped correctly"
        assert config.persistence_path == str((Path("data") / "rate_limits.db").resolve()), "persistence_path not mapped correctly"
        expected_services = {"openai": RuntimeServiceRateLimit(requests_per_minute=100)}
        assert config.services == expected_services, "services not mapped correctly"

    def test_from_settings_with_defaults(self) -> None:
        """from_settings() should handle default values from Settings."""
        # Use Settings defaults
        settings = RateLimitSettings()
        config = RuntimeRateLimitConfig.from_settings(settings)

        # RateLimitSettings defaults: enabled=True, default_requests_per_minute=200
        assert config.enabled is True
        assert config.default_requests_per_minute == 200
        assert config.default_limiter_wait_seconds is None
        assert config.persistence_path is None
        assert config.services == {}


class TestRuntimeRateLimitConvenienceFactories:
    """Test convenience factory methods."""

    def test_default_creates_disabled_config(self) -> None:
        """default() should create a disabled rate limit config."""
        config = RuntimeRateLimitConfig.default()

        # Default should be disabled (no rate limiting by default)
        assert config.enabled is False
        assert config.default_requests_per_minute == 200
        assert config.default_limiter_wait_seconds is None
        assert config.persistence_path is None
        assert config.services == {}


class TestRuntimeRateLimitPostInit:
    """Tests for RuntimeServiceRateLimit and RuntimeRateLimitConfig __post_init__."""

    def test_service_rate_limit_rejects_zero(self) -> None:
        with pytest.raises(ValueError, match="requests_per_minute must be >= 1"):
            RuntimeServiceRateLimit(requests_per_minute=0)

    def test_service_rate_limit_rejects_negative(self) -> None:
        with pytest.raises(ValueError, match="requests_per_minute must be >= 1"):
            RuntimeServiceRateLimit(requests_per_minute=-5)

    def test_config_rejects_zero_default_rpm(self) -> None:
        with pytest.raises(ValueError, match="default_requests_per_minute must be >= 1"):
            RuntimeRateLimitConfig(
                enabled=True,
                default_requests_per_minute=0,
                persistence_path=None,
                services=MappingProxyType({}),
            )

    def test_config_freezes_services_mapping(self) -> None:
        """Direct construction should freeze the services mapping."""
        mutable_dict = {"svc": RuntimeServiceRateLimit(requests_per_minute=10)}
        config = RuntimeRateLimitConfig(
            enabled=True,
            default_requests_per_minute=60,
            persistence_path=None,
            services=mutable_dict,
        )
        assert isinstance(config.services, MappingProxyType)

    def test_service_rate_limit_rejects_bool(self) -> None:
        """requests_per_minute=True should raise TypeError — bool is not int."""
        with pytest.raises(TypeError, match="requests_per_minute must be int"):
            RuntimeServiceRateLimit(requests_per_minute=True)

    def test_config_rejects_bool_default_rpm(self) -> None:
        """default_requests_per_minute=True should raise TypeError — bool is not int."""
        with pytest.raises(TypeError, match="default_requests_per_minute must be int"):
            RuntimeRateLimitConfig(
                enabled=True,
                default_requests_per_minute=True,
                persistence_path=None,
                services=MappingProxyType({}),
            )
