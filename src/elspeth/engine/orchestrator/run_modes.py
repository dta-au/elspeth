"""Application composition for direct Python and CLI run-mode admission."""

from __future__ import annotations

from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

from elspeth.contracts import RoutingMode, SinkName, SinkProtocol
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
    from collections.abc import Callable, Mapping

    from elspeth.core.config import ElspethSettings
    from elspeth.core.dag import ExecutionGraph
    from elspeth.engine.orchestrator.types import PipelineConfig


class AppendTargetError(ValueError):
    """An output cannot accept the configured append."""

    def __init__(self, output: str, message: str, *, database: bool = False) -> None:
        super().__init__(message)
        self.output = output
        self.database = database


def bind_csv_routes(sinks: Mapping[str, SinkProtocol], graph: ExecutionGraph) -> None:
    from elspeth.plugins.infrastructure.base import BaseSink
    from elspeth.plugins.sinks.csv_sink import CSVSink

    ids = graph.get_sink_id_map()
    for name, sink in sinks.items():
        # BaseSink only narrows the protocol for the type checker.
        if isinstance(sink, BaseSink) and isinstance(sink, CSVSink) and sink.needs_first_publication and not sink.requires_audit_context:
            incoming = graph.get_incoming_edges(ids[SinkName(name)])
            sink.route_can_widen = any(
                e.mode is RoutingMode.DIVERT and (sink.requires_terminal_path or graph.is_sink_node(e.from_node)) for e in incoming
            )


def check_fresh_append_targets(
    mode: RunMode,
    sinks: Mapping[str, SinkProtocol],
    graph: ExecutionGraph,
    replaced: Callable[[], frozenset[Path]] = frozenset,
) -> None:
    """Refuse unusable outputs. ``replaced`` names files that a dependency writes anew first."""
    if mode is not RunMode.LIVE:
        return
    from sqlalchemy.exc import DBAPIError, SQLAlchemyError

    from elspeth.plugins.infrastructure.base import BaseSink
    from elspeth.plugins.infrastructure.text_decoding import AppendBoundaryError
    from elspeth.plugins.sinks.csv_sink import CSVSink
    from elspeth.plugins.sinks.database_sink import DatabaseEffectLedgerError, DatabaseSink
    from elspeth.plugins.sinks.json_sink import JSONSink
    from elspeth.plugins.sinks.text_sink import TextSink

    bind_csv_routes(sinks, graph)
    for name, sink in sinks.items():
        # BaseSink only narrows the protocol for the type checker.
        if isinstance(sink, BaseSink) and isinstance(sink, DatabaseSink):
            try:
                sink.check_fresh_target()
            except DatabaseEffectLedgerError as exc:
                raise AppendTargetError(name, f"Output {name!r}: {exc}. Repair this before the run.", database=True) from None
            except FileNotFoundError:
                raise AppendTargetError(name, f"Output {name!r}: the database file is missing. Provision it.", database=True) from None
            except ImportError:
                raise AppendTargetError(name, f"Output {name!r}: the database driver isn't installed.", database=True) from None
            except (SQLAlchemyError, OSError) as exc:
                cause = exc.orig if isinstance(exc, DBAPIError) else exc
                # An error that Python's SQLite module raises itself has no code.
                code = vars(cause).get("sqlite_errorname", type(cause).__name__)
                raise AppendTargetError(
                    name,
                    f"Output {name!r}: the database can't be read ({code}). Check its address and your access to it, "
                    "or try again when the database answers.",
                    database=True,
                ) from None
        if not isinstance(sink, BaseSink) or not isinstance(sink, (CSVSink, JSONSink, TextSink)):
            continue
        if (target := sink.write_target()).on_existing != "append":
            continue
        try:
            result = sink.validate_output_target() if isinstance(sink, TextSink) else sink.validate_output_target(fresh=True)
            if result.valid:
                continue
            reason = result.error_message
        except (OSError, ValueError) as exc:
            reason = exc.reason if isinstance(exc, AppendBoundaryError) else str(exc)
        if Path(target.display).resolve() in replaced():
            continue
        raise AppendTargetError(
            name, f"Cannot append to {target.display}: {str(reason).rstrip('.')}. Repair the file or choose another output."
        )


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
