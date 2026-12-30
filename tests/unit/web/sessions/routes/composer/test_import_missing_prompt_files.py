"""An import whose LLM step lost its prompt files at export.

A public export leaves uploaded files out. A query whose prompt was a file then
has no ``template`` at all. Two rules hold for ``POST /state/yaml``:

* Without a common prompt the import saves a draft that names each query and
  cannot run. No prompt card is offered until every query has a prompt.
* With a common prompt, a query without a template looks like one that uses the
  common prompt. The import asks for an answer instead of deciding.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import astuple, replace
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, MetaData, event, select
from structlog.testing import capture_logs
from tests.fixtures.composer_fakes import StaticPluginSnapshotFactory
from tests.fixtures.identities import ensure_test_identity, grant_test_pipeline_user
from tests.helpers.session_fences import fenced_operation_context
from tests.unit.web.sessions.test_import_source_binding_prompt_file import CSV, _Env
from tests.unit.web.sessions.test_routes import _close_app_session_engines as _close_app_session_engines

from elspeth.contracts.composer_effect_receipts import UserRequest
from elspeth.contracts.composer_interpretation import InterpretationKind, InterpretationSurfaceOrigin
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.core.landscape.database import LandscapeDB
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.web.auth.middleware import get_current_user
from elspeth.web.auth.models import UserIdentity
from elspeth.web.composer.interpretation_surfacing import surface_pending_interpretation_reviews_for_state
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tool_error_payloads import arg_error_payload
from elspeth.web.composer.tools.blobs import _apply_inline_blob_marker
from elspeth.web.composer.tools.sessions import _assert_affected_component
from elspeth.web.composer.yaml_generator import generate_public_yaml, public_export_redaction, public_export_redaction_header
from elspeth.web.composer.yaml_importer import MAX_RUNTIME_YAML_IMPORT_CHARS, composition_state_from_runtime_yaml
from elspeth.web.config import WebSettings
from elspeth.web.interpretation_state import (
    PROMPT_SHIELD_USER_TERM,
    InterpretationReviewPending,
    interpretation_sites,
    materialize_state_for_execution,
)
from elspeth.web.paths import managed_blob_directory
from elspeth.web.plugin_policy.availability import build_plugin_snapshot
from elspeth.web.plugin_policy.compiler import compile_web_plugin_policy
from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry, RuntimeWebPluginConfig
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.inline_blob_preflight import InlinePreflightState, inline_blob_refs
from elspeth.web.sessions.models import composition_states_table
from elspeth.web.sessions.protocol import CompositionStateData, InterpretationPlaceholderConsumedError
from elspeth.web.sessions.telemetry import _FakeCounter

NODE = "rate"
PROMPT_AND_SHIELD = (
    (NODE, f"llm_prompt_template:{NODE}", InterpretationKind.LLM_PROMPT_TEMPLATE),
    (NODE, PROMPT_SHIELD_USER_TERM, InterpretationKind.PIPELINE_DECISION),
)
SINKS = {"main": {"path": {"folder": "outputs", "relative_path": "out.json"}}}
COMMON = "    prompt_template: \"COMMON {{ row['review'] }}\"\n"
# A marker with no list identifies only the step.
STEP_ONLY = f"# redacted-node: {NODE} stripped=blob-linkage\n"
MAPPING = "    queries:\n      q01: {input_fields: {review: review}}\n      q02: {input_fields: {review: review}}\n"
MAPPING_ONE_INLINE = (
    "    queries:\n      q01: {input_fields: {review: review}, template: \"ONE {{ row['review'] }}\"}\n"
    "      q02: {input_fields: {review: review}}\n"
)
LISTED = "    queries:\n    - {name: q01, input_fields: {review: review}}\n    - {name: q02, input_fields: {review: review}}\n"


def _options_line(*paths: str) -> str:
    return f"# redacted-node: {NODE} stripped=blob-linkage options={json.dumps(list(paths))}\n"


def _yaml(node_options: str, *, marker: str = STEP_ONLY) -> str:
    return (
        f"{marker}"
        "sources:\n  source:\n    plugin: csv\n    on_success: reviews\n    options:\n      on_validation_failure: discard\n"
        "      schema: {mode: flexible, fields: ['review: str']}\n"
        f"transforms:\n- name: {NODE}\n  plugin: llm\n  input: reviews\n  on_success: main\n  on_error: discard\n  options:\n"
        "    profile: task-role\n    system_prompt: You rate reviews.\n    schema: {mode: observed}\n"
        f"{node_options}"
        "sinks:\n  main:\n    plugin: json\n    on_write_failure: discard\n    options: {format: json, schema: {mode: observed}}\n"
    )


class _NoStoredSecrets:
    def server_generation(self, name: str) -> str | None:
        return None

    def user_generation(self, principal: str, name: str) -> str | None:
        return None

    def has_server_ref(self, name: str) -> bool:
        return False

    def has_user_ref(self, principal: str, name: str) -> bool:
        return False

    def has_ref(self, principal: str, name: str) -> bool:
        return False


def _env(tmp_path: Path) -> _Env:
    """The session app with one usable LLM profile. Without one, its absence is reported in place of a missing prompt."""
    env = _Env(tmp_path)
    state = env.app.state
    state.settings = WebSettings.model_validate(
        {
            **state.settings.model_dump(mode="python"),
            "llm_profiles": {"task-role": {"provider": "bedrock", "model": "bedrock/anthropic.claude-3-haiku-20240307-v1:0"}},
            "default_llm_profile": "task-role",
        }
    )
    runtime_policy = RuntimeWebPluginConfig.from_settings(state.settings)
    policy = compile_web_plugin_policy(registry=get_shared_plugin_manager(), settings=runtime_policy)
    state.operator_profile_registry = OperatorProfileRegistry(policy=policy, settings=runtime_policy)
    snapshot = build_plugin_snapshot(
        policy=policy,
        catalog=state.catalog_service,
        profiles=state.operator_profile_registry,
        principal_scope="local:alice",
        secret_inventory=_NoStoredSecrets(),
        generation_key=b"import-missing-prompt-files-test",
    )
    state.plugin_snapshot_factory = StaticPluginSnapshotFactory(snapshot)
    return env


async def _session_of(env: _Env, user: str) -> uuid.UUID:
    with env.service._engine.begin() as conn:
        ensure_test_identity(conn, identity_id=user)
    session_id: uuid.UUID = (await env.service.create_session(user, "Import", "local")).id
    return session_id


def _error_codes(response: Any) -> list[str]:
    return [entry["error_code"] for entry in response.json()["validation_errors"]]


async def _assert_prompt_and_shield_pending(env: _Env, session_id: uuid.UUID, response: Any) -> None:
    assert _error_codes(response) == ["interpretation_review_pending", "interpretation_review_pending"]
    cards = await env.pending(session_id)
    assert sorted((card.affected_node_id, card.user_term, card.kind) for card in cards) == sorted(PROMPT_AND_SHIELD)


def _slot(selector: str) -> str:
    return f"node:{NODE}.options.queries.{selector}.template"


async def _import(env: _Env, session_id: uuid.UUID, yaml: str, **fields: Any) -> Any:
    csv = await env.upload(session_id, "reviews.csv", CSV, "text/csv")
    return env.import_yaml(session_id, {"yaml": yaml, "source_blob_ids": {"source": str(csv.id)}, "sink_path_bindings": SINKS, **fields})


@pytest.mark.asyncio
@pytest.mark.parametrize("preview", [True, False])
@pytest.mark.parametrize("field", ["prompt_template", "system_prompt", "queries.q01.template"])
async def test_import_inline_prompt_limits(tmp_path: Path, preview: bool, field: str) -> None:
    env = _Env(tmp_path)
    session_id = await env.session()
    document = _yaml(MAPPING_ONE_INLINE + COMMON, marker="")
    target = {"prompt_template": "COMMON", "system_prompt": "You rate reviews.", "queries.q01.template": "ONE"}[field]
    long_text = "x" * 1001 if field == "system_prompt" else " ".join(["word"] * 101)

    async def submit(text: str) -> Any:
        yaml = document.replace(target, text)
        if preview:
            return env.client.post(f"/api/sessions/{session_id}/state/yaml/missing-files", json={"yaml": yaml})
        return await _import(env, session_id, yaml)

    refused = await submit(long_text)
    assert refused.status_code == 400
    detail = refused.json()["detail"]
    assert all(part in detail for part in (NODE, field, "100 words", "1000", "Shorten"))
    assert await env.service.get_current_state(session_id) is None
    accepted = await submit(" ".join(["word"] * 100))
    assert accepted.status_code == 200, accepted.text


@pytest.mark.asyncio
@pytest.mark.parametrize("listed", [False, True])
async def test_import_long_prompt_using_the_named_file_binding(tmp_path: Path, listed: bool) -> None:
    """A missing or inaccurate binding instruction strands the refused import."""
    env = _env(tmp_path)
    session_id = await env.session()
    text = "word " * 101 + "{{ row['review'] }}"
    corrected = LISTED + COMMON if listed else ""
    original = (
        corrected.replace("name: q01,", f'name: q01, template: "{text}",') if listed else COMMON.replace("COMMON {{ row['review'] }}", text)
    )
    refused = await _import(env, session_id, _yaml(original, marker=""))
    assert refused.status_code == 400
    field = "queries.0.template" if listed else "prompt_template"
    slot = f"node:{NODE}.options.{field}"
    detail = refused.json()["detail"]
    assert all(word in detail for word in ("UTF-8", f"remove {field}", "upload", "inline_blob_bindings", slot, "blob_id"))
    blob = await env.upload(session_id, "prompt.txt", text.encode(), "text/plain")
    result = await _import(env, session_id, _yaml(corrected, marker=""), inline_blob_bindings={slot: {"blob_id": str(blob.id)}})
    assert result.status_code == 200, result.text
    await _assert_prompt_and_shield_pending(env, session_id, result)


@pytest.mark.asyncio
@pytest.mark.parametrize("preview", [True, False])
async def test_scrape_header_import_keeps_the_draft_until_corrected(tmp_path: Path, preview: bool) -> None:
    env = _Env(tmp_path)
    session_id = await env.session()
    document = """
sources:
  source:
    plugin: csv
    on_success: reviews
    options:
      on_validation_failure: discard
      schema: {mode: flexible, fields: ['review: str']}
transforms:
- name: fetch
  plugin: web_scrape
  input: reviews
  on_success: main
  on_error: discard
  options:
    schema: {mode: observed}
    url_field: review
    content_field: content
    fingerprint_field: fingerprint
    http: {scraping_reason: 'Check — pages', abuse_contact: 'ops@dta.gov.au'}
sinks:
  main:
    plugin: json
    on_write_failure: discard
    options: {format: json, schema: {mode: observed}}
"""

    async def submit(text: str) -> Any:
        if preview:
            return env.client.post(f"/api/sessions/{session_id}/state/yaml/missing-files", json={"yaml": text})
        return await _import(env, session_id, text)

    refused = await submit(document)
    assert refused.status_code == 400, refused.text
    detail = refused.json()["detail"]
    assert detail["error_code"] == "plugin_options_invalid"
    assert "Step fetch" in detail["message"]
    assert "http.scraping_reason: replace U+2014 with '-'" in detail["message"]
    assert await env.service.get_current_state(session_id) is None
    corrected = await submit(document.replace("—", "-"))
    assert corrected.status_code == 200, corrected.text


async def _prompt_cards(env: _Env, session_id: uuid.UUID) -> list[Any]:
    return [event for event in await env.pending(session_id) if event.kind is InterpretationKind.LLM_PROMPT_TEMPLATE]


async def _prompt_file(env: _Env, session_id: uuid.UUID, name: str) -> dict[str, str]:
    blob = await env.upload(session_id, f"{name}.txt", f"{name.upper()} {{{{ row['review'] }}}}\n".encode(), "text/plain")
    return {"blob_id": str(blob.id)}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("queries", "missing", "present"),
    [
        pytest.param(MAPPING, ["q01", "q02"], [], id="no-query-has-a-prompt"),
        pytest.param(MAPPING_ONE_INLINE, ["q02"], ["q01"], id="one-inline-one-missing"),
        pytest.param(LISTED, ["q01", "q02"], [], id="list-form"),
    ],
)
async def test_import_without_the_files_saves_a_draft_that_names_each_query(
    tmp_path: Path, queries: str, missing: list[str], present: list[str]
) -> None:
    env = _env(tmp_path)
    session_id = await env.session()

    response = await _import(env, session_id, _yaml(queries))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["is_valid"] is False
    named = [entry["message"] for entry in body["validation_errors"] if entry["error_code"] == "llm_user_prompt_missing"]
    assert len(named) == 1
    assert all(f"'{name}'" in named[0] for name in missing)
    assert not any(f"'{name}'" in named[0] for name in present)
    # Checks and chat join the saved authoring error to the step after the dialog closes.
    reloaded = env.client.get(f"/api/sessions/{session_id}/state")
    assert reloaded.status_code == 200, reloaded.text
    draft = reloaded.json()
    assert draft["validation_errors"] == body["validation_errors"]
    (finding,) = [entry for entry in draft["validation_errors"] if entry["error_code"] == "llm_user_prompt_missing"]
    assert finding["component"] == f"node:{NODE}"
    (step,) = [node for node in draft["nodes"] if node["id"] == NODE]
    assert step["options"]["queries"] == body["nodes"][0]["options"]["queries"]
    assert await _prompt_cards(env, session_id) == []
    # The step still counts as not reviewed, so the run gate stays shut on its own.
    record = await env.service.get_current_state(session_id)
    assert record is not None
    gate = materialize_state_for_execution(state_from_record(record))
    assert isinstance(gate, InterpretationReviewPending)
    assert tuple((site.component_id, site.user_term, site.kind) for site in gate.sites) == PROMPT_AND_SHIELD


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["system_prompt", "prompt_template", "query"])
async def test_non_text_prompt_names_the_step_before_save(tmp_path: Path, role: str) -> None:
    env = _env(tmp_path)
    session_id = await env.session()
    document = _yaml(COMMON + (MAPPING_ONE_INLINE if role == "query" else ""), marker="")
    original = {
        "system_prompt": "You rate reviews.",
        "prompt_template": "\"COMMON {{ row['review'] }}\"",
        "query": "\"ONE {{ row['review'] }}\"",
    }
    response = await _import(env, session_id, document.replace(original[role], "123"))
    assert response.status_code == 400, response.text
    assert NODE in response.json()["detail"] and "text" in response.json()["detail"]
    assert await env.service.get_current_state(session_id) is None


@pytest.mark.asyncio
async def test_import_reviews_the_prompt_as_stored(tmp_path: Path) -> None:
    env = _env(tmp_path)
    session_id = await env.session()
    response = await _import(env, session_id, _yaml(COMMON.replace("COMMON", r"\ud83d\ude00"), marker=""))
    assert response.status_code == 200, response.text
    [card] = await _prompt_cards(env, session_id)
    assert "😀" in card.llm_draft
    assert "😀" in response.json()["nodes"][0]["options"]["prompt_template"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("prompt", "cards"), [("", 0), ("  ", 0), ("  Rate this review.  ", 1)])
async def test_single_prompt_card_requires_nonblank_text(tmp_path: Path, prompt: str, cards: int) -> None:
    env = _env(tmp_path)
    session_id = await env.session()
    document = _yaml(f'    prompt_template: "{prompt}"\n', marker="")

    response = await _import(env, session_id, document)

    assert response.status_code == 200, response.text
    assert ("llm_user_prompt_missing" in _error_codes(response)) == (cards == 0)
    assert len(await _prompt_cards(env, session_id)) == cards


@pytest.mark.asyncio
@pytest.mark.parametrize("queries", [pytest.param(MAPPING, id="mapping"), pytest.param(LISTED, id="list")])
async def test_the_one_card_appears_when_the_last_prompt_is_attached(tmp_path: Path, queries: str) -> None:
    env = _env(tmp_path)
    session_id = await env.session()
    first, second = ("0", "1") if queries is LISTED else ("q01", "q02")
    one = await _prompt_file(env, session_id, "q01")
    two = await _prompt_file(env, session_id, "q02")

    half = await _import(env, session_id, _yaml(queries), inline_blob_bindings={_slot(first): one})

    assert half.status_code == 200, half.text
    message = next(entry["message"] for entry in half.json()["validation_errors"] if entry["error_code"] == "llm_user_prompt_missing")
    assert "'q02'" in message and "'q01'" not in message
    assert await _prompt_cards(env, session_id) == []

    whole = await _import(env, session_id, _yaml(queries), inline_blob_bindings={_slot(first): one, _slot(second): two})

    assert whole.status_code == 200, whole.text
    await _assert_prompt_and_shield_pending(env, session_id, whole)
    snapshot = await env.approve_prompt_card(session_id)
    assert {binding["field_path"]: binding["text"] for binding in snapshot["bindings"]} == {
        f"queries.{first}.template": "Q01 {{ row['review'] }}\n",
        f"queries.{second}.template": "Q02 {{ row['review'] }}\n",
    }


def _assert_waiting_for_q02(state: CompositionState) -> None:
    from elspeth.web.composer.interpretation_surfacing import _backend_surface_args_for_site

    node = next(node for node in state.nodes if node.id == NODE)
    assert "approved_prompt_artifact_hash" not in node.options
    (review,) = [row for row in node.options["interpretation_requirements"] if row["kind"] == "llm_prompt_template"]
    assert review["status"] == "pending"
    assert review["resolved_prompt_template_hash"] is None and review["event_id"] is None
    (site,) = [site for site in interpretation_sites(state) if site.kind is InterpretationKind.LLM_PROMPT_TEMPLATE]
    assert _backend_surface_args_for_site(state, site) is None
    assert isinstance(materialize_state_for_execution(state), InterpretationReviewPending)
    (error,) = [entry for entry in state.validate().errors if entry.error_code == "llm_user_prompt_missing"]
    assert "'q02'" in error.message and "'q01'" not in error.message


@pytest.mark.asyncio
@pytest.mark.parametrize("approve", [pytest.param(False, id="open"), pytest.param(True, id="approved")])
async def test_an_incomplete_reimport_keeps_only_the_historical_prompt_snapshot(tmp_path: Path, approve: bool) -> None:
    from elspeth.web.blobs.prompt_text_routes import create_prompt_text_router

    env = _env(tmp_path)
    env.app.include_router(create_prompt_text_router())
    session_id = await env.session()
    first = await env.upload(session_id, "q01.txt", b"ONE {{ row.review }}", "text/plain")
    files = {_slot("q01"): {"blob_id": str(first.id)}, _slot("q02"): await _prompt_file(env, session_id, "q02")}
    whole = await _import(env, session_id, _yaml(MAPPING), inline_blob_bindings=files)
    assert whole.status_code == 200, whole.text
    (card,) = await _prompt_cards(env, session_id)
    url = f"/api/sessions/{session_id}/interpretations/{card.id}/prompt"
    before = env.client.get(url)
    assert before.status_code == 200 and before.json()["is_live_review"] is True
    if approve:
        await env.approve_prompt_card(session_id)
    approvals = env.approval_rows(session_id)
    assert len(approvals) == (2 if approve else 0)

    partial = await _import(env, session_id, _yaml(MAPPING), inline_blob_bindings={_slot("q01"): files[_slot("q01")]})
    assert partial.status_code == 200, partial.text
    assert any(e["error_code"] == "llm_user_prompt_missing" and "'q02'" in e["message"] for e in partial.json()["validation_errors"])
    record = await env.service.get_current_state(session_id)
    assert record is not None
    _assert_waiting_for_q02(state_from_record(record))
    assert await _prompt_cards(env, session_id) == []

    historical = env.client.get(url)
    assert historical.status_code == 200, historical.text
    assert historical.json() == {**before.json(), "is_live_review": False}
    saved = env.client.put(
        f"/api/sessions/{session_id}/blobs/{first.id}/prompt-text",
        json={"content": "Edited", "expected_sha256": first.content_hash, "node_id": NODE, "field_path": "queries.q01.template"},
    )
    assert (saved.status_code, saved.json()["detail"]["error_code"]) == (409, "prompt_file_stale")
    assert env.approval_rows(session_id) == approvals
    current = await env.service.get_current_state(session_id)
    assert current is not None and current.id == record.id
    assert await _prompt_cards(env, session_id) == []


@pytest.mark.asyncio
async def test_reconciliation_drops_prompt_approval_when_one_query_loses_its_file(tmp_path: Path) -> None:
    from elspeth.web.interpretation_state import reconcile_authoritative_reviews

    env = _env(tmp_path)
    session_id = await env.session()
    files = {_slot(name): await _prompt_file(env, session_id, name) for name in ("q01", "q02")}
    whole = await _import(env, session_id, _yaml(MAPPING), inline_blob_bindings=files)
    assert whole.status_code == 200, whole.text
    snapshot = await env.approve_prompt_card(session_id)
    record = await env.service.get_current_state(session_id)
    assert record is not None
    previous = state_from_record(record)
    node = next(node for node in previous.nodes if node.id == NODE)
    assert node.options["approved_prompt_artifact_hash"] == snapshot["effective_artifact_hash"]
    queries = dict(node.options["queries"])
    second = dict(queries["q02"])
    del second["template"]
    queries["q02"] = second
    proposed = previous.with_node(replace(node, options={**node.options, "queries": queries}))

    reconciled = reconcile_authoritative_reviews(previous, proposed, turn_start=previous)
    _assert_waiting_for_q02(reconciled)


@pytest.mark.asyncio
async def test_surfacing_a_saved_draft_leaves_an_incomplete_prompt_without_a_card(tmp_path: Path) -> None:
    """The chat turn and the later repair write cards through this same call."""
    env = _env(tmp_path)
    session_id = await env.session()
    state = composition_state_from_runtime_yaml(_yaml(MAPPING, marker=""))
    projected = state.to_dict()
    engine = env.service._engine
    with fenced_operation_context(engine, str(session_id), operation_kind=SessionOperationKind.COMPOSE) as context:
        saved = await env.service.save_composition_state(
            session_id,
            CompositionStateData(
                sources=projected["sources"],
                nodes=projected["nodes"],
                edges=projected["edges"],
                outputs=projected["outputs"],
                metadata_=projected["metadata"],
                is_valid=False,
            ),
            provenance="session_seed",
            session_operation_context=context,
        )
        await surface_pending_interpretation_reviews_for_state(
            state_from_record(saved),
            sessions_service=env.service,
            session_id=str(session_id),
            current_state_id=str(saved.id),
            surface_origin=InterpretationSurfaceOrigin.STATE_REVERT,
            model_identifier=None,
            model_version=None,
            provider=None,
            composer_skill_hash=None,
            session_operation_context=context,
        )
        # Control: the writer itself refuses such a step, with the class every caller knows.
        with pytest.raises(InterpretationPlaceholderConsumedError, match="no prompt for 'q01', 'q02'"):
            await env.service.create_pending_interpretation_event(
                session_id=session_id,
                composition_state_id=saved.id,
                affected_node_id=NODE,
                tool_call_id="test",
                user_term=f"llm_prompt_template:{NODE}",
                kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
                llm_draft="anything",
                session_operation_context=context,
                surface_origin=InterpretationSurfaceOrigin.STATE_REVERT,
                model_identifier=None,
                model_version=None,
                provider=None,
                composer_skill_hash=None,
            )
    assert await _prompt_cards(env, session_id) == []


def test_the_composer_cannot_ask_for_a_review_of_an_incomplete_prompt() -> None:
    # A blank common prompt is no prompt for the queries that would use it.
    state = composition_state_from_runtime_yaml(_yaml('    prompt_template: "  "\n' + MAPPING, marker=""))
    term = next(site.user_term for site in interpretation_sites(state))
    with pytest.raises(ToolArgumentError) as refused:
        _assert_affected_component(state, NODE, InterpretationKind.LLM_PROMPT_TEMPLATE, term)
    assert refused.value.argument == "affected_node_id"
    assert refused.value.expected == "the id of a step where each query has its own template or uses the step's common prompt_template"
    assert refused.value.actual_type == "missing value"
    feedback = arg_error_payload(refused.value, "request_interpretation_review")["error"]
    assert refused.value.expected in feedback
    assert NODE not in feedback and "q01" not in feedback and "q02" not in feedback

    single = composition_state_from_runtime_yaml(_yaml("", marker=""))
    with pytest.raises(ToolArgumentError) as no_template:
        _assert_affected_component(single, NODE, InterpretationKind.LLM_PROMPT_TEMPLATE, term)
    assert no_template.value.argument == "affected_node_id"
    assert no_template.value.expected == "the current non-empty options.prompt_template"
    assert no_template.value.actual_type == "invalid prompt_template state"
    assert no_template.value.expected in arg_error_payload(no_template.value, "request_interpretation_review")["error"]

    complete = composition_state_from_runtime_yaml(_yaml(COMMON + MAPPING, marker=""))
    assert _assert_affected_component(complete, NODE, InterpretationKind.LLM_PROMPT_TEMPLATE, term) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("marker", "queries", "asked", "not_asked"),
    [
        pytest.param(STEP_ONLY, MAPPING, ["q01", "q02"], [], id="step-only-line-asks-for-each"),
        pytest.param(STEP_ONLY, MAPPING_ONE_INLINE, ["q02"], ["q01"], id="own-prompt-is-not-asked"),
        pytest.param(STEP_ONLY, LISTED, ["0", "1"], [], id="list-form"),
        pytest.param(_options_line("queries.q02.template"), MAPPING, ["q02"], ["q01"], id="named-only"),
        pytest.param(_options_line("queries[1].template"), LISTED, ["1"], ["0"], id="named-in-list-form"),
        pytest.param(
            _options_line("queries.q01.template"), MAPPING.replace("q01", "question1"), ["question1", "q02"], ["q01"], id="renamed-query"
        ),
        pytest.param(
            _options_line("queries[1].template"),
            "    queries:\n    - {name: q02, input_fields: {review: review}}\n",
            ["0"],
            ["1"],
            id="removed-first-query",
        ),
    ],
)
async def test_import_asks_before_a_lost_file_becomes_the_common_prompt(
    tmp_path: Path, marker: str, queries: str, asked: list[str], not_asked: list[str]
) -> None:
    env = _env(tmp_path)
    session_id = await env.session()

    refused = await _import(env, session_id, _yaml(COMMON + queries, marker=marker))

    assert refused.status_code == 400, refused.text
    detail = refused.json()["detail"]
    assert detail["error_code"] == "import_prompt_files_missing"
    assert all(_slot(selector) in detail["message"] for selector in asked)
    assert not any(_slot(selector) in detail["message"] for selector in not_asked)
    assert await env.service.get_current_state(session_id) is None
    assert await env.pending(session_id) == []

    file = await _prompt_file(env, session_id, "lost")
    answered = await _import(
        env,
        session_id,
        _yaml(COMMON + queries, marker=marker),
        inline_blob_bindings={_slot(asked[-1]): file},
        common_prompt_queries=[_slot(selector) for selector in asked[:-1]],
    )

    assert answered.status_code == 200, answered.text
    snapshot = await env.approve_prompt_card(session_id)
    assert [binding["field_path"] for binding in snapshot["bindings"]] == [f"queries.{asked[-1]}.template"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("listed", "problem"),
    [
        ("[1]", "invalid options entry 1"),
        ('["queries.q02.template",1]', "invalid options entry 2"),
        ("[broken]", "invalid options list"),
        ('["queries.q01.template"', "invalid options list"),
        ("[]", "invalid options list"),
        ("", "invalid options list"),
    ],
)
async def test_damaged_file_list_is_named_and_asks_like_a_line_without_a_list(tmp_path: Path, listed: str, problem: str) -> None:
    env = _env(tmp_path)
    session_id = await env.session()
    document = _yaml(COMMON + MAPPING, marker=f"{STEP_ONLY.rstrip()} options={listed}\n")

    checked = _missing(env, session_id, document)
    refused = await _import(env, session_id, document)
    answered = await _import(env, session_id, document, common_prompt_queries=[_slot("q01"), _slot("q02")])

    assert checked["steps_without_names"] == [f"{NODE} ({problem})"]
    assert [prompt["name"] for prompt in checked["prompts"]] == ["q01", "q02"]
    assert refused.status_code == 400
    message = refused.json()["detail"]["message"]
    assert f"({NODE}: {problem})" in message and _slot("q01") in message and _slot("q02") in message
    assert answered.status_code == 200, answered.text


@pytest.mark.asyncio
async def test_import_without_a_marker_line_keeps_the_common_prompt(tmp_path: Path) -> None:
    """Control: a query without a template is the ordinary way to use the common prompt."""
    env = _env(tmp_path)
    session_id = await env.session()

    response = await _import(env, session_id, _yaml(COMMON + MAPPING, marker=""))

    assert response.status_code == 200, response.text
    assert len(await _prompt_cards(env, session_id)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("node_options", "query"),
    [
        pytest.param(COMMON + MAPPING, "q09", id="no-such-query"),
        pytest.param(COMMON + MAPPING_ONE_INLINE, "q01", id="has-its-own-prompt"),
        pytest.param(MAPPING, "q01", id="no-common-prompt"),
    ],
)
async def test_import_refuses_an_answer_that_fits_no_query(tmp_path: Path, node_options: str, query: str) -> None:
    env = _env(tmp_path)
    session_id = await env.session()

    response = await _import(env, session_id, _yaml(node_options), common_prompt_queries=[_slot(query)])

    assert response.status_code == 400, response.text
    assert _slot(query) in response.json()["detail"]
    assert await env.service.get_current_state(session_id) is None


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (STEP_ONLY, {NODE: None}),
        (_options_line("queries.q01.template", "tables[2].content"), {NODE: frozenset({"queries.q01.template", "tables.2.content"})}),
        (_options_line("queries.a\nb.template"), {NODE: frozenset({"queries.a\nb.template"})}),
        (STEP_ONLY.replace("\n", "\r\n"), {NODE: None}),
        (
            _options_line("queries.q01.template") + _options_line("system_prompt"),
            {NODE: frozenset({"queries.q01.template", "system_prompt"})},
        ),
        (STEP_ONLY + _options_line("system_prompt"), {NODE: None}),
        (_options_line("system_prompt") + STEP_ONLY, {NODE: None}),
        (f"name: '# redacted-node: {NODE} stripped=blob-linkage'\n", {}),
        ("", {}),
    ],
)
def test_marker_line_is_read_whole_or_as_naming_no_option(line: str, expected: dict[str, frozenset[str] | None]) -> None:
    from elspeth.web.sessions.routes.composer.state import _redaction_marker_options

    marked, damaged = _redaction_marker_options(f"# before\n{line}sources: {{}}\n")
    assert marked == {f"node:{name}": paths for name, paths in expected.items()}
    assert damaged == {}


def test_queries_without_a_prompt() -> None:
    from elspeth.web.composer.state import llm_queries_without_own_prompt, llm_queries_without_prompt

    def options(node_options: str) -> Any:
        state: CompositionState = composition_state_from_runtime_yaml(_yaml(node_options, marker=""))
        return state.nodes[0].options

    assert llm_queries_without_prompt(options(MAPPING)) == ("q01", "q02")
    assert llm_queries_without_prompt(options(COMMON + MAPPING)) == ()
    assert llm_queries_without_own_prompt(options(COMMON + MAPPING_ONE_INLINE)) == (("queries.q02.template", "q02"),)
    # A malformed entry has no query to name, and the positions of the others stay true.
    assert llm_queries_without_own_prompt({"queries": ["broken", {"name": "q02"}]}) == (("queries.1.template", "q02"),)
    assert llm_queries_without_own_prompt({"queries": "broken"}) == ()
    assert llm_queries_without_own_prompt({}) == ()


# ── The check before the import ──────────────────────────────────────────────


def _missing(env: _Env, session_id: uuid.UUID, yaml: str) -> dict[str, Any]:
    response = env.client.post(f"/api/sessions/{session_id}/state/yaml/missing-files", json={"yaml": yaml})
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("component", "option", "role"),
    [
        ("node:rate", "prompt_template", "common"),
        ("node:rate", "system_prompt", "system"),
        ("node:rate", "queries[1].template", "query"),
        ("node:rate", "lookup.blob_id", "other"),
        ("source:source", "system_prompt", "system"),
        ("source:source", "delimiter", "other"),
        ("output:main", "delimiter", "other"),
    ],
)
async def test_export_lists_the_file_and_import_reattaches_it(tmp_path: Path, component: str, option: str, role: str) -> None:
    env = _env(tmp_path)
    session_id = await env.session()
    marker = {"blob_ref": str(uuid.uuid4()), "mode": "inline_content", "sha256": "ab" * 32}
    state = composition_state_from_runtime_yaml(_yaml(COMMON + (LISTED if role == "query" else ""), marker=""))
    source, output = state.sources["source"], state.outputs[0]
    source = replace(source, options={**source.options, "path": "reviews.csv"})
    output = replace(output, plugin="csv", options={"path": "out.csv", "schema": {"mode": "observed"}})
    if component == "source:source" and option == "system_prompt":
        source = replace(
            source, plugin="llm", options={"profile": "task-role", "prompt_template": "Supply a review.", "response_field": "review"}
        )
    field = f"{component}.options.{option.replace('[1]', '.1')}"
    state = _apply_inline_blob_marker(replace(state, sources={"source": source}, outputs=(output,)), field, marker)
    document = public_export_redaction_header(state) + generate_public_yaml(state)
    kind, name = component.split(":")
    assert f'# redacted-{kind}: {name} stripped=blob-linkage options=["{option}"]' in document.splitlines()
    assert marker["blob_ref"] not in document
    redaction = public_export_redaction(state)
    paths = redaction["nodes"] if kind == "node" else redaction["sources"] if kind == "source" else redaction["outputs"]
    assert paths[name] == ([option, "path"] if option == "delimiter" else [option])
    missing = _missing(env, session_id, document)
    assert [item["name"] for item in missing["sources"]] == (["source"] if source.plugin == "csv" else [])
    assert missing["outputs"] == [{"name": "main", "option": "path"}]
    assert [(row["field_path"], row["role"]) for row in missing["prompts"]] == [(field, role)]
    blob = await env.upload(session_id, "option.txt", b"," if option == "delimiter" else b"Rate reviews.", "text/plain")
    data = {row["name"]: str((await env.upload(session_id, "reviews.csv", CSV, "text/csv")).id) for row in missing["sources"]}
    result = env.import_yaml(
        session_id,
        {
            "yaml": document,
            "source_blob_ids": data,
            "sink_path_bindings": SINKS,
            "inline_blob_bindings": {field: {"blob_id": str(blob.id)}},
        },
    )
    assert result.status_code == 200, result.text
    stored = await env.service.get_current_state(session_id)
    assert stored is not None
    (ref,) = inline_blob_refs(InlinePreflightState.from_stored_state(stored))
    assert (ref.field_path, ref.blob_id, ref.sha256) == (field, blob.id, blob.content_hash)


@pytest.mark.asyncio
@pytest.mark.parametrize("position", [0, 1, 2])
async def test_export_and_import_keep_a_file_in_its_column_position(tmp_path: Path, position: int) -> None:
    env = _env(tmp_path)
    session_id = await env.session()
    state = composition_state_from_runtime_yaml(_yaml(COMMON, marker=""))
    source = state.sources["source"]
    columns = ["a", "b", "c"]
    source = replace(source, options={**source.options, "columns": columns, "path": "reviews.csv"})
    field = f"source:source.options.columns.{position}"
    marker = {"blob_ref": str(uuid.uuid4()), "mode": "inline_content", "sha256": "ab" * 32}
    state = _apply_inline_blob_marker(replace(state, sources={"source": source}), field, marker)
    document = public_export_redaction_header(state) + generate_public_yaml(state)
    assert [item["field_path"] for item in _missing(env, session_id, document)["prompts"]] == [field]
    blob = await env.upload(session_id, "column.txt", columns[position].encode(), "text/plain")
    result = await _import(env, session_id, document, inline_blob_bindings={field: {"blob_id": str(blob.id)}})
    assert result.status_code == 200, result.text
    stored = await env.service.get_current_state(session_id)
    assert stored is not None
    (ref,) = inline_blob_refs(InlinePreflightState.from_stored_state(stored))
    assert (ref.field_path, ref.blob_id, ref.sha256) == (field, blob.id, blob.content_hash)
    restored = state_from_record(stored).sources["source"].options["columns"]
    assert len(restored) == 3
    assert all(restored[i] == column for i, column in enumerate(columns) if i != position)


@pytest.mark.asyncio
async def test_an_import_with_every_listed_row_answered_is_ready(tmp_path: Path) -> None:
    """The export names only the step. The list is enough to supply input, prompts and output."""
    env = _env(tmp_path)
    session_id = await env.session()
    yaml = _yaml(
        MAPPING,
        marker=f"# redacted-source: source stripped=blob-linkage,local-path\n{STEP_ONLY}# redacted-output: main stripped=local-path\n",
    )

    missing = _missing(env, session_id, yaml)

    assert missing["sources"] == [{"name": "source", "takes": "file", "path": None}]
    assert missing["outputs"] == [{"name": "main", "option": "path"}]
    assert missing["steps_without_names"] == [NODE]
    assert [(row["role"], row["name"], row["needed"]) for row in missing["prompts"]] == [
        ("common", "prompt_template", False),
        ("query", "q01", True),
        ("query", "q02", True),
    ]
    # The check itself stores nothing.
    assert await env.service.get_current_state(session_id) is None

    csv = await env.upload(session_id, "reviews.csv", CSV, "text/csv")
    response = env.import_yaml(
        session_id,
        {
            "yaml": yaml,
            "source_blob_ids": {row["name"]: str(csv.id) for row in missing["sources"]},
            "inline_blob_bindings": {
                row["field_path"]: await _prompt_file(env, session_id, row["name"]) for row in missing["prompts"] if row["needed"]
            },
            "sink_path_bindings": {
                row["name"]: {row["option"]: {"folder": "outputs", "relative_path": "out.json"}} for row in missing["outputs"]
            },
        },
    )

    assert response.status_code == 200, response.text
    await _assert_prompt_and_shield_pending(env, session_id, response)
    assert len((await env.approve_prompt_card(session_id))["bindings"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("marker", "path_line", "listed"),
    [
        pytest.param("# redacted-source: source stripped=local-path\n", "", True, id="left-out-by-the-export"),
        pytest.param("", "      path: /etc/reviews.csv\n", True, id="path-not-allowed"),
        pytest.param("", "      path: {blobs}/other/reviews.csv\n", True, id="unbound-session-file"),
        pytest.param("", '      path: "a\\0b.csv"\n', True, id="path-no-file-can-have"),
        pytest.param("", "", False, id="control-nothing-says-so"),
    ],
)
async def test_the_check_lists_a_source_exactly_when_the_import_refuses_it(
    tmp_path: Path, marker: str, path_line: str, listed: bool
) -> None:
    env = _env(tmp_path)
    session_id = await env.session()
    data_dir = str(env.app.state.settings.data_dir)
    line = path_line.format(blobs=managed_blob_directory(data_dir))
    yaml = _yaml(COMMON, marker=marker).replace("      on_validation_failure: discard\n", f"      on_validation_failure: discard\n{line}")

    missing = _missing(env, session_id, yaml)
    imported = env.import_yaml(session_id, {"yaml": yaml, "sink_path_bindings": SINKS})

    assert [row["name"] for row in missing["sources"]] == (["source"] if listed else [])
    assert imported.status_code == (400 if listed else 200), imported.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("marker", "node_options", "expected"),
    [
        pytest.param(STEP_ONLY, COMMON + MAPPING, [("query", "q01", True), ("query", "q02", True)], id="asked-with-a-common-prompt"),
        pytest.param(_options_line("queries.q02.template"), COMMON + MAPPING, [("query", "q02", True)], id="named-only"),
        pytest.param(_options_line("prompt_template"), MAPPING, [("common", "prompt_template", False)], id="lost-common-prompt"),
        pytest.param(_options_line("lookup"), COMMON, [("other", "lookup", False)], id="another-option"),
        pytest.param(
            _options_line("queries.old.template", "lookup"),
            COMMON + MAPPING_ONE_INLINE,
            [("query", "q02", True), ("other", "lookup", False)],
            id="renamed-query-beside-another-file",
        ),
        pytest.param("", COMMON + MAPPING, [], id="control-no-line"),
    ],
)
async def test_the_check_lists_the_prompts_a_step_may_have_lost(
    tmp_path: Path, marker: str, node_options: str, expected: list[tuple[str, str, bool]]
) -> None:
    env = _env(tmp_path)

    missing = _missing(env, await env.session(), _yaml(node_options, marker=marker))

    assert [(row["role"], row["name"], row["has_common_prompt"]) for row in missing["prompts"]] == expected


@pytest.mark.asyncio
async def test_a_step_whose_option_nobody_knows_is_named(tmp_path: Path) -> None:
    env = _env(tmp_path)

    missing = _missing(env, await env.session(), _yaml(COMMON, marker=STEP_ONLY))

    assert missing["prompts"] == []
    assert missing["steps_without_names"] == [NODE]


@pytest.mark.asyncio
async def test_the_check_answers_for_the_callers_own_session_only(tmp_path: Path) -> None:
    env = _env(tmp_path)
    foreign = await _session_of(env, "bob")

    response = env.client.post(f"/api/sessions/{foreign}/state/yaml/missing-files", json={"yaml": _yaml(COMMON)})

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_a_common_prompt_bound_in_the_same_import_counts(tmp_path: Path) -> None:
    """The step has a common prompt again once its file is bound, so its queries need an answer too."""
    env = _env(tmp_path)
    session_id = await env.session()
    common = {f"node:{NODE}.options.prompt_template": await _prompt_file(env, session_id, "common")}

    refused = await _import(env, session_id, _yaml(MAPPING), inline_blob_bindings=common)

    assert refused.status_code == 400, refused.text
    assert refused.json()["detail"]["error_code"] == "import_prompt_files_missing"
    assert await env.service.get_current_state(session_id) is None

    answered = await _import(
        env, session_id, _yaml(MAPPING), inline_blob_bindings=common, common_prompt_queries=[_slot("q01"), _slot("q02")]
    )

    assert answered.status_code == 200, answered.text
    assert len(await _prompt_cards(env, session_id)) == 1


@pytest.mark.asyncio
async def test_the_check_asks_for_several_files_where_the_source_reads_several(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    yaml = (
        "# redacted-source: letters stripped=blob-linkage\n"
        "sources:\n  letters:\n    plugin: blob_rows\n    on_success: main\n    options: {on_validation_failure: discard}\n"
        "sinks:\n  main:\n    plugin: json\n    on_write_failure: discard\n    options: {schema: {mode: observed}}\n"
    )

    missing = _missing(env, await env.session(), yaml)

    assert missing["sources"] == [{"name": "letters", "takes": "files", "path": None}]


@pytest.mark.asyncio
async def test_the_import_decides_again_after_the_check(tmp_path: Path) -> None:
    """The check only advises: a file that is gone when the import comes is refused there."""
    env = _env(tmp_path)
    session_id = await env.session()
    yaml = _yaml(MAPPING, marker=f"# redacted-source: source stripped=blob-linkage\n{STEP_ONLY}")
    missing = _missing(env, session_id, yaml)
    csv = await env.upload(session_id, "reviews.csv", CSV, "text/csv")
    files = {row["field_path"]: await _prompt_file(env, session_id, row["name"]) for row in missing["prompts"] if row["needed"]}
    with fenced_operation_context(env.service._engine, str(session_id), operation_kind=SessionOperationKind.COMPOSE) as context:
        await env.blobs.delete_blob(uuid.UUID(files[_slot("q02")]["blob_id"]), session_operation_context=context, origin=UserRequest())

    response = env.import_yaml(
        session_id,
        {"yaml": yaml, "source_blob_ids": {"source": str(csv.id)}, "inline_blob_bindings": files, "sink_path_bindings": SINKS},
    )

    assert response.status_code == 404, response.text
    assert await env.service.get_current_state(session_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "yaml",
    [
        pytest.param("sources: [unclosed\n", id="broken"),
        pytest.param("a: &a [x]\nsources: *a\n", id="alias"),
        pytest.param("just text\n", id="no-mapping"),
        pytest.param("", id="empty"),
        pytest.param("sources: {}\n#" + "x" * MAX_RUNTIME_YAML_IMPORT_CHARS, id="too-long"),
    ],
)
async def test_the_check_and_the_import_answer_unusable_yaml_alike(tmp_path: Path, yaml: str) -> None:
    env = _env(tmp_path)
    session_id = await env.session()

    imported = env.import_yaml(session_id, {"yaml": yaml})
    checked = env.client.post(f"/api/sessions/{session_id}/state/yaml/missing-files", json={"yaml": yaml})

    assert imported.status_code in (400, 422)
    assert (checked.status_code, checked.json()) == (imported.status_code, imported.json())


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", ["renamed", "deleted"])
async def test_check_and_import_refuse_a_comment_naming_an_absent_step(tmp_path: Path, edit: str) -> None:
    env = _env(tmp_path)
    session_id = await env.session()
    document = _yaml(COMMON + MAPPING)
    if edit == "renamed":
        document = document.replace("- name: rate", "- name: grade")
    else:
        document = document[: document.index("transforms:")] + document[document.index("sinks:") :]
        document = document.replace("on_success: reviews", "on_success: main")
    checked = env.client.post(f"/api/sessions/{session_id}/state/yaml/missing-files", json={"yaml": document})
    imported = await _import(env, session_id, document)
    assert checked.status_code == imported.status_code == 400
    assert checked.json() == imported.json()
    detail = checked.json()["detail"]
    assert "rate" in detail and "comment line" in detail and "rename" in detail and "delete" in detail
    assert await env.service.get_current_state(session_id) is None


@pytest.mark.asyncio
async def test_the_check_refuses_a_pipeline_that_could_not_be_opened(tmp_path: Path) -> None:
    """The user reads it before filling in files, in the words of the import. Nothing is stored."""
    env = _env(tmp_path)
    session_id = await env.session()
    document = _yaml(COMMON + MAPPING).replace("  main:", "  MAIN:")
    checked = env.client.post(f"/api/sessions/{session_id}/state/yaml/missing-files", json={"yaml": document})
    imported = await _import(env, session_id, document, sink_path_bindings={"MAIN": SINKS["main"]})
    assert checked.status_code == imported.status_code == 400
    assert checked.json() == imported.json()
    assert "could not be opened afterwards" in checked.json()["detail"] and "'MAIN'" in checked.json()["detail"]
    assert _tables_holding_marker(env.service._engine, "MAIN") == set()
    assert await env.service.get_current_state(session_id) is None


@pytest.mark.asyncio
async def test_check_and_import_accept_a_renamed_step_with_its_comment_updated(tmp_path: Path) -> None:
    env = _env(tmp_path)
    session_id = await env.session()
    marker = _options_line("queries.q01.template").replace("rate", "grade")
    document = _yaml(COMMON + MAPPING, marker=marker).replace("- name: rate", "- name: grade")
    (prompt,) = _missing(env, session_id, document)["prompts"]
    assert prompt["field_path"] == "node:grade.options.queries.q01.template"
    imported = await _import(env, session_id, document, common_prompt_queries=[prompt["field_path"]])
    assert imported.status_code == 200, imported.text


@pytest.mark.asyncio
async def test_check_and_import_keep_the_structured_prompt_error_code(tmp_path: Path) -> None:
    env = _env(tmp_path)
    session_id = await env.session()
    document = _yaml(
        f"    prompt_template:\n      blob_ref: {uuid.uuid4()}\n      mode: inline_content\n      sha256: {'a' * 64}\n"
        "    prompt_template_parts:\n    - kind: text\n      text: Review this\n",
        marker="",
    )
    checked = env.client.post(f"/api/sessions/{session_id}/state/yaml/missing-files", json={"yaml": document})
    imported = env.import_yaml(session_id, {"yaml": document})
    assert checked.status_code == imported.status_code == 400
    assert checked.json() == imported.json()
    assert checked.json()["detail"]["error_code"] == "prompt_template_parts_required"


def _tables_holding_marker(engine: Engine, marker: str) -> set[str]:
    metadata = MetaData()
    with engine.connect() as connection:
        metadata.reflect(bind=connection)
        assert metadata.tables
        return {
            table.name for table in metadata.tables.values() if any(marker in repr(tuple(row)) for row in connection.execute(select(table)))
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "status"),
    [("accepted", 200), ("broken-yaml", 400), ("repeated-key", 400), ("refused-plugin", 422)],
    ids=["accepted", "broken-yaml", "repeated-key", "refused-plugin"],
)
async def test_missing_files_check_neither_stores_nor_logs_the_document(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, case: str, status: int
) -> None:
    env = _env(tmp_path)
    session_id = await env.session()
    marker = f"unpublished-draft-text-{uuid.uuid4().hex}"
    prompt = COMMON.replace("COMMON", marker)
    document = _yaml(prompt + MAPPING).replace(
        "      on_validation_failure:", "      path: /etc/private-input.csv\n      on_validation_failure:"
    )
    if case == "broken-yaml":
        document += "unfinished: [\n"
    elif case == "repeated-key":
        document += f"{marker}: 1\n{marker}: 2\n"
    elif case == "refused-plugin":
        document = document.replace("plugin: llm", "plugin: absent_transform")
    assert marker in document
    statements: list[str] = []
    parameters: list[str] = []

    def record_sql(_conn: Any, _cursor: Any, statement: str, params: Any, _context: Any, _many: bool) -> None:
        statements.append(statement)
        parameters.append(repr(params))

    engine = env.service._engine
    settings = env.app.state.settings
    (settings.data_dir / "runs").mkdir(exist_ok=True)
    with LandscapeDB.from_url(settings.get_landscape_url()) as audit:
        event.listen(engine, "before_cursor_execute", record_sql)
        try:
            with caplog.at_level(logging.DEBUG), capture_logs() as logs:
                response = env.client.post(f"/api/sessions/{session_id}/state/yaml/missing-files", json={"yaml": document})
        finally:
            event.remove(engine, "before_cursor_execute", record_sql)
        assert response.status_code == status, response.text
        result = response.json()
        if case == "accepted":
            assert result["sources"][0]["path"] == "/etc/private-input.csv"
        elif case == "broken-yaml":
            assert result["detail"].startswith("YAML parse failed")
        elif case == "repeated-key":
            assert result["detail"].startswith(f"duplicate YAML mapping key '{marker}'")
        else:
            assert result["detail"]["error_code"] == "plugin_not_installed"
            assert result["detail"]["plugin_id"] == "transform:absent_transform"
        assert _tables_holding_marker(engine, marker) == set()
        assert _tables_holding_marker(audit.engine, marker) == set()
    assert statements and any(sql.lstrip().upper().startswith("SELECT") for sql in statements)
    assert not [sql for sql in statements if sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "REPLACE"))]
    assert await env.service.get_current_state(session_id) is None
    assert await env.pending(session_id) == []
    # Only the refusal of a repeated key names a part of the document, and only to its sender.
    assert (marker in repr(result)) is (case == "repeated-key")
    telemetry = env.app.state.sessions_telemetry
    assert telemetry is env.service._telemetry
    counters = astuple(telemetry)
    assert counters
    for counter in counters:
        assert isinstance(counter, _FakeCounter)
        assert marker not in repr(counter.calls)
    for text in ("private-input.csv", "unpublished-draft-text", marker):
        assert text not in repr(statements) and text not in repr(parameters)
        assert text not in repr(logs) and text not in caplog.text
        assert all(text not in repr(vars(record)) for record in caplog.records)

    plain = {"yaml": _yaml(COMMON, marker="")}
    check = f"/api/sessions/{session_id}/state/yaml/missing-files"
    second = await env.session()
    later = [env.client.post(f"/api/sessions/{second}/state/yaml/missing-files", json=plain)]
    alice = env.app.dependency_overrides[get_current_user]
    await _session_of(env, "bob")
    with engine.begin() as conn:
        grant_test_pipeline_user(conn, identity_id="bob")
    env.app.dependency_overrides[get_current_user] = lambda: UserIdentity(user_id="bob", username="bob")
    later += [env.client.get("/api/sessions"), env.client.get(f"/api/sessions/{session_id}/state"), env.client.post(check, json=plain)]
    env.app.dependency_overrides[get_current_user] = alice
    assert [answer.status_code for answer in later] == [200, 200, 404, 404]
    assert all(text not in answer.text for answer in later for text in ("private-input.csv", marker))

    imported = await _import(env, session_id, _yaml(prompt, marker=""))
    assert imported.status_code == 200, imported.text
    assert composition_states_table.name in _tables_holding_marker(engine, marker)


@pytest.mark.asyncio
async def test_the_check_does_not_tell_whether_a_file_exists(tmp_path: Path) -> None:
    """A file of another session gets the row that a file nobody has gets, and its path reaches no log."""
    env = _env(tmp_path)
    session_id = await env.session()
    other = await _session_of(env, "bob")
    theirs = str((await env.upload(other, "reviews.csv", CSV, "text/csv")).storage_path)
    nobodys = theirs.replace("reviews.csv", "nothing.csv")
    assert Path(theirs).exists() and theirs != nobodys and not Path(nobodys).exists()

    rows = []
    with capture_logs() as logs:
        for path in (theirs, nobodys):
            yaml = _yaml(COMMON, marker="").replace(
                "      on_validation_failure: discard\n", f"      on_validation_failure: discard\n      path: {path}\n"
            )
            (row,) = _missing(env, session_id, yaml)["sources"]
            assert row.pop("path") == path
            rows.append(row)

    assert rows[0] == rows[1]
    assert theirs not in repr(logs) and nobodys not in repr(logs)
