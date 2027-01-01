"""Permit-bound run creation survives retry without recycling authority."""

from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts import RunStatus
from elspeth.contracts.audit import SecretAuditActivity, SecretDeclaration
from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_identity import PayloadBinding, PayloadRunMode
from elspeth.contracts.run_prompt_input import RunPromptInputEvidence
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.core.checkpoint.recovery import NonResumableRunError
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository, TakeoverEntryPoint
from elspeth.core.landscape.run_start_admission import RunStartAdmissionRepository, RunStartAdmissionState
from elspeth.core.landscape.schema import (
    calls_table,
    nodes_table,
    payload_uses_table,
    run_coordination_events_table,
    run_prompt_inputs_table,
    runs_table,
    secret_resolutions_table,
)
from elspeth.core.landscape.secret_use_repository import SecretUseRepository
from elspeth.core.payload_ledger.permit import cancellation_for_permit, stage_for_permit
from tests.fixtures.landscape import leader_token_for, make_factory, make_landscape_db
from tests.fixtures.run_payload_admission import WEB_POLICY


def test_exact_permit_retry_does_not_mint_another_leader(tmp_path: Path) -> None:
    with make_landscape_db() as db:
        factory = make_factory(db)
        binding = RunStartPermitBinding("permit-run", "permit-1", 1, "a" * 64)
        payload = stage_for_permit(db, root=tmp_path / "payload", permit=binding, policy=WEB_POLICY).admission
        first = factory.run_lifecycle.begin_run(
            {},
            "v1",
            run_id=binding.run_id,
            run_start_permit=binding,
            payload_admission=payload,
            payload_policy=WEB_POLICY,
            initiated_by_user_id=WEB_POLICY.read_user_id,
            auth_provider_type=WEB_POLICY.read_auth_provider_type,
        )
        with db.engine.connect() as conn:
            before = conn.execute(select(run_coordination_events_table)).all()
        second = factory.run_lifecycle.begin_run(
            {},
            "v1",
            run_id=binding.run_id,
            run_start_permit=binding,
            payload_admission=payload,
            payload_policy=WEB_POLICY,
            initiated_by_user_id=WEB_POLICY.read_user_id,
            auth_provider_type=WEB_POLICY.read_auth_provider_type,
        )
        assert second.run_id == first.run_id
        assert second == factory.run_lifecycle.get_run(first.run_id)
        assert RunStartAdmissionRepository(db).observe(binding).state is RunStartAdmissionState.PREPARED
        with db.engine.connect() as conn:
            assert conn.execute(select(run_coordination_events_table)).all() == before
            assert len(conn.execute(select(runs_table)).all()) == 1
            assert conn.execute(select(runs_table.c.payload_mode)).scalar_one() == PayloadRunMode.RUNNABLE
            assert conn.execute(select(payload_uses_table)).all() == []


def test_cancel_issued_permit_materializes_once_without_plugins(tmp_path: Path) -> None:
    with make_landscape_db() as db:
        factory = make_factory(db)
        binding = RunStartPermitBinding("cancel-run", "cancel-permit", 1, "c" * 64)
        staged = stage_for_permit(db, root=tmp_path / "payload", permit=binding, policy=WEB_POLICY).admission
        with pytest.raises(AuditIntegrityError, match="requires an exact staging disposition"):
            factory.run_lifecycle.materialize_cancelled_permit(
                binding,
                {},
                "v1",
                payload_admission=staged,
                initiated_by_user_id=WEB_POLICY.read_user_id,
                auth_provider_type=WEB_POLICY.read_auth_provider_type,
                openrouter_catalog_sha256="a" * 64,
                openrouter_catalog_source="bundled",
            )
        assert RunStartAdmissionRepository(db).observe(binding) is None
        with db.engine.connect() as conn:
            assert conn.execute(select(runs_table)).all() == []
            assert conn.execute(select(run_coordination_events_table)).all() == []
            assert conn.execute(select(payload_uses_table)).all() == []

        payload = cancellation_for_permit(db, root=tmp_path / "payload", permit=binding)
        assert payload.staging == staged.staging
        first = factory.run_lifecycle.materialize_cancelled_permit(
            binding,
            {},
            "v1",
            payload_admission=payload,
            initiated_by_user_id=WEB_POLICY.read_user_id,
            auth_provider_type=WEB_POLICY.read_auth_provider_type,
            openrouter_catalog_sha256="a" * 64,
            openrouter_catalog_source="bundled",
        )
        assert first.status is RunStatus.INTERRUPTED
        with db.engine.connect() as conn:
            before = conn.execute(select(run_coordination_events_table)).all()
        second = factory.run_lifecycle.materialize_cancelled_permit(
            binding,
            {},
            "v1",
            payload_admission=payload,
            initiated_by_user_id=WEB_POLICY.read_user_id,
            auth_provider_type=WEB_POLICY.read_auth_provider_type,
            openrouter_catalog_sha256="a" * 64,
            openrouter_catalog_source="bundled",
        )
        assert first == second
        with db.engine.connect() as conn:
            assert conn.execute(select(run_coordination_events_table)).all() == before
            assert conn.execute(select(nodes_table)).all() == []
            assert conn.execute(select(calls_table)).all() == []
            assert conn.execute(select(runs_table.c.payload_mode)).scalar_one() == PayloadRunMode.CANCELLED
            assert conn.execute(select(payload_uses_table)).all() == []


def test_successor_cancels_prepared_baseline_under_new_epoch(tmp_path: Path) -> None:
    with make_landscape_db() as db:
        factory = make_factory(db)
        binding = RunStartPermitBinding("takeover-run", "takeover-permit", 1, "d" * 64)
        payload = stage_for_permit(db, root=tmp_path / "payload", permit=binding, policy=WEB_POLICY).admission
        factory.run_lifecycle.begin_run(
            {},
            "v1",
            run_id=binding.run_id,
            run_start_permit=binding,
            payload_admission=payload,
            payload_policy=WEB_POLICY,
            initiated_by_user_id=WEB_POLICY.read_user_id,
            auth_provider_type=WEB_POLICY.read_auth_provider_type,
            openrouter_catalog_sha256="a" * 64,
            openrouter_catalog_source="bundled",
        )
        original = leader_token_for(db, binding.run_id)
        factory.run_coordination.release_seat(token=original)
        run = factory.run_lifecycle.materialize_cancelled_permit(
            binding,
            {},
            "v1",
            payload_admission=payload,
            initiated_by_user_id=WEB_POLICY.read_user_id,
            auth_provider_type=WEB_POLICY.read_auth_provider_type,
            openrouter_catalog_sha256="a" * 64,
            openrouter_catalog_source="bundled",
        )
        assert run.status is RunStatus.INTERRUPTED
        with db.engine.connect() as conn:
            epochs = conn.execute(select(run_coordination_events_table.c.leader_epoch)).scalars().all()
        assert max(epoch for epoch in epochs if epoch is not None) > original.leader_epoch


def test_cancel_prepared_file_backed_run_keeps_its_prompt_evidence(tmp_path: Path) -> None:
    """A prepared run that recorded prompt files can still be cancelled, and cancellation writes no prompt evidence."""
    evidence = RunPromptInputEvidence(
        node_id="classify",
        field_path="prompt_template",
        blob_id="00000000-0000-0000-0000-000000000001",
        content_sha256="a" * 64,
        review_anchor="b" * 64,
        effective_artifact_hash=None,
    )
    with make_landscape_db() as db:
        factory = make_factory(db)
        binding = RunStartPermitBinding("file-run", "file-permit", 1, "e" * 64)
        payload = stage_for_permit(db, root=tmp_path / "payload", permit=binding, policy=WEB_POLICY).admission
        factory.run_lifecycle.begin_run(
            {},
            "v1",
            run_id=binding.run_id,
            run_start_permit=binding,
            payload_admission=payload,
            payload_policy=WEB_POLICY,
            initiated_by_user_id=WEB_POLICY.read_user_id,
            auth_provider_type=WEB_POLICY.read_auth_provider_type,
            openrouter_catalog_sha256="a" * 64,
            openrouter_catalog_source="bundled",
            run_prompt_inputs=(evidence,),
        )
        with db.engine.connect() as conn:
            before = conn.execute(select(run_prompt_inputs_table)).all()
        factory.run_coordination.release_seat(token=leader_token_for(db, binding.run_id))

        run = factory.run_lifecycle.materialize_cancelled_permit(
            binding,
            {},
            "v1",
            payload_admission=payload,
            initiated_by_user_id=WEB_POLICY.read_user_id,
            auth_provider_type=WEB_POLICY.read_auth_provider_type,
            openrouter_catalog_sha256="a" * 64,
            openrouter_catalog_source="bundled",
        )

        assert run.status is RunStatus.INTERRUPTED
        with db.engine.connect() as conn:
            assert conn.execute(select(run_prompt_inputs_table)).all() == before
        assert len(before) == 1


def test_mismatched_permit_and_configuration_refuse_without_mutation(tmp_path: Path) -> None:
    with make_landscape_db() as db:
        factory = make_factory(db)
        binding = RunStartPermitBinding("permit-run", "permit-1", 1, "a" * 64)
        payload = stage_for_permit(db, root=tmp_path / "payload", permit=binding, policy=WEB_POLICY).admission
        factory.run_lifecycle.begin_run(
            {},
            "v1",
            run_id=binding.run_id,
            run_start_permit=binding,
            payload_admission=payload,
            payload_policy=WEB_POLICY,
            initiated_by_user_id=WEB_POLICY.read_user_id,
            auth_provider_type=WEB_POLICY.read_auth_provider_type,
        )
        with db.engine.connect() as conn:
            before = conn.execute(select(run_coordination_events_table)).all()
        with pytest.raises(AuditIntegrityError, match="different start permit"):
            factory.run_lifecycle.begin_run(
                {},
                "v1",
                run_id=binding.run_id,
                run_start_permit=replace(binding, subject_hash="b" * 64),
                payload_admission=payload,
                payload_policy=WEB_POLICY,
                initiated_by_user_id=WEB_POLICY.read_user_id,
                auth_provider_type=WEB_POLICY.read_auth_provider_type,
            )
        with pytest.raises(AuditIntegrityError, match="changed canonical version"):
            factory.run_lifecycle.begin_run(
                {},
                "v2",
                run_id=binding.run_id,
                run_start_permit=binding,
                payload_admission=payload,
                payload_policy=WEB_POLICY,
                initiated_by_user_id=WEB_POLICY.read_user_id,
                auth_provider_type=WEB_POLICY.read_auth_provider_type,
            )
        with pytest.raises(NonResumableRunError) as refused:
            factory.run_lifecycle.begin_run(
                {"changed": True},
                "v1",
                run_id=binding.run_id,
                run_start_permit=binding,
                payload_admission=payload,
                payload_policy=WEB_POLICY,
                initiated_by_user_id=WEB_POLICY.read_user_id,
                auth_provider_type=WEB_POLICY.read_auth_provider_type,
            )
        assert refused.value.cause is ResumeRefusalCause.RUN_SETTINGS_CHANGED
        with db.engine.connect() as conn:
            assert conn.execute(select(run_coordination_events_table)).all() == before


def test_prepared_reset_removes_only_pure_setup_and_refuses_advanced_checkpoint(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    from elspeth.core.landscape.schema import checkpoints_table
    from tests.fixtures.landscape import register_test_node

    with make_landscape_db() as db:
        factory = make_factory(db)
        binding = RunStartPermitBinding("reset-run", "reset-permit", 1, "e" * 64)
        payload = stage_for_permit(db, root=tmp_path / "payload", permit=binding, policy=WEB_POLICY).admission
        factory.run_lifecycle.begin_run(
            {},
            "v1",
            run_id=binding.run_id,
            run_start_permit=binding,
            payload_admission=payload,
            payload_policy=WEB_POLICY,
            initiated_by_user_id=WEB_POLICY.read_user_id,
            auth_provider_type=WEB_POLICY.read_auth_provider_type,
        )
        token = leader_token_for(db, binding.run_id)
        register_test_node(factory.data_flow, binding.run_id, "pure-node")
        admission = RunStartAdmissionRepository(db)
        admission.reset_prepared_initialization(binding, coordination_token=token)
        with db.engine.connect() as conn:
            assert conn.execute(select(nodes_table)).all() == []
        register_test_node(factory.data_flow, binding.run_id, "pure-node")
        with db.write_connection() as conn:
            conn.execute(
                checkpoints_table.insert().values(
                    checkpoint_id="advanced",
                    run_id=binding.run_id,
                    sequence_number=1,
                    created_at=datetime.now(UTC),
                    upstream_topology_hash="f" * 64,
                    format_version=5,
                )
            )
        with db.engine.connect() as conn:
            nodes_before = conn.execute(select(nodes_table)).all()
            checkpoints_before = conn.execute(select(checkpoints_table)).all()
        with pytest.raises(AuditIntegrityError, match="execution checkpoint"):
            admission.reset_prepared_initialization(binding, coordination_token=token)
        with db.engine.connect() as conn:
            assert conn.execute(select(nodes_table)).all() == nodes_before
            assert conn.execute(select(checkpoints_table)).all() == checkpoints_before


def test_prepared_restart_retains_first_start_secret_accesses(tmp_path: Path) -> None:
    with make_landscape_db() as db:
        factory = make_factory(db)
        binding = RunStartPermitBinding("secret-reset-run", "secret-reset-permit", 1, "9" * 64)
        payload = stage_for_permit(db, root=tmp_path / "payload", permit=binding, policy=WEB_POLICY).admission
        secrets = SecretUseRepository(db)
        resolution_id = secrets.begin(
            SecretAuditActivity("first-web-start", "web_launch", None),
            SecretDeclaration(env_var_name="MODEL_KEY", source="env"),
        )
        secrets.settle_success(resolution_id, source="env", fingerprint=None, resolution_latency_ms=0.0)
        factory.run_lifecycle.begin_run(
            {},
            "v1",
            run_id=binding.run_id,
            run_start_permit=binding,
            payload_admission=payload,
            payload_policy=WEB_POLICY,
            initiated_by_user_id=WEB_POLICY.read_user_id,
            auth_provider_type=WEB_POLICY.read_auth_provider_type,
        )
        token = leader_token_for(db, binding.run_id)
        factory.run_lifecycle.link_secret_occurrence("first-web-start", coordination_token=token)
        with db.engine.connect() as conn:
            before = conn.execute(select(secret_resolutions_table)).all()

        RunStartAdmissionRepository(db).reset_prepared_initialization(binding, coordination_token=token)

        with db.engine.connect() as conn:
            assert conn.execute(select(secret_resolutions_table)).all() == before


def test_changed_policy_and_source_schema_refuse_exact_permit_retry(tmp_path: Path) -> None:
    from tests.unit.core.landscape.test_run_lifecycle_repository import _web_policy_evidence

    with make_landscape_db() as db:
        factory = make_factory(db)
        binding = RunStartPermitBinding("policy-run", "policy-permit", 1, "f" * 64)
        payload = stage_for_permit(db, root=tmp_path / "payload", permit=binding, policy=WEB_POLICY).admission
        policy = _web_policy_evidence()
        factory.run_lifecycle.begin_run(
            {},
            "v1",
            run_id=binding.run_id,
            run_start_permit=binding,
            payload_admission=payload,
            payload_policy=WEB_POLICY,
            initiated_by_user_id=WEB_POLICY.read_user_id,
            auth_provider_type=WEB_POLICY.read_auth_provider_type,
            source_schema_json="original",
            web_plugin_policy_evidence=policy,
        )
        with db.engine.connect() as conn:
            before = conn.execute(select(run_coordination_events_table)).all()
        with pytest.raises(AuditIntegrityError, match="policy evidence"):
            factory.run_lifecycle.begin_run(
                {},
                "v1",
                run_id=binding.run_id,
                run_start_permit=binding,
                payload_admission=payload,
                payload_policy=WEB_POLICY,
                initiated_by_user_id=WEB_POLICY.read_user_id,
                auth_provider_type=WEB_POLICY.read_auth_provider_type,
                source_schema_json="original",
                web_plugin_policy_evidence=replace(policy, decision_codes=("changed",)),
            )
        with pytest.raises(AuditIntegrityError, match="source schema"):
            factory.run_lifecycle.begin_run(
                {},
                "v1",
                run_id=binding.run_id,
                run_start_permit=binding,
                payload_admission=payload,
                payload_policy=WEB_POLICY,
                initiated_by_user_id=WEB_POLICY.read_user_id,
                auth_provider_type=WEB_POLICY.read_auth_provider_type,
                source_schema_json="changed",
                web_plugin_policy_evidence=policy,
            )
        with db.engine.connect() as conn:
            assert conn.execute(select(run_coordination_events_table)).all() == before


@pytest.mark.parametrize("verb", ["run-start-reset-prepared", "run-start-effects"])
def test_stale_leader_cannot_change_start_admission_or_setup(verb: str, tmp_path: Path) -> None:
    import json

    from sqlalchemy import update

    from elspeth.contracts.errors import RunLeadershipLostError
    from elspeth.core.landscape.schema import metadata, run_coordination_table
    from tests.fixtures.landscape import register_test_node

    with make_landscape_db() as db:
        factory = make_factory(db)
        binding = RunStartPermitBinding("stale-admission", "stale-permit", 1, "a" * 64)
        payload = stage_for_permit(db, root=tmp_path / "payload", permit=binding, policy=WEB_POLICY).admission
        factory.run_lifecycle.begin_run(
            {},
            "v1",
            run_id=binding.run_id,
            run_start_permit=binding,
            payload_admission=payload,
            payload_policy=WEB_POLICY,
            initiated_by_user_id=WEB_POLICY.read_user_id,
            auth_provider_type=WEB_POLICY.read_auth_provider_type,
        )
        stale = leader_token_for(db, binding.run_id)
        register_test_node(factory.data_flow, binding.run_id, "preserved-setup")
        # Deterministic takeover seam, matching the shared stale-token suite.
        with db.engine.begin() as connection:
            connection.execute(
                update(run_coordination_table)
                .where(run_coordination_table.c.run_id == binding.run_id)
                .values(leader_epoch=stale.leader_epoch + 1)
            )
        with db.engine.connect() as connection:
            before = {
                table.name: connection.execute(select(table)).all()
                for table in metadata.sorted_tables
                if table is not run_coordination_events_table
            }
            prior_seqs = set(connection.execute(select(run_coordination_events_table.c.seq)).scalars())
        admission = RunStartAdmissionRepository(db)
        with pytest.raises(RunLeadershipLostError) as raised:
            if verb == "run-start-reset-prepared":
                admission.reset_prepared_initialization(binding, coordination_token=stale)
            else:
                admission.mark_executing(binding, coordination_token=stale)
        assert raised.value.verb == verb
        with db.engine.connect() as connection:
            for table in metadata.sorted_tables:
                if table is not run_coordination_events_table:
                    assert connection.execute(select(table)).all() == before[table.name], table.name
            additions = [row for row in connection.execute(select(run_coordination_events_table)).all() if row.seq not in prior_seqs]
        assert len(additions) == 1
        assert additions[0].event_type == "fence_refusal"
        assert json.loads(additions[0].context_json)["verb"] == verb


@pytest.mark.parametrize("owner_status", [status for status in RunStatus if status is not RunStatus.RUNNING])
@pytest.mark.parametrize("owner_ends", ["before_the_cancel", "between_the_read_and_the_takeover"])
def test_cancel_of_a_prepared_run_that_ends_on_its_own_keeps_the_runs_outcome(
    monkeypatch: pytest.MonkeyPatch, owner_status: RunStatus, owner_ends: str, tmp_path: Path
) -> None:
    """A run that ends on its own while a prepared cancel is under way keeps its own outcome.

    The control ends it before the cancel reads the run; the interleave ends it
    after that read and before the takeover. Both must leave the runs row and
    the coordination events exactly as the owner's own completion wrote them.
    """
    with make_landscape_db() as db:
        factory = make_factory(db)
        binding = RunStartPermitBinding("owner-ends-run", "owner-ends-permit", 1, "9" * 64)
        payload = stage_for_permit(db, root=tmp_path / "payload", permit=binding, policy=WEB_POLICY).admission
        factory.run_lifecycle.begin_run(
            {},
            "v1",
            run_id=binding.run_id,
            run_start_permit=binding,
            payload_admission=payload,
            payload_policy=WEB_POLICY,
            initiated_by_user_id=WEB_POLICY.read_user_id,
            auth_provider_type=WEB_POLICY.read_auth_provider_type,
            openrouter_catalog_sha256="a" * 64,
            openrouter_catalog_source="bundled",
        )
        owner = leader_token_for(db, binding.run_id)
        owner_image: dict[str, object] = {}

        def owner_records_its_outcome() -> None:
            factory.run_lifecycle.complete_run(owner_status, coordination_token=owner)
            factory.run_coordination.release_seat(token=owner)
            with db.engine.connect() as conn:
                owner_image["runs"] = conn.execute(select(runs_table)).all()
                owner_image["events"] = conn.execute(select(run_coordination_events_table)).all()

        if owner_ends == "before_the_cancel":
            owner_records_its_outcome()
        else:
            real_acquire = RunCoordinationRepository.acquire_run_leadership

            def owner_ends_before_the_takeover(
                self: RunCoordinationRepository,
                *,
                run_id: str,
                worker_id: str,
                window_seconds: float,
                entry_point: TakeoverEntryPoint,
                payload_binding: PayloadBinding | None = None,
            ) -> CoordinationToken:
                assert payload_binding == payload.binding
                if not owner_image:
                    owner_records_its_outcome()
                return real_acquire(
                    self,
                    run_id=run_id,
                    worker_id=worker_id,
                    window_seconds=window_seconds,
                    entry_point=entry_point,
                    payload_binding=payload_binding,
                )

            monkeypatch.setattr(RunCoordinationRepository, "acquire_run_leadership", owner_ends_before_the_takeover)

        run = factory.run_lifecycle.materialize_cancelled_permit(
            binding,
            {},
            "v1",
            payload_admission=payload,
            initiated_by_user_id=WEB_POLICY.read_user_id,
            auth_provider_type=WEB_POLICY.read_auth_provider_type,
            openrouter_catalog_sha256="a" * 64,
            openrouter_catalog_source="bundled",
        )

        assert owner_image, "the owner's completion never ran"
        assert run.status is owner_status
        with db.engine.connect() as conn:
            assert conn.execute(select(runs_table)).all() == owner_image["runs"]
            assert conn.execute(select(run_coordination_events_table)).all() == owner_image["events"]


def test_cancel_of_a_prepared_run_revived_before_its_reread_defers_without_writing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A resume that revives the run between the cancel's refusal and its re-read wins: the cancel defers.

    The owner ends the run, the cancel's takeover is refused as not running,
    and a real resume takeover revives the run before the cancel re-reads it.
    The cancel re-raises its refusal (a race, not corruption), writes nothing,
    and the run stays running for the next recovery pass.
    """
    from elspeth.contracts.checkpoint import ResumeRefusalCause
    from elspeth.contracts.coordination import mint_worker_id
    from elspeth.core.checkpoint.recovery import NonResumableRunError

    with make_landscape_db() as db:
        factory = make_factory(db)
        binding = RunStartPermitBinding("revived-run", "revived-permit", 1, "8" * 64)
        payload = stage_for_permit(db, root=tmp_path / "payload", permit=binding, policy=WEB_POLICY).admission
        factory.run_lifecycle.begin_run(
            {},
            "v1",
            run_id=binding.run_id,
            run_start_permit=binding,
            payload_admission=payload,
            payload_policy=WEB_POLICY,
            initiated_by_user_id=WEB_POLICY.read_user_id,
            auth_provider_type=WEB_POLICY.read_auth_provider_type,
            openrouter_catalog_sha256="a" * 64,
            openrouter_catalog_source="bundled",
        )
        owner = leader_token_for(db, binding.run_id)
        image: dict[str, object] = {}
        real_acquire = RunCoordinationRepository.acquire_run_leadership

        def owner_ends_then_a_resume_revives(
            self: RunCoordinationRepository,
            *,
            run_id: str,
            worker_id: str,
            window_seconds: float,
            entry_point: TakeoverEntryPoint,
            payload_binding: PayloadBinding | None = None,
        ) -> CoordinationToken:
            assert entry_point == "cancel-prepared"
            assert payload_binding == payload.binding
            factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=owner)
            factory.run_coordination.release_seat(token=owner)
            try:
                return real_acquire(
                    self,
                    run_id=run_id,
                    worker_id=worker_id,
                    window_seconds=window_seconds,
                    entry_point=entry_point,
                    payload_binding=payload_binding,
                )
            finally:
                real_acquire(
                    self,
                    run_id=run_id,
                    worker_id=mint_worker_id(run_id),
                    window_seconds=window_seconds,
                    entry_point="resume",
                    payload_binding=payload.binding,
                )
                with db.engine.connect() as conn:
                    image["runs"] = conn.execute(select(runs_table)).all()
                    image["events"] = conn.execute(select(run_coordination_events_table)).all()

        monkeypatch.setattr(RunCoordinationRepository, "acquire_run_leadership", owner_ends_then_a_resume_revives)

        with pytest.raises(NonResumableRunError) as refused:
            factory.run_lifecycle.materialize_cancelled_permit(
                binding,
                {},
                "v1",
                payload_admission=payload,
                initiated_by_user_id=WEB_POLICY.read_user_id,
                auth_provider_type=WEB_POLICY.read_auth_provider_type,
                openrouter_catalog_sha256="a" * 64,
                openrouter_catalog_source="bundled",
            )

        assert refused.value.cause is ResumeRefusalCause.RUN_NOT_RUNNING
        assert image, "the revival never ran"
        with db.engine.connect() as conn:
            assert conn.execute(select(runs_table)).all() == image["runs"]
            assert conn.execute(select(run_coordination_events_table)).all() == image["events"]
            assert conn.execute(select(runs_table.c.status)).scalar_one() == RunStatus.RUNNING.value
