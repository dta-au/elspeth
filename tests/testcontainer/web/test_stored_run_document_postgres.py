"""PostgreSQL gives the stored run document back as it was written, order included."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from sqlalchemy import text
from tests.fixtures.identities import ensure_test_identity, grant_test_pipeline_user
from tests.helpers.declared_order import OTHER_SCRIPTS, lost_orders, reversed_names
from tests.helpers.postgres_target import postgres_test_target
from tests.helpers.secret_audit import recorded_secret_accesses
from tests.integration.web.conftest import _save_composition_state_with_compose_authority
from tests.testcontainer.web.test_cross_process_run_reconciliation_postgres import _service

from elspeth.web.composer.yaml_generator import generate_yaml
from elspeth.web.coordination.contracts import SessionOperationKind
from elspeth.web.execution.envelope import ExecutionEnvelope, build_run_execution_input, capture_execution_envelope
from elspeth.web.execution.protocol import FrozenRunSettings
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot, PluginId
from elspeth.web.secrets.wiring_policy import EMPTY_SECRET_WIRING_POLICY
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.protocol import CompositionStateData
from elspeth.web.sessions.schema import initialize_session_schema

pytestmark = pytest.mark.testcontainer

_SNAPSHOT = PluginAvailabilitySnapshot.create(
    policy_hash="b" * 64,
    principal_scope="local:alice",
    available=frozenset({PluginId("source", "csv")}),
    unavailable=(),
    selected=(),
    usable_profile_aliases=(),
    selected_profile_aliases=(),
    binding_generation_fingerprint="c" * 64,
)


@pytest.fixture
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as url:
        yield url


def test_the_run_document_comes_back_with_its_order_and_its_digest(postgres_url: str, tmp_path: Path) -> None:
    declared = yaml.safe_load(generate_yaml(reversed_names(tmp_path, tmp_path)))
    for source in declared["sources"].values():
        del source["options"]["path"]  # no input file is kept here; only the document is under test
    frozen = FrozenRunSettings(_SNAPSHOT, declared, declared, None)
    with recorded_secret_accesses("web_launch") as recorder:
        envelope = capture_execution_envelope(
            frozen,
            user_id="alice",
            auth_provider_type="local",
            resolver=None,
            implementation_fingerprint="d" * 64,
            deployment_generation="image-1",
            secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
            secret_recorder=recorder,
        )
    admitted = build_run_execution_input(envelope, frozen, "d" * 64, "image-1", ())

    engine = create_session_engine(postgres_url)
    try:
        initialize_session_schema(engine)
        with engine.begin() as connection:
            ensure_test_identity(connection, identity_id="alice")
            grant_test_pipeline_user(connection, identity_id="alice")
        owner = f"starts-{uuid4()}"
        sessions = _service(engine, owner)
        authority = sessions.session_operation_authority

        async def start_and_read_back() -> None:
            session = await sessions.create_session("alice", "stored run document", "local")
            state = await _save_composition_state_with_compose_authority(
                sessions, session.id, CompositionStateData(is_valid=True), provenance="session_seed"
            )
            execute = authority.acquire(
                session_id=session.id, operation_kind=SessionOperationKind.EXECUTE, owner_instance_id=owner, lease_seconds=120
            )
            run = await sessions.create_run(session.id, state.id, session_operation_context=execute, execution_input=admitted)
            assert await sessions.get_run_execution_input(run.id) == admitted
            assert ExecutionEnvelope(admitted.envelope_json).digest == admitted.canonical_input_digest
            assert OTHER_SCRIPTS in admitted.envelope_json
            assert hashlib.sha256(admitted.envelope_json.encode("utf-8")).hexdigest() == admitted.canonical_input_digest
            with engine.connect() as connection:
                column = connection.execute(
                    text("SELECT envelope::text FROM run_execution_inputs WHERE run_id = :run_id"), {"run_id": str(run.id)}
                ).scalar_one()
            assert lost_orders(declared, json.loads(column)["executable_config"]) == []
            assert lost_orders(declared, json.loads(column)["audit_safe_config"]) == []

        asyncio.run(start_and_read_back())
    finally:
        engine.dispose()
