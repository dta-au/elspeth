"""HTTP wire admission and the visible-ASCII policy for configured headers."""

from collections.abc import Iterable, Mapping
from typing import ClassVar, Never

from h11._headers import _field_value_re
from httpx._models import _normalize_header_value


def is_httpx_header_value(value: str | bytes) -> bool:
    """Apply httpx encoding and h11 field validation in wire order."""
    try:
        encoded = _normalize_header_value(value)
    except UnicodeEncodeError:
        return False
    return _field_value_re.fullmatch(encoded) is not None


def is_admissible_http_header_value(value: object) -> bool:
    """Configured headers: visible ASCII with internal spaces only (a stricter rule than the wire predicate above)."""
    if type(value) is str:
        return not value.startswith(" ") and not value.endswith(" ") and all(" " <= char <= "~" for char in value)
    if type(value) is bytes:
        return not value.startswith(b" ") and not value.endswith(b" ") and all(32 <= byte <= 126 for byte in value)
    return False


def is_admissible_http_header_name(name: str) -> bool:
    return name.isascii() and bool(name) and all(char.isalnum() or char in "!#$%&'*+-.^_`|~" for char in name)


class InvalidHTTPHeaderValue(Exception):
    """A deterministic, pre-dispatch refusal."""

    code: ClassVar[str] = "invalid_http_header_value"
    message: ClassVar[str] = "Outbound HTTP header value rejected."

    def __init__(self, name: object = None, *, config_field: str | None = None) -> None:
        super().__init__(self.message)
        self.config_field = config_field
        self.header_name: str | None = None
        if is_admissible_http_header_value(name):
            if type(name) is bytes:
                name = name.decode("ascii")
            if type(name) is str and is_admissible_http_header_name(name):
                self.header_name = name


def reject_http_header(name: object = None, *, config_field: str | None = None) -> Never:
    try:
        raise InvalidHTTPHeaderValue(name, config_field=config_field) from None
    except InvalidHTTPHeaderValue as refusal:
        # Keep the same contract even when called from an active handler.
        refusal.__context__ = None
        raise


def require_http_header_value(value: object, name: object = None, *, config_field: str | None = None) -> None:
    if not is_admissible_http_header_value(value):
        reject_http_header(name, config_field=config_field)


def require_bearer_token(value: object, *, config_field: str | None = None) -> None:
    require_http_header_value(value, "Authorization", config_field=config_field)


def require_http_header_pairs(pairs: Iterable[tuple[object, object]]) -> None:
    for name, value in pairs:
        require_http_header_value(value, name)


def require_http_headers(headers: Mapping[str, str | bytes]) -> None:
    require_http_header_pairs(headers.items())


def require_provider_headers(headers: object) -> None:
    """Admit an explicit SDK header mapping after provider precedence."""
    if headers is None:
        return
    if not isinstance(headers, Mapping):
        reject_http_header()
    require_http_headers(headers)
