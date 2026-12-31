"""Runtime inputs selected by the public run façade, and mode-independent admission checks."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from elspeth.contracts.call_mode import RuntimeRunMode as RuntimeRunMode
from elspeth.contracts.checkpoint import check_stored_run_mode_resumable
from elspeth.contracts.enums import RunMode, RunStatus
from elspeth.contracts.errors import OrchestrationInvariantError
from elspeth.core.landscape.factory import RecorderFactory

if TYPE_CHECKING:
    from collections.abc import Mapping

    from elspeth.core.config import ElspethSettings
    from elspeth.core.landscape.database import LandscapeDB
    from elspeth.engine.orchestrator.types import PipelineConfig


@dataclass(frozen=True, slots=True, weakref_slot=True, eq=False)
class AdmittedRun:
    """Application-owned snapshot for one replay or verify invocation."""

    config: PipelineConfig
    settings: ElspethSettings
    runtime_mode: RuntimeRunMode
    plugin_classes: tuple[tuple[object, type], ...]


def configured_run_mode(config: PipelineConfig, settings: ElspethSettings | None) -> RuntimeRunMode:
    """Read the persisted config and reject a conflicting settings object.

    Programmatic callers may omit ``settings``. The resolved PipelineConfig is
    still authoritative: ignoring its mode would turn an intended replay into
    a live execution while recording ``run_mode=replay`` in settings_json.
    """
    raw_mode = config.config["run_mode"] if "run_mode" in config.config else RunMode.LIVE.value
    if type(raw_mode) not in (str, RunMode):
        raise OrchestrationInvariantError("PipelineConfig.run_mode must be a string")
    try:
        mode = RunMode(raw_mode)
    except ValueError as exc:
        raise OrchestrationInvariantError(f"Unsupported PipelineConfig.run_mode: {raw_mode!r}") from exc

    replay_from = config.config["replay_from"] if "replay_from" in config.config else None
    if replay_from is not None and (type(replay_from) is not str or not replay_from.strip()):
        raise OrchestrationInvariantError("PipelineConfig.replay_from must be a non-empty run ID when set")
    if mode is not RunMode.LIVE and replay_from is None:
        raise OrchestrationInvariantError(f"PipelineConfig.replay_from is required for {mode.value} mode")

    if settings is not None and (settings.run_mode is not mode or settings.replay_from != replay_from):
        raise OrchestrationInvariantError("PipelineConfig run_mode/replay_from disagree with ElspethSettings")

    if mode is not RunMode.LIVE:
        if settings is None:
            raise OrchestrationInvariantError("Replay/verify requires full ElspethSettings for admission")
        admit_nonlive_settings(settings)

    return RuntimeRunMode(mode=mode, replay_from=replay_from)


def require_runtime_run_mode(
    config: PipelineConfig,
    settings: ElspethSettings | None,
    admission: AdmittedRun | None,
    issued: Mapping[int, AdmittedRun],
) -> RuntimeRunMode:
    """Require the issuing orchestrator's receipt for these exact non-live inputs."""
    runtime_mode = configured_run_mode(config, settings)
    if runtime_mode.mode is RunMode.LIVE and admission is None:
        return runtime_mode
    if admission is None or id(admission) not in issued or issued[id(admission)] is not admission:
        raise OrchestrationInvariantError(f"A {runtime_mode.mode.value} run requires application admission")
    if admission.config is not config or admission.settings is not settings or admission.runtime_mode != runtime_mode:
        raise OrchestrationInvariantError("Replay/verify admission belongs to different inputs")
    if any(type(plugin) is not expected for plugin, expected in admission.plugin_classes):
        raise OrchestrationInvariantError("Replay/verify runtime plugin class changed after admission")
    return runtime_mode


def admit_nonlive_settings(settings: ElspethSettings) -> None:
    """Refuse side channels that have no mode-aware execution contract."""
    if settings.run_mode is RunMode.LIVE:
        return
    if settings.concurrency.max_workers != 1:
        raise OrchestrationInvariantError("Replay/verify requires concurrency.max_workers=1")
    if settings.depends_on:
        raise OrchestrationInvariantError("Replay/verify with depends_on is unsupported without mode-bound dependency runs")
    if settings.collection_probes:
        raise OrchestrationInvariantError("Replay/verify with collection_probes is unsupported")
    if settings.commencement_gates:
        raise OrchestrationInvariantError("Replay/verify with commencement_gates is unsupported")
    if settings.landscape.export.enabled:
        raise OrchestrationInvariantError("Replay/verify with Landscape export is unsupported without an isolated export sink")
    if settings.telemetry.enabled:
        raise OrchestrationInvariantError("Replay/verify with telemetry exporters is unsupported")


def admit_source_run(db: LandscapeDB, runtime_mode: RuntimeRunMode, *, current_run_id: str | None = None) -> None:
    """Refuse missing, moving, or partial source runs before effects."""
    if runtime_mode.mode is RunMode.LIVE:
        return
    source_run_id = runtime_mode.replay_from
    if source_run_id is None:
        raise OrchestrationInvariantError("Replay/verify source run ID is missing")
    if source_run_id == current_run_id:
        raise OrchestrationInvariantError("A run cannot replay or verify against itself")
    source = RecorderFactory.read_only(db).run_lifecycle.get_run(source_run_id)
    if source is None:
        raise OrchestrationInvariantError(f"Replay/verify source run {source_run_id!r} does not exist")
    if source.status not in (RunStatus.COMPLETED, RunStatus.COMPLETED_WITH_FAILURES, RunStatus.EMPTY):
        raise OrchestrationInvariantError(
            f"Replay/verify source run {source_run_id!r} is not a completed run (status={source.status.value})"
        )
    if source.completed_at is None:
        raise OrchestrationInvariantError(f"Replay/verify source run {source_run_id!r} has no completion timestamp")


def refuse_nonlive_resume(db: LandscapeDB, run_id: str) -> None:
    """Prevent a prior replay/verify attempt from resuming as live work."""
    source = RecorderFactory.read_only(db).run_lifecycle.get_run(run_id)
    if source is not None:
        check = check_stored_run_mode_resumable(run_id, source.run_mode)
        if not check.can_resume:
            assert check.reason is not None
            raise OrchestrationInvariantError(check.reason)
