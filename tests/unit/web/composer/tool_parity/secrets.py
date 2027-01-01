"""Argument path specimens for the secrets tool plane."""

from __future__ import annotations

import pytest

from elspeth.contracts.composer_audit import SchemaViolation, SchemaViolationCode
from elspeth.web.composer.state import CompositionState, SourceSpec
from elspeth.web.composer.tools._common import ToolContext
from elspeth.web.composer.tools.declarations import GRAPH_EFFECTS, ToolEffects
from elspeth.web.secrets.wiring_policy import SecretWiringPolicy, SecretWiringRule
from tests.unit.web.composer.test_secret_rejection_contracts import _ReferenceInventory
from tests.unit.web.composer.test_set_pipeline_candidate import _trained_context
from tests.unit.web.composer.test_tools import _empty_state
from tests.unit.web.composer.tool_parity import Admission, ExpectedOutcome, ToolParityFixture, argument_paths, model_error


def _secret_context(_request: pytest.FixtureRequest) -> tuple[CompositionState, ToolContext]:
    source = SourceSpec(
        plugin="azure_blob",
        on_success="rows",
        options={"schema": {"mode": "observed"}},
        on_validation_failure="discard",
    )
    return _empty_state().with_named_source("source", source), _trained_context(
        secret_service=_ReferenceInventory(),
        user_id="test-user",
        secret_wiring_policy=SecretWiringPolicy(
            rules=(
                SecretWiringRule(
                    secret="ROUTE_REF",
                    component_type="source",
                    plugin="azure_blob",
                    option_key="sas_token",
                    origin="https://parity.blob.core.windows.net",
                ),
            )
        ),
    )


def _fixture(name: str, arguments: dict[str, object], *, discovery: bool, expectation: str) -> ToolParityFixture:
    label = f"{name} arguments" if name != "list_secret_refs" else "tool arguments"
    valid = ExpectedOutcome(True, Admission.MODEL_ADMITTED, ToolEffects() if discovery else GRAPH_EFFECTS, state_advanced=not discovery)
    return ToolParityFixture(
        name,
        argument_paths(
            name,
            valid,
            model_error(label, expectation),
            discovery=discovery,
            schema_violation=SchemaViolation((), SchemaViolationCode.UNEXPECTED, remove_root_extras=name == "list_secret_refs"),
        ),
        _secret_context,
        arguments,
        {**arguments, "extra": True},
    )


FIXTURES: tuple[ToolParityFixture, ...] = (
    _fixture("list_secret_refs", {}, discovery=True, expectation="an object conforming to the declared argument schema"),
    _fixture(
        "validate_secret_ref", {"name": "ROUTE_REF"}, discovery=True, expectation="object conforming to _ValidateSecretRefArgumentsModel"
    ),
    _fixture(
        "wire_secret_ref",
        {"name": "ROUTE_REF", "target": "source", "option_key": "sas_token"},
        discovery=False,
        expectation="object conforming to _WireSecretRefArgumentsModel",
    ),
)
