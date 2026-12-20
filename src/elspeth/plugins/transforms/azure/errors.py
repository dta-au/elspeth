"""Shared error types for Azure transform plugins."""

from elspeth.contracts.malformed_response import MalformedResponseError as ContractResponseError


class MalformedResponseError(ContractResponseError):
    """An Azure response with an invalid structure or field."""
