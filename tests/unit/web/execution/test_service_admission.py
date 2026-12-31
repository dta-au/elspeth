"""Execution admission: authoritative proof, fanout and governed/semantic gates."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch
from uuid import UUID, uuid4

import pytest

from elspeth.contracts import SinkProtocol, SourceProtocol, hashing
from elspeth.contracts.chargeable_admission import AdmissionRefusalReason
from elspeth.contracts.enums import CreationModality
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.secrets import (
    AdmittedSecretSite,
    AdmittedSecretSites,
    NamedListEntry,
    ResolvedSecret,
    SecretInventoryItem,
    WebSecretResolver,
)
from elspeth.engine.orchestrator.types import PipelineConfig
from elspeth.web.blobs.protocol import BlobFinalizationResult, BlobIntegrityError, BlobNotFoundError, BlobServiceProtocol
from elspeth.web.composer.state import CompositionRestoreError
from elspeth.web.coordination.contracts import StartPermitState
from elspeth.web.coordination.sqlite_authority import SQLiteLocalSessionOperationAuthority
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.execution.errors import ExecutionApprovalRequired, PipelineValidationError
from elspeth.web.execution.protocol import FrozenRunSettings
from elspeth.web.execution.secret_guard import ExecutionSecretApprovalRequired
from elspeth.web.execution.secret_sites import SecretSiteAdmissionDiverged
from elspeth.web.execution.service import ExecutionServiceImpl, RunBridgeUnsettledError
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot, PluginId
from elspeth.web.secrets.wiring_policy import SecretWiringPolicy, SecretWiringRule
from elspeth.web.sessions.converters import state_from_committed_record
from tests.helpers.execution_custody import ExecutionTestCustody
from tests.helpers.secret_audit import recorded_scoped_secret_accesses
from tests.helpers.session_fences import make_blob_read_context
from tests.helpers.web_sources import graph_source
from tests.unit.web.execution import test_service as _service_tests
from tests.unit.web.execution.test_service import (
    _TEST_PIPELINE_YAML,
    _blob_record_stub,
    _blob_rows_entry,
    _blob_rows_pipeline_yaml,
    _blob_rows_record_for_entry,
    _blob_service_stub,
    _coalesce_node,
    _collector_marker_node,
    _composition_state_record,
    _connect_execution_inputs,
    _execute,
    _execute_lease,
    _execution_graph_stub,
    _fanout_llm_node,
    _fork_gate_node,
    _governed_approval_inputs,
    _install_ready_proof_blob,
    _install_ready_proof_blobs,
    _mock_pipeline_settings,
    _ModelCopyNamespace,
    _plugin_bundle_stub,
    _proof_gate_state,
    _queue_fan_in_state,
    _queue_node,
    _row_union_node,
    _run_record_stub,
    _successful_core_validation_result,
    _text_source,
    _WebSettingsStub,
    _with_accepted_shield_review,
    _YamlGeneratorStub,
)

_live_execute_lease = _service_tests._live_execute_lease
broadcaster = _service_tests.broadcaster
execution_fixture = _service_tests.execution_fixture
isolate_raw_sink_effect_eligibility_gate = _service_tests.isolate_raw_sink_effect_eligibility_gate
mock_loop = _service_tests.mock_loop
mock_session_service = _service_tests.mock_session_service
mock_settings = _service_tests.mock_settings
real_loop = _service_tests.real_loop
service = _service_tests.service


def _frozen_state(service: ExecutionServiceImpl, session_id: UUID, nodes: list[dict[str, Any]]) -> UUID:
    """Stage the revision a frozen config was compiled from; its approvals are what admission asserts."""
    record = _composition_state_record(session_id=session_id, source_path=Path("input.csv"), output_path=Path("output.jsonl"), nodes=nodes)
    cast(MagicMock, service._session_service).get_state_in_session.return_value = record
    return record.id


def _llm_prompt_node(node_id: str, marker: dict[str, str]) -> dict[str, Any]:
    return {
        "id": node_id,
        "node_type": "transform",
        "plugin": "llm",
        "input": "source_rows",
        "on_success": "out",
        "on_error": "discard",
        "options": {"prompt_template": marker},
    }


class TestAuthoritativeProofDiagnostics:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "mode",
        [
            "configuration_only",
            "availability_only",
            "configuration_first",
            "configuration_last",
            "configuration_after_cap",
        ],
    )
    async def test_unavailable_source_cannot_improve_independent_authoring_readiness(
        self,
        service: ExecutionServiceImpl,
        tmp_path: Path,
        mode: str,
    ) -> None:
        session_id = uuid4()
        blob_id = uuid4()
        path = tmp_path / "amounts.csv"
        path.write_text("amount\n750.00\n", encoding="utf-8")
        # This condition is refused whatever the other sources deliver.
        state = _proof_gate_state(source_path=path, blob_id=blob_id, condition="row['amount'] * 2 == '55'")
        blob_service = _install_ready_proof_blob(service, session_id=session_id, blob_id=blob_id, source_path=path)
        ready_record = blob_service.get_blob.return_value

        def lookup(requested_id: UUID, *, session_operation_context: Any) -> Any:
            assert session_operation_context.fence.session_id == str(session_id)
            if requested_id == blob_id:
                return ready_record
            raise BlobNotFoundError(str(requested_id))

        blob_service.get_blob.side_effect = lookup
        unavailable_count = 0 if mode == "configuration_only" else 17 if mode == "configuration_after_cap" else 1
        missing = {
            f"missing_{index}": replace(
                state.sources["source"],
                on_success=f"unavailable_rows_{index}",
                options={
                    **state.sources["source"].options,
                    "blob_ref": str(uuid4()),
                },
            )
            for index in range(unavailable_count)
        }
        if mode == "availability_only":
            state = replace(state, sources=missing, nodes=())
        elif mode == "configuration_first":
            state = replace(state, sources={**state.sources, **missing})
        else:
            state = replace(state, sources={**missing, **state.sources})
        with patch("elspeth.web.execution.validation.validate_pipeline", return_value=_successful_core_validation_result()):
            context = make_blob_read_context(session_id)
            result = await service.validate_state(state, session_operation_context=context, user_id="alice", session_id=session_id)
        assert result.is_valid is False
        assert result.readiness.execution_ready is False
        assert result.readiness.completion_ready is False
        assert result.readiness.authoring_valid is (mode == "availability_only")
        assert result.checks[22].name == "proof_diagnostics"
        assert result.checks[22].passed is False
        if mode == "configuration_after_cap":
            assert len(result.errors) == 16
            assert all(error.error_code == "source_blob_unavailable" for error in result.errors)
            assert any(blocker.code == "proof_diagnostics" for blocker in result.readiness.blockers)
        else:
            codes = {error.error_code for error in result.errors}
            assert ("source_blob_unavailable" in codes) is (mode != "configuration_only")
            assert ("gate_expression_unbounded_string_amplification" in codes) is (mode != "availability_only")
        assert blob_service.get_blob.await_count == unavailable_count + int(mode != "availability_only")
        assert blob_service.read_blob_content_prefix_verified.await_count == int(mode != "availability_only")

    @pytest.mark.asyncio
    async def test_freeform_claimed_blob_with_wrong_session_fails_closed_without_reading(
        self,
        service: ExecutionServiceImpl,
        tmp_path: Path,
    ) -> None:
        session_id = uuid4()
        blob_id = uuid4()
        source_path = tmp_path / "freeform-claimed-amounts.csv"
        source_path.write_text("amount\n250.00\n750.00\n", encoding="utf-8")
        state = _proof_gate_state(source_path=source_path, blob_id=blob_id)
        blob_service = create_autospec(BlobServiceProtocol, instance=True)
        blob_service.get_blob.return_value = _blob_record_stub(
            blob_id=blob_id,
            session_id=uuid4(),
            filename=source_path.name,
            mime_type="text/csv",
            size_bytes=source_path.stat().st_size,
            content_hash=hashlib.sha256(source_path.read_bytes()).hexdigest(),
            storage_path=str(source_path),
            status="ready",
        )
        service._blob_service = blob_service

        with patch(
            "elspeth.web.execution.validation.validate_pipeline",
            return_value=_successful_core_validation_result(),
        ):
            context = make_blob_read_context(session_id)
            result = await service.validate_state(state, session_operation_context=context, user_id="alice", session_id=session_id)

        assert result.is_valid is False
        assert result.checks[22].name == "proof_diagnostics"
        assert result.checks[22].passed is False
        assert [error.error_code for error in result.errors] == ["source_blob_unavailable"]
        assert result.readiness.authoring_valid is True
        blob_service.get_blob.assert_awaited_once_with(blob_id, session_operation_context=context)
        blob_service.read_blob_content_prefix_verified.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_freeform_blob_with_valid_custody_reads_once_and_rejects_numeric_gate(
        self,
        service: ExecutionServiceImpl,
        tmp_path: Path,
    ) -> None:
        session_id = uuid4()
        blob_id = uuid4()
        source_path = tmp_path / "freeform-amounts.csv"
        source_path.write_text("amount\n250.00\n750.00\n", encoding="utf-8")
        state = _proof_gate_state(source_path=source_path, blob_id=blob_id)
        blob_service = _install_ready_proof_blob(
            service,
            session_id=session_id,
            blob_id=blob_id,
            source_path=source_path,
        )

        with patch(
            "elspeth.web.execution.validation.validate_pipeline",
            return_value=_successful_core_validation_result(),
        ):
            context = make_blob_read_context(session_id)
            result = await service.validate_state(state, session_operation_context=context, user_id="alice", session_id=session_id)

        assert result.is_valid is False
        assert result.checks[22].name == "proof_diagnostics"
        assert result.checks[22].passed is False
        assert [error.error_code for error in result.errors] == ["gate_expression_type_mismatch_against_source_schema"]
        blob_service.get_blob.assert_awaited_once_with(blob_id, session_operation_context=context)
        blob_service.read_blob_content_prefix_verified.assert_awaited_once_with(
            blob_id,
            prefix_bytes=8 * 1024,
            session_operation_context=context,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("sound", [True, False])
    async def test_a_file_that_needs_review_does_not_hide_an_independent_finding(
        self, service: ExecutionServiceImpl, tmp_path: Path, sound: bool
    ) -> None:
        session_id = uuid4()
        blob_id = uuid4()
        path = tmp_path / "amounts.csv"
        path.write_text("amount\n750.00\n", encoding="utf-8")
        condition = "row['amount'] == '750.00'" if sound else "row['amount'] * 2 == '55'"
        state = _proof_gate_state(source_path=path, blob_id=blob_id, condition=condition)
        blob_service = _install_ready_proof_blob(service, session_id=session_id, blob_id=blob_id, source_path=path)
        blob_service.get_blob.return_value = replace(blob_service.get_blob.return_value, creation_modality=CreationModality.LLM_GENERATED)
        with patch("elspeth.web.execution.validation.validate_pipeline", return_value=_successful_core_validation_result()):
            context = make_blob_read_context(session_id)
            result = await service.validate_state(state, session_operation_context=context, user_id="alice", session_id=session_id)

        codes = [error.error_code for error in result.errors]
        assert codes == [*([] if sound else ["gate_expression_unbounded_string_amplification"]), "source_file_review_required"]
        assert [blocker.code for blocker in result.readiness.blockers] == codes
        assert result.is_valid is False
        assert result.readiness.authoring_valid is sound
        assert result.readiness.execution_ready is False
        assert result.readiness.completion_ready is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", [OSError("storage busy"), RunBridgeUnsettledError("gave_up", operation="read"), "pending"])
    @pytest.mark.parametrize("read", ["get_blob", "read_blob_content_prefix_verified"])
    async def test_a_file_that_was_not_read_is_refused_although_a_later_read_succeeds(
        self, service: ExecutionServiceImpl, tmp_path: Path, read: str, failure: Exception | str
    ) -> None:
        session_id, blob_id = uuid4(), uuid4()
        path = tmp_path / "amounts.csv"
        path.write_text("amount\n750.00\n", encoding="utf-8")
        state = _proof_gate_state(source_path=path, blob_id=blob_id, condition="row['amount'] == '750.00'")
        blob_service = _install_ready_proof_blob(service, session_id=session_id, blob_id=blob_id, source_path=path)
        record = replace(blob_service.get_blob.return_value, creation_modality=CreationModality.LLM_GENERATED)
        blob_service.get_blob.return_value = record
        if pending := failure == "pending":
            read, failure = "get_blob", cast(Any, replace(record, status="pending"))
        reader = blob_service.get_blob if read == "get_blob" else blob_service.read_blob_content_prefix_verified
        reader.side_effect = [failure, *[reader.return_value] * 5]
        with patch("elspeth.web.execution.validation.validate_pipeline", return_value=_successful_core_validation_result()):
            context = make_blob_read_context(session_id)
            first = await service.validate_state(state, session_operation_context=context, user_id="alice", session_id=session_id)
            second = await service.validate_state(state, session_operation_context=context, user_id="alice", session_id=session_id)

        [error] = first.errors
        assert (error.error_code, error.component_id) == ("source_blob_unavailable", "source")
        again = "Source 'source' could not be read now. Try again."
        assert error.message == again + (" If that does not help, ask Composer to connect its file to 'source' again." if pending else "")
        assert first.is_valid is False
        assert first.readiness.execution_ready is False
        assert first.readiness.completion_ready is False
        # The failed read is not remembered: the next look asks for the review.
        assert [error.error_code for error in second.errors] == ["source_file_review_required"]

    @pytest.mark.asyncio
    async def test_each_refused_file_is_named_once_beside_an_independent_finding(
        self, service: ExecutionServiceImpl, tmp_path: Path
    ) -> None:
        session_id = uuid4()
        ids = {name: uuid4() for name in ("sound", "gone", "unreviewed")}
        paths = {name: tmp_path / f"{name}.csv" for name in ids}
        for path in paths.values():
            path.write_text("amount\n750.00\n", encoding="utf-8")
        base = _proof_gate_state(source_path=paths["sound"], blob_id=ids["sound"], condition="row['amount'] * 2 == '55'")
        source = base.sources["source"]
        sources = {name: replace(source, options={**source.options, "path": str(paths[name]), "blob_ref": str(ids[name])}) for name in ids}
        state = replace(
            base,
            sources={name: value if name == "sound" else replace(value, on_success="more") for name, value in sources.items()},
            nodes=(*base.nodes, _queue_node("more"), replace(base.nodes[0], id="other_gate", input="more")),
        )
        blob_service = _install_ready_proof_blobs(service, session_id=session_id, bindings={ids[name]: paths[name] for name in ids})
        ready = blob_service.get_blob.side_effect

        def get_blob(blob_id: UUID, *, session_operation_context: Any) -> Any:
            if blob_id == ids["gone"]:
                raise BlobNotFoundError(str(blob_id))
            record = ready(blob_id, session_operation_context=session_operation_context)
            return replace(record, creation_modality=CreationModality.LLM_GENERATED) if blob_id == ids["unreviewed"] else record

        blob_service.get_blob.side_effect = get_blob
        with patch("elspeth.web.execution.validation.validate_pipeline", return_value=_successful_core_validation_result()):
            context = make_blob_read_context(session_id)
            result = await service.validate_state(state, session_operation_context=context, user_id="alice", session_id=session_id)

        found = [(error.error_code, error.component_id) for error in result.errors]
        assert ("gate_expression_unbounded_string_amplification", "amount_gate") in found
        assert found[-2:] == [("source_blob_unavailable", "source:gone"), ("source_file_review_required", "source:unreviewed")]
        assert [entry for entry in found if entry[0] == "source_blob_unavailable"] == found[-2:-1]
        missing = result.errors[-2]
        assert missing.message == "Source 'gone' is missing its file. Upload it again, then ask Composer to connect it to 'gone'."
        assert missing.suggestion == "Upload the file, then connect it."
        assert [(blocker.code, blocker.component_id) for blocker in result.readiness.blockers] == found
        assert result.readiness.blockers[-2].detail == missing.message
        assert result.readiness.blockers[-2].suggestion == missing.suggestion

    @pytest.mark.asyncio
    async def test_a_failed_check_without_a_refusal_is_not_a_valid_result(self, service: ExecutionServiceImpl, tmp_path: Path) -> None:
        session_id, blob_id = uuid4(), uuid4()
        path = tmp_path / "amounts.csv"
        path.write_text("amount\n750.00\n", encoding="utf-8")
        state = _proof_gate_state(source_path=path, blob_id=blob_id, condition="row['amount'] == '750.00'")
        _install_ready_proof_blob(service, session_id=session_id, blob_id=blob_id, source_path=path)
        with (
            patch("elspeth.web.execution.validation.validate_pipeline", return_value=_successful_core_validation_result()),
            patch("elspeth.web.composer.tools.generation.compute_proof_diagnostics", side_effect=OSError("storage busy")),
            pytest.raises(OSError, match="storage busy"),
        ):
            context = make_blob_read_context(session_id)
            await service.validate_state(state, session_operation_context=context, user_id="alice", session_id=session_id)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "custody_failure",
        ["wrong_session", "wrong_path", "not_ready", "not_found"],
    )
    async def test_freeform_blob_with_failed_custody_is_invalid_without_reading(
        self,
        service: ExecutionServiceImpl,
        tmp_path: Path,
        custody_failure: str,
    ) -> None:
        session_id = uuid4()
        blob_id = uuid4()
        source_path = tmp_path / f"freeform-{custody_failure}.csv"
        source_path.write_text("amount\n250.00\n750.00\n", encoding="utf-8")
        state = _proof_gate_state(source_path=source_path, blob_id=blob_id)
        blob_service = create_autospec(BlobServiceProtocol, instance=True)
        if custody_failure == "not_found":
            blob_service.get_blob.side_effect = BlobNotFoundError(str(blob_id))
        else:
            blob_service.get_blob.return_value = _blob_record_stub(
                blob_id=blob_id,
                session_id=uuid4() if custody_failure == "wrong_session" else session_id,
                filename=source_path.name,
                mime_type="text/csv",
                size_bytes=source_path.stat().st_size,
                content_hash=hashlib.sha256(source_path.read_bytes()).hexdigest(),
                storage_path=(str(tmp_path / "different-custody-path.csv") if custody_failure == "wrong_path" else str(source_path)),
                status="pending" if custody_failure == "not_ready" else "ready",
            )
        service._blob_service = blob_service

        with patch(
            "elspeth.web.execution.validation.validate_pipeline",
            return_value=_successful_core_validation_result(),
        ):
            context = make_blob_read_context(session_id)
            result = await service.validate_state(state, session_operation_context=context, user_id="alice", session_id=session_id)

        assert result.is_valid is False
        assert result.checks[22].name == "proof_diagnostics"
        assert result.checks[22].passed is False
        assert [error.error_code for error in result.errors] == ["source_blob_unavailable"]
        [blocker] = result.readiness.blockers
        assert blocker.component_id == result.errors[0].component_id == "source"
        assert blocker.detail == result.errors[0].message
        assert result.readiness.authoring_valid is True
        blob_service.get_blob.assert_awaited_once_with(blob_id, session_operation_context=context)
        blob_service.read_blob_content_prefix_verified.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_numeric_gate_after_a_queue_with_a_numeric_source_is_admitted(
        self,
        service: ExecutionServiceImpl,
        tmp_path: Path,
    ) -> None:
        from dataclasses import replace

        from elspeth.web.composer.state import SourceSpec

        session_id = uuid4()
        blob_id = uuid4()
        source_path = tmp_path / "queued-amounts.csv"
        source_path.write_text("amount\n250.00\n750.00\n", encoding="utf-8")
        direct_state = _proof_gate_state(source_path=source_path, blob_id=blob_id)
        other = graph_source("inbound", key="other.csv")
        other["options"]["schema"] = {"mode": "fixed", "fields": ["amount: float"]}
        state = replace(
            direct_state,
            sources={
                "source": replace(
                    direct_state.sources["source"],
                    on_success="inbound",
                ),
                "other": SourceSpec(**other),
            },
            nodes=(
                _queue_node("inbound"),
                replace(direct_state.nodes[0], input="inbound"),
            ),
        )
        _install_ready_proof_blob(
            service,
            session_id=session_id,
            blob_id=blob_id,
            source_path=source_path,
        )

        with patch(
            "elspeth.web.execution.validation.validate_pipeline",
            return_value=_successful_core_validation_result(),
        ):
            context = make_blob_read_context(session_id)
            result = await service.validate_state(state, session_operation_context=context, user_id="alice", session_id=session_id)

        assert result.is_valid is True
        assert not result.errors
        assert any(check.name == "proof_diagnostics" and check.passed for check in result.checks)

    @pytest.mark.asyncio
    async def test_more_than_256_blob_sources_blocks_instead_of_partially_passing(
        self,
        service: ExecutionServiceImpl,
        tmp_path: Path,
    ) -> None:
        from dataclasses import replace

        from elspeth.web.composer.state import SourceSpec

        base = _proof_gate_state(source_path=tmp_path / "source-0.csv", blob_id=uuid4())
        sources = {
            f"source_{index}": SourceSpec(
                plugin="csv",
                on_success=f"rows_{index}",
                options={
                    "path": str(tmp_path / f"source-{index}.csv"),
                    "blob_ref": str(uuid4()),
                    "schema": {"mode": "observed"},
                },
                on_validation_failure="discard",
            )
            for index in range(257)
        }
        state = replace(base, sources=sources, nodes=())
        service._blob_service = None

        with patch(
            "elspeth.web.execution.validation.validate_pipeline",
            return_value=_successful_core_validation_result(),
        ):
            session_id = uuid4()
            context = make_blob_read_context(session_id)
            result = await service.validate_state(state, session_operation_context=context, user_id="alice", session_id=session_id)

        assert result.is_valid is False
        assert [error.error_code for error in result.errors] == ["source_inspection_failed", *["source_blob_unavailable"] * 16]

    @pytest.mark.asyncio
    async def test_observed_csv_numeric_gate_after_passthrough_is_rejected(
        self,
        service: ExecutionServiceImpl,
        tmp_path: Path,
    ) -> None:
        from dataclasses import replace

        from elspeth.web.composer.state import NodeSpec

        session_id = uuid4()
        blob_id = uuid4()
        source_path = tmp_path / "passthrough-amounts.csv"
        source_path.write_text("amount\n250.00\n750.00\n", encoding="utf-8")
        direct_state = _proof_gate_state(source_path=source_path, blob_id=blob_id)
        gate = direct_state.nodes[0]
        passthrough = NodeSpec(
            id="retain_fields",
            node_type="transform",
            plugin="passthrough",
            input="rows",
            on_success="preserved_rows",
            on_error=None,
            options={"schema": {"mode": "observed"}},
            condition=None,
            routes=None,
            fork_to=None,
            branches=None,
            policy=None,
            merge=None,
        )
        state = replace(
            direct_state,
            nodes=(passthrough, replace(gate, input="preserved_rows")),
        )
        _install_ready_proof_blob(
            service,
            session_id=session_id,
            blob_id=blob_id,
            source_path=source_path,
        )

        with patch(
            "elspeth.web.execution.validation.validate_pipeline",
            return_value=_successful_core_validation_result(),
        ):
            context = make_blob_read_context(session_id)
            result = await service.validate_state(state, session_operation_context=context, user_id="alice", session_id=session_id)

        assert result.is_valid is False
        assert [error.error_code for error in result.errors] == ["gate_expression_type_mismatch_against_source_schema"]

    @pytest.mark.asyncio
    async def test_second_observed_csv_source_feeding_numeric_gate_is_warned_about(
        self,
        service: ExecutionServiceImpl,
        tmp_path: Path,
    ) -> None:
        from dataclasses import replace

        from elspeth.web.composer.state import SourceSpec

        session_id = uuid4()
        safe_blob_id = uuid4()
        risky_blob_id = uuid4()
        safe_path = tmp_path / "first-safe.csv"
        risky_path = tmp_path / "second-risky.csv"
        safe_path.write_text("label\nready\n", encoding="utf-8")
        risky_path.write_text("amount\n250.00\n750.00\n", encoding="utf-8")
        risky_state = _proof_gate_state(source_path=risky_path, blob_id=risky_blob_id)
        risky_source = replace(risky_state.sources["source"], on_success="risky_rows")
        state = replace(
            risky_state,
            sources={
                "source": SourceSpec(
                    plugin="csv",
                    on_success="safe_rows",
                    options={
                        "path": str(safe_path),
                        "blob_ref": str(safe_blob_id),
                        "schema": {"mode": "observed"},
                    },
                    on_validation_failure="discard",
                ),
                "risky": risky_source,
            },
            nodes=(replace(risky_state.nodes[0], input="risky_rows"),),
        )
        blob_service = _install_ready_proof_blobs(
            service,
            session_id=session_id,
            bindings={safe_blob_id: safe_path, risky_blob_id: risky_path},
        )

        with patch(
            "elspeth.web.execution.validation.validate_pipeline",
            return_value=_successful_core_validation_result(),
        ):
            context = make_blob_read_context(session_id)
            result = await service.validate_state(state, session_operation_context=context, user_id="alice", session_id=session_id)

        # The rows of the other source still arrive, so the run is not refused.
        assert result.is_valid is True
        assert result.errors == []
        (warning,) = result.warnings
        assert warning.component_id == "amount_gate"
        assert warning.warning_code == "gate_expression_type_mismatch_against_source_schema"
        assert warning.message.startswith("Source 'risky':")
        assert blob_service.read_blob_content_prefix_verified.await_count == 2

    @pytest.mark.asyncio
    async def test_sources_sharing_blob_evaluate_both_topologies_with_one_verified_read(
        self,
        service: ExecutionServiceImpl,
        tmp_path: Path,
    ) -> None:
        from dataclasses import replace

        session_id = uuid4()
        blob_id = uuid4()
        source_path = tmp_path / "shared-amounts.csv"
        source_path.write_text("amount\n250.00\n750.00\n", encoding="utf-8")
        base = _proof_gate_state(source_path=source_path, blob_id=blob_id)
        base_source = base.sources["source"]
        base_gate = base.nodes[0]
        state = replace(
            base,
            sources={
                "orders": replace(base_source, on_success="order_rows"),
                "refunds": replace(base_source, on_success="refund_rows"),
            },
            nodes=(
                replace(base_gate, id="order_gate", input="order_rows"),
                replace(base_gate, id="refund_gate", input="refund_rows"),
            ),
        )
        blob_service = _install_ready_proof_blob(
            service,
            session_id=session_id,
            blob_id=blob_id,
            source_path=source_path,
        )

        with patch(
            "elspeth.web.execution.validation.validate_pipeline",
            return_value=_successful_core_validation_result(),
        ):
            context = make_blob_read_context(session_id)
            result = await service.validate_state(state, session_operation_context=context, user_id="alice", session_id=session_id)

        assert result.is_valid is False
        assert [error.component_id for error in result.errors] == ["order_gate", "refund_gate"]
        assert all(error.error_code == "gate_expression_type_mismatch_against_source_schema" for error in result.errors)
        assert all("the run cannot succeed" in error.message and "does not stop" not in error.message for error in result.errors)
        blob_service.read_blob_content_prefix_verified.assert_awaited_once_with(
            blob_id,
            prefix_bytes=8 * 1024,
            session_operation_context=context,
        )

    @pytest.mark.asyncio
    async def test_validate_state_rejects_observed_csv_numeric_gate_after_canonical_core(
        self,
        service: ExecutionServiceImpl,
        tmp_path: Path,
    ) -> None:
        session_id = uuid4()
        blob_id = uuid4()
        source_path = tmp_path / "amounts.csv"
        source_path.write_text("amount\n250.00\n750.00\n", encoding="utf-8")
        state = _proof_gate_state(source_path=source_path, blob_id=blob_id)
        _install_ready_proof_blob(
            service,
            session_id=session_id,
            blob_id=blob_id,
            source_path=source_path,
        )

        with patch(
            "elspeth.web.execution.validation.validate_pipeline",
            return_value=_successful_core_validation_result(),
        ):
            context = make_blob_read_context(session_id)
            result = await service.validate_state(state, session_operation_context=context, user_id="alice", session_id=session_id)

        assert [check.name for check in result.checks[:22]] == [check.name for check in _successful_core_validation_result().checks]
        assert result.checks[22].name == "proof_diagnostics"
        assert result.checks[22].passed is False
        assert [error.error_code for error in result.errors] == ["gate_expression_type_mismatch_against_source_schema"]
        assert result.is_valid is False
        assert result.readiness.authoring_valid is False
        assert result.readiness.execution_ready is False
        assert result.readiness.completion_ready is False

    @pytest.mark.asyncio
    async def test_authoritative_proof_uses_verified_prefix_without_direct_path_read(
        self,
        service: ExecutionServiceImpl,
        tmp_path: Path,
    ) -> None:
        session_id = uuid4()
        blob_id = uuid4()
        source_path = tmp_path / "verified-prefix.csv"
        source_path.write_text("amount\n250.00\n", encoding="utf-8")
        state = _proof_gate_state(source_path=source_path, blob_id=blob_id)
        blob_service = _install_ready_proof_blob(
            service,
            session_id=session_id,
            blob_id=blob_id,
            source_path=source_path,
        )

        with (
            patch(
                "elspeth.web.execution.validation.validate_pipeline",
                return_value=_successful_core_validation_result(),
            ),
            patch.object(Path, "read_bytes", side_effect=AssertionError("proof must use verified prefix API")),
        ):
            context = make_blob_read_context(session_id)
            result = await service.validate_state(state, session_operation_context=context, user_id="alice", session_id=session_id)

        assert result.is_valid is False
        blob_service.read_blob_content_prefix_verified.assert_awaited_once_with(
            blob_id,
            prefix_bytes=8 * 1024,
            session_operation_context=context,
        )

    @pytest.mark.asyncio
    async def test_execute_rejects_observed_csv_numeric_gate_before_create_run(
        self,
        service: ExecutionServiceImpl,
        mock_session_service: MagicMock,
        mock_settings: _WebSettingsStub,
        tmp_path: Path,
        execution_fixture: ExecutionTestCustody,
    ) -> None:
        session_id = uuid4()
        blob_id = uuid4()
        source_dir = tmp_path / "blobs" / str(session_id)
        source_dir.mkdir(parents=True)
        source_path = source_dir / "amounts.csv"
        source_path.write_text("amount\n250.00\n750.00\n", encoding="utf-8")
        state = _proof_gate_state(source_path=source_path, blob_id=blob_id)
        state_dict = state.to_dict()
        state_record = mock_session_service.get_current_state.return_value
        state_record.session_id = session_id
        state_record.sources = state_dict["sources"]
        state_record.nodes = state_dict["nodes"]
        state_record.edges = state_dict["edges"]
        state_record.outputs = state_dict["outputs"]
        mock_settings.data_dir = tmp_path
        _install_ready_proof_blob(
            service,
            session_id=session_id,
            blob_id=blob_id,
            source_path=source_path,
        )
        snapshot_calls = 0
        snapshot = PluginAvailabilitySnapshot.for_trained_operator(create_catalog_service())

        def _snapshot_for_user(_user_id: str) -> PluginAvailabilitySnapshot:
            nonlocal snapshot_calls
            snapshot_calls += 1
            return snapshot

        service._plugin_snapshot_factory = _snapshot_for_user

        with (
            patch(
                "elspeth.web.execution.validation.validate_pipeline",
                return_value=_successful_core_validation_result(),
            ),
            patch("elspeth.web.execution.service.validate_semantic_contracts", return_value=((), (), ())),
            pytest.raises(PipelineValidationError) as exc_info,
        ):
            await _execute(service, session_id=session_id, user_id="alice", execution_fixture=execution_fixture)

        assert exc_info.value.errors[0].error_code == "gate_expression_type_mismatch_against_source_schema"
        assert snapshot_calls == 1
        mock_session_service.create_run.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("schema_mode", ["fixed", "flexible"])
    async def test_explicit_numeric_source_schema_passes_proof(
        self,
        service: ExecutionServiceImpl,
        tmp_path: Path,
        schema_mode: str,
    ) -> None:
        session_id = uuid4()
        blob_id = uuid4()
        source_path = tmp_path / f"{schema_mode}-amounts.csv"
        source_path.write_text("amount\n250.00\n", encoding="utf-8")
        state = _proof_gate_state(
            source_path=source_path,
            blob_id=blob_id,
            schema_mode=schema_mode,
        )
        _install_ready_proof_blob(
            service,
            session_id=session_id,
            blob_id=blob_id,
            source_path=source_path,
        )

        with patch(
            "elspeth.web.execution.validation.validate_pipeline",
            return_value=_successful_core_validation_result(),
        ):
            context = make_blob_read_context(session_id)
            result = await service.validate_state(state, session_operation_context=context, user_id="alice", session_id=session_id)

        assert result.is_valid is True
        assert result.checks[22].name == "proof_diagnostics"
        assert result.checks[22].passed is True
        assert result.errors == []

    @pytest.mark.asyncio
    async def test_observed_string_comparison_passes_proof(
        self,
        service: ExecutionServiceImpl,
        tmp_path: Path,
    ) -> None:
        session_id = uuid4()
        blob_id = uuid4()
        source_path = tmp_path / "regions.csv"
        source_path.write_text("region\nNSW\nVIC\n", encoding="utf-8")
        state = _proof_gate_state(
            source_path=source_path,
            blob_id=blob_id,
            condition="row['region'] == 'NSW'",
        )
        _install_ready_proof_blob(
            service,
            session_id=session_id,
            blob_id=blob_id,
            source_path=source_path,
        )

        with patch(
            "elspeth.web.execution.validation.validate_pipeline",
            return_value=_successful_core_validation_result(),
        ):
            context = make_blob_read_context(session_id)
            result = await service.validate_state(state, session_operation_context=context, user_id="alice", session_id=session_id)

        assert result.is_valid is True
        assert result.checks[22].name == "proof_diagnostics"
        assert result.checks[22].passed is True

    @pytest.mark.asyncio
    async def test_uninspectable_claimed_blob_source_fails_closed(
        self,
        service: ExecutionServiceImpl,
        tmp_path: Path,
    ) -> None:
        blob_id = uuid4()
        source_path = tmp_path / "not-authoritatively-resolved.csv"
        state = _proof_gate_state(
            source_path=source_path,
            blob_id=blob_id,
        )
        service._blob_service = None

        with patch(
            "elspeth.web.execution.validation.validate_pipeline",
            return_value=_successful_core_validation_result(),
        ):
            session_id = uuid4()
            context = make_blob_read_context(session_id)
            result = await service.validate_state(state, session_operation_context=context, user_id="alice", session_id=session_id)

        assert result.is_valid is False
        assert result.checks[22].name == "proof_diagnostics"
        assert result.checks[22].passed is False
        assert [error.error_code for error in result.errors] == ["source_blob_unavailable"]
        assert result.readiness.authoring_valid is True

    @pytest.mark.asyncio
    async def test_ambiguous_blob_path_binding_fails_without_reading_bytes(
        self,
        service: ExecutionServiceImpl,
        tmp_path: Path,
    ) -> None:
        from dataclasses import replace

        session_id = uuid4()
        blob_id = uuid4()
        source_path = tmp_path / "canonical.csv"
        source_path.write_text("amount\n250.00\n", encoding="utf-8")
        base = _proof_gate_state(source_path=source_path, blob_id=blob_id)
        source = base.sources["source"]
        state = replace(
            base,
            sources={
                "source": replace(
                    source,
                    options={
                        **source.options,
                        "file": str(tmp_path / "conflicting.csv"),
                    },
                )
            },
        )
        blob_service = _install_ready_proof_blob(
            service,
            session_id=session_id,
            blob_id=blob_id,
            source_path=source_path,
        )

        with patch(
            "elspeth.web.execution.validation.validate_pipeline",
            return_value=_successful_core_validation_result(),
        ):
            context = make_blob_read_context(session_id)
            result = await service.validate_state(state, session_operation_context=context, user_id="alice", session_id=session_id)

        assert result.is_valid is False
        assert result.checks[22].name == "proof_diagnostics"
        assert result.checks[22].passed is False
        assert [error.error_code for error in result.errors] == ["source_blob_unavailable"]
        assert result.readiness.authoring_valid is True
        blob_service.read_blob_content_prefix_verified.assert_not_awaited()


class TestFanoutGuardProducerIndexDerivesPublication:
    """The producer index must ask the helper, not test ``on_success`` by hand.

    ``_build_producer_index`` read ``node.on_success`` directly and installed
    only queues under their own id. A non-terminal coalesce and an aggregation
    that omits ``on_success`` publish under their own ids too, so neither was
    ever registered — and ``walk_label`` does a ``.get()`` that returns
    silently on a miss, so the upstream trace simply stopped.

    Consequence (elspeth-8190d4e4cf): a ``batch_replicate`` aggregation over
    500 rows feeding an ``llm`` node returned no guard at all. No 428, no ack
    token, and ``annotate_pipeline_yaml_with_fanout_guard`` never ran, so the
    launch YAML lost its audit comment as well. Unacknowledged LLM spend with
    no record a guard was ever owed. FALSE ACCEPT.
    """

    @staticmethod
    def _state_with(node: Any, *, llm_input: str, data_path: Path) -> Any:
        from elspeth.web.composer.state import CompositionState, OutputSpec, PipelineMetadata, SourceSpec

        return CompositionState(
            source=SourceSpec(
                plugin="csv",
                on_success="src_out",
                options={"path": str(data_path.name), "schema": {"mode": "observed"}},
                on_validation_failure="discard",
            ),
            nodes=(node, _fanout_llm_node(llm_input)),
            edges=(),
            outputs=(
                OutputSpec(name="out", plugin="json", options={"schema": {"mode": "observed"}}, on_write_failure="discard"),
                OutputSpec(name="errors", plugin="json", options={"schema": {"mode": "observed"}}, on_write_failure="discard"),
            ),
            metadata=PipelineMetadata(),
            version=1,
        )

    @staticmethod
    def _replicating_aggregation(*, on_success: str | None) -> Any:
        from elspeth.web.composer.state import NodeSpec

        return NodeSpec(
            id="agg",
            node_type="aggregation",
            plugin="batch_replicate",
            input="src_out",
            on_success=on_success,
            on_error="errors",
            options={"schema": {"mode": "observed"}},
            condition=None,
            routes=None,
            fork_to=None,
            branches=None,
            policy=None,
            merge=None,
            trigger={"count": 10},
            output_mode="transform",
        )

    def _csv(self, tmp_path: Path) -> Path:
        path = tmp_path / "in.csv"
        path.write_text("a,b\n" + "".join(f"{i},{i}\n" for i in range(500)), encoding="utf-8")
        return path

    def test_implicit_aggregation_upstream_of_llm_still_raises_the_guard(self, tmp_path: Path) -> None:
        """The reproduction: two runtime-identical graphs, only the guard differed."""
        from elspeth.web.execution.fanout_guard import evaluate_execution_fanout_guard

        data_path = self._csv(tmp_path)
        implicit = self._state_with(self._replicating_aggregation(on_success=None), llm_input="agg", data_path=data_path)
        explicit = self._state_with(self._replicating_aggregation(on_success="agg_out"), llm_input="agg_out", data_path=data_path)

        implicit_guard = evaluate_execution_fanout_guard(implicit, data_dir=tmp_path)
        explicit_guard = evaluate_execution_fanout_guard(explicit, data_dir=tmp_path)

        assert implicit_guard is not None, (
            "A transform-mode batch_replicate aggregation feeding an LLM raised NO guard when it omitted "
            "on_success — unacknowledged LLM spend, and no audit comment on the launch YAML either."
        )
        assert explicit_guard is not None
        assert implicit_guard.risk_level == explicit_guard.risk_level, (
            "The two graphs are runtime-identical; omitting on_success must not change the risk level."
        )
        assert [risk.node_id for risk in implicit_guard.risks] == [risk.node_id for risk in explicit_guard.risks]

    def test_every_implicit_self_publisher_registers_as_a_producer_of_its_own_id(self, tmp_path: Path) -> None:
        """The pin, ENUMERATED FROM the helper's own set — not restated here.

        A fourth node kind added to ``_IMPLICIT_SELF_PUBLISHING_NODE_TYPES``
        cannot skip this site: it joins the loop automatically and fails here
        if the producer index does not register it.
        """
        from elspeth.web.composer._producer_resolver import _IMPLICIT_SELF_PUBLISHING_NODE_TYPES, published_success_connection
        from elspeth.web.composer.state import NodeSpec
        from elspeth.web.execution.fanout_guard import _build_producer_index

        data_path = self._csv(tmp_path)
        for kind in sorted(_IMPLICIT_SELF_PUBLISHING_NODE_TYPES):
            node = NodeSpec(
                id="publisher",
                node_type=kind,
                plugin=None,
                # A queue's input IS its own id; the others consume upstream.
                input="publisher" if kind == "queue" else "src_out",
                on_success=None,
                on_error=None,
                options={},
                condition=None,
                routes=None,
                fork_to=None,
                branches={"only": "src_out"} if kind == "coalesce" else None,
                policy="all" if kind == "coalesce" else None,
                merge="row_union" if kind == "coalesce" else None,
                **({"trigger": {"count": 10}} if kind == "aggregation" else {}),
            )
            assert published_success_connection(node) == "publisher", kind
            index = _build_producer_index(self._state_with(node, llm_input="publisher", data_path=data_path))
            assert "publisher" in index.by_connection, (
                f"A '{kind}' publishing under its own id is not registered in the fanout guard's producer "
                "index, so walk_label() returns silently on it and the upstream trace stops — the LLM "
                "fanout guard is disabled for every pipeline routing through one. Register "
                "published_success_connection(node); do not restate the set here."
            )

    def test_a_queue_owns_its_own_id_regardless_of_node_order(self, tmp_path: Path) -> None:
        """Deleting the separate queue install must not depend on declaration order.

        The removed block re-installed each queue as the canonical producer of
        its id AFTER the main loop. Deriving the channel makes the queue
        self-register inside the loop instead, and ``register``'s divert only
        routes away producers whose key is not ``node:<queue id>`` — so the
        queue wins either way. Measured here rather than reasoned.
        """
        from elspeth.web.composer.state import CompositionState, OutputSpec, PipelineMetadata, SourceSpec
        from elspeth.web.execution.fanout_guard import _build_producer_index

        data_path = self._csv(tmp_path)
        queue = _queue_node("q")
        feeders = (_fanout_llm_node("src_out", node_id="a"), _fanout_llm_node("src_out", node_id="b"))
        feeders = tuple(replace(node, on_success="q") for node in feeders)

        for label, nodes in (
            ("feeders first", (*feeders, queue)),
            ("queue first", (queue, *feeders)),
        ):
            state = CompositionState(
                source=SourceSpec(
                    plugin="csv",
                    on_success="src_out",
                    options={"path": str(data_path.name), "schema": {"mode": "observed"}},
                    on_validation_failure="discard",
                ),
                nodes=nodes,
                edges=(),
                outputs=(
                    OutputSpec(name="out", plugin="json", options={"schema": {"mode": "observed"}}, on_write_failure="discard"),
                    OutputSpec(name="errors", plugin="json", options={"schema": {"mode": "observed"}}, on_write_failure="discard"),
                ),
                metadata=PipelineMetadata(),
                version=1,
            )
            index = _build_producer_index(state)
            owner = index.by_connection.get("q")
            assert owner is not None and owner.node is not None and owner.node.id == "q", label
            assert sorted(p.node.id for p in index.queue_predecessors.get("q", ()) if p.node) == ["a", "b"], label


class TestPowerAutomateCurrentAddress:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("component_type", ["source", "sink"])
    @pytest.mark.parametrize("method", ["managed_identity", "service_principal"])
    async def test_launch_refuses_identity_flow_without_current_address(
        self,
        service: ExecutionServiceImpl,
        mock_session_service: MagicMock,
        mock_settings: MagicMock,
        tmp_path: Path,
        execution_fixture: ExecutionTestCustody,
        component_type: str,
        method: str,
    ) -> None:
        origin = "https://logic.azure.com"
        auth = {"method": method, "client_id": "client"}
        if method == "service_principal":
            auth.update({"tenant_id": "tenant", "client_secret": {"secret_ref": "FLOW_SECRET"}})
        options = {
            "schema": {"mode": "observed"},
            "auth": auth,
            "trigger_url": f"{origin}/workflows/example/triggers/manual/paths/invoke",
            "allowed_origin": origin,
        }
        session_id = uuid4()
        record = _composition_state_record(
            session_id=session_id,
            source_path=tmp_path / "blobs" / "unused.csv",
            output_path=tmp_path / "outputs" / "out.jsonl",
            nodes=[],
        )
        if component_type == "source":
            record = replace(
                record,
                sources={
                    "source": {
                        "plugin": "power_automate",
                        "on_success": "out",
                        "on_validation_failure": "discard",
                        "options": options,
                    }
                },
            )
        else:
            record = replace(
                record,
                outputs=[
                    {
                        "name": "out",
                        "plugin": "power_automate",
                        "options": {**options, "fields": ["record_id"]},
                        "on_write_failure": "discard",
                    }
                ],
            )
        mock_settings.data_dir = tmp_path
        mock_session_service.get_current_state.return_value = record
        service._plugin_snapshot_factory = lambda _user_id: PluginAvailabilitySnapshot.create(
            policy_hash="a" * 64,
            principal_scope="user:test",
            available=frozenset(
                {
                    PluginId("source", "text"),
                    PluginId("source", "power_automate"),
                    PluginId("sink", "json"),
                    PluginId("sink", "power_automate"),
                }
            ),
            unavailable=(),
            selected=(),
            usable_profile_aliases=(),
            selected_profile_aliases=(),
            binding_generation_fingerprint="b" * 64,
            power_automate_allowed_origins=("https://api.powerplatform.com",),
        )

        with (
            patch("elspeth.web.execution.validation.validate_pipeline", side_effect=_service_tests._real_validate_pipeline),
            patch.object(service, "_run_pipeline"),
        ):
            validation = await service.validate_state(
                state_from_committed_record(record),
                session_operation_context=make_blob_read_context(session_id),
                user_id="alice",
                session_id=session_id,
                fresh=True,
            )
            with pytest.raises(PipelineValidationError) as raised:
                await _execute(service, session_id=session_id, user_id="alice", execution_fixture=execution_fixture)

        assert [error.message for error in validation.errors] == [
            "This address is the old form; copy the current address of the flow from its trigger in Power Automate and have its host permitted."
        ]
        assert [error.message for error in raised.value.errors] == [
            "This address is the old form; copy the current address of the flow from its trigger in Power Automate and have its host permitted."
        ]
        mock_session_service.create_run.assert_not_awaited()


class TestExecutionFanoutGuard:
    @pytest.mark.asyncio
    async def test_launch_uses_the_managed_identity_address_admitted_without_a_user_id(
        self,
        service: ExecutionServiceImpl,
        mock_session_service: MagicMock,
        mock_settings: MagicMock,
        tmp_path: Path,
        execution_fixture: ExecutionTestCustody,
    ) -> None:
        address = "https://TEAMSTORE.BLOB.CORE.WINDOWS.NET:8443/"
        mock_settings.data_dir = tmp_path
        session_id = uuid4()
        mock_session_service.get_current_state.return_value = _composition_state_record(
            session_id=session_id,
            source_path=tmp_path / "unused.csv",
            output_path=tmp_path / "outputs" / "out.jsonl",
            nodes=[],
            sources={
                "source": {
                    "plugin": "azure_blob",
                    "on_success": "out",
                    "on_validation_failure": "discard",
                    "options": {
                        "use_managed_identity": "yes",
                        "account_url": address,
                        "container": "data",
                        "blob_path": "rows.csv",
                        "format": "csv",
                        "schema": {"mode": "observed"},
                    },
                }
            },
        )
        policy = SecretWiringPolicy(
            rules=(SecretWiringRule(None, "source", "azure_blob", "use_managed_identity", "https://teamstore.blob.core.windows.net:8443"),)
        )

        with patch.object(service, "_secret_wiring_policy", policy), patch.object(service, "_run_pipeline") as run_pipeline:
            run_id = await _execute(service, session_id=session_id, execution_fixture=execution_fixture)

        assert isinstance(run_id, UUID)
        run_pipeline.assert_called_once()
        assert mock_session_service.get_current_state.return_value.sources["source"]["options"]["account_url"] == address

    @pytest.mark.asyncio
    @pytest.mark.parametrize("managed_identity_value", ["yes", 1])
    async def test_launch_rechecks_blob_managed_identity_origin_without_a_user_id(
        self,
        service: ExecutionServiceImpl,
        mock_session_service: MagicMock,
        mock_settings: MagicMock,
        tmp_path: Path,
        execution_fixture: ExecutionTestCustody,
        managed_identity_value: object,
    ) -> None:
        mock_settings.data_dir = tmp_path
        session_id = uuid4()
        mock_session_service.get_current_state.return_value = _composition_state_record(
            session_id=session_id,
            source_path=tmp_path / "unused.csv",
            output_path=tmp_path / "outputs" / "out.jsonl",
            nodes=[],
            sources={
                "source": {
                    "plugin": "azure_blob",
                    "on_success": "out",
                    "on_validation_failure": "discard",
                    "options": {
                        "auth_mode": "managed_identity",
                        "use_managed_identity": managed_identity_value,
                        "account_url": "https://teamstore.blob.core.windows.net",
                        "container": "data",
                        "blob_path": "rows.csv",
                        "format": "csv",
                        "schema": {"mode": "observed"},
                    },
                }
            },
        )

        with patch.object(service, "_run_pipeline"), pytest.raises(SecretSiteAdmissionDiverged) as raised:
            await _execute(service, session_id=session_id, execution_fixture=execution_fixture)

        message = str(raised.value)
        assert "step 'source'" in message
        assert "option 'use_managed_identity'" in message
        assert "secret_wiring_allowlist" in message
        mock_session_service.create_run.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_launch_reads_false_managed_identity_flag_as_sas(
        self,
        service: ExecutionServiceImpl,
        mock_session_service: MagicMock,
        mock_settings: MagicMock,
        tmp_path: Path,
        execution_fixture: ExecutionTestCustody,
    ) -> None:
        class _AdmissionReached(Exception):
            pass

        class _Store(WebSecretResolver):
            access_recorder = staticmethod(recorded_scoped_secret_accesses)

            def list_refs(self, user_id: str) -> list[SecretInventoryItem]:
                return [SecretInventoryItem("BLOB_KEY", "user", True)]

            def has_ref(self, user_id: str, name: str) -> bool:
                return name == "BLOB_KEY"

            def resolve(self, user_id: str, name: str) -> ResolvedSecret | None:
                return ResolvedSecret(name, "sv=test&sig=test", "user", "a" * 64)

        mock_settings.data_dir = tmp_path
        session_id = uuid4()
        mock_session_service.get_current_state.return_value = _composition_state_record(
            session_id=session_id,
            source_path=tmp_path / "unused.csv",
            output_path=tmp_path / "outputs" / "out.jsonl",
            nodes=[],
            sources={
                "source": {
                    "plugin": "azure_blob",
                    "on_success": "out",
                    "on_validation_failure": "discard",
                    "options": {
                        "use_managed_identity": "false",
                        "sas_token": {"secret_ref": "BLOB_KEY"},
                        "account_url": "https://teamstore.blob.core.windows.net",
                        "container": "data",
                        "blob_path": "rows.csv",
                        "format": "csv",
                        "schema": {"mode": "observed"},
                    },
                }
            },
        )
        store = _Store()
        policy = SecretWiringPolicy(
            rules=(SecretWiringRule("BLOB_KEY", "source", "azure_blob", "sas_token", "https://teamstore.blob.core.windows.net"),)
        )

        def stop_after_admission(frozen: FrozenRunSettings, **_kwargs: object) -> None:
            assert frozen.admitted_secret_sites is not None
            assert [(site.secret_name, site.document_path) for site in frozen.admitted_secret_sites.sites] == [
                ("BLOB_KEY", ("sources", "source", "options", "sas_token"))
            ]
            raise _AdmissionReached

        with (
            patch.object(service, "_secret_service", store),
            patch.object(service, "_secret_wiring_policy", policy),
            patch("elspeth.web.execution.service.capture_execution_envelope", side_effect=stop_after_admission),
        ):
            with pytest.raises(ExecutionSecretApprovalRequired) as raised:
                await _execute(
                    service,
                    session_id=session_id,
                    user_id="alice",
                    auth_provider_type="local",
                    execution_fixture=execution_fixture,
                )
            with pytest.raises(_AdmissionReached):
                await _execute(
                    service,
                    session_id=session_id,
                    user_id="alice",
                    auth_provider_type="local",
                    secret_ack_token=raised.value.guard.ack_token,
                    execution_fixture=execution_fixture,
                )

    def test_source_native_llm_bounds_downstream_llm_transform_to_one_row(self, tmp_path: Path) -> None:
        """A source:llm may emit zero or one row, never unknown fanout."""
        from elspeth.web.composer.state import CompositionState, PipelineMetadata, SourceSpec
        from elspeth.web.execution.fanout_guard import evaluate_execution_fanout_guard

        state = CompositionState(
            source=SourceSpec(
                plugin="llm",
                on_success="generated",
                options={
                    "provider": "openrouter",
                    "model": "openai/gpt-4o-mini",
                    "prompt_template": "Write one briefing.",
                    "schema": {"mode": "observed"},
                },
                on_validation_failure="discard",
            ),
            nodes=(_fanout_llm_node("generated", node_id="refine"),),
            edges=(),
            outputs=(),
            metadata=PipelineMetadata(),
            version=1,
        )

        assert evaluate_execution_fanout_guard(state, data_dir=tmp_path) is None

    @pytest.mark.asyncio
    async def test_line_explode_to_llm_requires_ack_before_run_creation(
        self,
        service: ExecutionServiceImpl,
        mock_session_service: MagicMock,
        mock_settings: MagicMock,
        tmp_path: Path,
        execution_fixture: ExecutionTestCustody,
    ) -> None:
        """A deaggregation transform upstream of LLM must stop at launch."""
        from elspeth.web.execution.fanout_guard import ExecutionFanoutGuardRequired

        data_dir = tmp_path
        session_id = uuid4()
        blob_dir = data_dir / "blobs" / str(session_id)
        output_dir = data_dir / "outputs" / str(session_id)
        blob_dir.mkdir(parents=True)
        output_dir.mkdir(parents=True)
        source_path = blob_dir / "input.txt"
        source_path.write_text("alpha\nbeta\n", encoding="utf-8")
        mock_settings.data_dir = data_dir
        record = _composition_state_record(
            session_id=session_id,
            source_path=source_path,
            output_path=output_dir / "out.jsonl",
            nodes=[
                {
                    "id": "explode_lines",
                    "node_type": "transform",
                    "plugin": "line_explode",
                    "input": "source_rows",
                    "on_success": "line_rows",
                    "on_error": "errors",
                    "options": {"source_field": "body", "schema": {"mode": "observed"}},
                },
                {
                    "id": "classify_line",
                    "node_type": "transform",
                    "plugin": "llm",
                    "input": "line_rows",
                    "on_success": "out",
                    "on_error": "errors",
                    "options": {
                        "provider": "openrouter",
                        "model": "openai/gpt-4o-mini",
                        "api_key": {"secret_ref": "OPENROUTER_API_KEY"},
                    },
                },
            ],
        )

        record, owner = await _connect_execution_inputs(service, execution_fixture, record, data_dir)
        mock_session_service.get_current_state.return_value = _with_accepted_shield_review(
            record, "classify_line", service._plugin_snapshot_for_user(None, operation="fanout test")
        )
        with (
            patch.object(service, "_run_pipeline"),
            patch("elspeth.web.execution.service.validate_semantic_contracts", return_value=((), (), ())),
        ):
            # The wired OPENROUTER_API_KEY trips the secret-approval guard
            # first (elspeth-f3c1aafd25); acknowledge it to reach the fanout
            # guard under test.
            with pytest.raises(ExecutionSecretApprovalRequired) as secret_raised:
                await _execute(service, session_id=session_id, execution_fixture=execution_fixture, authority=owner)
            with pytest.raises(ExecutionFanoutGuardRequired) as raised:
                await _execute(
                    service,
                    authority=owner,
                    session_id=session_id,
                    secret_ack_token=secret_raised.value.guard.ack_token,
                    execution_fixture=execution_fixture,
                )

        guard = raised.value.guard
        assert guard.ack_token
        assert guard.risks[0].node_id == "classify_line"
        assert guard.risks[0].provider == "openrouter"
        assert guard.risks[0].model == "openai/gpt-4o-mini"
        assert guard.risks[0].credential_ref == "secret_ref:OPENROUTER_API_KEY"
        assert guard.risks[0].estimated_provider_calls is None
        assert mock_session_service.create_run.await_count == 0

    @pytest.mark.asyncio
    async def test_acknowledged_line_explode_to_llm_records_guard_in_run_yaml(
        self,
        service: ExecutionServiceImpl,
        mock_session_service: MagicMock,
        mock_settings: MagicMock,
        tmp_path: Path,
        execution_fixture: ExecutionTestCustody,
    ) -> None:
        """Accepted fanout warnings are persisted with the run launch record."""
        from elspeth.web.execution.fanout_guard import ExecutionFanoutGuardRequired

        data_dir = tmp_path
        blob_dir = data_dir / "blobs"
        output_dir = data_dir / "outputs"
        blob_dir.mkdir()
        output_dir.mkdir()
        source_path = blob_dir / "input.txt"
        source_path.write_text("alpha\nbeta\n", encoding="utf-8")
        session_id = uuid4()
        mock_settings.data_dir = data_dir
        record = _composition_state_record(
            session_id=session_id,
            source_path=source_path,
            output_path=output_dir / "out.jsonl",
            nodes=[
                {
                    "id": "explode_lines",
                    "node_type": "transform",
                    "plugin": "line_explode",
                    "input": "source_rows",
                    "on_success": "line_rows",
                    "on_error": "errors",
                    "options": {"source_field": "body", "schema": {"mode": "observed"}},
                },
                {
                    "id": "classify_line",
                    "node_type": "transform",
                    "plugin": "llm",
                    "input": "line_rows",
                    "on_success": "out",
                    "on_error": "errors",
                    "options": {
                        "provider": "openrouter",
                        "model": "openai/gpt-4o-mini",
                        "api_key": {"secret_ref": "OPENROUTER_API_KEY"},
                    },
                },
            ],
        )

        record, owner = await _connect_execution_inputs(service, execution_fixture, record, data_dir)
        mock_session_service.get_current_state.return_value = _with_accepted_shield_review(
            record, "classify_line", service._plugin_snapshot_for_user(None, operation="fanout test")
        )
        with (
            patch.object(service, "_run_pipeline"),
            patch("elspeth.web.execution.service.validate_semantic_contracts", return_value=((), (), ())),
        ):
            # Secret approval (elspeth-f3c1aafd25) gates first, then fanout.
            with pytest.raises(ExecutionSecretApprovalRequired) as secret_raised:
                await _execute(service, session_id=session_id, execution_fixture=execution_fixture, authority=owner)
            with pytest.raises(ExecutionFanoutGuardRequired) as raised:
                await _execute(
                    service,
                    authority=owner,
                    session_id=session_id,
                    secret_ack_token=secret_raised.value.guard.ack_token,
                    execution_fixture=execution_fixture,
                )

        run_id = uuid4()
        mock_session_service.create_run.return_value = _run_record_stub(id=run_id)
        # This test isolates fanout acknowledgement. Direct source ->
        # line_explode now correctly fails the independent UNKNOWN semantic
        # contract gate, so keep that sibling gate stubbed on the accepted
        # retry just as it is on the initial guard-producing call above.
        authority = execution_fixture.observe_existing_authority(SQLiteLocalSessionOperationAuthority(owner.authority._engine), session_id)
        with (
            patch.object(service, "_run_pipeline") as run_pipeline,
            patch.object(service, "_loop", asyncio.get_running_loop()),
            patch("elspeth.web.execution.service.validate_semantic_contracts", return_value=((), (), ())),
        ):
            try:
                await _execute(
                    service,
                    session_id=session_id,
                    authority=authority,
                    fanout_ack_token=raised.value.guard.ack_token,
                    secret_ack_token=secret_raised.value.guard.ack_token,
                    execution_fixture=execution_fixture,
                )
            finally:
                # The real executor and its lease-completion callback must
                # finish before the fixture closes the worker's bridge loop.
                await execution_fixture.shutdown_service(service)

        run_pipeline.assert_called_once()
        acquired = [context for name, context in authority.calls if name == "acquire"]
        released = [context for name, context in authority.calls if name == "release"]
        assert len(acquired) == 1
        assert released == acquired
        assert not service._lease_completion_futures

        create_call = mock_session_service.create_run.await_args_list[-1]
        persisted_yaml = create_call.kwargs["pipeline_yaml"]
        assert "elspeth_execution_fanout_guard" in persisted_yaml
        assert "elspeth_execution_secret_approval" in persisted_yaml
        assert '"accepted":true' in persisted_yaml
        assert raised.value.guard.ack_token in persisted_yaml
        assert secret_raised.value.guard.ack_token in persisted_yaml
        assert '"node_id":"classify_line"' in persisted_yaml
        assert '"secret_name":"OPENROUTER_API_KEY"' in persisted_yaml

    @pytest.mark.asyncio
    async def test_direct_small_text_source_to_llm_executes_without_ack(
        self,
        service: ExecutionServiceImpl,
        mock_session_service: MagicMock,
        mock_settings: MagicMock,
        tmp_path: Path,
        execution_fixture: ExecutionTestCustody,
    ) -> None:
        """A direct low-cardinality source->LLM path remains a one-click run."""
        data_dir = tmp_path
        blob_dir = data_dir / "blobs"
        output_dir = data_dir / "outputs"
        blob_dir.mkdir()
        output_dir.mkdir()
        source_path = blob_dir / "input.txt"
        source_path.write_text("alpha\nbeta\n", encoding="utf-8")
        session_id = uuid4()
        mock_settings.data_dir = data_dir
        record = _composition_state_record(
            session_id=session_id,
            source_path=source_path,
            output_path=output_dir / "out.jsonl",
            nodes=[
                {
                    "id": "classify_row",
                    "node_type": "transform",
                    "plugin": "llm",
                    "input": "source_rows",
                    "on_success": "out",
                    "on_error": "errors",
                    "options": {
                        "provider": "openrouter",
                        "model": "openai/gpt-4o-mini",
                        "api_key": {"secret_ref": "OPENROUTER_API_KEY"},
                    },
                },
            ],
        )

        record, owner = await _connect_execution_inputs(service, execution_fixture, record, data_dir)
        mock_session_service.get_current_state.return_value = _with_accepted_shield_review(
            record, "classify_row", service._plugin_snapshot_for_user(None, operation="fanout test")
        )
        with (
            patch.object(service, "_run_pipeline"),
            patch.object(service, "_loop", asyncio.get_running_loop()),
            patch("elspeth.web.execution.service.validate_semantic_contracts", return_value=((), (), ())),
        ):
            try:
                # The wired secret still requires its own out-of-band approval
                # (elspeth-f3c1aafd25); low cardinality only removes the FANOUT ack.
                with pytest.raises(ExecutionSecretApprovalRequired) as secret_raised:
                    await _execute(service, session_id=session_id, execution_fixture=execution_fixture, authority=owner)
                authority = execution_fixture.observe_existing_authority(
                    SQLiteLocalSessionOperationAuthority(owner.authority._engine), session_id
                )
                run_id = await _execute(
                    service,
                    session_id=session_id,
                    authority=authority,
                    secret_ack_token=secret_raised.value.guard.ack_token,
                    execution_fixture=execution_fixture,
                )
            finally:
                await execution_fixture.shutdown_service(service)

        assert isinstance(run_id, UUID)
        acquired = [context for name, context in authority.calls if name == "acquire"]
        released = [context for name, context in authority.calls if name == "release"]
        assert len(acquired) == 1
        assert released == acquired
        assert not service._lease_completion_futures
        persisted_yaml = mock_session_service.create_run.await_args.kwargs["pipeline_yaml"]
        assert "elspeth_execution_fanout_guard" not in persisted_yaml
        assert "elspeth_execution_secret_approval" in persisted_yaml

    @pytest.mark.asyncio
    async def test_non_first_named_source_to_llm_uses_its_own_cardinality(
        self,
        service: ExecutionServiceImpl,
        mock_session_service: MagicMock,
        mock_settings: MagicMock,
        tmp_path: Path,
        execution_fixture: ExecutionTestCustody,
    ) -> None:
        """Named source fanout accounting must not inspect only the compatibility source."""
        from elspeth.web.execution.fanout_guard import ExecutionFanoutGuardRequired

        data_dir = tmp_path
        session_id = uuid4()
        blob_dir = data_dir / "blobs" / str(session_id)
        output_dir = data_dir / "outputs" / str(session_id)
        blob_dir.mkdir(parents=True)
        output_dir.mkdir(parents=True)
        orders_path = blob_dir / "orders.txt"
        refunds_path = blob_dir / "refunds.txt"
        orders_path.write_text("one\n", encoding="utf-8")
        refunds_path.write_text("\n".join(f"refund-{i}" for i in range(101)) + "\n", encoding="utf-8")
        mock_settings.data_dir = data_dir
        record = _composition_state_record(
            session_id=session_id,
            source_path=orders_path,
            output_path=output_dir / "out.jsonl",
            sources={
                "orders": {
                    "plugin": "text",
                    "on_success": "orders_rows",
                    "on_validation_failure": "discard",
                    "options": {"path": str(orders_path), "column": "body", "schema": {"mode": "observed"}},
                },
                "refunds": {
                    "plugin": "text",
                    "on_success": "refunds_rows",
                    "on_validation_failure": "discard",
                    "options": {"path": str(refunds_path), "column": "body", "schema": {"mode": "observed"}},
                },
            },
            nodes=[
                {
                    "id": "classify_refund",
                    "node_type": "transform",
                    "plugin": "llm",
                    "input": "refunds_rows",
                    "on_success": "out",
                    "on_error": "errors",
                    "options": {
                        "provider": "openrouter",
                        "model": "openai/gpt-4o-mini",
                        "api_key": {"secret_ref": "OPENROUTER_API_KEY"},
                    },
                },
            ],
        )

        record, owner = await _connect_execution_inputs(service, execution_fixture, record, data_dir)
        mock_session_service.get_current_state.return_value = _with_accepted_shield_review(
            record, "classify_refund", service._plugin_snapshot_for_user(None, operation="fanout test")
        )
        with (
            patch.object(service, "_run_pipeline"),
            patch("elspeth.web.execution.service.validate_semantic_contracts", return_value=((), (), ())),
        ):
            # Acknowledge the wired-secret approval first (elspeth-f3c1aafd25).
            with pytest.raises(ExecutionSecretApprovalRequired) as secret_raised:
                await _execute(service, session_id=session_id, execution_fixture=execution_fixture, authority=owner)
            with pytest.raises(ExecutionFanoutGuardRequired) as raised:
                await _execute(
                    service,
                    authority=owner,
                    session_id=session_id,
                    secret_ack_token=secret_raised.value.guard.ack_token,
                    execution_fixture=execution_fixture,
                )

        risk = raised.value.guard.risks[0]
        assert risk.estimated_provider_calls == 101
        assert risk.upstream_fanout == ("source:refunds:text:estimated_rows=101",)
        assert mock_session_service.create_run.await_count == 0

    def test_coalesce_mapping_traverses_values_once_across_nesting_and_cycles(self, tmp_path: Path) -> None:
        """Mapping values remain reachable and duplicate/cyclic paths are visited once."""
        from elspeth.web.composer.state import CompositionState, PipelineMetadata
        from elspeth.web.execution.fanout_guard import evaluate_execution_fanout_guard

        rows = tmp_path / "rows.txt"
        rows.write_text("\n".join(f"row-{i}" for i in range(101)) + "\n", encoding="utf-8")
        inner = _coalesce_node(
            node_id="inner",
            on_success="inner_rows",
            branches={
                "primary_branch": "actual_source_rows",
                "duplicate_branch": "actual_source_rows",
                "cycle_branch": "outer_rows",
            },
        )
        outer = _coalesce_node(
            node_id="outer",
            on_success="outer_rows",
            branches={"nested_branch": "inner_rows"},
        )
        state = CompositionState(
            sources={"rows": _text_source(rows, "actual_source_rows")},
            nodes=(inner, outer, _fanout_llm_node("outer_rows")),
            edges=(),
            outputs=(),
            metadata=PipelineMetadata(),
            version=1,
        )

        guard = evaluate_execution_fanout_guard(state, data_dir=tmp_path)

        assert guard is not None, "101 reachable rows must require a guard"
        risk = guard.risks[0]
        assert risk.estimated_provider_calls == 101
        assert risk.upstream_fanout == ("source:rows:text:estimated_rows=101",)

    def test_row_union_traverses_every_branch_for_provider_cost(self, tmp_path: Path) -> None:
        """A downstream LLM sees the summed cardinality of every released branch."""
        from elspeth.web.composer.state import CompositionState, PipelineMetadata
        from elspeth.web.execution.fanout_guard import evaluate_execution_fanout_guard

        control = tmp_path / "control.txt"
        treatment = tmp_path / "treatment.txt"
        control.write_text("\n".join(f"control-{i}" for i in range(60)) + "\n", encoding="utf-8")
        treatment.write_text("\n".join(f"treatment-{i}" for i in range(60)) + "\n", encoding="utf-8")
        state = CompositionState(
            sources={
                "control": _text_source(control, "control_done"),
                "treatment": _text_source(treatment, "treatment_done"),
            },
            nodes=(
                _row_union_node(
                    branches={
                        "control": "control_done",
                        "treatment": "treatment_done",
                    }
                ),
                _fanout_llm_node("unioned_rows"),
            ),
            edges=(),
            outputs=(),
            metadata=PipelineMetadata(),
            version=1,
        )

        guard = evaluate_execution_fanout_guard(state, data_dir=tmp_path)

        assert guard is not None
        assert guard.risks[0].estimated_provider_calls == 120
        assert set(guard.risks[0].upstream_fanout) == {
            "source:control:text:estimated_rows=60",
            "source:treatment:text:estimated_rows=60",
        }

    # ── Queue fan-in provider-cost guard (elspeth-6421ffa028) ───────────
    # A declared queue fans multiple upstream sources into one LLM. The
    # cost guard MUST traverse EVERY predecessor and combine cardinalities
    # conservatively — never resolve to whichever source registered last.

    def test_queue_fan_in_combines_known_source_cardinalities(self, tmp_path: Path) -> None:
        """Two known source predecessors of a queue are summed, not last-writer-wins."""
        from elspeth.web.execution.fanout_guard import evaluate_execution_fanout_guard

        orders = tmp_path / "orders.txt"
        refunds = tmp_path / "refunds.txt"
        orders.write_text("\n".join(f"order-{i}" for i in range(60)) + "\n", encoding="utf-8")
        refunds.write_text("\n".join(f"refund-{i}" for i in range(60)) + "\n", encoding="utf-8")
        state = _queue_fan_in_state(
            sources={
                "orders": _text_source(orders, "inbound"),
                "refunds": _text_source(refunds, "inbound"),
            }
        )

        guard = evaluate_execution_fanout_guard(state, data_dir=tmp_path)

        assert guard is not None, "60 + 60 = 120 > threshold must require a guard"
        risk = guard.risks[0]
        assert risk.node_id == "classify"
        # Summed conservatively across both predecessors, not a single source's 60.
        assert risk.estimated_provider_calls == 120
        assert set(risk.upstream_fanout) == {
            "source:orders:text:estimated_rows=60",
            "source:refunds:text:estimated_rows=60",
        }

    def test_queue_fan_in_one_unknown_predecessor_guards_with_unknown_calls(self, tmp_path: Path) -> None:
        """Any unknown-cardinality predecessor keeps the sum None and risk HIGH."""
        from elspeth.web.composer.state import SourceSpec
        from elspeth.web.execution.fanout_guard import evaluate_execution_fanout_guard

        orders = tmp_path / "orders.txt"
        orders.write_text("\n".join(f"order-{i}" for i in range(5)) + "\n", encoding="utf-8")
        # A csv source with no path/limit has an unknowable cardinality.
        unknown = SourceSpec(
            plugin="csv",
            on_success="inbound",
            options={"schema": {"mode": "observed"}},
            on_validation_failure="discard",
        )
        state = _queue_fan_in_state(sources={"orders": _text_source(orders, "inbound"), "refunds": unknown})

        guard = evaluate_execution_fanout_guard(state, data_dir=tmp_path)

        assert guard is not None, "an unknown predecessor must never silently return no guard"
        risk = guard.risks[0]
        assert risk.estimated_provider_calls is None
        assert risk.risk_level == "high"
        assert "source:refunds:csv:estimated_rows=unknown" in risk.upstream_fanout

    def test_queue_fan_in_token_creating_predecessor_stays_visible(self, tmp_path: Path) -> None:
        """A token-creating transform feeding the queue is not lost behind the queue."""
        from elspeth.web.composer.state import NodeSpec
        from elspeth.web.execution.fanout_guard import evaluate_execution_fanout_guard

        orders = tmp_path / "orders.txt"
        refunds = tmp_path / "refunds.txt"
        orders.write_text("alpha\nbeta\n", encoding="utf-8")
        refunds.write_text("gamma\ndelta\n", encoding="utf-8")
        explode = NodeSpec(
            id="explode_lines",
            node_type="transform",
            plugin="line_explode",
            input="orders_rows",
            on_success="inbound",
            on_error="errors",
            options={"source_field": "body", "schema": {"mode": "observed"}},
            condition=None,
            routes=None,
            fork_to=None,
            branches=None,
            policy=None,
            merge=None,
        )
        state = _queue_fan_in_state(
            sources={
                "orders": _text_source(orders, "orders_rows"),
                "refunds": _text_source(refunds, "inbound"),
            },
            extra_nodes=(explode,),
        )

        guard = evaluate_execution_fanout_guard(state, data_dir=tmp_path)

        assert guard is not None
        risk = guard.risks[0]
        # Token-creating fanout upstream of a queue is unbounded, not summable.
        assert risk.estimated_provider_calls is None
        assert any(marker.startswith("transform:explode_lines:line_explode") for marker in risk.upstream_fanout)

    def test_queue_fan_in_guard_is_source_order_invariant(self, tmp_path: Path) -> None:
        """Reversing predecessor order yields an identical guard decision."""
        from elspeth.web.execution.fanout_guard import evaluate_execution_fanout_guard

        orders = tmp_path / "orders.txt"
        refunds = tmp_path / "refunds.txt"
        orders.write_text("\n".join(f"order-{i}" for i in range(60)) + "\n", encoding="utf-8")
        refunds.write_text("\n".join(f"refund-{i}" for i in range(60)) + "\n", encoding="utf-8")
        forward = _queue_fan_in_state(
            sources={
                "orders": _text_source(orders, "inbound"),
                "refunds": _text_source(refunds, "inbound"),
            }
        )
        reverse = _queue_fan_in_state(
            sources={
                "refunds": _text_source(refunds, "inbound"),
                "orders": _text_source(orders, "inbound"),
            }
        )

        guard_forward = evaluate_execution_fanout_guard(forward, data_dir=tmp_path)
        guard_reverse = evaluate_execution_fanout_guard(reverse, data_dir=tmp_path)

        assert guard_forward is not None and guard_reverse is not None
        assert guard_forward.risks[0].estimated_provider_calls == 120
        assert guard_reverse.risks[0].estimated_provider_calls == 120
        assert sorted(guard_forward.risks[0].upstream_fanout) == sorted(guard_reverse.risks[0].upstream_fanout)

    # ── Deterministic fork fan-out arithmetic (elspeth session 39578c6f) ─
    # A fork gate duplicates each row exactly once per branch, so fork-only
    # topologies keep provable per-row and total call counts. Only genuinely
    # unbounded expansion (creates_tokens / collector / transform-mode
    # aggregation) or a fork recombined by a combining fan-in stays unknown.

    def test_fork_gate_keeps_estimate_and_reports_per_row_calls(self, tmp_path: Path) -> None:
        """Fork-only topology: per-node estimate = rows x 1, risk graded by magnitude."""
        from elspeth.web.composer.state import CompositionState, PipelineMetadata
        from elspeth.web.execution.fanout_guard import evaluate_execution_fanout_guard

        rows = tmp_path / "rows.txt"
        rows.write_text("\n".join(f"row-{i}" for i in range(5)) + "\n", encoding="utf-8")
        state = CompositionState(
            sources={"rows": _text_source(rows, "raw_rows")},
            nodes=(
                _fork_gate_node(node_id="fan_out", input_label="raw_rows", fork_to=("branch_a", "branch_b")),
                _fanout_llm_node("branch_a", node_id="assess_a"),
                _fanout_llm_node("branch_b", node_id="assess_b"),
            ),
            edges=(),
            outputs=(),
            metadata=PipelineMetadata(),
            version=1,
        )

        guard = evaluate_execution_fanout_guard(state, data_dir=tmp_path)

        assert guard is not None, "fork markers still require an acknowledgement"
        assert len(guard.risks) == 2
        for risk in guard.risks:
            # Each source row reaches each leaf exactly once: 5 rows x 1 call.
            assert risk.estimated_provider_calls == 5
            assert risk.provider_calls_per_row == 1
            # A known, small estimate is graded by magnitude, not by the mere
            # presence of a fork marker.
            assert risk.risk_level == "medium"
            assert "per source row" in risk.message
        assert guard.risk_level == "medium"
        # The pipeline-level per-row cost is the number an operator can
        # sanity-check against intent: 2 calls per source row, 10 total.
        assert "2 provider call(s) per source row" in guard.summary
        assert "estimated 10 total" in guard.summary

    def test_fork_gate_with_unknown_rows_reports_per_row_calls(self, tmp_path: Path) -> None:
        """Unknown row count + deterministic forks: say the per-row cost, stay high."""
        from elspeth.web.composer.state import CompositionState, PipelineMetadata, SourceSpec
        from elspeth.web.execution.fanout_guard import evaluate_execution_fanout_guard

        unknown = SourceSpec(
            plugin="csv",
            on_success="raw_rows",
            options={"schema": {"mode": "observed"}},
            on_validation_failure="discard",
        )
        state = CompositionState(
            sources={"rows": unknown},
            nodes=(
                _fork_gate_node(node_id="fan_out", input_label="raw_rows", fork_to=("branch_a", "branch_b")),
                _fanout_llm_node("branch_a", node_id="assess_a"),
                _fanout_llm_node("branch_b", node_id="assess_b"),
            ),
            edges=(),
            outputs=(),
            metadata=PipelineMetadata(),
            version=1,
        )

        guard = evaluate_execution_fanout_guard(state, data_dir=tmp_path)

        assert guard is not None
        for risk in guard.risks:
            assert risk.estimated_provider_calls is None
            assert risk.risk_level == "high", "unknown row count keeps spend unbounded"
            assert "1 openrouter model openai/gpt-4o-mini call(s) per source row" in risk.message
        assert "2 provider call(s) per source row" in guard.summary
        assert "could not be estimated" in guard.summary

    def test_fork_recombined_by_row_union_refuses_the_arithmetic(self, tmp_path: Path) -> None:
        """Fork copies rejoined by a row_union would double-count the deduped source."""
        from elspeth.web.composer.state import CompositionState, PipelineMetadata
        from elspeth.web.execution.fanout_guard import evaluate_execution_fanout_guard

        rows = tmp_path / "rows.txt"
        rows.write_text("\n".join(f"row-{i}" for i in range(5)) + "\n", encoding="utf-8")
        state = CompositionState(
            sources={"rows": _text_source(rows, "raw_rows")},
            nodes=(
                _fork_gate_node(node_id="fan_out", input_label="raw_rows", fork_to=("branch_a", "branch_b")),
                _row_union_node(branches={"a": "branch_a", "b": "branch_b"}),
                _fanout_llm_node("unioned_rows"),
            ),
            edges=(),
            outputs=(),
            metadata=PipelineMetadata(),
            version=1,
        )

        guard = evaluate_execution_fanout_guard(state, data_dir=tmp_path)

        assert guard is not None
        risk = guard.risks[0]
        # The truth is 10 calls (2 copies x 5 rows) but the source dedup
        # counts 5; the guard must refuse the estimate rather than publish it.
        assert risk.estimated_provider_calls is None
        assert risk.risk_level == "high"
        assert "unknown number" in risk.message
        assert "per source row" not in risk.message


class TestGovernedExecutionAdmission:
    def test_config_mismatch_refuses_before_blob_rows_payload_staging(
        self, service: ExecutionServiceImpl, mock_session_service: MagicMock
    ) -> None:
        service._settings.workflow_governance = "on"
        run_id = uuid4()
        owner_session = uuid4()
        content = b"row source content"
        blob_id = uuid4()
        entry = _blob_rows_entry(content, blob_id=blob_id)
        config = json.loads(_blob_rows_pipeline_yaml([entry]))
        snapshot = service._plugin_snapshot_for_user("author", operation="approval test")
        frozen = FrozenRunSettings(
            plugin_snapshot=snapshot, executable_config=config, audit_safe_config=config, admitted_secret_sites=AdmittedSecretSites(())
        )
        envelope = SimpleNamespace(
            settings=frozen,
            secret_resolver=None,
            blob_inputs=[SimpleNamespace(reference=SimpleNamespace(blob_id=blob_id), retained=object())],
        )
        run_record = _run_record_stub(id=run_id, session_id=owner_session, status="running", landscape_run_id=str(run_id))
        mock_session_service.get_run.return_value = run_record
        mock_session_service.assess_run_start_admission.side_effect = [
            SimpleNamespace(state=StartPermitState.PENDING, execution_refusal=None),
            SimpleNamespace(state=StartPermitState.REFUSED, execution_refusal=AdmissionRefusalReason.APPROVAL_BINDING_MISMATCH),
        ]
        blob_service = _blob_service_stub()
        blob_service.get_blob.return_value = _blob_rows_record_for_entry(entry, session_id=owner_session)
        service._blob_service = blob_service
        pipeline_config = PipelineConfig(
            sources={"main": MagicMock(spec=SourceProtocol)},
            transforms=[],
            sinks={"primary": MagicMock(spec=SinkProtocol)},
            config={"changed": True},
        )

        with (
            patch.object(service, "_approval_inputs_from_frozen", return_value=_governed_approval_inputs(service)) as approval_inputs,
            patch.object(service, "_require_current_binding_generation"),
            patch.object(service, "_settle_admission_refusal", new_callable=AsyncMock) as settle,
            patch("elspeth.core.landscape.run_start_admission.RunStartAdmissionRepository.observe", return_value=None),
            patch("elspeth.web.execution.service.open_landscape_db"),
            patch("elspeth.web.execution.service._stage_web_payloads") as payload_store,
            patch("elspeth.web.execution.service.read_retained_input", return_value=content),
            patch("elspeth.web.execution.service.load_settings_from_config_dict", return_value=_mock_pipeline_settings()),
            patch("elspeth.web.execution.service.build_validated_runtime_graph") as graph,
            patch("elspeth.web.execution.service.assemble_and_validate_pipeline_config", return_value=pipeline_config),
            patch("elspeth.web.execution.service.audit_safe_resolved_config", return_value={"changed": True}),
        ):
            graph.return_value = SimpleNamespace(plugin_bundle=_plugin_bundle_stub(), graph=_execution_graph_stub())
            payload_store.return_value.store.store_as.return_value = entry["payload_ref"]
            outcome = service._run_pipeline(
                str(run_id),
                _blob_rows_pipeline_yaml([entry]),
                threading.Event(),
                frozen,
                "author",
                session_operation_lease=_execute_lease(),
                durable_admission=True,
                restored_envelope=cast(Any, envelope),
            )

        assert outcome is None
        # Governed worker start asserts approvals on the run's own revision, not the head.
        assert approval_inputs.call_args.kwargs["state_id"] == run_record.state_id
        assert mock_session_service.assess_run_start_admission.await_count == 2
        settle.assert_awaited_once()
        payload_store.assert_not_called()

    def test_approval_re_read_of_unrestorable_saved_state_raises_audit_integrity_error(
        self, service: ExecutionServiceImpl, mock_session_service: MagicMock
    ) -> None:
        context = _execute_lease().context
        session_id = UUID(context.fence.session_id)
        service.set_openrouter_catalog_snapshot(sha256="b" * 64, source="bundled")
        record = _composition_state_record(session_id=session_id, source_path=Path("input.csv"), output_path=Path("out.jsonl"), nodes=[])
        config = {"source": {"plugin": "csv", "options": {}}}
        snapshot = service._plugin_snapshot_for_user("author", operation="approval test")
        frozen = FrozenRunSettings(
            plugin_snapshot=snapshot, executable_config=config, audit_safe_config=config, admitted_secret_sites=AdmittedSecretSites(())
        )
        mock_session_service.get_state_in_session.return_value = replace(record, metadata_=None)

        with pytest.raises(AuditIntegrityError, match=r"^Saved composition state cannot be restored$") as caught:
            service._approval_inputs_from_frozen(
                frozen, state_id=record.id, user_id="author", session_id=session_id, session_operation_context=context
            )

        mock_session_service.get_state_in_session.assert_awaited_once_with(record.id, session_id)
        assert isinstance(caught.value.__cause__, CompositionRestoreError)

    @pytest.mark.parametrize("damaged", [False, True], ids=["stored version", "other bytes"])
    def test_a_bound_source_is_approved_only_from_its_stored_version(
        self, service: ExecutionServiceImpl, mock_session_service: MagicMock, tmp_path: Path, damaged: bool
    ) -> None:
        context = _execute_lease().context
        session_id = UUID(context.fence.session_id)
        service.set_openrouter_catalog_snapshot(sha256="b" * 64, source="bundled")
        source_path = tmp_path / "blobs" / str(session_id) / "input.csv"
        source_path.parent.mkdir(parents=True)
        source_path.write_bytes(b"other\n")
        digest = hashlib.sha256(b"stored\n").hexdigest()
        blob_id = uuid4()
        options = {"path": str(source_path), "blob_ref": str(blob_id), "schema": {"mode": "observed"}}
        record = _composition_state_record(
            session_id=session_id,
            source_path=source_path,
            output_path=Path("out.jsonl"),
            nodes=[],
            sources={"source": {"plugin": "csv", "on_success": "rows", "on_validation_failure": "discard", "options": options}},
        )
        mock_session_service.get_state_in_session.return_value = record
        blob_service = create_autospec(BlobServiceProtocol, instance=True)
        refusal = BlobIntegrityError(str(blob_id), expected=digest, actual="0" * 64)
        blob_service.read_blob_content_prefix_verified.side_effect = refusal if damaged else [(b"s", digest, 7)]
        service._blob_service = blob_service
        config = {"source": {"plugin": "csv", "options": {"path": str(source_path)}}}
        frozen = FrozenRunSettings(
            plugin_snapshot=service._plugin_snapshot_for_user("author", operation="approval test"),
            executable_config=config,
            audit_safe_config=config,
            admitted_secret_sites=AdmittedSecretSites(()),
        )
        loaded: list[dict[str, Any]] = []

        class _Compiled(Exception):
            """Everything after the settings are loaded is another test's subject."""

        def load(config_dict: dict[str, Any], *, expand_env_vars: bool) -> Any:
            loaded.append(config_dict)
            raise _Compiled

        with (
            patch("elspeth.web.execution.service.load_settings_from_config_dict", side_effect=load),
            pytest.raises(BlobIntegrityError if damaged else _Compiled),
        ):
            service._approval_inputs_from_frozen(
                frozen, state_id=record.id, user_id="author", session_id=session_id, session_operation_context=context
            )

        blob_service.read_blob_content_prefix_verified.assert_awaited_once_with(blob_id, prefix_bytes=1, session_operation_context=context)
        assert [config["source"]["options"]["path"] for config in loaded] == (
            [] if damaged else [str(Path(service._settings.data_dir) / "retained-run-inputs" / f"{digest}.csv")]
        )

    def test_inline_content_is_compiled_from_verified_bytes(
        self, service: ExecutionServiceImpl, mock_session_service: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        patched_version = "sha256-rfc8785-test"
        monkeypatch.setattr(hashing, "CANONICAL_VERSION", patched_version)
        content = b"Verified user prompt"
        blob_id = uuid4()
        session_id = uuid4()
        digest = hashlib.sha256(content).hexdigest()
        service.set_openrouter_catalog_snapshot(sha256="b" * 64, source="bundled")
        blob_service = create_autospec(BlobServiceProtocol, instance=True)
        blob_service.get_blob.return_value = _blob_record_stub(
            blob_id=blob_id,
            session_id=session_id,
            content_hash=digest,
            size_bytes=len(content),
            mime_type="text/plain",
            status="ready",
            creation_modality=CreationModality.VERBATIM,
        )
        blob_service.read_blob_content.return_value = content
        service._blob_service = blob_service
        marker = {"blob_ref": str(blob_id), "mode": "inline_content", "sha256": digest}
        config = {
            "source": {"plugin": "csv", "options": {}},
            "transforms": [{"name": "classify", "plugin": "llm", "options": {"prompt_template": marker}}],
        }
        snapshot = service._plugin_snapshot_for_user("author", operation="approval test")
        frozen = FrozenRunSettings(
            plugin_snapshot=snapshot, executable_config=config, audit_safe_config=config, admitted_secret_sites=AdmittedSecretSites(())
        )
        loaded: list[dict[str, Any]] = []

        def load(config_dict: dict[str, Any], *, expand_env_vars: bool) -> _ModelCopyNamespace:
            assert expand_env_vars is False
            loaded.append(config_dict)
            return _mock_pipeline_settings()

        with (
            patch("elspeth.web.execution.service.load_settings_from_config_dict", side_effect=load),
            patch("elspeth.web.operator_telemetry.apply_operator_pipeline_telemetry", side_effect=lambda settings, _web: settings),
            patch(
                "elspeth.web.execution.export_marking.apply_operator_export_marking",
                return_value=_mock_pipeline_settings().landscape.export,
            ),
            patch("elspeth.web.execution.service.audit_safe_resolved_config", side_effect=lambda *_args, **_kwargs: loaded[-1]),
            patch("elspeth.web.execution.service.runtime_val_manifest_sha256", return_value="c" * 64),
        ):
            inputs = service._approval_inputs_from_frozen(
                frozen,
                state_id=_frozen_state(service, session_id, [_llm_prompt_node("classify", marker)]),
                user_id="author",
                session_id=session_id,
                session_operation_context=_execute_lease().context,
            )

        from elspeth.core.prompt_artifact import approved_prompt_artifact_hash

        options = loaded[0]["transforms"][0]["options"]
        assert options["prompt_template"] == content.decode()
        # The frozen revision's admitted snapshot binds the hash the worker binds too.
        assert options["approved_prompt_artifact_hash"] == approved_prompt_artifact_hash(
            prompt_template=content.decode(), system_prompt=None
        )
        assert inputs.config_hash == stable_hash(loaded[0])
        assert inputs.canonical_version == patched_version
        (snapshot,) = [call.args[0] for call in mock_session_service.assert_prompt_file_approvals.call_args_list]
        assert snapshot.node_id == "classify"
        blob_service.get_blob.assert_awaited_once()
        blob_service.read_blob_content.assert_awaited_once()

    def test_approval_compilation_resolves_only_the_admitted_site(self, service: ExecutionServiceImpl) -> None:
        """The approval tuple is compiled from a config where only the admitted position holds the value."""
        service.set_openrouter_catalog_snapshot(sha256="b" * 64, source="bundled")
        lookups: list[str] = []

        class _Store(WebSecretResolver):
            access_recorder = staticmethod(recorded_scoped_secret_accesses)

            def list_refs(self, user_id: str) -> list[SecretInventoryItem]:
                return [SecretInventoryItem("ACCESS", "user", True)]

            def has_ref(self, user_id: str, name: str) -> bool:
                return name == "ACCESS"

            def resolve(self, user_id: str, name: str) -> ResolvedSecret | None:
                lookups.append(name)
                return ResolvedSecret("ACCESS", "approval-canary-value", "user", "a" * 64) if name == "ACCESS" else None

        service._secret_service = _Store()
        marker = {"secret_ref": "ACCESS"}
        config = {
            "source": {"plugin": "csv", "options": {}},
            "transforms": [{"name": "classify", "plugin": "llm", "options": {"api_key": marker, "note": marker, "items": [marker]}}],
        }
        snapshot = service._plugin_snapshot_for_user("author", operation="approval test")
        sites = AdmittedSecretSites(
            (AdmittedSecretSite(("transforms", NamedListEntry("classify"), "options", "api_key"), "ACCESS", None, "marker", "authored"),)
        )
        frozen = FrozenRunSettings(
            plugin_snapshot=snapshot, executable_config=config, audit_safe_config=config, admitted_secret_sites=sites
        )
        loaded: list[dict[str, Any]] = []

        def load(config_dict: dict[str, Any], *, expand_env_vars: bool) -> _ModelCopyNamespace:
            assert expand_env_vars is False
            loaded.append(config_dict)
            return _mock_pipeline_settings()

        session_id = uuid4()
        with (
            patch("elspeth.web.execution.service.load_settings_from_config_dict", side_effect=load),
            patch("elspeth.web.operator_telemetry.apply_operator_pipeline_telemetry", side_effect=lambda settings, _web: settings),
            patch(
                "elspeth.web.execution.export_marking.apply_operator_export_marking",
                return_value=_mock_pipeline_settings().landscape.export,
            ),
            patch("elspeth.web.execution.service.audit_safe_resolved_config", side_effect=lambda *_args, **_kwargs: loaded[-1]),
            patch("elspeth.web.execution.service.runtime_val_manifest_sha256", return_value="c" * 64),
        ):
            service._approval_inputs_from_frozen(
                frozen,
                state_id=_frozen_state(service, session_id, []),
                user_id="author",
                session_id=session_id,
                session_operation_context=_execute_lease().context,
            )

        assert lookups == ["ACCESS"]
        (compiled,) = loaded
        assert compiled["transforms"][0]["options"] == {"api_key": "approval-canary-value", "note": marker, "items": [marker]}

    def test_an_approval_settings_failure_never_carries_a_resolved_value(self, service: ExecutionServiceImpl) -> None:
        """A settings failure after resolution is refused as invalid; its text, cause and traceback hold no resolved value."""
        import traceback

        from pydantic import BaseModel
        from pydantic import ValidationError as PydanticValidationError

        canary = "approval-settings-canary"
        service.set_openrouter_catalog_snapshot(sha256="b" * 64, source="bundled")

        class _Store(WebSecretResolver):
            access_recorder = staticmethod(recorded_scoped_secret_accesses)

            def list_refs(self, user_id: str) -> list[SecretInventoryItem]:
                return [SecretInventoryItem("ACCESS", "user", True)]

            def has_ref(self, user_id: str, name: str) -> bool:
                return name == "ACCESS"

            def resolve(self, user_id: str, name: str) -> ResolvedSecret | None:
                return ResolvedSecret("ACCESS", canary, "user", "a" * 64) if name == "ACCESS" else None

        class _Options(BaseModel):
            api_key: int

        class _Transform(BaseModel):
            options: _Options

        class _RejectsTransforms(BaseModel):
            transforms: list[_Transform]

        service._secret_service = _Store()
        config = {
            "source": {"plugin": "csv", "options": {}},
            "transforms": [{"name": "classify", "plugin": "llm", "options": {"api_key": {"secret_ref": "ACCESS"}}}],
        }
        sites = AdmittedSecretSites(
            (AdmittedSecretSite(("transforms", NamedListEntry("classify"), "options", "api_key"), "ACCESS", None, "marker", "authored"),)
        )
        frozen = FrozenRunSettings(
            plugin_snapshot=service._plugin_snapshot_for_user("author", operation="approval test"),
            executable_config=config,
            audit_safe_config=config,
            admitted_secret_sites=sites,
        )
        raw: list[PydanticValidationError] = []

        def load(config_dict: dict[str, Any], *, expand_env_vars: bool) -> _ModelCopyNamespace:
            try:
                _RejectsTransforms.model_validate(config_dict)
            except PydanticValidationError as exc:
                raw.append(exc)
                raise
            raise AssertionError("the planted settings model must refuse")

        session_id = uuid4()
        with (
            patch("elspeth.web.execution.service.load_settings_from_config_dict", side_effect=load),
            pytest.raises(PipelineValidationError) as refused,
        ):
            service._approval_inputs_from_frozen(
                frozen,
                state_id=_frozen_state(service, session_id, []),
                user_id="author",
                session_id=session_id,
                session_operation_context=_execute_lease().context,
            )

        # Control: the planted failure's own text carries the resolved value in full.
        (planted,) = raw
        assert f"input_value='{canary}'" in str(planted)
        rendered = "".join(traceback.format_exception(refused.value))
        assert canary not in rendered
        assert all(canary not in error.message for error in refused.value.errors)
        # Neither the cause nor the context keeps the pydantic error as object data.
        assert refused.value.__cause__ is None
        assert refused.value.__context__ is None

    def test_inline_content_hash_drift_refuses_approval_compilation(self, service: ExecutionServiceImpl) -> None:
        content = b"Original user prompt"
        blob_id = uuid4()
        session_id = uuid4()
        digest = hashlib.sha256(content).hexdigest()
        service.set_openrouter_catalog_snapshot(sha256="b" * 64, source="bundled")
        blob_service = create_autospec(BlobServiceProtocol, instance=True)
        blob_service.get_blob.return_value = _blob_record_stub(
            blob_id=blob_id,
            session_id=session_id,
            content_hash=digest,
            size_bytes=len(content),
            mime_type="text/plain",
            status="ready",
            creation_modality=CreationModality.VERBATIM,
        )
        blob_service.read_blob_content.return_value = b"Changed user prompt"
        service._blob_service = blob_service
        config = {
            "source": {"plugin": "csv", "options": {}},
            "transforms": [
                {
                    "name": "classify",
                    "plugin": "llm",
                    "options": {"prompt_template": {"blob_ref": str(blob_id), "mode": "inline_content", "sha256": digest}},
                }
            ],
        }
        snapshot = service._plugin_snapshot_for_user("author", operation="approval test")
        frozen = FrozenRunSettings(
            plugin_snapshot=snapshot, executable_config=config, audit_safe_config=config, admitted_secret_sites=AdmittedSecretSites(())
        )
        with pytest.raises(BlobIntegrityError):
            service._approval_inputs_from_frozen(
                frozen,
                state_id=_frozen_state(
                    service,
                    session_id,
                    [_llm_prompt_node("classify", {"blob_ref": str(blob_id), "mode": "inline_content", "sha256": digest})],
                ),
                user_id="author",
                session_id=session_id,
                session_operation_context=_execute_lease().context,
            )

    def _file_inject_approval_inputs(
        self,
        service: ExecutionServiceImpl,
        options: dict[str, Any],
        *,
        blob_id: UUID,
        content: bytes,
        modality: CreationModality,
        created_by: str = "user",
    ) -> tuple[Any, Any, list[dict[str, Any]]]:
        """Compile approval inputs for one ``file_inject`` node; returns (inputs, blob service, loaded configs)."""
        session_id = uuid4()
        service.set_openrouter_catalog_snapshot(sha256="b" * 64, source="bundled")
        blob_service = create_autospec(BlobServiceProtocol, instance=True)
        blob_service.get_blob.return_value = replace(
            _blob_record_stub(
                blob_id=blob_id,
                session_id=session_id,
                content_hash=hashlib.sha256(content).hexdigest(),
                size_bytes=len(content),
                mime_type="text/plain",
                status="ready",
                creation_modality=modality,
            ),
            created_by=created_by,
        )
        blob_service.read_blob_content.return_value = content
        service._blob_service = blob_service
        config = {
            "source": {"plugin": "csv", "options": {}},
            "transforms": [{"name": "inject", "plugin": "file_inject", "options": options}],
        }
        snapshot = service._plugin_snapshot_for_user("author", operation="approval test")
        frozen = FrozenRunSettings(
            plugin_snapshot=snapshot, executable_config=config, audit_safe_config=config, admitted_secret_sites=AdmittedSecretSites(())
        )
        loaded: list[dict[str, Any]] = []

        def load(config_dict: dict[str, Any], *, expand_env_vars: bool) -> _ModelCopyNamespace:
            assert expand_env_vars is False
            loaded.append(config_dict)
            return _mock_pipeline_settings()

        with (
            patch("elspeth.web.execution.service.load_settings_from_config_dict", side_effect=load),
            patch("elspeth.web.operator_telemetry.apply_operator_pipeline_telemetry", side_effect=lambda settings, _web: settings),
            patch(
                "elspeth.web.execution.export_marking.apply_operator_export_marking",
                return_value=_mock_pipeline_settings().landscape.export,
            ),
            patch("elspeth.web.execution.service.audit_safe_resolved_config", side_effect=lambda *_args, **_kwargs: loaded[-1]),
            patch("elspeth.web.execution.service.runtime_val_manifest_sha256", return_value="c" * 64),
        ):
            inputs = service._approval_inputs_from_frozen(
                frozen,
                state_id=_frozen_state(service, session_id, []),
                user_id="author",
                session_id=session_id,
                session_operation_context=_execute_lease().context,
            )
        return inputs, blob_service, loaded

    def test_approval_compilation_admits_user_uploaded_file_inject_content(self, service: ExecutionServiceImpl) -> None:
        content = b"Check the totals.\n"
        blob_id = uuid4()
        marker = {"blob_ref": str(blob_id), "mode": "inline_content", "sha256": hashlib.sha256(content).hexdigest()}

        _inputs, blob_service, loaded = self._file_inject_approval_inputs(
            service,
            {"files": {"invoice": {"content": marker, "format": "text"}}},
            blob_id=blob_id,
            content=content,
            modality=CreationModality.VERBATIM,
        )

        assert loaded[0]["transforms"][0]["options"]["files"]["invoice"]["content"] == content.decode()
        blob_service.read_blob_content.assert_awaited_once()

    @pytest.mark.parametrize(
        ("refused", "field_path"),
        [
            pytest.param("llm_authored_blob", "node:inject.options.files.invoice.content", id="llm_authored_blob"),
            pytest.param("assistant_verbatim_blob", "node:inject.options.files.invoice.content", id="assistant_verbatim_blob"),
            pytest.param("pipeline_output_blob", "node:inject.options.files.invoice.content", id="pipeline_output_blob"),
            pytest.param("literal_content", "node:inject.options.files.invoice.content", id="literal_content"),
            pytest.param("default_content", "node:inject.options.default_content", id="default_content"),
        ],
    )
    def test_approval_compilation_refuses_file_inject_content_that_is_not_an_upload(
        self, service: ExecutionServiceImpl, refused: str, field_path: str
    ) -> None:
        from elspeth.web.execution.service import InlineBlobPromptSurfaceAdmissionError

        content = b"Check the totals.\n"
        blob_id = uuid4()
        marker = {"blob_ref": str(blob_id), "mode": "inline_content", "sha256": hashlib.sha256(content).hexdigest()}
        options: dict[str, Any] = {"files": {"invoice": {"content": marker, "format": "text"}}}
        modality = CreationModality.VERBATIM
        created_by = "user"
        if refused == "llm_authored_blob":
            modality = CreationModality.LLM_GENERATED
            created_by = "assistant"
        elif refused == "assistant_verbatim_blob":
            # A composer create_blob of the user's own words, or a fork copy of a planner blob.
            created_by = "assistant"
        elif refused == "pipeline_output_blob":
            created_by = "pipeline"
        elif refused == "literal_content":
            options["files"]["invoice"]["content"] = "Planner-written guidance.\n"
        else:
            options["on_miss"] = "default"
            options["default_content"] = "Planner-written fallback.\n"

        with pytest.raises(InlineBlobPromptSurfaceAdmissionError) as caught:
            self._file_inject_approval_inputs(service, options, blob_id=blob_id, content=content, modality=modality, created_by=created_by)

        assert field_path in str(caught.value)
        assert "Planner-written" not in str(caught.value)
        service._blob_service.read_blob_content.assert_not_awaited()

    def test_worker_prompt_re_read_of_unrestorable_saved_state_raises_audit_integrity_error(
        self, service: ExecutionServiceImpl, mock_session_service: MagicMock, tmp_path: Path
    ) -> None:
        lease = _execute_lease()
        session_id = UUID(lease.context.fence.session_id)
        content = b"Summarize the input."
        blob_id = uuid4()
        digest = hashlib.sha256(content).hexdigest()
        marker = {"blob_ref": str(blob_id), "mode": "inline_content", "sha256": digest}
        record = _composition_state_record(
            session_id=session_id,
            source_path=tmp_path / "input.csv",
            output_path=tmp_path / "out.jsonl",
            nodes=[_llm_prompt_node("classify", marker)],
        )
        run_id = uuid4()
        mock_session_service.get_run.return_value = _run_record_stub(id=run_id, session_id=session_id, state_id=record.id)
        mock_session_service.get_state_in_session.return_value = replace(record, metadata_=None)
        blob_service = _blob_service_stub()
        blob_service.get_blob.return_value = _blob_record_stub(
            blob_id=blob_id, session_id=session_id, content_hash=digest, size_bytes=len(content), storage_path=str(tmp_path / "prompt.txt")
        )
        blob_service.read_blob_content.return_value = content
        blob_service.finalize_run_output_blobs.return_value = BlobFinalizationResult(finalized=(), errors=())
        service._blob_service = blob_service
        config = {
            "source": {"plugin": "csv", "options": {"path": str(tmp_path / "input.csv")}},
            "transforms": [{"name": "classify", "plugin": "llm", "options": {"prompt_template": marker}}],
            "sinks": {"out": {"plugin": "json", "options": {"path": str(tmp_path / "out.jsonl")}}},
        }

        with pytest.raises(AuditIntegrityError, match=r"^Saved composition state cannot be restored$") as caught:
            service._run_pipeline(str(run_id), json.dumps(config), threading.Event(), session_operation_lease=lease)

        blob_service.read_blob_content.assert_awaited_once_with(blob_id, session_operation_context=lease.context)
        mock_session_service.get_state_in_session.assert_awaited_once_with(record.id, session_id)
        mock_session_service.assert_prompt_file_approvals.assert_not_awaited()
        assert isinstance(caught.value.__cause__, CompositionRestoreError)

    @pytest.mark.parametrize("refused", ["literal_content", "default_content", "assistant_verbatim_blob"])
    def test_governed_run_refuses_file_inject_content_that_is_not_an_upload(
        self, service: ExecutionServiceImpl, mock_session_service: MagicMock, refused: str
    ) -> None:
        """The governed arm: ``_run_pipeline`` reads the frozen executable config, not the YAML text."""
        from elspeth.web.execution.service import InlineBlobPromptSurfaceAdmissionError

        content = b"Check the totals.\n"
        blob_id = uuid4()
        owner_session = uuid4()
        marker = {"blob_ref": str(blob_id), "mode": "inline_content", "sha256": hashlib.sha256(content).hexdigest()}
        options: dict[str, Any] = {"files": {"invoice": {"content": marker, "format": "text"}}}
        if refused == "literal_content":
            options["files"]["invoice"]["content"] = "Planner-written guidance.\n"
        elif refused == "default_content":
            options["on_miss"] = "default"
            options["default_content"] = "Planner-written fallback.\n"
        config = {
            "source": {"plugin": "csv", "options": {"path": "input.csv"}},
            "transforms": [{"name": "inject", "plugin": "file_inject", "options": options}],
            "sinks": {"primary": {"plugin": "json", "options": {"path": "output.jsonl"}}},
        }
        snapshot = service._plugin_snapshot_for_user("author", operation="governed run test")
        frozen = FrozenRunSettings(
            plugin_snapshot=snapshot, executable_config=config, audit_safe_config=config, admitted_secret_sites=AdmittedSecretSites(())
        )
        mock_session_service.get_run.return_value = _run_record_stub(status="running", session_id=owner_session)
        blob_service = create_autospec(BlobServiceProtocol, instance=True)
        blob_service.get_blob.return_value = replace(
            _blob_record_stub(
                blob_id=blob_id,
                session_id=owner_session,
                content_hash=hashlib.sha256(content).hexdigest(),
                size_bytes=len(content),
                mime_type="text/plain",
                status="ready",
                creation_modality=CreationModality.VERBATIM,
            ),
            created_by="assistant" if refused == "assistant_verbatim_blob" else "user",
        )
        service._blob_service = blob_service

        with (
            patch("elspeth.web.execution.service.Orchestrator") as orchestrator,
            patch("elspeth.web.execution.service.load_settings_from_config_dict") as load,
            patch("elspeth.web.execution.service.open_landscape_db"),
            patch("elspeth.web.execution.service._stage_web_payloads"),
            pytest.raises(InlineBlobPromptSurfaceAdmissionError) as caught,
        ):
            service._run_pipeline(
                str(uuid4()),
                # Deliberately not the refused pipeline: the governed arm must judge the frozen config.
                json.dumps({"source": {"plugin": "csv", "options": {}}, "sinks": {}}),
                threading.Event(),
                frozen,
                "author",
                session_operation_lease=_execute_lease(),
            )

        expected_path = "default_content" if refused == "default_content" else "files.invoice.content"
        assert f"node:inject.options.{expected_path}" in str(caught.value)
        assert "Planner-written" not in str(caught.value)
        blob_service.link_blob_to_run.assert_not_awaited()
        blob_service.read_blob_content.assert_not_awaited()
        load.assert_not_called()
        orchestrator.assert_not_called()

    @pytest.mark.asyncio
    async def test_missing_approval_refuses_before_run_creation(
        self, service: ExecutionServiceImpl, mock_session_service: MagicMock, tmp_path: Path, execution_fixture: ExecutionTestCustody
    ) -> None:
        service._settings.workflow_governance = "on"
        service._settings.data_dir = tmp_path
        source = tmp_path / "input.csv"
        source.write_bytes(b"name\nAda\n")
        cast(_YamlGeneratorStub, service._yaml_generator).result = json.dumps(
            {"source": {"plugin": "csv", "options": {"path": str(source)}}}
        )
        approval = _governed_approval_inputs(service)
        mock_session_service.check_approval_binding.return_value = AdmissionRefusalReason.APPROVAL_REQUIRED

        with (
            patch.object(service, "_approval_inputs_from_frozen", return_value=approval),
            pytest.raises(ExecutionApprovalRequired) as exc_info,
        ):
            await _execute(service, session_id=uuid4(), user_id="author", execution_fixture=execution_fixture)

        assert exc_info.value.reason is AdmissionRefusalReason.APPROVAL_REQUIRED
        assert exc_info.value.binding == approval.binding
        mock_session_service.check_approval_binding.assert_awaited_once()
        mock_session_service.create_run.assert_not_awaited()
        assert not (tmp_path / "retained-run-inputs").exists()

    @pytest.mark.asyncio
    async def test_approval_rechecked_after_retaining_source_bytes(
        self, service: ExecutionServiceImpl, mock_session_service: MagicMock, tmp_path: Path, execution_fixture: ExecutionTestCustody
    ) -> None:
        service._settings.workflow_governance = "on"
        service._settings.data_dir = tmp_path
        source = tmp_path / "input.csv"
        source.write_bytes(b"name\nAda\n")
        cast(_YamlGeneratorStub, service._yaml_generator).result = json.dumps(
            {"source": {"plugin": "csv", "options": {"path": str(source)}}}
        )
        approval = _governed_approval_inputs(service)
        mock_session_service.check_approval_binding.side_effect = [
            None,
            AdmissionRefusalReason.APPROVAL_BINDING_MISMATCH,
        ]

        with (
            patch.object(service, "_approval_inputs_from_frozen", return_value=approval),
            pytest.raises(ExecutionApprovalRequired) as exc_info,
        ):
            await _execute(service, session_id=uuid4(), user_id="author", execution_fixture=execution_fixture)

        assert exc_info.value.reason is AdmissionRefusalReason.APPROVAL_BINDING_MISMATCH
        assert mock_session_service.check_approval_binding.await_count == 2
        assert (tmp_path / "retained-run-inputs").is_dir()
        mock_session_service.create_run.assert_not_awaited()

    def test_worker_rechecks_approval_before_permit_issue(self, service: ExecutionServiceImpl, mock_session_service: MagicMock) -> None:
        service._settings.workflow_governance = "on"
        approval = _governed_approval_inputs(service)
        snapshot = service._plugin_snapshot_for_user("author", operation="approval test")
        frozen = FrozenRunSettings(
            plugin_snapshot=snapshot,
            executable_config={"source": {"plugin": "csv", "options": {}}},
            audit_safe_config={"source": {"plugin": "csv", "options": {}}},
            admitted_secret_sites=AdmittedSecretSites(()),
        )
        mock_session_service.assess_run_start_admission.return_value = SimpleNamespace(
            state=StartPermitState.REFUSED, execution_refusal=None
        )
        mock_session_service.assess_run_start_admission.side_effect = None
        with (
            patch.object(service, "_approval_inputs_from_frozen", return_value=approval),
            patch.object(service, "_settle_admission_refusal", new_callable=AsyncMock) as settle,
        ):
            outcome = service._run_pipeline(
                str(uuid4()),
                _TEST_PIPELINE_YAML,
                threading.Event(),
                frozen,
                "author",
                session_operation_lease=_execute_lease(),
                durable_admission=True,
            )
        assert outcome is None
        assert mock_session_service.assess_run_start_admission.await_args.kwargs["approval"] is approval
        mock_session_service.issue_run_start_permit.assert_not_awaited()
        settle.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_off_mode_keeps_existing_run_start_calls(
        self, service: ExecutionServiceImpl, mock_session_service: MagicMock, execution_fixture: ExecutionTestCustody
    ) -> None:
        service._settings.workflow_governance = "off"
        with patch.object(service, "_run_pipeline"):
            await _execute(service, session_id=uuid4(), user_id="author", execution_fixture=execution_fixture)
        mock_session_service.check_approval_binding.assert_not_awaited()
        mock_session_service.create_run.assert_awaited_once()


class TestExecuteSemanticContractViolation:
    """Execution must reject transform pairings that violate semantic contracts.

    Replaces the legacy TestTransformFramingRestriction. The new
    SemanticContractViolationError carries structured ``entries`` and
    ``contracts`` records; the regex assertions still anchor on
    ``line_explode``/``Semantic contract`` because the diagnostic now
    names the consumer plugin and the contract code in the message,
    not the option that the operator must edit (``text_separator``).
    """

    @staticmethod
    def _set_web_scrape_line_explode_state(
        mock_session_service: MagicMock,
        *,
        session_id: UUID,
        scrape_options: dict[str, Any] | None = None,
    ) -> None:
        state = mock_session_service.get_current_state.return_value
        web_scrape_options = {
            "schema": {"mode": "flexible", "fields": ["url: str"]},
            "required_input_fields": ["url"],
            "url_field": "url",
            "content_field": "content",
            "fingerprint_field": "content_fingerprint",
            "format": "text",
            "fingerprint_mode": "content",
            "http": {
                "abuse_contact": "pipeline@example.com",
                "scraping_reason": "test scrape",
                "allowed_hosts": "public_only",
            },
        }
        web_scrape_options.update(scrape_options or {})
        state.sources = {
            "source": {
                "plugin": "text",
                "on_success": "scrape_in",
                "options": {
                    "path": f"blobs/{session_id}/urls.txt",
                    "column": "url",
                    "schema": {"mode": "fixed", "fields": ["url: str"]},
                },
                "on_validation_failure": "discard",
            },
        }
        state.nodes = [
            {
                "id": "scrape_page",
                "node_type": "transform",
                "plugin": "web_scrape",
                "input": "scrape_in",
                "on_success": "explode_in",
                "on_error": "discard",
                "options": web_scrape_options,
            },
            {
                "id": "split_lines",
                "node_type": "transform",
                "plugin": "line_explode",
                "input": "explode_in",
                "on_success": "results",
                "on_error": "discard",
                "options": {
                    "schema": {
                        "mode": "flexible",
                        "fields": [
                            "url: str",
                            "content: str",
                            "content_fingerprint: str",
                        ],
                    },
                    "required_input_fields": ["content"],
                    "source_field": "content",
                    "output_field": "line",
                    "include_index": True,
                    "index_field": "line_index",
                },
            },
        ]
        state.edges = None
        state.outputs = [
            {
                "name": "results",
                "plugin": "json",
                "options": {"path": "outputs/lines.json", "format": "json"},
                "on_write_failure": "discard",
            }
        ]

    @pytest.mark.asyncio
    async def test_execute_rejects_compact_web_scrape_text_before_creating_run(
        self,
        service: ExecutionServiceImpl,
        mock_session_service: MagicMock,
        mock_settings: MagicMock,
        execution_fixture: ExecutionTestCustody,
    ) -> None:
        mock_settings.data_dir = "/tmp/elspeth_data"
        session_id = uuid4()
        self._set_web_scrape_line_explode_state(mock_session_service, session_id=session_id)

        # SemanticContractViolationError IS a ValueError, so legacy
        # ``except ValueError`` paths still catch it. New callers should
        # catch the specific type and read .entries/.contracts.
        with pytest.raises(ValueError, match="line_explode"):
            await _execute(service, session_id=session_id, execution_fixture=execution_fixture)

        mock_session_service.create_run.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_execute_compact_text_raises_structured_exception(
        self,
        service: ExecutionServiceImpl,
        mock_session_service: MagicMock,
        mock_settings: MagicMock,
        execution_fixture: ExecutionTestCustody,
    ) -> None:
        """Verify the structured payload — the whole point of the new exception.

        Frontend banners and MCP error renderers consume entries and
        contracts directly; falling back to ``str(exc)`` parsing would
        make this surface as fragile as the pre-Phase-4 string concat.
        """
        from elspeth.web.execution.errors import SemanticContractViolationError

        mock_settings.data_dir = "/tmp/elspeth_data"
        session_id = uuid4()
        self._set_web_scrape_line_explode_state(mock_session_service, session_id=session_id)

        with pytest.raises(SemanticContractViolationError) as excinfo:
            await _execute(service, session_id=session_id, execution_fixture=execution_fixture)

        exc = excinfo.value
        assert len(exc.entries) >= 1
        assert any("Semantic contract" in e.message for e in exc.entries)
        assert any(c.outcome.value == "conflict" for c in exc.contracts)
        assert any(c.consumer_plugin == "line_explode" for c in exc.contracts)

    @pytest.mark.asyncio
    async def test_execute_allows_newline_framed_web_scrape_text(
        self,
        service: ExecutionServiceImpl,
        mock_session_service: MagicMock,
        mock_settings: MagicMock,
        execution_fixture: ExecutionTestCustody,
    ) -> None:
        mock_settings.data_dir = "/tmp/elspeth_data"
        session_id = uuid4()
        self._set_web_scrape_line_explode_state(
            mock_session_service,
            session_id=session_id,
            scrape_options={"text_separator": "\n"},
        )
        state = mock_session_service.get_current_state.return_value
        entry = graph_source("scrape_in")
        entry["options"]["schema"] = {"mode": "fixed", "fields": ["url: str"]}
        state.sources = {"source": entry}

        with patch.object(service, "_run_pipeline"):
            run_id = await _execute(service, session_id=session_id, execution_fixture=execution_fixture)

        assert isinstance(run_id, UUID)


class TestFanoutMarkerCollectorArm:
    def test_collector_contributes_a_fanout_marker(self) -> None:
        from elspeth.web.execution.fanout_guard import _fanout_marker_for_node

        marker = _fanout_marker_for_node(_collector_marker_node("collector"))

        assert marker == "collector:c1:batch_replicate"

    def test_collector_is_no_longer_asymmetric_with_aggregation(self) -> None:
        """The defect in one line: the SAME collector-eligible plugin was
        marked on an aggregation and unmarked on a collector. Both kinds
        release plugin-authored output rows, so both must be visible.
        """
        from elspeth.web.execution.fanout_guard import _fanout_marker_for_node

        assert _fanout_marker_for_node(_collector_marker_node("aggregation")) is not None
        assert _fanout_marker_for_node(_collector_marker_node("collector")) is not None

    def test_collector_arm_does_not_key_on_creates_tokens(self) -> None:
        """Pins the trap the arm's comment names.

        ``batch_replicate`` declares ``creates_tokens=False`` yet multiplies
        M = sum(copies), and it is collector-eligible. Narrowing the collector
        arm to ``transform_cls.creates_tokens`` by analogy with the transform
        arm would return None here and silently reinstate the gap. This test
        fails if anyone does that.
        """
        from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
        from elspeth.web.execution.fanout_guard import _fanout_marker_for_node

        plugin_cls = get_shared_plugin_manager().get_transform_by_name("batch_replicate")
        assert plugin_cls.creates_tokens is False, "premise: the counter-example still declares creates_tokens=False"
        assert plugin_cls.is_batch_aware is True, "premise: the counter-example is still collector-eligible"

        assert _fanout_marker_for_node(_collector_marker_node("collector")) is not None

    def test_collector_marker_reaches_the_guard_trace(self, tmp_path: Path) -> None:
        """End to end: the collector's marker must appear in the risk row's
        ``upstream_fanout``, not merely somewhere in the guard. The opener's
        marker is present too and is the control — before the fix the tuple
        held only the opener.
        """
        import csv

        from elspeth.web.composer.state import CompositionState, NodeSpec, PipelineMetadata, SourceSpec
        from elspeth.web.execution.fanout_guard import evaluate_execution_fanout_guard

        source_path = tmp_path / "in.csv"
        with source_path.open("w", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["a"])
            for index in range(20):
                writer.writerow([f"r{index}"])

        opener = NodeSpec(
            id="op",
            node_type="transform",
            plugin="json_explode",
            input="src_out",
            on_success="op_out",
            on_error="errors",
            options={"source_field": "a"},
            condition=None,
            routes=None,
            fork_to=None,
            branches=None,
            policy=None,
            merge=None,
        )
        state = CompositionState(
            source=SourceSpec(
                plugin="csv",
                on_success="src_out",
                options={"path": "in.csv"},
                on_validation_failure="discard",
            ),
            nodes=(opener, _collector_marker_node("collector"), _fanout_llm_node("c1_out", node_id="gen")),
            edges=(),
            outputs=(),
            metadata=PipelineMetadata(),
            version=1,
        )

        guard = evaluate_execution_fanout_guard(state, data_dir=str(tmp_path))

        assert guard is not None
        upstream = guard.risks[0].upstream_fanout
        assert "collector:c1:batch_replicate" in upstream
        assert "transform:op:json_explode" in upstream  # control: the opener was always marked
