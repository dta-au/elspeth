"""Read the response on the caller's wire from a live test run."""

import json
from typing import Any

from tests.unit.web.composer.tool_dictionary.observations import StepObservation, WireObservation


def same(one: Any, other: Any) -> bool:
    """Equal as JSON. Python takes true, 1 and 1.0 for the same value, and a caller does not."""
    return json.dumps(one, sort_keys=True) == json.dumps(other, sort_keys=True)


def answer(step: StepObservation) -> dict[str, Any]:
    assert isinstance(step.wire, WireObservation)
    (block,) = (block for block in step.wire.blocks if block.call_id == step.call_id and block.role in ("tool", "text"))
    body = json.loads(block.text)
    assert isinstance(body, dict)
    return body
