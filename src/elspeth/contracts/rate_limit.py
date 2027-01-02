"""Run call admission and immutable, path-free policy evidence for the run header."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from elspeth.contracts.hashing import canonical_json

DEFAULT_REQUESTS_PER_MINUTE = 200


@dataclass(frozen=True, slots=True)
class RunCallDecision:
    """One committed grant or the time in seconds until the next expiry."""

    allowed: bool
    retry_after: float | None

    def __post_init__(self) -> None:
        delay = self.retry_after
        if type(self.allowed) is not bool or self.allowed != (delay is None):
            raise ValueError("Only a refused call has a retry delay")
        if delay is not None and (type(delay) not in (int, float) or delay <= 0 or not math.isfinite(delay)):
            raise ValueError("A retry delay must be finite and positive")


# Exact service name and resolved requests per minute. Each call asks for one grant.
type RunCallCounter = Callable[[str, int], RunCallDecision]


class ServiceRateLimitPolicy(BaseModel):
    """Each override has independent provenance, even when equal to the default."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, allow_inf_nan=False)
    name: str
    requests_per_minute: int = Field(gt=0)
    requests_per_minute_source: Literal["entry", "default"]
    limiter_wait_seconds: float | None = Field(gt=0)
    limiter_wait_seconds_source: Literal["entry", "default"]


class RateLimitPolicy(BaseModel):
    """The rule for all services, including names first encountered during execution."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, allow_inf_nan=False)
    version: int = Field(ge=1, le=1)
    enabled: bool
    default_requests_per_minute: int = Field(gt=0)
    default_limiter_wait_seconds: float | None = Field(gt=0)
    persistence_enabled: bool
    services: tuple[ServiceRateLimitPolicy, ...]

    @model_validator(mode="after")
    def _validate_resolution(self) -> RateLimitPolicy:
        if not self.enabled and self.services:
            raise ValueError("Disabled rate limiting cannot have active services")
        previous = None
        for service in self.services:
            if previous is not None and previous >= service.name:
                raise ValueError("Service names must be unique and sorted")
            previous = service.name
            if service.requests_per_minute_source == "default" and service.requests_per_minute != self.default_requests_per_minute:
                raise ValueError("Inherited rate differs from default")
            if service.limiter_wait_seconds_source == "default":
                if service.limiter_wait_seconds != self.default_limiter_wait_seconds:
                    raise ValueError("Inherited wait cap differs from default")
            elif service.limiter_wait_seconds is None:
                raise ValueError("An explicit wait cap must have a value")
        return self

    def to_json(self) -> str:
        return canonical_json(self.model_dump(mode="json"))

    @classmethod
    def from_json(cls, text: str) -> RateLimitPolicy:
        from elspeth.contracts.errors import AuditIntegrityError

        try:
            policy = cls.model_validate_json(text)
            # Exact round-trip also rejects duplicate keys and non-canonical numbers.
            if policy.to_json() != text:
                raise ValueError("Non-canonical policy")
        except (TypeError, ValueError, OverflowError) as exc:
            raise AuditIntegrityError("Invalid rate_limit_policy_json in run header") from exc
        return policy


NO_RATE_LIMIT_REGISTRY = RateLimitPolicy(
    version=1,
    enabled=False,
    default_requests_per_minute=DEFAULT_REQUESTS_PER_MINUTE,
    default_limiter_wait_seconds=None,
    persistence_enabled=False,
    services=(),
)
