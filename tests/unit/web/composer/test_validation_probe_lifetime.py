"""A refused configuration must release the caller and its locals."""

import gc
from collections.abc import Callable
from types import FrameType

import pytest
from pydantic import ValidationError

from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.sinks.csv_sink import CSVSinkConfig
from elspeth.plugins.sources.csv_source import CSVSourceConfig
from elspeth.web.composer.state import NodeSpec, ValidationProbeCache


def _live_counts() -> tuple[int, int]:
    gc.collect()
    objects = gc.get_objects()
    return sum(type(obj) is ValidationError for obj in objects), sum(type(obj) is FrameType for obj in objects)


def _raw_validation() -> None:
    ring: list[ValidationError] = []
    try:
        CSVSinkConfig.model_validate({"path": ""})
    except ValidationError as exc:
        ring.append(exc)


def test_counter_sees_a_validator_cycle() -> None:
    errors, frames = _live_counts()
    _raw_validation()
    try:
        live_errors, live_frames = _live_counts()
        assert live_errors > errors and live_frames > frames
    finally:
        # Break only the deliberate cycle, so this test releases its own stack.
        for obj in gc.get_objects():
            if type(obj) is FrameType and obj.f_code is _raw_validation.__code__:
                obj.clear()


def _probe() -> None:
    node = NodeSpec(
        id="n",
        node_type="transform",
        plugin="llm",
        input="input",
        on_success="out",
        on_error="discard",
        options={
            "provider": "openrouter",
            "model": "m",
            "api_key": "k",
            "prompt_template": "hello",
            "approved_prompt_artifact_hash": "0" * 64,
            "required_input_fields": [],
            "schema": {"mode": "observed"},
        },
        condition=None,
        routes=None,
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )
    with ValidationProbeCache() as cache:
        for _ in range(2):
            with pytest.raises(ValueError, match="approved_prompt_artifact_hash must match"):
                cache.transform("llm", node)


def _csv_config(model: type[CSVSourceConfig] | type[CSVSinkConfig]) -> None:
    # A consumer can inspect both the refusal and the explicit validator cause.
    options = {"path": "data.csv", "schema": {"mode": "observed"}, "delimiter": "xx", "encoding": "bad-encoding"}
    if model is CSVSourceConfig:
        options["on_validation_failure"] = "discard"
    with pytest.raises(PluginConfigError) as failure:
        model.from_dict(options, plugin_name="csv")
    cause = failure.value.__cause__
    assert isinstance(cause, ValidationError)
    assert failure.value.cause is not None
    assert "unknown encoding: 'bad-encoding'" in failure.value.cause
    inner = {item["loc"]: item["ctx"]["error"] for item in cause.errors()}
    assert type(inner[("delimiter",)]) is ValueError
    assert type(inner[("encoding",)].__cause__) is LookupError


@pytest.mark.parametrize(
    "check", [_probe, lambda: _csv_config(CSVSourceConfig), lambda: _csv_config(CSVSinkConfig)], ids=["probe", "source", "sink"]
)
def test_refused_config_releases_caller(check: Callable[[], None]) -> None:
    check()  # Warm discovery and schema caches before measuring.
    errors, frames = _live_counts()
    for _ in range(50):
        check()
    live_errors, live_frames = _live_counts()
    # 50 refusals would keep 50 errors and hundreds of frames. A few may belong to threads of other tests.
    assert live_errors - errors < 10 and live_frames - frames < 25
