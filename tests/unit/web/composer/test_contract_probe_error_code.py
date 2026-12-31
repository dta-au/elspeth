"""Instance regression for the contract-probe warning audit code."""

import pytest

from elspeth.web.composer.redaction import redact_tool_call_response
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from tests.unit.web.composer.test_tools import _mock_catalog, execute_tool


def test_contract_probe_warning_survives_mutation_audit_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
    from elspeth.plugins.infrastructure.templates import TemplateError

    def fail_probe(*_args: object) -> None:
        raise TemplateError("Fixture transform construction failed")

    state = CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="input",
            options={"schema": {"mode": "fixed", "fields": ["body: str"]}},
            on_validation_failure="discard",
        ),
        nodes=(
            NodeSpec(
                id="transform",
                node_type="transform",
                plugin="passthrough",
                input="input",
                on_success="main",
                on_error="discard",
                options={"schema": {"mode": "observed"}},
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
        ),
        edges=(),
        outputs=(
            OutputSpec(
                name="main",
                plugin="csv",
                options={"path": "outputs/main.csv", "schema": {"mode": "observed", "required_fields": ["body"]}},
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(),
        version=1,
    )
    monkeypatch.setattr(get_shared_plugin_manager(), "create_transform", fail_probe)
    (warning,) = (entry for entry in state.validate().warnings if entry.error_code == "contract_probe_failed")
    result = execute_tool("set_metadata", {"patch": {"name": "Example"}}, state, _mock_catalog())
    assert result.success
    warning_index = result.validation.warnings.index(warning)

    persisted = redact_tool_call_response("set_metadata", dict(result.to_dict()), telemetry=NoopRedactionTelemetry())

    assert persisted["validation"]["warnings"][warning_index]["error_code"] == "contract_probe_failed"
