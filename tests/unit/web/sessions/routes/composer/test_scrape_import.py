"""Keep one scrape field or drop both. The second import always uses the real GET response."""

from dataclasses import replace
from uuid import UUID

import pytest
import yaml
from tests.unit.web.sessions.routes.composer import test_decision_cards_follow_the_draft as cards
from tests.unit.web.sessions.routes.composer import test_explicit_approve_accept_review_cards as edit
from tests.unit.web.sessions.routes.composer import test_import_missing_prompt_files as seed

from elspeth.web.dependencies import create_catalog_service
from elspeth.web.interpretation_state import (
    RAW_HTML_CLEANUP_REVIEW_DRAFT,
    RAW_HTML_CLEANUP_USER_TERM,
    InterpretationReviewPending,
    materialize_state_for_execution,
)

pytestmark = pytest.mark.asyncio

# User input, with the same HTTP identity and file bindings as the import suite.
DOCUMENT = """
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
  on_success: scraped
  on_error: discard
  options:
    schema: {mode: observed}
    url_field: review
    content_field: content
    fingerprint_field: fingerprint
    http: {scraping_reason: 'Check pages', abuse_contact: 'ops@dta.gov.au'}
- name: cleanup
  plugin: field_mapper
  input: scraped
  on_success: main
  on_error: discard
  options:
    schema: {mode: observed}
    select_only: true
    mapping: {review: review, content: content}
sinks:
  main:
    plugin: json
    on_write_failure: discard
    options: {format: json, schema: {mode: observed}}
"""
RULE = {"kind": "pipeline_decision", "user_term": RAW_HTML_CLEANUP_USER_TERM, "draft": RAW_HTML_CLEANUP_REVIEW_DRAFT}


async def head(h):
    record = await h.service.get_current_state(h.session_id)
    return record.id, edit.state_from_record(record)


async def review(h, *, drop):
    _, state = await head(h)
    mapper = next(node for node in state.nodes if node.plugin == "field_mapper")
    patch = {"interpretation_requirements": [RULE]}
    if drop:
        patch["mapping"] = {"review": "review"}
    # Re-send the complete mapper so a recursive patch cannot preserve content.
    node = {
        "id": mapper.id,
        "plugin": mapper.plugin,
        "node_type": "transform",
        "input": mapper.input,
        "on_success": mapper.on_success,
        "on_error": mapper.on_error,
        "options": {**edit.deep_thaw(mapper.options), **patch},
    }
    before = h.provider.calls
    await edit._compose_turn(
        h,
        lambda *_: (
            edit._call("upsert_node", node, "drop" if drop else "review"),
            edit._call(
                "request_interpretation_review",
                {"affected_node_id": mapper.id, **{k: RULE[k] for k in ("kind", "user_term")}},
                "stage-drop" if drop else "stage-review",
            ),
            edit._make_llm_response(content="Please review the cleanup."),
        ),
        "Drop the raw fields and prepare the review." if drop else "Prepare the missing review of the field mapping.",
    )
    assert h.provider.calls > before


async def approve(h):
    (card,) = [c for c in await cards._open_cards(h) if c["user_term"] == RAW_HTML_CLEANUP_USER_TERM]
    before = h.provider.calls
    r = await cards._decide(h, UUID(card["id"]))
    assert r.status_code == 200, r.text
    assert h.provider.calls == before


@pytest.mark.parametrize("mode", ["preserve", "ordinary", "opt_out", "malformed"])
async def test_scrape_round_trip_preserves_review_debt(tmp_path, monkeypatch, mode):
    env = seed._Env(tmp_path)
    monkeypatch.setattr(edit, "_make_app", lambda _: (env.app, env.service))
    monkeypatch.setattr(edit, "_mock_catalog", create_catalog_service)
    first = await edit._empty_harness(tmp_path, monkeypatch, "auto_commit")
    env.app.state.composer_service = first.composer
    r = await seed._import(env, first.session_id, DOCUMENT)
    assert r.status_code == 200, r.text
    h = first.with_start(*await head(first))
    if mode != "preserve":
        await review(h, drop=True)
        await approve(h)
    exported = env.client.get(f"/api/sessions/{h.session_id}/state/yaml")
    assert exported.status_code == 200, exported.text
    document = exported.json()["yaml"]
    assert sorted(node["plugin"] for node in yaml.safe_load(document)["transforms"]) == ["field_mapper", "web_scrape"]
    fresh = replace(first, session_id=await env.session())
    await fresh.service.update_composer_preferences(fresh.session_id, trust_mode="auto_commit", density_default="high", actor="user:alice")
    if mode == "opt_out":
        assert env.client.post(f"/api/sessions/{fresh.session_id}/interpretations/opt_out").status_code == 200
    if mode == "malformed":
        data = yaml.safe_load(document)
        mapper = next(n for n in data["transforms"] if n["plugin"] == "field_mapper")
        mapper["options"]["interpretation_requirements"] = [{"kind": "pipeline_decision", "user_term": RAW_HTML_CLEANUP_USER_TERM}]
        document = yaml.safe_dump(data)
    before = h.provider.calls
    r = await seed._import(env, fresh.session_id, document)
    assert h.provider.calls == before
    if r.status_code != 200:
        assert await fresh.service.get_current_state(fresh.session_id) is None
        assert await edit._pending_cards(fresh) == []
    if mode == "malformed":
        assert r.status_code == 400
        return
    assert r.status_code == 200, r.text
    h = fresh.with_start(*await head(fresh))
    assert not any(c.user_term == RAW_HTML_CLEANUP_USER_TERM for c in await edit._pending_cards(h))
    if mode == "preserve":
        assert not any(site.user_term == RAW_HTML_CLEANUP_USER_TERM for site in edit.interpretation_sites(h.seed_state))
        return
    blocked = materialize_state_for_execution(h.seed_state)
    assert isinstance(blocked, InterpretationReviewPending) and any(s.user_term == RAW_HTML_CLEANUP_USER_TERM for s in blocked.sites)
    await edit._compose_turn(
        h,
        lambda *_: (edit._make_llm_response(content="It drops the raw page fields."),),
        "Explain the mapping only. Do not change anything.",
    )
    assert h.provider.calls > before and (await head(h))[0] == h.seed_state_id
    assert not any(c.user_term == RAW_HTML_CLEANUP_USER_TERM for c in await edit._pending_cards(h))
    await review(h, drop=False)
    if mode == "ordinary":
        await approve(h)
    else:
        rows = env.client.get(f"/api/sessions/{h.session_id}/interpretations/opt_out_summary").json()["events"]
        assert any(e["user_term"] == RAW_HTML_CLEANUP_USER_TERM and e["resolved_at"] for e in rows)
    assert not any(s.user_term == RAW_HTML_CLEANUP_USER_TERM for s in edit.interpretation_sites((await head(h))[1]))
