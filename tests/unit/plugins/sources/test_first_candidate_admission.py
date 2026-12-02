"""Fixed row-name sources keep rejected candidates out of inferred metadata."""

from pathlib import Path
from unittest.mock import patch

import pytest

from elspeth.contracts.token_usage import TokenUsage
from elspeth.plugins.sources.csv_source import CSVSource
from elspeth.plugins.sources.llm import LLMSource
from elspeth.plugins.sources.text_source import TextSource
from elspeth.plugins.transforms.llm.provider import FinishReason, LLMQueryResult
from tests.fixtures.factories import make_operation_context, make_source_context
from tests.unit.plugins.sources import test_blob_rows as blobs
from tests.unit.plugins.sources.llm.conftest import FakeProvider


@pytest.mark.parametrize("kind", ["csv", "text", "blob_rows", "llm"])
def test_rejected_first_candidate_not_authority(tmp_path: Path, kind: str) -> None:
    if kind in {"csv", "text"}:
        path = tmp_path / "rows.txt"
        path.write_text("Known\nbad\n1\n" if kind == "csv" else "bad\n1\n")
        options = {
            "path": str(path),
            "schema": {"mode": "flexible", "fields": ["known: int"]},
            "on_validation_failure": "quarantine",
        }
        source = CSVSource(options) if kind == "csv" else TextSource({**options, "column": "known"})
        iterator = source.load(make_source_context(plugin_name=kind))
        try:
            rejected = next(iterator)
            assert rejected.is_quarantined
            assert source.get_schema_contract() is None
            accepted = next(iterator)
            assert not accepted.is_quarantined
            assert accepted.row == {"known": 1}
            contract = source.require_schema_contract()
            assert [(field.normalized_name, field.python_type, field.source) for field in contract.fields] == [("known", int, "declared")]
            assert contract.get_field("known").original_name == ("Known" if kind == "csv" else "known")
            assert list(iterator) == []
        finally:
            iterator.close()
            source.close()
    elif kind == "blob_rows":
        source, _ = blobs._make_source(
            blobs._config(
                [blobs._entry(1)],
                schema={"mode": "flexible", "fields": ["blob_filename: int"]},
                on_validation_failure="quarantine",
            )
        )
        iterator = source.load(make_source_context(plugin_name="blob_rows"))
        try:
            assert next(iterator).is_quarantined
            assert source.get_schema_contract() is None
            assert list(iterator) == []
            contract = source.require_schema_contract()
            assert [(field.normalized_name, field.python_type, field.source) for field in contract.fields] == [
                ("blob_filename", int, "declared")
            ]
            assert source.get_field_resolution() is None
        finally:
            iterator.close()
            source.close()
    else:
        source = LLMSource(
            {
                "provider": "openrouter",
                "model": "openai/gpt-4o-mini",
                "api_key": "test-api-key",
                "prompt_template": "Return a score.",
                "output_fields": [{"suffix": "score", "type": "integer"}],
                "schema": {"mode": "observed"},
                "on_validation_failure": "quarantine",
            }
        )
        ctx = make_operation_context(plugin_name="llm")
        provider = FakeProvider(
            LLMQueryResult(
                content='{"score": "bad"}',
                usage=TokenUsage.known(prompt_tokens=7, completion_tokens=3),
                model="served-model",
                finish_reason=FinishReason.STOP,
            )
        )
        try:
            with patch.object(source, "_create_provider", return_value=provider):
                source.on_start(ctx)
                builder = source._contract_builder
                assert builder is not None
                initial = builder.contract
                rows = list(source.load(ctx))
            assert len(rows) == 1 and rows[0].is_quarantined
            assert provider.calls == 1
            assert source.get_schema_contract() is None
            assert builder.contract is initial
            assert not initial.locked
            assert all(field.source == "declared" for field in initial.fields)
            assert source.get_field_resolution() is None
        finally:
            source.close()
