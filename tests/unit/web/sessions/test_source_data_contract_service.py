"""Service round trip for the source_data_contract acknowledgement flow.

Pins the writer boundary (server-computed draft, planner field lists
structurally impossible) and the resolve arm (stamps EXACTLY the backtraced
demand set into ``schema.guaranteed_fields``, upserts the resolved
requirement with the versioned semantic artifact hash) — elspeth-da68332faf work
item 2.

Fixture pattern mirrors ``test_interpretation_events_service.py``: in-memory
SQLite engine + ``SessionServiceImpl``; states are seeded with a real
uploaded-style csv source (path on disk, no ``source_authoring``) and an llm
consumer whose ``required_input_fields`` is the demand.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from sqlalchemy import insert
from sqlalchemy.pool import StaticPool

from elspeth.contracts.composer_interpretation import (
    InterpretationChoice,
    InterpretationKind,
    InterpretationSurfaceOrigin,
)
from elspeth.web.composer.source_demand import (
    SOURCE_DATA_CONTRACT_USER_TERM,
    build_source_data_contract_draft,
    source_data_contract_artifact_hash,
)
from elspeth.web.composer.state import CompositionState, NodeSpec, PipelineMetadata, SourceSpec
from elspeth.web.interpretation_state import INTERPRETATION_REQUIREMENTS_KEY
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import interpretation_events_table, sessions_table
from elspeth.web.sessions.pending_interpretation import _resolve_source_data_contract
from elspeth.web.sessions.protocol import (
    CompositionStateData,
    CompositionStateRecord,
    InterpretationResolveError,
)
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.identities import ensure_test_identity
from tests.helpers.session_fences import seed_live_compose_context
from tests.unit.web.sessions.session_test_authority import FencedSessionServiceHarness


@pytest.fixture
def engine():
    eng = create_session_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    initialize_session_schema(eng)
    with eng.begin() as conn:
        ensure_test_identity(conn, identity_id="alice")
    return eng


@pytest.fixture
def service(engine) -> SessionServiceImpl:
    return FencedSessionServiceHarness(
        engine,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test"),
    )


def _uploaded_state_dict(csv_path: str, *, required: list[str]) -> dict[str, Any]:
    state = CompositionState(
        source=None,
        sources={
            "source": SourceSpec(
                plugin="csv",
                on_success="source",
                options={"path": csv_path},
                on_validation_failure="discard",
            )
        },
        nodes=(
            NodeSpec(
                id="rate",
                node_type="transform",
                plugin="llm",
                input="source",
                on_success="rated",
                on_error="discard",
                options={
                    "prompt_template": "Rate {{ row.colour }}",
                    "model": "gpt-test",
                    "schema": {"mode": "observed"},
                    "required_input_fields": required,
                },
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
        ),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(name="Data contract test", description=""),
        version=1,
    )
    return state.to_dict()


async def _seed_state(
    service: SessionServiceImpl,
    *,
    session_id: UUID,
    csv_path: str,
    required: list[str],
) -> CompositionStateRecord:
    with service._engine.begin() as conn:
        conn.execute(
            insert(sessions_table).values(
                id=str(session_id),
                user_id="alice",
                auth_provider_type="local",
                title="Data contract test",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )
    state_dict = _uploaded_state_dict(csv_path, required=required)
    return await service.save_composition_state(
        session_id,
        CompositionStateData(
            sources=state_dict["sources"],
            nodes=state_dict["nodes"],
            metadata_={"name": "Data contract test", "description": ""},
            is_valid=False,
        ),
        provenance="tool_call",
    )


def _server_draft(csv_header: tuple[str, ...] | None, demand: list[str]) -> str:
    return build_source_data_contract_draft(demand, csv_header)


async def _create_contract_event(
    service: SessionServiceImpl,
    *,
    session_id: UUID,
    state: CompositionStateRecord,
    llm_draft: str,
):
    return (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=state.id,
            affected_node_id="source",
            tool_call_id="call_data_contract",
            user_term=SOURCE_DATA_CONTRACT_USER_TERM,
            kind=InterpretationKind.SOURCE_DATA_CONTRACT,
            llm_draft=llm_draft,
            model_identifier="anthropic/test-model",
            model_version="1",
            provider="anthropic",
            composer_skill_hash="0" * 64,
        )
    ).event


@pytest.mark.asyncio
async def test_round_trip_stamps_exactly_the_demand_set(service, tmp_path: Path) -> None:
    csv_path = tmp_path / "upload.csv"
    csv_path.write_text("colour,extra\nred,1\n", encoding="utf-8")
    sid = uuid4()
    state = await _seed_state(service, session_id=sid, csv_path=str(csv_path), required=["colour"])

    draft = _server_draft(("colour", "extra"), ["colour"])
    event = await _create_contract_event(service, session_id=sid, state=state, llm_draft=draft)
    assert event.choice is InterpretationChoice.PENDING
    assert event.kind is InterpretationKind.SOURCE_DATA_CONTRACT

    resolved_event, new_state = await service.resolve_interpretation_event(
        session_id=sid,
        event_id=event.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="alice",
    )
    assert resolved_event.choice is InterpretationChoice.ACCEPTED_AS_DRAFTED

    patched = state_from_record(new_state)
    source_options = patched.sources["source"].options
    # Stamp is EXACTLY the demand set — never the full sample header.
    assert list(source_options["schema"]["guaranteed_fields"]) == ["colour"]
    assert source_options["schema"]["mode"] == "observed"
    rows = source_options[INTERPRETATION_REQUIREMENTS_KEY]
    assert len(rows) == 1
    row = dict(rows[0])
    assert row["kind"] == InterpretationKind.SOURCE_DATA_CONTRACT.value
    assert row["status"] == "resolved"
    assert row["event_id"] == str(event.id)
    assert row["accepted_artifact_hash"] == source_data_contract_artifact_hash(["colour"])
    # accepted_value round-trips the acknowledged field set for the re-open check.
    from elspeth.web.composer.source_demand import parse_source_data_contract_accepted_fields

    assert parse_source_data_contract_accepted_fields(row["accepted_value"]) == ("colour",)
    assert json.loads(row["accepted_value"])["contract_version"] == 3


def test_resolution_replaces_the_contract_row_and_keeps_its_identity_and_neighbours() -> None:
    def pending(row_id: str, kind: InterpretationKind, term: str) -> dict[str, Any]:
        return {
            "id": row_id,
            "kind": kind.value,
            "user_term": term,
            "status": "pending",
            "draft": "old draft",
            "event_id": None,
            "accepted_value": None,
            "accepted_artifact_hash": None,
            "resolved_prompt_template_hash": None,
            "display_title": f"Title of {row_id}",
        }

    before = pending("before", InterpretationKind.VAGUE_TERM, "recent")
    after = pending("after", InterpretationKind.VAGUE_TERM, "large")
    state_dict = _uploaded_state_dict("upload.csv", required=["colour"])
    state_dict["sources"]["source"]["options"] = {
        **state_dict["sources"]["source"]["options"],
        INTERPRETATION_REQUIREMENTS_KEY: [
            before,
            pending("chosen-id", InterpretationKind.SOURCE_DATA_CONTRACT, SOURCE_DATA_CONTRACT_USER_TERM),
            after,
        ],
    }
    record = CompositionStateRecord(
        id=uuid4(),
        session_id=uuid4(),
        version=1,
        sources=state_dict["sources"],
        nodes=state_dict["nodes"],
        edges=None,
        outputs=None,
        metadata_=state_dict["metadata"],
        is_valid=False,
        validation_errors=None,
        created_at=datetime.now(UTC),
        derived_from_state_id=None,
    )
    draft = _server_draft(("colour",), ["colour"])

    sources, _nodes, _prompt_hash = _resolve_source_data_contract(
        record,
        settled_by_opt_out=False,
        event_id="review-one",
        affected_node_id="source",
        user_term=SOURCE_DATA_CONTRACT_USER_TERM,
        llm_draft=draft,
        accepted_value=draft,
    )

    resolved = {
        "id": "chosen-id",
        "kind": InterpretationKind.SOURCE_DATA_CONTRACT.value,
        "user_term": SOURCE_DATA_CONTRACT_USER_TERM,
        "status": "resolved",
        "draft": draft,
        "event_id": "review-one",
        "accepted_value": draft,
        "accepted_artifact_hash": source_data_contract_artifact_hash(["colour"]),
        "resolved_prompt_template_hash": None,
        "settled_by_opt_out": False,
        "display_title": "Title of chosen-id",
    }
    assert json.dumps(sources["source"]["options"][INTERPRETATION_REQUIREMENTS_KEY]) == json.dumps([before, resolved, after])


@pytest.mark.asyncio
async def test_writer_boundary_rejects_planner_supplied_field_list(service, tmp_path: Path) -> None:
    csv_path = tmp_path / "upload.csv"
    csv_path.write_text("colour,extra\nred,1\n", encoding="utf-8")
    sid = uuid4()
    state = await _seed_state(service, session_id=sid, csv_path=str(csv_path), required=["colour"])

    forged = _server_draft(("colour", "extra"), ["colour", "extra"])  # planner tries the full header
    with pytest.raises(InterpretationResolveError):
        await _create_contract_event(service, session_id=sid, state=state, llm_draft=forged)


@pytest.mark.asyncio
async def test_writer_boundary_rejects_composer_authored_source(service, tmp_path: Path) -> None:
    csv_path = tmp_path / "generated.csv"
    csv_path.write_text("colour\nred\n", encoding="utf-8")
    sid = uuid4()
    state_dict = _uploaded_state_dict(str(csv_path), required=["colour"])
    source_options = dict(state_dict["sources"]["source"]["options"])
    source_options["source_authoring"] = {
        "modality": "llm_generated",
        "content_hash": "0" * 64,
        "review_event_id": None,
        "resolved_kind": None,
    }
    state_dict["sources"]["source"]["options"] = source_options
    with service._engine.begin() as conn:
        conn.execute(
            insert(sessions_table).values(
                id=str(sid),
                user_id="alice",
                auth_provider_type="local",
                title="Data contract test",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )
    state = await service.save_composition_state(
        sid,
        CompositionStateData(
            sources=state_dict["sources"],
            nodes=state_dict["nodes"],
            metadata_={"name": "Data contract test", "description": ""},
            is_valid=False,
        ),
        provenance="tool_call",
    )
    draft = _server_draft(("colour",), ["colour"])
    with pytest.raises(InterpretationResolveError):
        await _create_contract_event(service, session_id=sid, state=state, llm_draft=draft)


@pytest.mark.asyncio
async def test_writer_boundary_rejects_no_demand(service, tmp_path: Path) -> None:
    csv_path = tmp_path / "upload.csv"
    csv_path.write_text("colour\nred\n", encoding="utf-8")
    sid = uuid4()
    state = await _seed_state(service, session_id=sid, csv_path=str(csv_path), required=[])
    draft = _server_draft(("colour",), [])
    with pytest.raises(InterpretationResolveError):
        await _create_contract_event(service, session_id=sid, state=state, llm_draft=draft)


@pytest.mark.asyncio
async def test_demand_drift_between_surface_and_resolve_is_refused(service, tmp_path: Path) -> None:
    """A card acknowledges the demand THE USER SAW. If the graph's demand
    changes between surfacing and resolve, the live identity no longer
    matches the surfacing identity and the resolve is refused — the card
    must be re-requested against the new demand."""
    csv_path = tmp_path / "upload.csv"
    csv_path.write_text("colour,size\nred,10\n", encoding="utf-8")
    sid = uuid4()
    state = await _seed_state(service, session_id=sid, csv_path=str(csv_path), required=["colour"])
    draft = _server_draft(("colour", "size"), ["colour"])
    event = await _create_contract_event(service, session_id=sid, state=state, llm_draft=draft)

    # The demand grows after the card was surfaced.
    new_state_dict = _uploaded_state_dict(str(csv_path), required=["colour", "size"])
    await service.save_composition_state(
        sid,
        CompositionStateData(
            sources=new_state_dict["sources"],
            nodes=new_state_dict["nodes"],
            metadata_={"name": "Data contract test", "description": ""},
            is_valid=False,
        ),
        provenance="tool_call",
    )

    with pytest.raises(InterpretationResolveError):
        await service.resolve_interpretation_event(
            session_id=sid,
            event_id=event.id,
            choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
            amended_value=None,
            actor="alice",
        )


@pytest.mark.asyncio
async def test_settlement_surfacer_mints_the_card_for_a_blocked_uploaded_source(service, tmp_path: Path) -> None:
    """The ordinary settlement surfacer mints a data-contract review card
    from the server-computed draft, without a planner tool call."""
    from elspeth.web.composer.interpretation_surfacing import surface_pending_interpretation_reviews_for_state
    from elspeth.web.interpretation_state import BACKEND_AUTO_SURFACE_TOOL_CALL_PREFIX

    csv_path = tmp_path / "upload.csv"
    csv_path.write_text("colour,extra\nred,1\n", encoding="utf-8")
    sid = uuid4()
    state = await _seed_state(service, session_id=sid, csv_path=str(csv_path), required=["colour"])

    await surface_pending_interpretation_reviews_for_state(
        state_from_record(state),
        sessions_service=service,
        session_id=str(sid),
        session_operation_context=seed_live_compose_context(service._engine, sid),
        current_state_id=str(state.id),
        surface_origin=InterpretationSurfaceOrigin.COMPOSER_LLM,
        model_identifier="anthropic/test-model",
        model_version="1",
        provider="anthropic",
        composer_skill_hash="0" * 64,
    )

    events = await service.list_interpretation_events(sid, status="all")
    contract_events = [event for event in events if event.kind is InterpretationKind.SOURCE_DATA_CONTRACT]
    assert len(contract_events) == 1
    event = contract_events[0]
    assert event.choice is InterpretationChoice.PENDING
    assert event.affected_node_id == "source"
    assert (event.tool_call_id or "").startswith(BACKEND_AUTO_SURFACE_TOOL_CALL_PREFIX)
    assert event.llm_draft == _server_draft(("colour", "extra"), ["colour"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "only_missing_evidence",
    (False, True),
    ids=("normal-settlement", "repair-backstop"),
)
async def test_settlement_surfacer_rejects_a_pending_legacy_v1_card(
    service,
    tmp_path: Path,
    only_missing_evidence: bool,
) -> None:
    """A retired persisted contract fails closed without migrating audit rows."""
    from elspeth.contracts.errors import AuditIntegrityError
    from elspeth.web.composer.interpretation_surfacing import surface_pending_interpretation_reviews_for_state

    csv_path = tmp_path / "upload.csv"
    csv_path.write_text("colour,extra\nred,1\n", encoding="utf-8")
    sid = uuid4()
    state = await _seed_state(service, session_id=sid, csv_path=str(csv_path), required=["colour"])
    legacy_draft = json.dumps(
        {
            "contract_version": 1,
            "kind": SOURCE_DATA_CONTRACT_USER_TERM,
            "demanded_fields": ["colour"],
            "sample_header": ["colour", "extra"],
            "missing_from_sample": [],
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    legacy_event_id = uuid4()
    with service._engine.begin() as conn:
        conn.execute(
            insert(interpretation_events_table).values(
                id=str(legacy_event_id),
                session_id=str(sid),
                composition_state_id=str(state.id),
                affected_node_id="source",
                tool_call_id="legacy-v1-card",
                user_term=SOURCE_DATA_CONTRACT_USER_TERM,
                kind=InterpretationKind.SOURCE_DATA_CONTRACT.value,
                llm_draft=legacy_draft,
                accepted_value=None,
                choice=InterpretationChoice.PENDING.value,
                created_at=datetime.now(UTC),
                resolved_at=None,
                actor="composer-llm",
                model_identifier="anthropic/test-model",
                model_version="1",
                provider="anthropic",
                composer_skill_hash="0" * 64,
                arguments_hash=None,
                hash_domain_version=None,
                interpretation_source="user_approved",
                surface_origin="composer_llm",
            )
        )

    with pytest.raises(AuditIntegrityError):
        await service.resolve_interpretation_event(
            session_id=sid,
            event_id=legacy_event_id,
            choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
            amended_value=None,
            actor="alice",
        )

    with pytest.raises(AuditIntegrityError):
        await surface_pending_interpretation_reviews_for_state(
            state_from_record(state),
            sessions_service=service,
            session_id=str(sid),
            session_operation_context=seed_live_compose_context(service._engine, sid),
            current_state_id=str(state.id),
            surface_origin=InterpretationSurfaceOrigin.COMPOSER_LLM,
            model_identifier="anthropic/test-model",
            model_version="1",
            provider="anthropic",
            composer_skill_hash="0" * 64,
            only_missing_evidence=only_missing_evidence,
        )

    events = [
        event
        for event in await service.list_interpretation_events(sid, status="all")
        if event.kind is InterpretationKind.SOURCE_DATA_CONTRACT
    ]
    assert [(event.id, event.choice, event.llm_draft) for event in events] == [
        (legacy_event_id, InterpretationChoice.PENDING, legacy_draft)
    ]
    assert (await service.get_current_state(sid)).id == state.id


@pytest.mark.asyncio
async def test_settlement_surfacer_skips_card_ineligible_sources(service, tmp_path: Path) -> None:
    """Composer-authored bound content never gets a data-contract card from
    the surfacer (the invented_source flow owns it), and neither does a
    source the pipeline demands nothing from."""
    from elspeth.web.composer.interpretation_surfacing import _backend_surface_args_for_site
    from elspeth.web.interpretation_state import InterpretationReviewSite

    csv_path = tmp_path / "generated.csv"
    csv_path.write_text("colour\nred\n", encoding="utf-8")
    state_dict = _uploaded_state_dict(str(csv_path), required=["colour"])
    source_options = dict(state_dict["sources"]["source"]["options"])
    source_options["source_authoring"] = {
        "modality": "llm_generated",
        "content_hash": "0" * 64,
        "review_event_id": None,
        "resolved_kind": None,
    }
    state_dict["sources"]["source"]["options"] = source_options
    from elspeth.web.composer.state import CompositionState

    authored_state = CompositionState.from_dict(state_dict)
    site = InterpretationReviewSite(
        component_id="source",
        component_type="source",
        user_term=SOURCE_DATA_CONTRACT_USER_TERM,
        kind=InterpretationKind.SOURCE_DATA_CONTRACT,
    )
    assert _backend_surface_args_for_site(authored_state, site) is None

    no_demand_state = CompositionState.from_dict(_uploaded_state_dict(str(csv_path), required=[]))
    assert _backend_surface_args_for_site(no_demand_state, site) is None


def _stamped_state_dict(csv_path: str, *, required: list[str], guaranteed: list[str]) -> dict[str, Any]:
    """The planner-stamp shape from the elspeth-d73139155a repro: the source
    carries an observed-mode guarantee covering the whole demand, so
    ``backtraced_source_demand`` collapses to ``()`` and the review site dies."""
    state_dict = _uploaded_state_dict(csv_path, required=required)
    source_options = dict(state_dict["sources"]["source"]["options"])
    source_options["schema"] = {"mode": "observed", "guaranteed_fields": guaranteed}
    state_dict["sources"]["source"]["options"] = source_options
    return state_dict


@pytest.mark.asyncio
async def test_state_commit_supersedes_pending_card_when_demand_collapses(service, tmp_path: Path) -> None:
    """The zombie-card lifecycle fix (elspeth-d73139155a): a commit that
    extinguishes the review site terminally retires the persisted PENDING
    row as SUPERSEDED in the same transaction — the card leaves the pending
    list (ungating Run) instead of rejecting Acknowledge with an
    unactionable drift error forever."""
    csv_path = tmp_path / "upload.csv"
    csv_path.write_text("colour,extra\nred,1\n", encoding="utf-8")
    sid = uuid4()
    state = await _seed_state(service, session_id=sid, csv_path=str(csv_path), required=["colour"])
    draft = _server_draft(("colour", "extra"), ["colour"])
    event = await _create_contract_event(service, session_id=sid, state=state, llm_draft=draft)
    assert event.choice is InterpretationChoice.PENDING

    stamped = _stamped_state_dict(str(csv_path), required=["colour"], guaranteed=["colour"])
    await service.save_composition_state(
        sid,
        CompositionStateData(
            sources=stamped["sources"],
            nodes=stamped["nodes"],
            metadata_={"name": "Data contract test", "description": ""},
            is_valid=True,
        ),
        provenance="tool_call",
    )

    events = [
        row for row in await service.list_interpretation_events(sid, status="all") if row.kind is InterpretationKind.SOURCE_DATA_CONTRACT
    ]
    assert [row.choice for row in events] == [InterpretationChoice.SUPERSEDED]
    assert events[0].resolved_at is not None
    assert events[0].accepted_value is None
    pending = await service.list_interpretation_events(sid, status="pending")
    assert pending == []
    # A racing Acknowledge degrades to the ordinary already-resolved
    # refusal, not the eternal drift error.
    with pytest.raises(InterpretationResolveError):
        await service.resolve_interpretation_event(
            session_id=sid,
            event_id=event.id,
            choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
            amended_value=None,
            actor="alice",
        )


@pytest.mark.asyncio
async def test_state_commit_keeps_pending_card_when_demand_changes_but_survives(service, tmp_path: Path) -> None:
    """The sweep predicate is site DEATH, never site drift: a demand that
    changes but still exists leaves the card pending — the surfacing dedup
    path owns that reconciliation (abandon + fresh card)."""
    csv_path = tmp_path / "upload.csv"
    csv_path.write_text("colour,size\nred,10\n", encoding="utf-8")
    sid = uuid4()
    state = await _seed_state(service, session_id=sid, csv_path=str(csv_path), required=["colour"])
    draft = _server_draft(("colour", "size"), ["colour"])
    event = await _create_contract_event(service, session_id=sid, state=state, llm_draft=draft)

    grown = _uploaded_state_dict(str(csv_path), required=["colour", "size"])
    await service.save_composition_state(
        sid,
        CompositionStateData(
            sources=grown["sources"],
            nodes=grown["nodes"],
            metadata_={"name": "Data contract test", "description": ""},
            is_valid=False,
        ),
        provenance="tool_call",
    )

    pending = await service.list_interpretation_events(sid, status="pending")
    assert [row.id for row in pending] == [event.id]
    assert pending[0].choice is InterpretationChoice.PENDING


@pytest.mark.asyncio
async def test_stale_surfacer_returns_superseded_row_after_sweep(service, tmp_path: Path) -> None:
    """A delayed surfacer holding a pre-collapse projection must not turn a
    successful state commit into an error once the sweep has already retired
    the site's card — it receives the terminal row, mirroring the abandon
    fallback for the un-swept race."""
    csv_path = tmp_path / "upload.csv"
    csv_path.write_text("colour,extra\nred,1\n", encoding="utf-8")
    sid = uuid4()
    state = await _seed_state(service, session_id=sid, csv_path=str(csv_path), required=["colour"])
    draft = _server_draft(("colour", "extra"), ["colour"])
    await _create_contract_event(service, session_id=sid, state=state, llm_draft=draft)

    stamped = _stamped_state_dict(str(csv_path), required=["colour"], guaranteed=["colour"])
    await service.save_composition_state(
        sid,
        CompositionStateData(
            sources=stamped["sources"],
            nodes=stamped["nodes"],
            metadata_={"name": "Data contract test", "description": ""},
            is_valid=True,
        ),
        provenance="tool_call",
    )

    stale_result = await _create_contract_event(service, session_id=sid, state=state, llm_draft=draft)
    assert stale_result.choice is InterpretationChoice.SUPERSEDED
    pending = await service.list_interpretation_events(sid, status="pending")
    assert pending == []


@pytest.mark.asyncio
async def test_amended_resolution_is_refused(service, tmp_path: Path) -> None:
    csv_path = tmp_path / "upload.csv"
    csv_path.write_text("colour\nred\n", encoding="utf-8")
    sid = uuid4()
    state = await _seed_state(service, session_id=sid, csv_path=str(csv_path), required=["colour"])
    draft = _server_draft(("colour",), ["colour"])
    event = await _create_contract_event(service, session_id=sid, state=state, llm_draft=draft)
    with pytest.raises(InterpretationResolveError):
        await service.resolve_interpretation_event(
            session_id=sid,
            event_id=event.id,
            choice=InterpretationChoice.AMENDED,
            amended_value="colour, extra",
            actor="alice",
        )
