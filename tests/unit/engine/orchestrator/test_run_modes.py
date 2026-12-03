"""Replay/verify admission cannot silently downgrade to a live run."""

from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest

from elspeth.contracts import SinkProtocol, SourceProtocol
from elspeth.contracts.enums import RunMode
from elspeth.contracts.errors import OrchestrationInvariantError
from elspeth.core.config import ElspethSettings, resolve_config
from elspeth.core.landscape.database import LandscapeDB
from elspeth.engine.orchestrator import Orchestrator
from elspeth.engine.orchestrator.run_mode_policy import require_runtime_run_mode
from elspeth.engine.orchestrator.run_modes import RunModeAdmissions, admit_source_run, resolve_runtime_run_mode
from elspeth.engine.orchestrator.types import PipelineConfig
from elspeth.plugins.sinks.csv_sink import CSVSink
from elspeth.plugins.sources.csv_source import CSVSource
from tests.fixtures.landscape import make_landscape_db
from tests.fixtures.stores import MockPayloadStore


def _settings(mode: RunMode, *, workers: int = 1) -> ElspethSettings:
    return ElspethSettings(
        sources={"primary": {"plugin": "csv", "on_success": "output"}},
        sinks={"output": {"plugin": "csv", "on_write_failure": "discard"}},
        run_mode=mode,
        replay_from="run-does-not-exist" if mode is not RunMode.LIVE else None,
        concurrency={"max_workers": workers},
    )


def _pipeline(settings: ElspethSettings) -> PipelineConfig:
    return PipelineConfig(
        sources={"primary": cast(SourceProtocol, object.__new__(CSVSource))},
        transforms=[],
        sinks={"output": cast(SinkProtocol, object.__new__(CSVSink))},
        config=resolve_config(settings),
    )


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
def test_nonlive_mode_is_resolved_from_persisted_config(mode: RunMode) -> None:
    settings = _settings(mode)
    resolved = resolve_runtime_run_mode(_pipeline(settings), settings)
    assert resolved.mode is mode
    assert resolved.replay_from == "run-does-not-exist"


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
def test_resume_requires_live_requested_mode(mode: RunMode, tmp_path: Path) -> None:
    settings = _settings(mode)
    sink = CSVSink({"path": str(tmp_path / "output.csv"), "schema": {"mode": "observed"}})
    config = replace(_pipeline(settings), sinks={"output": sink})
    orchestrator = Orchestrator(make_landscape_db())
    with (
        patch.object(orchestrator._resume_coordinator, "resume"),
        pytest.raises(OrchestrationInvariantError, match="Resume requires live mode"),
    ):
        orchestrator.resume(cast(Any, None), config, cast(Any, None), payload_store=MockPayloadStore(), settings=settings)


def test_nonlive_mode_rejects_omitted_settings_or_parallel_workers() -> None:
    settings = _settings(RunMode.REPLAY)
    with pytest.raises(OrchestrationInvariantError, match="full ElspethSettings"):
        resolve_runtime_run_mode(_pipeline(settings), None)

    parallel_settings = _settings(RunMode.REPLAY, workers=2)
    with pytest.raises(OrchestrationInvariantError, match="max_workers=1"):
        resolve_runtime_run_mode(_pipeline(parallel_settings), parallel_settings)


def test_nonlive_mode_rejects_programmatic_impostor_before_runtime_work() -> None:
    settings = _settings(RunMode.REPLAY)
    pipeline = PipelineConfig(
        sources={"primary": cast(SourceProtocol, object())},
        transforms=[],
        sinks={"output": cast(SinkProtocol, object.__new__(CSVSink))},
        config=resolve_config(settings),
    )
    with pytest.raises(OrchestrationInvariantError, match="not the reviewed built-in class"):
        resolve_runtime_run_mode(pipeline, settings)


def test_nonlive_mode_refuses_caller_supplied_noop_validator() -> None:
    settings = _settings(RunMode.REPLAY)
    with pytest.raises(TypeError, match="nonlive_plugin_validator"):
        PipelineConfig(
            sources={"primary": cast(SourceProtocol, object.__new__(CSVSource))},
            transforms=[],
            sinks={"output": cast(SinkProtocol, object.__new__(CSVSink))},
            config=resolve_config(settings),
            nonlive_plugin_validator=lambda *_: None,
        )


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
def test_direct_python_run_checks_exact_instances_before_database_setup(tmp_path: Path, mode: RunMode) -> None:
    settings = _settings(mode)
    sink = CSVSink({"path": str(tmp_path / "output.csv"), "schema": {"mode": "observed"}})
    config = replace(_pipeline(settings), sinks={"output": sink})
    db = make_landscape_db()
    try:
        orchestrator = Orchestrator(db)
        with patch.object(orchestrator, "_initialize_database_phase") as initialize:
            with pytest.raises(OrchestrationInvariantError, match="does not exist"):
                orchestrator.run(config, cast(Any, object()), settings, payload_store=MockPayloadStore())
            other = replace(config, sources={"primary": cast(SourceProtocol, object())})
            with pytest.raises(OrchestrationInvariantError, match="not the reviewed built-in class"):
                orchestrator.run(other, cast(Any, object()), settings, payload_store=MockPayloadStore())
            initialize.assert_not_called()
    finally:
        db.close()


def test_nonlive_engine_check_requires_original_issued_bundle_and_inputs() -> None:
    settings = _settings(RunMode.REPLAY)
    config = _pipeline(settings)
    owner = RunModeAdmissions()
    mode, admission = owner.admit(config, settings)
    assert admission is not None
    settings.sources.clear()
    assert "primary" in admission.settings.sources
    assert require_runtime_run_mode(config, admission.settings, admission, owner.issued) == mode
    for absent_or_copied in (None, replace(admission)):
        with pytest.raises(OrchestrationInvariantError, match="requires application admission"):
            require_runtime_run_mode(config, admission.settings, absent_or_copied, owner.issued)
    with pytest.raises(OrchestrationInvariantError, match="requires application admission"):
        require_runtime_run_mode(config, admission.settings, admission, RunModeAdmissions().issued)
    with pytest.raises(OrchestrationInvariantError, match="different inputs"):
        require_runtime_run_mode(replace(config), admission.settings, admission, owner.issued)
    with pytest.raises(OrchestrationInvariantError, match="different inputs"):
        require_runtime_run_mode(config, admission.settings.model_copy(), admission, owner.issued)


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
def test_nonexistent_source_run_refused_before_effects(tmp_path: Path, mode: RunMode) -> None:
    settings = _settings(mode)
    runtime_mode = resolve_runtime_run_mode(_pipeline(settings), settings)
    db = LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}")
    try:
        with pytest.raises(OrchestrationInvariantError, match="does not exist"):
            admit_source_run(db, runtime_mode)
    finally:
        db.close()
