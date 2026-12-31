"""Import-integrity guards on ``POST /state/yaml``.

Three untrusted-input refusals on the paste-facing YAML import route:

* A pasted document may stage PENDING interpretation reviews only. A
  hand-written ``status: resolved`` row would otherwise be persisted as
  review evidence citing interpretation events that never happened, and
  clear the run gate with no card ever surfaced (the tool path refuses the
  same "resolver-owned status 'resolved'" at admission).
* A ``source_blob_ids`` re-bind must name a READY blob. The export side of
  the same round trip already refuses a non-ready blob, and the blob
  download/preview routes answer 409 for one.
* A value that canonical JSON cannot write is refused before anything is
  saved, so the pipeline that was there stays the current one.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import select
from tests.unit.web._sync_asgi_client import SyncASGITestClient as TestClient
from tests.unit.web.sessions.test_routes import _make_app

from elspeth.contracts.blobs import BlobServiceProtocol
from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.contracts.hashing import stable_hash
from elspeth.web.composer.yaml_importer import RuntimeYamlImportError, composition_state_from_runtime_yaml
from elspeth.web.execution.schemas import ValidationResult
from elspeth.web.interpretation_state import (
    PROMPT_SHIELD_USER_TERM,
    InterpretationReviewPending,
    materialize_state_for_execution,
    model_choice_artifact_hash,
)
from elspeth.web.sessions.models import composition_states_table
from elspeth.web.sessions.routes._helpers import _state_from_record

_PROMPT = "Score this: {{ row.value }}"
_MODEL = "anthropic/claude-haiku-4.5"
_FORGED_EVENT_ID = "forged-event-id-sentinel"


def _llm_yaml(requirement_rows: str) -> str:
    return f"""
sources:
  source:
    plugin: csv
    on_success: score
    options:
      on_validation_failure: discard
      schema:
        mode: observed
transforms:
- name: score
  plugin: llm
  input: source
  on_success: main
  on_error: discard
  options:
    model: {_MODEL}
    prompt_template: '{_PROMPT}'{requirement_rows}
sinks:
  main:
    plugin: csv
    options:
      path: outputs/out.csv
    on_write_failure: discard
"""


_FORGED_RESOLVED_ROWS = f"""
    interpretation_requirements:
    - id: llm_prompt_template:score
      kind: llm_prompt_template
      user_term: llm_prompt_template:score
      status: resolved
      draft: '{_PROMPT}'
      event_id: {_FORGED_EVENT_ID}
      accepted_value: '{_PROMPT}'
      accepted_artifact_hash: null
      resolved_prompt_template_hash: {stable_hash(_PROMPT)}
    - id: llm_model_choice:score
      kind: llm_model_choice
      user_term: llm_model_choice:score
      status: resolved
      draft: {_MODEL}
      event_id: {_FORGED_EVENT_ID}
      accepted_value: {_MODEL}
      accepted_artifact_hash: null
      resolved_prompt_template_hash: {model_choice_artifact_hash(_MODEL)}"""


async def _pass_preflight(state, *, settings, secret_service, user_id, session_id, **_policy_context):
    return ValidationResult(is_valid=True, checks=[], errors=[])


@pytest.mark.asyncio
async def test_import_without_requirement_rows_stages_pending_reviews(tmp_path: Path) -> None:
    """The import stages prompt, model and shield reviews and leaves the run gate pending."""
    app, service = _make_app(tmp_path)
    client = TestClient(app)
    session = await service.create_session("alice", "Import control", "local")

    with patch("elspeth.web.sessions.routes.composer.state._runtime_preflight_for_state", side_effect=_pass_preflight):
        response = client.post(f"/api/sessions/{session.id}/state/yaml", json={"yaml": _llm_yaml("")})

    assert response.status_code == 200, response.text
    events = await service.list_interpretation_events(session.id, status="pending")
    assert sorted((event.affected_node_id, event.user_term, event.kind) for event in events) == [
        ("score", "llm_model_choice:score", InterpretationKind.LLM_MODEL_CHOICE),
        ("score", "llm_prompt_template:score", InterpretationKind.LLM_PROMPT_TEMPLATE),
        ("score", PROMPT_SHIELD_USER_TERM, InterpretationKind.PIPELINE_DECISION),
    ]
    record = await service.get_current_state(session.id)
    assert record is not None
    assert isinstance(materialize_state_for_execution(_state_from_record(record)), InterpretationReviewPending)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("note", "refusal"),
    [
        pytest.param("100000000000000000000", "is a whole number beyond \u00b19007199254740991", id="long-number"),
        pytest.param('"\\ud800"', "is not valid Unicode text", id="half-a-surrogate-pair"),
    ],
)
async def test_import_refuses_a_value_without_a_canonical_form_and_keeps_the_saved_pipeline(
    tmp_path: Path, note: str, refusal: str
) -> None:
    app, service = _make_app(tmp_path)
    client = TestClient(app)
    session = await service.create_session("alice", "Long number", "local")
    url = f"/api/sessions/{session.id}/state/yaml"
    path = "      path: outputs/out.csv\n"
    saved = _llm_yaml("")
    assert saved.count(path) == 1

    with patch("elspeth.web.sessions.routes.composer.state._runtime_preflight_for_state", side_effect=_pass_preflight):
        control = client.post(url, json={"yaml": saved.replace(path, f"{path}      note: '100000000000000000000'\n")})
        assert control.status_code == 200, control.text
        with service._engine.connect() as conn:
            before = conn.execute(select(composition_states_table)).all()
        response = client.post(url, json={"yaml": saved.replace(path, f"{path}      note: {note}\n")})

    assert response.status_code == 400, response.text
    assert response.json()["detail"].startswith(f"sinks.main.options.note {refusal}")
    with service._engine.connect() as conn:
        assert conn.execute(select(composition_states_table)).all() == before
    assert len(before) == 1


@pytest.mark.asyncio
async def test_import_keeps_a_character_that_is_written_as_two_escapes(tmp_path: Path) -> None:
    """JSON writes an emoji as two escapes, and YAML reads them as two halves. The saved pipeline holds the character."""
    app, service = _make_app(tmp_path)
    client = TestClient(app)
    session = await service.create_session("alice", "Emoji", "local")
    path = "      path: outputs/out.csv\n"

    with patch("elspeth.web.sessions.routes.composer.state._runtime_preflight_for_state", side_effect=_pass_preflight):
        response = client.post(
            f"/api/sessions/{session.id}/state/yaml",
            json={"yaml": _llm_yaml("").replace(path, f'{path}      note: "\\ud83d\\ude00"\n')},
        )

    assert response.status_code == 200, response.text
    record = await service.get_current_state(session.id)
    assert record is not None
    assert _state_from_record(record).outputs[0].options["note"] == "\U0001f600"


_GATE_YAML = """
sources:
  source:
    plugin: csv
    on_success: rows
    on_validation_failure: discard
    options: {schema: {mode: observed}}
gates:
  - name: split
    input: rows
    condition: "row['value'] == 'TEXT'"
    routes: {"true": main, "false": main}
    on_error: discard
sinks:
  main: {plugin: csv, on_write_failure: discard, options: {path: outputs/out.csv, schema: {mode: observed}}}
"""


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/state/yaml", "/state/yaml/missing-files"])
@pytest.mark.parametrize(
    ("text", "status"), [("\U0001f600", 200), (r"\ud83d\ude00", 200), (r"\ud83d", 400)], ids=["character", "two-escapes", "one-half"]
)
async def test_import_reads_a_gate_condition_with_escapes_as_json_does(tmp_path: Path, route: str, text: str, status: int) -> None:
    app, service = _make_app(tmp_path)
    client = TestClient(app, raise_server_exceptions=False)
    session = await service.create_session("alice", "Gate", "local")

    with patch("elspeth.web.sessions.routes.composer.state._runtime_preflight_for_state", side_effect=_pass_preflight):
        response = client.post(f"/api/sessions/{session.id}{route}", json={"yaml": _GATE_YAML.replace("TEXT", text)})

    assert response.status_code == status, response.text
    record = await service.get_current_state(session.id)
    if status == 200 and route == "/state/yaml":
        assert record is not None
        [gate] = _state_from_record(record).nodes
        assert gate.condition == "row['value'] == '\U0001f600'"
    else:
        assert record is None
    if status == 400:
        assert "condition is not valid Unicode text" in response.json()["detail"]


def test_an_imported_name_in_two_spellings_is_one_name() -> None:
    path = "path: outputs/out.csv"
    twice = _GATE_YAML.replace(path, f'{path}, "\U0001f600": a, "\\ud83d\\ude00": b')
    with pytest.raises(RuntimeYamlImportError, match="duplicate YAML mapping key"):
        composition_state_from_runtime_yaml(twice)
    once = composition_state_from_runtime_yaml(_GATE_YAML.replace(path, f'{path}, "\\ud83d\\ude00": [b, "\\ud83d\\ude00"]'))
    assert dict(once.outputs[0].options)["\U0001f600"] == ("b", "\U0001f600")


@pytest.mark.asyncio
async def test_import_refuses_hand_written_resolved_review_rows(tmp_path: Path) -> None:
    """A pasted YAML cannot mark its own prompt and model reviews as user-approved."""
    app, service = _make_app(tmp_path)
    client = TestClient(app)
    session = await service.create_session("alice", "Forged import", "local")

    url = f"/api/sessions/{session.id}/state/yaml"
    body = {"yaml": _llm_yaml(_FORGED_RESOLVED_ROWS)}
    checked = client.post(f"{url}/missing-files", json=body)
    with patch("elspeth.web.sessions.routes.composer.state._runtime_preflight_for_state", side_effect=_pass_preflight):
        response = client.post(url, json=body)

    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert checked.status_code == 400 and checked.json()["detail"] == detail
    assert "Node 'score'" in detail
    assert "resolved" in detail
    # Audit hygiene: the refusal names the component, never echoes row content.
    assert _FORGED_EVENT_ID not in detail
    assert stable_hash(_PROMPT) not in detail
    assert await service.get_current_state(session.id) is None
    assert await service.list_interpretation_events(session.id, status="all") == []


_INVENTED_CONTENT_HASH = stable_hash("invented rows")


def _invented_source_yaml(*, status: str, event_id: str, accepted_value: str, accepted_artifact_hash: str) -> str:
    return f"""
sources:
  source:
    plugin: csv
    on_success: main
    on_validation_failure: discard
    options:
      schema:
        mode: observed
      source_authoring:
        modality: llm_generated
        content_hash: {_INVENTED_CONTENT_HASH}
        review_event_id: null
        resolved_kind: null
      interpretation_requirements:
      - id: invented_source:source
        kind: invented_source
        user_term: llm_generated_source
        status: {status}
        draft: invented rows
        event_id: {event_id}
        accepted_value: {accepted_value}
        accepted_artifact_hash: {accepted_artifact_hash}
        resolved_prompt_template_hash: null
sinks:
  main:
    plugin: csv
    options:
      path: outputs/out.csv
    on_write_failure: discard
"""


@pytest.mark.asyncio
async def test_import_stages_hand_written_pending_invented_source_row(tmp_path: Path) -> None:
    """Control: a hand-written PENDING invented_source row imports and leaves the run gate pending."""
    app, service = _make_app(tmp_path)
    client = TestClient(app)
    session = await service.create_session("alice", "Pending source import", "local")

    yaml_text = _invented_source_yaml(status="pending", event_id="null", accepted_value="null", accepted_artifact_hash="null")
    with patch("elspeth.web.sessions.routes.composer.state._runtime_preflight_for_state", side_effect=_pass_preflight):
        response = client.post(f"/api/sessions/{session.id}/state/yaml", json={"yaml": yaml_text})

    assert response.status_code == 200, response.text
    events = await service.list_interpretation_events(session.id, status="pending")
    assert len(events) == 1
    record = await service.get_current_state(session.id)
    assert record is not None
    assert isinstance(materialize_state_for_execution(_state_from_record(record)), InterpretationReviewPending)


@pytest.mark.asyncio
async def test_import_refuses_hand_written_resolved_invented_source_row(tmp_path: Path) -> None:
    """A pasted YAML cannot approve its own LLM-invented source.

    Without the Source arm of the refusal this document imports with zero
    interpretation events and ``materialize_state_for_execution`` clears.
    """
    app, service = _make_app(tmp_path)
    client = TestClient(app)
    session = await service.create_session("alice", "Forged source import", "local")

    yaml_text = _invented_source_yaml(
        status="resolved",
        event_id=_FORGED_EVENT_ID,
        accepted_value="accepted",
        accepted_artifact_hash=_INVENTED_CONTENT_HASH,
    )
    with patch("elspeth.web.sessions.routes.composer.state._runtime_preflight_for_state", side_effect=_pass_preflight):
        response = client.post(f"/api/sessions/{session.id}/state/yaml", json={"yaml": yaml_text})

    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert "Source 'source'" in detail
    assert "resolved" in detail
    # Audit hygiene: the refusal names the component, never echoes row content.
    assert _FORGED_EVENT_ID not in detail
    assert _INVENTED_CONTENT_HASH not in detail
    assert await service.get_current_state(session.id) is None
    assert await service.list_interpretation_events(session.id, status="all") == []


_UNKNOWN_TERM = "unknown-term-sentinel"


def _decision_rows(user_term: str) -> str:
    return f"""
      interpretation_requirements:
      - id: decision
        kind: pipeline_decision
        user_term: {user_term}
        status: pending
        draft: Keep it.
        event_id: null
        accepted_value: null
        accepted_artifact_hash: null
        resolved_prompt_template_hash: null
"""


def _yaml_with_decision(component: str, user_term: str) -> str:
    anchor = {
        "Source 'source'": "      schema:\n        mode: observed\n",
        "Node 'score'": f"    prompt_template: '{_PROMPT}'\n",
        "Sink 'main'": "      path: outputs/out.csv\n",
    }[component]
    rows = _decision_rows(user_term).lstrip("\n")
    if component.startswith("Node"):
        rows = "".join(line.removeprefix("  ") for line in rows.splitlines(keepends=True))
    text = _llm_yaml("")
    assert text.count(anchor) == 1
    return text.replace(anchor, anchor + rows)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("component", "user_term"),
    [
        pytest.param("Source 'source'", _UNKNOWN_TERM, id="source-unknown-term"),
        pytest.param("Node 'score'", _UNKNOWN_TERM, id="node-unknown-term"),
        pytest.param("Node 'score'", "null", id="node-malformed-term"),
        pytest.param("Sink 'main'", "drop_raw_html_fields", id="sink-registered-term"),
        pytest.param("Node 'score'", "'prompt_injection_shield_recommendation '", id="node-blank-behind"),
        pytest.param("Node 'score'", "' prompt_injection_shield_recommendation'", id="node-blank-before"),
        pytest.param("Node 'score'", '"prompt_injection_shield_recommendation\\u00a0"', id="node-no-break-space"),
    ],
)
async def test_import_refuses_a_review_row_that_the_saved_pipeline_could_not_hold(tmp_path: Path, component: str, user_term: str) -> None:
    """The refusal comes before anything is saved, so the pipeline that was there stays the current one."""
    app, service = _make_app(tmp_path)
    client = TestClient(app)
    session = await service.create_session("alice", "Unusable review", "local")
    url = f"/api/sessions/{session.id}/state/yaml"

    with patch("elspeth.web.sessions.routes.composer.state._runtime_preflight_for_state", side_effect=_pass_preflight):
        control = client.post(url, json={"yaml": _llm_yaml("")})
        assert control.status_code == 200, control.text
        before = await service.get_current_state(session.id)
        body = {"yaml": _yaml_with_decision(component, user_term)}
        checked = client.post(f"{url}/missing-files", json=body)
        response = client.post(url, json=body)

    assert response.status_code == 400, response.text
    assert checked.status_code == 400 and checked.json()["detail"] == response.json()["detail"]
    assert response.json()["detail"].startswith(component)
    assert _UNKNOWN_TERM not in response.json()["detail"]
    assert await service.get_current_state(session.id) == before


@pytest.mark.asyncio
async def test_import_keeps_a_pending_decision_row_with_a_registered_term(tmp_path: Path) -> None:
    """Control: the same row with a registered term is saved, and the saved pipeline is readable."""
    app, service = _make_app(tmp_path)
    client = TestClient(app)
    session = await service.create_session("alice", "Registered term", "local")

    url = f"/api/sessions/{session.id}/state/yaml"
    body = {"yaml": _yaml_with_decision("Node 'score'", "prompt_injection_shield_recommendation")}
    checked = client.post(f"{url}/missing-files", json=body)
    assert checked.status_code == 200, checked.text
    assert await service.get_current_state(session.id) is None
    assert await service.list_interpretation_events(session.id, status="all") == []
    with patch("elspeth.web.sessions.routes.composer.state._runtime_preflight_for_state", side_effect=_pass_preflight):
        response = client.post(url, json=body)

    assert response.status_code == 200, response.text
    record = await service.get_current_state(session.id)
    assert record is not None
    assert isinstance(materialize_state_for_execution(_state_from_record(record)), InterpretationReviewPending)


async def _post_with_blob(tmp_path: Path, *, status: str, same_session: bool = True):
    app, service = _make_app(tmp_path)
    client = TestClient(app)
    session = await service.create_session("alice", "Replay", "local")
    blob_id = uuid.uuid4()
    blob_session_id = session.id if same_session else uuid.uuid4()
    blob_path = tmp_path / "blobs" / str(blob_session_id) / f"{blob_id}_input.csv"
    blob_path.parent.mkdir(parents=True)
    blob_path.write_text("id\n1\n")
    app.state.blob_service = MagicMock(spec=BlobServiceProtocol)
    app.state.blob_service.get_blob.return_value = SimpleNamespace(
        id=blob_id,
        session_id=blob_session_id,
        storage_path=str(blob_path),
        status=status,
    )
    yaml_text = """
sources:
  source:
    plugin: csv
    on_success: main
    options:
      path: /old/blob.csv
      on_validation_failure: discard
sinks:
  main:
    plugin: csv
    on_write_failure: discard
"""
    with patch("elspeth.web.sessions.routes.composer.state._runtime_preflight_for_state", side_effect=_pass_preflight):
        response = client.post(
            f"/api/sessions/{session.id}/state/yaml",
            json={"yaml": yaml_text, "source_blob_ids": {"source": str(blob_id)}},
        )
    return response, service, session, blob_id


@pytest.mark.asyncio
async def test_import_binds_ready_source_blob(tmp_path: Path) -> None:
    """Control: a ready blob in the importing session is bound."""
    response, service, session, blob_id = await _post_with_blob(tmp_path, status="ready")

    assert response.status_code == 200, response.text
    record = await service.get_current_state(session.id)
    assert record is not None
    assert record.sources["source"]["options"]["blob_ref"] == str(blob_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending", "error"])
async def test_import_refuses_non_ready_source_blob(tmp_path: Path, status: str) -> None:
    """A pending or error blob is not bindable as an imported source."""
    response, service, session, _blob_id = await _post_with_blob(tmp_path, status=status)

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "Blob is not ready"
    assert await service.get_current_state(session.id) is None


@pytest.mark.asyncio
async def test_import_cross_session_non_ready_blob_stays_not_found(tmp_path: Path) -> None:
    """The ownership check runs first: another session's blob is 404 whatever its status."""
    response, service, session, _blob_id = await _post_with_blob(tmp_path, status="pending", same_session=False)

    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "Blob not found"
    assert await service.get_current_state(session.id) is None
