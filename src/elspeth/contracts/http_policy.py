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
# Which check refused a URL, and why its host name gave no address.
SSRFRefusalKind = Literal[
    "origin_not_allowed",
    "malformed_url",
    "invalid_port",
    "missing_scheme",
    "credentials_in_url",
    "forbidden_scheme",
    "missing_hostname",
    "port_zero",
    "unparseable_ip",
    "always_blocked_range",
    "blocked_range",
    "archived_request_mismatch",
]
DNSFailureKind = Literal[
    "dns_failed",
    "dns_capacity_exhausted",
    "dns_timeout",
    "dns_no_addresses",
]
HTTP_FAILURE_CODES: frozenset[str] = frozenset(get_args(HTTPFailureCode))
