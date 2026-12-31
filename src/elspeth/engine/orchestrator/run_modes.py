"""Application composition for direct Python and CLI run-mode admission."""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

from elspeth.contracts.call_mode import RuntimeRunMode as RuntimeRunMode
from elspeth.contracts.enums import RunMode
from elspeth.engine.orchestrator.run_mode_policy import (
    AdmittedRun,
    configured_run_mode,
)
from elspeth.engine.orchestrator.run_mode_policy import (
    admit_nonlive_settings as admit_nonlive_settings,
)
from elspeth.engine.orchestrator.run_mode_policy import (
    admit_source_run as admit_source_run,
)
from elspeth.engine.orchestrator.run_mode_policy import (
    refuse_nonlive_resume as refuse_nonlive_resume,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from elspeth.core.config import ElspethSettings
    from elspeth.engine.orchestrator.types import PipelineConfig


def _checked_run_mode(config: PipelineConfig, settings: ElspethSettings | None) -> tuple[RuntimeRunMode, tuple[tuple[object, type], ...]]:
    runtime_mode = configured_run_mode(config, settings)
    if runtime_mode.mode is not RunMode.LIVE:
        assert settings is not None  # configured_run_mode requires full non-live settings.
        from elspeth.plugins.infrastructure.run_mode_capabilities import admit_nonlive_runtime_plugin_instances

        return runtime_mode, admit_nonlive_runtime_plugin_instances(config, settings)
    return runtime_mode, ()


def resolve_runtime_run_mode(config: PipelineConfig, settings: ElspethSettings | None) -> RuntimeRunMode:
    """Resolve the effective mode and verify exact built-ins for replay and verify."""
    runtime_mode, _ = _checked_run_mode(config, settings)
    return runtime_mode


class RunModeAdmissions:
    """Issue instance-bound inputs for one orchestrator's lower runtime services."""

    def __init__(self) -> None:
        self._issued: WeakValueDictionary[int, AdmittedRun] = WeakValueDictionary()
        self.issued: Mapping[int, AdmittedRun] = MappingProxyType(self._issued)

    def admit(self, config: PipelineConfig, settings: ElspethSettings | None) -> tuple[RuntimeRunMode, AdmittedRun | None]:
        # Settings models contain mutable nested lists and mappings. Own the
        # non-live snapshot before checking it and use it through plugin start.
        if settings is not None and settings.run_mode is not RunMode.LIVE:
            settings = settings.model_copy(deep=True)
        mode, plugin_classes = _checked_run_mode(config, settings)
        if mode.mode is RunMode.LIVE:
            return mode, None
        assert settings is not None
        admitted = AdmittedRun(config, settings, mode, plugin_classes)
        self._issued[id(admitted)] = admitted
        return mode, admitted
