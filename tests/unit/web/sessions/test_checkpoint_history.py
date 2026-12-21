"""Recovered history keeps each damaged version at its original position."""

from pathlib import Path
from uuid import uuid4

import pytest

from elspeth.web.sessions.protocol import CompositionStateData
from tests.helpers.earlier_release_reviews import earlier_release_state_dict
from tests.unit.web.sessions.test_revert_checkpoint_recovery import _damage, _history, _seed
from tests.unit.web.sessions.test_routes import _close_app_session_engines as _close_app_session_engines
from tests.unit.web.sessions.test_routes import _save_test_composition_state

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    "damage",
    ["invalid-json", "bad-envelope", "bad-composer-meta", "bad-gates", "missing-metadata", "dangling-edge"],
)
async def test_history_after_revert_isolates_unavailable_version(tmp_path: Path, damage: str) -> None:
    client, service, target, head = await _seed(tmp_path)
    state = f"/api/sessions/{head.session_id}/state"
    clean = client.get(f"{state}/versions")
    assert clean.status_code == 200, clean.text
    earlier, later = clean.json()
    assert earlier["id"] == str(target.id)
    assert earlier["is_milestone"] is False
    assert later["metadata"]["name"] == "Later"
    _damage(service, head.id, damage)
    original = _history(service)
    restored = client.post(f"{state}/revert", json={"operation_id": str(uuid4()), "state_id": str(target.id)})
    assert restored.status_code == 200, restored.text
    assert restored.json()["version"] == 3
    assert restored.json()["derived_from_state_id"] == str(target.id)
    assert "is_milestone" not in restored.json()
    assert "error_type" not in restored.json()
    after_revert = _history(service)
    assert after_revert[:-1] == original

    history = client.get(f"{state}/versions")
    assert history.status_code == 200, history.text
    unavailable = {
        "id": str(head.id),
        "session_id": str(head.session_id),
        "version": head.version,
        "created_at": later["created_at"],
        "error_type": "composition_state_unavailable",
    }
    assert history.json() == [earlier, unavailable, {**restored.json(), "is_milestone": False}]
    assert client.get(f"{state}/versions?offset=1&limit=1").json() == [unavailable]
    assert client.get(f"{state}/versions?offset=2&limit=1").json() == history.json()[2:]
    assert _history(service) == after_revert


async def test_history_after_empty_reset_keeps_multiple_unavailable_versions(tmp_path: Path) -> None:
    client, service, target, head = await _seed(tmp_path)
    state = f"/api/sessions/{head.session_id}/state"
    clean = client.get(f"{state}/versions").json()
    _damage(service, target.id, "bad-envelope")
    _damage(service, head.id, "invalid-json")
    restored = client.post(f"{state}/revert", json={"operation_id": str(uuid4()), "state_id": "empty"})
    assert restored.status_code == 200, restored.text
    history = client.get(f"{state}/versions")
    assert history.status_code == 200, history.text
    assert history.json()[:-1] == [
        {**{key: row[key] for key in ("id", "session_id", "version", "created_at")}, "error_type": "composition_state_unavailable"}
        for row in clean
    ]
    assert history.json()[-1] == {**restored.json(), "is_milestone": False}


@pytest.mark.parametrize("damaged", [False, True])
async def test_history_distinguishes_earlier_release_from_corruption(tmp_path: Path, damaged: bool) -> None:
    client, service, target, head = await _seed(tmp_path)
    data = earlier_release_state_dict()
    prior_release = await _save_test_composition_state(
        service,
        head.session_id,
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
    if damaged:
        _damage(service, prior_release.id, "missing-metadata")
    history = client.get(f"/api/sessions/{head.session_id}/state/versions")
    assert history.status_code == 200, history.text
    first, second, refused = history.json()
    assert (first["id"], second["id"]) == (str(target.id), str(head.id))
    assert refused["id"] == str(prior_release.id)
    assert refused["error_type"] == ("composition_state_unavailable" if damaged else "session_conversation_earlier_release")
    assert set(refused) == {"id", "session_id", "version", "created_at", "error_type"}
