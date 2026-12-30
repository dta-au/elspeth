import httpx

CONFIGURED_ADDRESS_ERROR = (
    "The service answered with a redirect, and ELSPETH does not follow it. Put the service's final address in the settings."
)


def configured_address_response(exc: BaseException) -> bool:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        status = current.response.status_code if isinstance(current, httpx.HTTPStatusError) else current.__dict__.get("status_code")
        if type(status) is int and status in (301, 302, 303, 307, 308):
            return True
        current = current.__cause__ if current.__cause__ is not None else (None if current.__suppress_context__ else current.__context__)
    return False
