"""Render nested CSV cells with the JSON sink's single-line encoding."""

import json
from types import MappingProxyType

from elspeth.contracts.diversion import OutputRefusalKind
from elspeth.contracts.freeze import deep_thaw

_ENCODER = json.JSONEncoder(allow_nan=False, default=deep_thaw)


class CSVCellError(Exception):
    kind = OutputRefusalKind.ENCODING


def csv_cell(value: object) -> object:
    if type(value) not in (MappingProxyType, tuple, dict, list):
        return value
    try:
        return _ENCODER.encode(dict(value) if type(value) is MappingProxyType else value)
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise CSVCellError("CSV cell cannot be written as JSON. Use a JSON object or list with finite numbers and string keys.") from None
