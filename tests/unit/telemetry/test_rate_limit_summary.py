"""Run-start summaries remain usable within OTLP attribute limits."""

import json
from datetime import UTC, datetime

import pytest

from elspeth.contracts.config.runtime import RuntimeRateLimitConfig
from elspeth.contracts.events import RateLimitSummary, RunStarted
from elspeth.core.config import RateLimitSettings, ServiceRateLimit
from elspeth.core.rate_limit import RateLimitRegistry
from elspeth.telemetry.serialization import _safe_otlp_attribute_value, serialize_otlp_event_attributes


def _start(settings: RateLimitSettings) -> RunStarted:
    policy = RateLimitRegistry(RuntimeRateLimitConfig.from_settings(settings)).policy()
    return RunStarted(datetime.now(UTC), "run", "hash", "csv", RateLimitSummary.from_policy(policy))


@pytest.mark.parametrize("extra", [0, 1])
def test_summary_keeps_sorted_bounded_services_and_total(extra: int) -> None:
    count = RateLimitSummary.MAX_SERVICES + extra
    event = _start(
        RateLimitSettings(
            default_requests_per_minute=94,
            default_limiter_wait_seconds=3.5,
            services={f"api{i:03d}": ServiceRateLimit(requests_per_minute=i + 1) for i in reversed(range(count))},
        )
    )
    summary = event.rate_limit_policy
    assert len(summary.services) == RateLimitSummary.MAX_SERVICES
    assert summary.service_count == count
    assert summary.truncated is bool(extra)
    attributes = serialize_otlp_event_attributes(event)
    assert attributes["rate_limit_enabled"] is True
    assert attributes["rate_limit_default_requests_per_minute"] == 94
    assert attributes["rate_limit_default_limiter_wait_seconds"] == 3.5
    assert attributes["rate_limit_service_count"] == count
    assert attributes["rate_limit_truncated"] is bool(extra)
    assert [json.loads(value) for value in attributes["rate_limit_services"]] == [
        {"name": f"api{i:03d}", "requests_per_minute": i + 1, "limiter_wait_seconds": 3.5} for i in range(RateLimitSummary.MAX_SERVICES)
    ]


def test_long_name_and_otlp_omissions_are_signalled_without_losing_ordinary_words() -> None:
    key = "ghp_" + "a1B2" * 9
    names = ["a" * (RateLimitSummary.MAX_NAME_CHARS + 1), "/local/path", key, "password-reset", "secretariat", "api"]
    event = _start(RateLimitSettings(services={name: ServiceRateLimit() for name in names}))
    assert event.rate_limit_policy.truncated
    assert [s.name for s in event.rate_limit_policy.services] == ["/local/path", "api", key, "password-reset", "secretariat"]
    attributes = serialize_otlp_event_attributes(event)
    assert attributes["rate_limit_service_count"] == 6
    assert attributes["rate_limit_default_limiter_wait_seconds"] == "none"
    assert [json.loads(value)["name"] for value in attributes["rate_limit_services"]] == ["api", "password-reset", "secretariat"]
    assert attributes["rate_limit_truncated"] is True
    filtered = _start(RateLimitSettings(services={"/local/path": ServiceRateLimit()}))
    assert not filtered.rate_limit_policy.truncated
    assert serialize_otlp_event_attributes(filtered)["rate_limit_truncated"] is True


@pytest.mark.parametrize("value", ["https://example.invalid", "\\\\server\\share", "line\nbreak"])
def test_otlp_value_gate_independently_refuses_urls_paths_and_nonprintable_text(value: str) -> None:
    assert not _safe_otlp_attribute_value(value)


def test_otlp_docstring_keeps_the_numbered_unmet_promise() -> None:
    assert "Not yet met in 0.8.22" in serialize_otlp_event_attributes.__doc__
