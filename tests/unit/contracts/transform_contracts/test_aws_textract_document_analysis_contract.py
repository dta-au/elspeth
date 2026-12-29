"""ADR-009 forward-invariant contract for Amazon Textract enrichment."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

from elspeth.contracts import Determinism
from elspeth.contracts.coordination import WorkerMembershipToken
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.plugins.transforms.aws.textract_document_analysis import AWSTextractDocumentAnalysis
from elspeth.testing import make_pipeline_row
from tests.fixtures.call_dispatch import begin_recording
from tests.fixtures.factories import make_context, make_token_info
from tests.fixtures.mock_audit import mock_audit_authority


def _probe_transform() -> AWSTextractDocumentAnalysis:
    return AWSTextractDocumentAnalysis(AWSTextractDocumentAnalysis.probe_config())


@dataclass
class _ProbeAuditWriter:
    calls: list[dict[str, Any]] = field(default_factory=list)

    def allocate_call_index(self, state_id: str, *, member_token: WorkerMembershipToken, work_item: TokenWorkItem) -> int:
        del state_id
        return len(self.calls)

    begin_call = begin_recording

    def record_call(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(kwargs)
        return SimpleNamespace(call_id=f"probe-call-{len(self.calls)}")


def _probe_context() -> PluginContext:
    return make_context(
        **mock_audit_authority("probe-run"),
        state_id="probe-state",
        token=make_token_info(token_id="token-1"),
        landscape=_ProbeAuditWriter(),
        run_id="probe-run",
    )


def test_transform_declares_external_call_passthrough() -> None:
    transform = _probe_transform()

    assert transform.name == "aws_textract_document_analysis"
    assert transform.determinism is Determinism.EXTERNAL_CALL
    assert transform.passes_through_input is True
    assert transform.input_schema is not None
    assert transform.output_schema is not None


def test_forward_invariant_probe_enriches_and_passes_through() -> None:
    transform = _probe_transform()
    rows = transform.forward_invariant_probe_rows(make_pipeline_row({"existing_field": "keep-me"}))
    assert len(rows) == 1

    result = transform.execute_forward_invariant_probe(rows, _probe_context())

    assert result.status == "success"
    output = result.row.to_dict()
    assert output["textract_text"] == "probe"
    assert output["document_bucket"] == "probe-bucket"
    assert output["document_key"] == "probe-document.pdf"
    assert output["existing_field"] == "keep-me"


def test_forward_invariant_probe_success_reason_action() -> None:
    transform = _probe_transform()
    rows = transform.forward_invariant_probe_rows(make_pipeline_row({}))
    context = _probe_context()
    result = transform.execute_forward_invariant_probe(rows, context)

    assert result.success_reason["action"] == "enriched"
    assert [call["request_data"].to_dict()["operation"] for call in context.landscape.calls] == [
        "head_bucket_region",
        "start_document_analysis",
        "get_document_analysis",
    ]


def test_forward_invariant_probe_uses_isolated_clients_and_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    transform = _probe_transform()
    rows = transform.forward_invariant_probe_rows(make_pipeline_row({}))
    monkeypatch.setattr(
        "elspeth.plugins.transforms.aws.textract_document_analysis.build_s3_head_bucket_sdk_client",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("probe touched S3 network builder")),
    )
    monkeypatch.setattr(
        "elspeth.plugins.transforms.aws.textract_document_analysis.build_textract_sdk_client",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("probe touched Textract network builder")),
    )

    result = transform.execute_forward_invariant_probe(rows, _probe_context())

    assert result.status == "success"
