"""Validation for connection options shown as examples."""

from pydantic_core import PydanticCustomError


def require_deployment_connection_value(value: str, *, field_name: str, samples: frozenset[str]) -> str:
    """Require a deployment value when an example option is supplied unchanged."""
    if value in samples:
        raise PydanticCustomError("unfilled_placeholder_option", f"{field_name} requires a deployment value")
    return value
