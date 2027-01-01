"""Credential-safe, origin-bound authentication for the web scrape transform."""

from __future__ import annotations

import base64
import re
from typing import Literal

from pydantic import BaseModel, Field, SecretStr, model_validator

from elspeth.contracts.http_header_values import require_bearer_token, require_http_header_value
from elspeth.core.secrets import is_deferred_secret_value
from elspeth.core.security.web import HTTPOrigin, parse_http_origin

_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")
_RESERVED_HEADERS = frozenset(
    {
        "authorization",
        "cookie",
        "host",
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-connection",
        "forwarded",
        "content-length",
        "content-type",
        "transfer-encoding",
        "proxy-authorization",
        "te",
        "trailer",
        "upgrade",
        "accept",
        "accept-language",
        "user-agent",
        "x-requested-with",
        "x-abuse-contact",
        "x-scraping-reason",
    }
)
# Proxy-forwarding metadata is rewritten or stripped by intermediaries.
_RESERVED_HEADER_PREFIXES = ("x-forwarded-",)


class WebScrapeAuthConfig(BaseModel):
    """One resolved secret, bound to one HTTPS origin and one auth scheme.

    ``credential`` is a secret-ref destination in the authored config. The
    resolver replaces the marker before plugin construction; the value is
    never put into a row or model representation.
    """

    model_config = {"extra": "forbid", "hide_input_in_errors": True}

    scheme: Literal["basic", "bearer", "api_key"]
    origin: str = Field(description="Exact HTTPS origin receiving the credential.", repr=False)
    credential: SecretStr = Field(
        repr=False,
        description="Resolved secret; author as a secret reference.",
        json_schema_extra={"elspeth_secret_config": True},
    )
    header_name: str | None = Field(default=None, description="API-key header name; defaults to X-API-Key.")

    @model_validator(mode="after")
    def _validate_binding(self) -> WebScrapeAuthConfig:
        origin = parse_http_origin(self.origin)
        if origin[0] != "https":
            raise ValueError("auth.origin must use HTTPS")
        if self.scheme != "api_key" and self.header_name is not None:
            raise ValueError("auth.header_name is only valid for api_key")
        if self.scheme == "api_key":
            header_name = self.header_name or "X-API-Key"
            folded = header_name.casefold()
            if _HEADER_NAME.fullmatch(header_name) is None or folded in _RESERVED_HEADERS or folded.startswith(_RESERVED_HEADER_PREFIXES):
                raise ValueError("auth.header_name is not an allowed API-key header")
        if not is_deferred_secret_value(self.credential.get_secret_value()):
            self.header()
        return self

    @property
    def parsed_origin(self) -> HTTPOrigin:
        return parse_http_origin(self.origin)

    def header(self) -> tuple[str, str, tuple[str, ...]]:
        """Build one wire header and the exact credential forms it represents."""
        credential = self.credential.get_secret_value()
        if self.scheme == "api_key":
            require_http_header_value(credential, self.header_name or "X-API-Key", config_field="auth.credential")
        elif self.scheme == "bearer":
            require_bearer_token(credential, config_field="auth.credential")
        if not credential or len(credential) > 4096 or any(ord(char) < 32 or ord(char) > 126 for char in credential):
            raise ValueError("auth credential is empty, oversized, or not a safe ASCII header value")
        if self.scheme == "basic":
            if ":" not in credential:
                raise ValueError("auth basic credential must be user-id:password (RFC 7617)")
            encoded = base64.b64encode(credential.encode("ascii")).decode("ascii")
            return "Authorization", f"Basic {encoded}", (encoded, credential)
        if self.scheme == "bearer":
            return "Authorization", f"Bearer {credential}", (credential,)
        return self.header_name or "X-API-Key", credential, (credential,)
