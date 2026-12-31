"""Admit one enrolled local Web service, from deployment pin to server shutdown."""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from elspeth.core.payload_ledger.activation import ActivationError, ActiveDeployment
from elspeth.managed import activation_configured, activation_target
from elspeth.web.auth.local import LocalAuthStorageSecurityError
from elspeth.web.config import WebSettings, settings_from_env
from elspeth.web.deployment_contract import resolve_deployment_state_mode
from elspeth.web.local_store_admission import admit_local_stores

_launch: ContextVar[WebSettings | None] = ContextVar("web_launch", default=None)


def admit_managed_web(active: ActiveDeployment) -> WebSettings:
    """Check all current Web stores together, including for offline maintenance."""
    settings = settings_from_env()
    if (
        settings.deployment_target != "linux-systemd"
        or settings.deployment_state_mode != "sqlite-single"
        or resolve_deployment_state_mode(settings) != "sqlite-single"
    ):
        raise ActivationError("Managed Web requires a local SQLite deployment")
    active.require_web(settings.get_session_db_url(), settings.data_dir, local_auth=settings.auth_provider == "local")
    active.require_payload_root(settings.get_payload_store_path())
    active.verify_existing(landscape_url=settings.get_landscape_url(), passphrase=settings.landscape_passphrase)
    try:
        admit_local_stores(settings, require_current=True)
    except LocalAuthStorageSecurityError as exc:
        raise ActivationError("Local auth storage refused. Check the service account, file ownership and permissions.") from exc
    return settings


@contextmanager
def managed_web_launch() -> Iterator[WebSettings]:
    """Hold the service or maintenance command's lease over its admitted settings."""
    if sys.platform != "linux" or os.environ.get("WEB_CONCURRENCY", "1") != "1":
        raise ActivationError("Managed Web requires one Linux process")
    with activation_target().launch() as active:
        settings = admit_managed_web(active)
        token = _launch.set(settings)
        try:
            yield settings
        finally:
            _launch.reset(token)


def admitted_web_settings(settings: WebSettings | None) -> WebSettings | None:
    """Consume exactly the admitted settings in the Uvicorn factory."""
    admitted = _launch.get()
    if admitted is None:
        if activation_configured():
            raise ActivationError("Use the managed launcher for this deployment")
        return settings
    if settings is not None:
        raise ActivationError("The managed launch cannot override its admitted settings")
    return admitted
