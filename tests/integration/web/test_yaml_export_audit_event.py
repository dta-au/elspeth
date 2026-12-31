"""Integration test for the Phase 6A B3 audit-event side effect on YAML export.

Phase 6A Task 7 (UX redesign 2026-05). The pre-existing
``GET /api/sessions/{session_id}/state/yaml`` route gains a Tier-1 audit
write to ``composer_completion_events_table`` with ``event_type='export_yaml'``.
Sync, crash-on-failure per the audit primacy rule (``logging-telemetry-policy``
skill §Logging Policy) — no telemetry-class exemption.
"""

from __future__ import annotations

from uuid import UUID

from fastapi.testclient import TestClient
from sqlalchemy import select

from elspeth.web.sessions.models import composer_completion_events_table


def test_yaml_export_records_audit_event(
    audit_readiness_client_with_state: tuple[TestClient, UUID],
) -> None:
    """GET /state/yaml writes an export_yaml row keyed by (session, state, actor)."""
    client, session_id = audit_readiness_client_with_state
    response = client.get(f"/api/sessions/{session_id}/state/yaml")
    assert response.status_code == 200, response.text
    assert "yaml" in response.json()
    # Verify the audit row landed.
    engine = client.app.state.session_engine
    with engine.connect() as conn:
        rows = conn.execute(
            select(composer_completion_events_table).where(composer_completion_events_table.c.session_id == str(session_id))
        ).all()
    assert len(rows) == 1
    row = rows[0]
    assert row.event_type == "export_yaml"
    assert row.actor == "alice"
    # composition_state_id is populated (UUID string).
    assert row.composition_state_id is not None
    # payload_digest and expires_at stay NULL for export_yaml.
    assert row.payload_digest is None
    assert row.expires_at is None


def test_yaml_export_appends_audit_row_per_call(
    audit_readiness_client_with_state: tuple[TestClient, UUID],
) -> None:
    """Each export adds a row. Append-only audit — distinct ids, distinct
    created_at timestamps."""
    client, session_id = audit_readiness_client_with_state
    r1 = client.get(f"/api/sessions/{session_id}/state/yaml")
    r2 = client.get(f"/api/sessions/{session_id}/state/yaml")
    assert r1.status_code == 200
    assert r2.status_code == 200
    engine = client.app.state.session_engine
    with engine.connect() as conn:
        rows = conn.execute(
            select(composer_completion_events_table).where(composer_completion_events_table.c.session_id == str(session_id))
        ).all()
    assert len(rows) == 2
    assert all(r.event_type == "export_yaml" for r in rows)
    # Distinct primary keys.
    assert rows[0].id != rows[1].id


def test_yaml_export_of_an_earlier_release_head_answers_the_earlier_release_409_before_any_write(
    audit_readiness_client_with_state: tuple[TestClient, UUID],
) -> None:
    """The head holds a decision review an earlier release wrote, with a term this release does not register.

    Public YAML drops review rows, so exporting would hand the user a document
    without the review. The export is refused as an earlier release's session
    before the YAML is built and before the export row is written.
    """
    import asyncio

    from elspeth.web.sessions.protocol import CompositionStateData
    from tests.helpers.earlier_release_reviews import EARLIER_RELEASE_PUBLIC_DETAIL, earlier_release_state_dict
    from tests.integration.web.conftest import _save_composition_state_with_compose_authority

    client, session_id = audit_readiness_client_with_state
    data = earlier_release_state_dict()
    asyncio.run(
        _save_composition_state_with_compose_authority(
            client.app.state.session_service,
            session_id,
            CompositionStateData(
                sources=data["sources"],
                nodes=data["nodes"],
                edges=data["edges"],
                outputs=data["outputs"],
                metadata_=data["metadata"],
                is_valid=False,
            ),
            provenance="session_seed",
        )
    )

    response = client.get(f"/api/sessions/{session_id}/state/yaml")

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert type(detail.pop("request_id")) is str
    assert detail == EARLIER_RELEASE_PUBLIC_DETAIL
    with client.app.state.session_engine.connect() as conn:
        rows = conn.execute(
            select(composer_completion_events_table).where(composer_completion_events_table.c.session_id == str(session_id))
        ).all()
    assert rows == []
