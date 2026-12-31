"""Output path collision helpers for local file sinks."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from elspeth.contracts.sink import SinkWriteTarget
from elspeth.core.file_queries import stat_if_present
from elspeth.plugins.infrastructure.config_base import APPEND_OUTPUT_COLLISION_POLICIES, OutputCollisionPolicy


def validate_output_collision_policy_mode(
    *,
    plugin_name: str,
    mode: str,
    collision_policy: OutputCollisionPolicy | None,
) -> None:
    """Validate mode/policy combinations for local file sinks."""
    if collision_policy is None:
        return

    if mode == "append":
        if collision_policy not in APPEND_OUTPUT_COLLISION_POLICIES:
            raise ValueError(f"{plugin_name} mode='append' requires collision_policy='append_or_create', got {collision_policy!r}.")
        return

    if mode == "write":
        if collision_policy in APPEND_OUTPUT_COLLISION_POLICIES:
            raise ValueError(
                f"{plugin_name} collision_policy='append_or_create' requires mode='append'. "
                "Use 'fail_if_exists' or 'auto_increment' for mode='write'."
            )
        return

    raise ValueError(f"{plugin_name} mode must be 'write' or 'append', got {mode!r}.")


def local_write_target(
    path: Path,
    *,
    mode: str,
    collision_policy: OutputCollisionPolicy | None,
    file_format: str,
) -> SinkWriteTarget:
    """Declare the configured local file, identified as the write effect resolves it."""
    on_existing: Literal["exclusive", "append", "separate"] = "exclusive"
    if mode == "append":
        on_existing = "append"
    elif collision_policy == "auto_increment":
        on_existing = "separate"
    return SinkWriteTarget(
        location=f"file:{path.resolve(strict=False)}",
        display=str(path),
        on_existing=on_existing,
        file_format=file_format,
    )


def resolve_output_collision_path(
    path: Path,
    collision_policy: OutputCollisionPolicy | None,
) -> Path:
    """Resolve the target path for a local file sink collision policy."""
    if collision_policy is None or collision_policy == "append_or_create":
        return path

    if collision_policy == "fail_if_exists":
        if stat_if_present(path) is not None:
            raise FileExistsError(f"Output path already exists: {path}. Choose a different path or use collision_policy='auto_increment'.")
        return path

    if collision_policy == "auto_increment":
        return next_available_output_path(path)

    raise AssertionError(f"Unexpected output collision policy: {collision_policy!r}")


def next_available_output_path(path: Path) -> Path:
    """Return ``path`` if free, otherwise ``stem-N`` in the same directory."""
    if stat_if_present(path) is None:
        return path

    suffix = "".join(path.suffixes)
    if suffix:
        stem = path.name[: -len(suffix)]
    else:
        stem = path.name

    for index in range(1, 10_000):
        candidate = path.with_name(f"{stem}-{index}{suffix}")
        if stat_if_present(candidate) is None:
            return candidate

    raise FileExistsError(f"No free output path found near {path}.")
