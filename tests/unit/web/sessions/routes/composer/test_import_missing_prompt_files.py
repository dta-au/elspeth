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
import uuid
from pathlib import Path
from typing import Any

import pytest
from structlog.testing import capture_logs
from tests.fixtures.composer_fakes import StaticPluginSnapshotFactory
from tests.fixtures.identities import ensure_test_identity
from tests.helpers.session_fences import fenced_operation_context
from tests.unit.web.sessions.test_import_source_binding_prompt_file import CSV, _Env
from tests.unit.web.sessions.test_routes import _close_app_session_engines as _close_app_session_engines

from elspeth.contracts.composer_effect_receipts import UserRequest
from elspeth.contracts.composer_interpretation import InterpretationKind, InterpretationSurfaceOrigin
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.web.composer.interpretation_surfacing import surface_pending_interpretation_reviews_for_state
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.state import CompositionState, llm_queries_without_own_prompt, llm_queries_without_prompt
from elspeth.web.composer.tools.sessions import _assert_affected_component
from elspeth.web.composer.yaml_importer import MAX_RUNTIME_YAML_IMPORT_CHARS, composition_state_from_runtime_yaml
from elspeth.web.config import WebSettings
from elspeth.web.interpretation_state import InterpretationReviewPending, interpretation_sites, materialize_state_for_execution
from elspeth.web.paths import managed_blob_directory
from elspeth.web.plugin_policy.availability import build_plugin_snapshot
from elspeth.web.plugin_policy.compiler import compile_web_plugin_policy
from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry, RuntimeWebPluginConfig
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.protocol import CompositionStateData, InterpretationPlaceholderConsumedError
from elspeth.web.sessions.routes.composer.state import _redaction_marker_node_options

NODE = "rate"
SINKS = {"main": {"path": {"folder": "outputs", "relative_path": "out.json"}}}
COMMON = "    prompt_template: \"COMMON {{ row['review'] }}\"\n"
# The comment lines of a real export. The first form names the step only.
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


def _slot(selector: str) -> str:
    return f"node:{NODE}.options.queries.{selector}.template"


async def _import(env: _Env, session_id: uuid.UUID, yaml: str, **fields: Any) -> Any:
    csv = await env.upload(session_id, "reviews.csv", CSV, "text/csv")
    return env.import_yaml(session_id, {"yaml": yaml, "source_blob_ids": {"source": str(csv.id)}, "sink_path_bindings": SINKS, **fields})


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
    assert await _prompt_cards(env, session_id) == []
    # The step still counts as not reviewed, so the run gate stays shut on its own.
    record = await env.service.get_current_state(session_id)
    assert record is not None
    gate = materialize_state_for_execution(state_from_record(record))
    assert isinstance(gate, InterpretationReviewPending)
    assert [(site.component_id, site.kind) for site in gate.sites] == [(NODE, InterpretationKind.LLM_PROMPT_TEMPLATE)]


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
    assert _error_codes(whole) == ["interpretation_review_pending"]
    snapshot = await env.approve_prompt_card(session_id)
    assert {binding["field_path"]: binding["text"] for binding in snapshot["bindings"]} == {
        f"queries.{first}.template": "Q01 {{ row['review'] }}\n",
        f"queries.{second}.template": "Q02 {{ row['review'] }}\n",
    }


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
    state = composition_state_from_runtime_yaml(_yaml(MAPPING, marker=""))
    term = next(site.user_term for site in interpretation_sites(state))
    with pytest.raises(ToolArgumentError) as refused:
        _assert_affected_component(state, NODE, InterpretationKind.LLM_PROMPT_TEMPLATE, term)
    assert refused.value.argument == "affected_node_id"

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
        (f"# redacted-node: {NODE} stripped=blob-linkage options=[1]\n", {NODE: None}),
        (f"# redacted-node: {NODE} stripped=blob-linkage options=[broken]\n", {NODE: None}),
        (STEP_ONLY.replace("\n", "\r\n"), {NODE: None}),
        (f"name: '# redacted-node: {NODE} stripped=blob-linkage'\n", {}),
        ("", {}),
    ],
)
def test_marker_line_is_read_whole_or_as_naming_no_option(line: str, expected: dict[str, frozenset[str] | None]) -> None:
    assert _redaction_marker_node_options(f"# before\n{line}sources: {{}}\n") == expected


def test_queries_without_a_prompt() -> None:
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
async def test_an_import_with_every_listed_row_answered_is_ready(tmp_path: Path) -> None:
    """An export of an earlier release: input, prompts and output are all left out, and the list is enough to complete it."""
    env = _env(tmp_path)
    session_id = await env.session()
    yaml = _yaml(
        MAPPING,
        marker=f"# redacted-source: source stripped=blob-linkage,local-path\n{STEP_ONLY}# redacted-output: main stripped=local-path\n",
    )

    missing = _missing(env, session_id, yaml)

    assert missing["sources"] == [{"name": "source", "takes": "file", "path": None}]
    assert missing["outputs"] == [{"name": "main", "option": "path"}]
    assert missing["steps_without_names"] == []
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
    assert _error_codes(response) == ["interpretation_review_pending"]
    assert len((await env.approve_prompt_card(session_id))["bindings"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("marker", "path_line", "listed"),
    [
        pytest.param("# redacted-source: source stripped=local-path\n", "", True, id="left-out-by-the-export"),
        pytest.param("", "      path: /etc/reviews.csv\n", True, id="path-not-allowed"),
        pytest.param("", "      path: {blobs}/other/reviews.csv\n", True, id="unbound-session-file"),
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
