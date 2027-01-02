"""Admission and evidence for retries inside one synchronous AWS invocation."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from elspeth.contracts.errors import FrameworkBugError, LimiterWaitExceeded
from elspeth.plugins.infrastructure.clients.base import CallTiming, acquire_rate_limit

if TYPE_CHECKING:
    from elspeth.contracts.contexts import LimiterProtocol

DOCUMENT_TRANSPORT_ERRORS = (TimeoutError, ConnectionError)


def sdk_error_types() -> tuple[type[Exception], ...]:
    from botocore.exceptions import BotoCoreError, ClientError

    return BotoCoreError, ClientError


class _Classifier[T](Protocol):
    def __call__(self, error: Exception, *, observed_attempts: int) -> T: ...


class RepeatStopped(Exception):
    """A repeat ended before dispatch, during admission or request preparation."""

    def __init__(self, cause: Exception, *, admitted: bool) -> None:
        super().__init__()
        self.cause = cause
        self.admitted = admitted


def after_settlement(error: Exception, provider_error: Exception, *, document: bool = False) -> Exception:
    """Live and replay make the same row decision from the last dispatched attempt."""
    if not isinstance(error, RepeatStopped) or isinstance(error.cause, LimiterWaitExceeded):
        return provider_error
    if error.admitted and (isinstance(error.cause, sdk_error_types()) or (document and isinstance(error.cause, DOCUMENT_TRANSPORT_ERRORS))):
        return provider_error
    return error.cause


@dataclass(slots=True)
class _Invocation[T]:
    hooks: AttemptHooks[T]
    limiter: LimiterProtocol | None
    count: int = 0
    preparing_repeat: bool = False
    last: T | None = None
    retry_wait_ms: float | None = None

    @contextmanager
    def provider_call(self, timing: CallTiming) -> Iterator[None]:
        outer = self.hooks.current
        self.hooks.current = self
        try:
            with timing.provider_call():
                yield
        except Exception as error:
            if not self.preparing_repeat:
                raise
            raise RepeatStopped(error, admitted=True) from error
        finally:
            self.hooks.current = outer
            # The first acquisition precedes the provider clock. SDK backoff
            # and transport time remain part of that clock.
            if self.retry_wait_ms is not None:
                timing.limiter_wait_ms = (timing.limiter_wait_ms or 0.0) + self.retry_wait_ms
                if timing.latency_ms is not None:
                    timing.latency_ms = max(0.0, timing.latency_ms - self.retry_wait_ms)

    def failure(self, error: Exception) -> T:
        if isinstance(error, RepeatStopped):
            if self.last is None:
                raise FrameworkBugError("AWS repeat stopped without a preceding outcome") from error
            return self.last
        return self.hooks.classify(error, observed_attempts=max(1, self.count))


class AttemptHooks[T](threading.local):
    """One set of callbacks per service, shared by all its SDK clients."""

    def __init__(self, classify: _Classifier[T]) -> None:
        self.classify = classify
        self.current: _Invocation[T] | None = None

    def register(self, register: Callable[..., None], service: str) -> None:
        register(f"before-send.{service}", self.before_send)
        register(f"before-sign.{service}", self.before_sign)
        register(f"response-received.{service}", self.response_received)

    def invocation(self, limiter: LimiterProtocol | None) -> _Invocation[T]:
        return _Invocation(self, limiter)

    def before_send(self, **_: object) -> None:
        if self.current is not None:
            self.current.preparing_repeat = False
            self.current.count += 1

    def before_sign(self, **_: object) -> None:
        call = self.current
        if call is None or not call.count:
            return
        timing = CallTiming()
        try:
            acquire_rate_limit(call.limiter, timing=timing)
        except Exception as stop:
            raise RepeatStopped(stop, admitted=False) from stop
        finally:
            if timing.limiter_wait_ms is not None:
                call.retry_wait_ms = (call.retry_wait_ms or 0.0) + timing.limiter_wait_ms
        call.preparing_repeat = True

    def response_received(self, *, exception: Exception | None, parsed_response: object, response_dict: object, **_: object) -> None:
        call = self.current
        if call is None:
            return
        if exception is None:
            match response_dict:
                case {"status_code": int() as status} if status >= 300:
                    pass
                case _:
                    return
            from botocore.exceptions import ClientError

            # Botocore supplies RetryAttempts only on the final response.
            # Project just the fields consumed by the service classifier.
            details = {}
            match parsed_response:
                case {"Error": {"Code": str() as code}}:
                    details["Code"] = code
            metadata = {"HTTPStatusCode": status, "RetryAttempts": call.count - 1}
            exception = ClientError({"Error": details, "ResponseMetadata": metadata}, "AWS")
        call.last = self.classify(exception, observed_attempts=call.count)
