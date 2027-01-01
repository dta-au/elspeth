"""Public YAML carries open decisions without changing the private prompt."""

from dataclasses import replace
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts.hashing import stable_hash
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.yaml_generator import generate_public_yaml, generate_yaml, public_export_redaction_header
from elspeth.web.composer.yaml_importer import composition_state_from_runtime_yaml
from elspeth.web.interpretation_state import materialize_state_for_authoring
from tests.unit.web.sessions.test_import_source_binding_prompt_file import _yaml


def draft(term: str = "very cool", *, repeated: bool = False) -> CompositionState:
    doc = yaml.safe_load(_yaml(node_extra="    prompt_template: 'Rate {{ row.review }}'\n"))
    options = doc["transforms"][0]["options"]
    del options["profile"]
    options.update(provider="openrouter", model="stand/in")
    state = composition_state_from_runtime_yaml(yaml.safe_dump(doc))
    node = state.nodes[0]
    row = {
        "id": "style",
        "kind": "vague_term",
        "user_term": term,
        "status": "pending",
        "draft": "private suggestion",
        "event_id": None,
        "accepted_value": None,
        "accepted_artifact_hash": None,
        "resolved_prompt_template_hash": None,
    }
    ref = {"kind": "interpretation_ref", "requirement_id": "style"}
    parts = [{"kind": "text", "text": "Rate "}, ref]
    rows = [row]
    if repeated:
        parts.extend(
            [
                {"kind": "text", "text": " and "},
                ref,
                {"kind": "text", "text": " or "},
                {"kind": "interpretation_ref", "requirement_id": "tone"},
            ]
        )
        rows.append(
            dict(
                row,
                id="tone",
                user_term="mood",
                status="resolved",
                event_id="accepted",
                accepted_value="cheerful",
                resolved_prompt_template_hash=stable_hash("cheerful"),
            )
        )
    parts.append({"kind": "text", "text": " for {{ row.review }}"})
    options.update(interpretation_requirements=rows, prompt_template_parts=parts)
    return materialize_state_for_authoring(replace(state, nodes=(replace(node, options=options),)))


def test_open_term_export() -> None:
    state = draft(repeated=True)
    body = generate_public_yaml(state)
    assert (
        yaml.safe_load(body)["transforms"][0]["options"]["prompt_template"]
        == "Rate {{interpretation:very cool}} and {{interpretation:very cool}} or cheerful for {{ row.review }}"
    )
    assert "pending interpretation" not in body
    assert "pending interpretation" in generate_yaml(state)
    header = public_export_redaction_header(state)
    assert "rate_step" in header and "replace" in header.lower()
    assert header.count("replace the placeholder") == 1
    assert all(x not in header for x in ("private suggestion", "cheerful", "row.review", "stand/in", "mood"))


def test_two_open_terms_and_profile_owned_model() -> None:
    state = draft(repeated=True)
    node = state.nodes[0]
    first, second = node.options["interpretation_requirements"]
    options = dict(node.options)
    del options["model"], options["provider"]
    options.update(profile="task-role", interpretation_requirements=[first, dict(first, id=second["id"], user_term="mood")])
    state = materialize_state_for_authoring(replace(state, nodes=(replace(node, options=options),)))
    prompt = yaml.safe_load(generate_public_yaml(state))["transforms"][0]["options"]["prompt_template"]
    assert prompt == "Rate {{interpretation:very cool}} and {{interpretation:very cool}} or {{interpretation:mood}} for {{ row.review }}"
    header = public_export_redaction_header(state)
    assert header.count("replace the placeholder") == 2
    assert "model" not in header


@pytest.mark.parametrize("term", ["a{b}c", "x" * 5000], ids=["braces", "long"])
def test_marker_is_importable_yaml_even_for_unusual_terms(term: str) -> None:
    from elspeth.web.validation import INTERPRETATION_PLACEHOLDER_RE

    state = draft(term)
    text = public_export_redaction_header(state) + generate_public_yaml(state)
    prompt = yaml.safe_load(text)["transforms"][0]["options"]["prompt_template"]
    assert INTERPRETATION_PLACEHOLDER_RE.search(prompt)
    assert term in text


def test_local_answer_lists_decisions_outside_yaml(tmp_path: Path) -> None:
    from tests.unit.composer_mcp.test_server import _dispatch_session_once, _valid_state_with_no_edge_contracts

    state = draft()
    state = replace(
        state,
        nodes=(replace(state.nodes[0], options={**state.nodes[0].options, "system_prompt": "Rate the review."}),),
        outputs=(
            replace(
                state.outputs[0],
                options={"schema": {"mode": "observed"}, "collision_policy": "auto_increment", "mode": "write", "path": "out.json"},
            ),
        ),
    )
    answer = _dispatch_session_once("generate_yaml", {}, state, tmp_path)
    assert answer["success"], answer
    assert "{{interpretation:very cool}}" in answer["data"]
    assert not answer["data"].startswith("#")
    assert answer["open_decisions"] and answer["open_decisions"] == [
        line[2:] for line in public_export_redaction_header(state).splitlines() if line.startswith("# Open")
    ]
    closed = _dispatch_session_once("generate_yaml", {}, _valid_state_with_no_edge_contracts(), tmp_path)
    assert closed["open_decisions"] == []


@pytest.mark.asyncio
async def test_export_repair_and_import(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.web.plugin_policy.models import PluginId
    from elspeth.web.sessions.converters import composition_save_columns
    from elspeth.web.sessions.protocol import CompositionStateData
    from tests.unit.web.sessions.test_import_source_binding_prompt_file import CSV, SINK_BINDING, _Env
    from tests.unit.web.sessions.test_routes import _install_restricted_plugin_policy, _save_test_composition_state

    env = _Env(tmp_path)
    sid = await env.session()
    await _save_test_composition_state(
        env.service, sid, CompositionStateData(**composition_save_columns(draft())), provenance="session_seed"
    )
    url = f"/api/sessions/{sid}/state/yaml"
    assert env.client.get(url).status_code == 409
    _install_restricted_plugin_policy(env.app, PluginId("transform", "llm"))
    resp = env.client.get(url)
    assert resp.status_code == 200, resp.text
    text = resp.json()["yaml"]
    assert "replace" in text.lower() and "before" in text and "import" in text
    env = _Env(tmp_path / "import")
    target = await env.session()
    blob = await env.upload(target, "reviews.csv", CSV, "text/csv")
    bindings = {"source_blob_ids": {"source": str(blob.id)}, "sink_path_bindings": SINK_BINDING}
    refused = env.import_yaml(target, {"yaml": text, **bindings})
    assert refused.status_code == 400, refused.text
    detail = refused.json()["detail"]
    assert "{{interpretation:<term>}}" in detail and "replace" in detail.lower() and "import again" in detail
    assert await env.service.get_current_state(target) is None and not await env.pending(target)
    corrected = text.replace("{{interpretation:very cool}}", "visually appealing")
    imported = env.import_yaml(target, {"yaml": corrected, **bindings})
    assert imported.status_code == 200, imported.text
    saved = await env.service.get_current_state(target)
    assert saved is not None
    assert saved.nodes[0]["options"]["prompt_template"] == "Rate visually appealing for {{ row.review }}"
    # The CLI needs local bindings in place of the Web session's upload.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "input.csv").write_bytes(CSV)
    doc = yaml.safe_load(corrected)
    doc["sources"]["source"]["options"]["path"] = "input.csv"
    doc["sinks"]["main"]["options"]["path"] = "output.json"
    doc["transforms"][0]["options"].update(api_key="fake-key-for-validation", base_url="https://testserver/v1")
    (tmp_path / "settings.yaml").write_text(yaml.safe_dump(doc))
    result = CliRunner().invoke(app, ["validate", "--settings", "settings.yaml"])
    assert result.exit_code == 0, result.output


def test_all_review_kinds_have_advice_even_without_removed_paths() -> None:
    from elspeth.contracts.composer_interpretation import InterpretationKind
    from elspeth.web.interpretation_state import REGISTERED_PIPELINE_DECISION_USER_TERMS, pending_execution_interpretation_sites

    labels = {
        "gate_condition_authored": "gate condition",
        "web_scrape_http_identity": "web request identity",
        "drop_raw_html_fields": "raw HTML",
        "prompt_injection_shield_recommendation": "prompt shield",
    }
    assert labels.keys() == REGISTERED_PIPELINE_DECISION_USER_TERMS
    state = draft()
    source = state.sources["source"]
    invented = replace(
        source,
        options={
            **source.options,
            "source_authoring": {"modality": "llm_generated", "content_hash": "a" * 64, "review_event_id": None, "resolved_kind": None},
        },
    )
    contract = replace(source, options={"schema": {"mode": "observed"}})
    node = state.nodes[0]
    kinds = set()
    for src in (source, invented, contract):
        case = replace(state, sources={"source": src})
        kinds.update(s.kind for s in pending_execution_interpretation_sites(case))
        header = public_export_redaction_header(case)
        assert "Open" in header and "prompt" in header and "model" in header
        if src is invented:
            assert "generated source" in header
        if src is contract:
            assert "source fields" in header
    for term, label in labels.items():
        row = dict(node.options["interpretation_requirements"][0], kind="pipeline_decision", user_term=term, id="choice")
        step = replace(
            node,
            options={
                **node.options,
                "interpretation_requirements": [row],
                "prompt_template_parts": None,
                "prompt_template": "Read {{ row.review }}",
            },
        )
        case = replace(state, nodes=(step,))
        kinds.update(s.kind for s in pending_execution_interpretation_sites(case))
        assert label in public_export_redaction_header(case)
    assert kinds == set(InterpretationKind)


@pytest.mark.asyncio
async def test_bare_term_refusal_explains_replacement(tmp_path: Path) -> None:
    from tests.unit.web.sessions.test_import_source_binding_prompt_file import CSV, SINK_BINDING, _Env

    env = _Env(tmp_path)
    sid = await env.session()
    blob = await env.upload(sid, "reviews.csv", CSV, "text/csv")
    doc = _yaml(node_extra="    prompt_template: 'Rate {{interpretation:cool}} for {{ row.review }}'\n")
    refused = env.import_yaml(sid, {"yaml": doc, "source_blob_ids": {"source": str(blob.id)}, "sink_path_bindings": SINK_BINDING})
    assert refused.status_code == 400
    assert "replace {{interpretation:<term>}}" in refused.json()["detail"].lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("supplied", [False, True], ids=["inferred-cleanup", "cleanup-without-draft"])
async def test_mixed_open_review_refusal_explains_each_repair(tmp_path: Path, supplied: bool) -> None:
    from elspeth.contracts.composer_interpretation import InterpretationKind
    from elspeth.web.composer.tools._common import _pending_interpretation_requirement
    from elspeth.web.interpretation_state import (
        RAW_HTML_CLEANUP_USER_TERM,
        InterpretationReviewPending,
        materialize_state_for_execution,
    )
    from elspeth.web.sessions.converters import state_from_record
    from tests.unit.web.sessions.test_import_source_binding_prompt_file import CSV, SINK_BINDING, _Env

    env = _Env(tmp_path)
    sid = await env.session()
    blob = await env.upload(sid, "reviews.csv", CSV, "text/csv")
    doc = yaml.safe_load(_yaml(node_extra="    prompt_template: 'Rate {{interpretation:cool}} for {{ row.review }}'\n"))
    doc["sources"]["source"]["on_success"] = "raw"
    doc["transforms"] = [
        {
            "name": "fetch",
            "plugin": "web_scrape",
            "input": "raw",
            "on_success": "fetched",
            "on_error": "discard",
            "options": {
                "schema": {"mode": "observed"},
                "url_field": "review",
                "content_field": "html",
                "fingerprint_field": "fingerprint",
                "format": "raw",
                "http": {"abuse_contact": "operator@example.org", "scraping_reason": "test"},
            },
        },
        {
            "name": "drop",
            "plugin": "field_mapper",
            "input": "fetched",
            "on_success": "reviews",
            "on_error": "discard",
            "options": {"schema": {"mode": "observed"}, "mapping": {"review": "review"}, "select_only": True},
        },
        *doc["transforms"],
    ]
    if supplied:
        requirement = _pending_interpretation_requirement(
            requirement_id="cleanup", kind=InterpretationKind.PIPELINE_DECISION, user_term=RAW_HTML_CLEANUP_USER_TERM, draft=""
        )
        doc["transforms"][1]["options"]["interpretation_requirements"] = [requirement]
    bindings = {"source_blob_ids": {"source": str(blob.id)}, "sink_path_bindings": SINK_BINDING}
    text = yaml.safe_dump(doc)
    refused = env.import_yaml(sid, {"yaml": text, **bindings})

    assert refused.status_code == 400
    detail = refused.json()["detail"]
    assert "rate_step:vague_term" in detail
    assert "Replace {{interpretation:<term>}}" in detail
    assert await env.service.get_current_state(sid) is None and not await env.pending(sid)

    replaced = env.import_yaml(sid, {"yaml": text.replace("{{interpretation:cool}}", "visually appealing"), **bindings})
    if supplied:
        assert "drop:pipeline_decision" in detail and "cannot be imported as written" in detail
        assert replaced.status_code == 400
        assert "drop:pipeline_decision" in replaced.json()["detail"]
        assert "cannot be imported as written" in replaced.json()["detail"]
        assert await env.service.get_current_state(sid) is None and not await env.pending(sid)
    else:
        assert "drop:pipeline_decision" not in detail
        assert replaced.status_code == 200, replaced.text
        saved = await env.service.get_current_state(sid)
        assert saved is not None
        blocked = materialize_state_for_execution(state_from_record(saved))
        assert isinstance(blocked, InterpretationReviewPending)
        assert any(site.component_id == "drop" and site.user_term == RAW_HTML_CLEANUP_USER_TERM for site in blocked.sites)
