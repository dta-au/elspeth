"""Closed, composition-selected HTTP evidence and diagnostic policies."""

from enum import Enum
from typing import Literal, get_args


class HTTPAuditPolicy(Enum):
    GENERIC = "generic"
    POWER_AUTOMATE_V1 = "power_automate_v1"


# Failures of HTTP delivery. JSON parse diagnostics such as depth_exceeded
# belong to the retained body and the service adapter after delivery.
HTTPFailureCode = Literal[
    "transport_failed",
    "deadline_exceeded",
    "limiter_wait_exceeded",
    "response_too_large",
    "invalid_encoding",
    "invalid_json",
    "authority_refused",
]
HTTP_FAILURE_CODES: frozenset[str] = frozenset(get_args(HTTPFailureCode))
