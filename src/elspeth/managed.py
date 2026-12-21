"""Deployment activation pins supplied by the operator, independent of restored storage."""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING

from elspeth.core.payload_ledger.activation import ActivationError, ActivationTarget, ActiveDeployment

if TYPE_CHECKING:
    from elspeth.core.config import ElspethSettings, LandscapeSettings, PayloadStoreSettings

PIPELINE_COMMANDS = frozenset({"run", "resume", "join", "abandon", "explain", "export-resume"})
_deployment: ContextVar[ActiveDeployment | None] = ContextVar("managed_pipeline", default=None)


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


@contextmanager
def managed_pipeline_launch(database: str | None) -> Iterator[None]:
    """Pin admission before preflight and retain the shared lease through teardown."""
    with activation_target().launch() as active:
        if database is not None:
            active.require_landscape(f"sqlite:///{Path(database).expanduser().resolve()}")
        if active.has_web_stores:
            from elspeth.web.managed_launch import admit_managed_web

            admit_managed_web(active)
        token = _deployment.set(active)
        try:
            yield
        finally:
            _deployment.reset(token)


def admit_pipeline_stores(landscape: LandscapeSettings, payloads: PayloadStoreSettings) -> None:
    """Check the effective settings before any managed pipeline opens either store."""
    active = _deployment.get()
    if active is None:
        return
    from elspeth.cli_helpers import resolve_audit_passphrase

    if payloads.shared or payloads.backend != "filesystem":
        raise ActivationError("Managed deployment requires local filesystem storage")
    active.require_payload_root(payloads.base_path.expanduser())
    active.verify_existing(landscape_url=landscape.url, passphrase=resolve_audit_passphrase(landscape))


def admit_pipeline_settings(config: ElspethSettings) -> None:
    """Check the exact settings object that will be used for execution."""
    admit_pipeline_stores(config.landscape, config.payload_store)
