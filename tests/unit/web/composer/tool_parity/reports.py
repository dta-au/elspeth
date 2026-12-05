"""Argument path specimens for the reports tool plane."""

from elspeth.web.composer.tools.declarations import EffectDomain, ToolEffects
from tests.unit.web.composer.tool_parity import Admission, ExpectedOutcome, ToolParityFixture
from tests.unit.web.composer.tool_parity.blobs import argument_paths, blob_context, model_error

PENDING: frozenset[str] = frozenset()

_REPORT: dict[str, object] = {
    "summary": "Observed a guidance mismatch",
    "expected_behavior": "The tool accepts the documented input.",
    "observed_behavior": "The tool refused the documented input.",
}
FIXTURES: tuple[ToolParityFixture, ...] = (
    ToolParityFixture(
        "report_composer_bug",
        argument_paths(
            ExpectedOutcome(True, Admission.MODEL_ADMITTED, ToolEffects((EffectDomain.BLOB_STORE,))),
            model_error("report_composer_bug arguments", "object conforming to ReportComposerBugArgumentsModel"),
            schema_violation=None,
        ),
        blob_context,
        _REPORT,
        {**_REPORT, "summary": " "},
    ),
)
