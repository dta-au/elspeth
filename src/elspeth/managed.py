"""Deployment activation pins supplied by the operator, independent of restored storage."""

from __future__ import annotations

import os
import re
from pathlib import Path

from elspeth.core.payload_ledger.activation import ActivationError, ActivationTarget


def activation_configured() -> bool:
    """Even a partial pin requires the managed launcher."""
    return any(name.startswith("ELSPETH_ACTIVATION_") for name in os.environ)


def activation_target() -> ActivationTarget:
    """Read the explicit, externally pinned deployment generation."""
    try:
        record = os.environ["ELSPETH_ACTIVATION_RECORD"]
        deployment = os.environ["ELSPETH_ACTIVATION_DEPLOYMENT"]
        generation = os.environ["ELSPETH_ACTIVATION_GENERATION"]
    except KeyError:
        raise ActivationError("Deployment activation requires an absolute record path, deployment ID and generation") from None
    if re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", deployment) is None or re.fullmatch(r"[1-9][0-9]{0,17}", generation) is None:
        raise ActivationError("Invalid deployment activation ID or generation")
    return ActivationTarget(Path(record), deployment, int(generation))
