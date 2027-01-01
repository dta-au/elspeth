"""File edits through the Composer, its approval route and the direct Python surfaces."""

import json
import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal
from unittest.mock import Mock, call, patch
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from elspeth.contracts.blobs import BlobCreator
from elspeth.contracts.composer_audit import SchemaViolation, SchemaViolationCode, ToolArgumentErrorCategory
from elspeth.contracts.composer_effect_receipts import UserRequest
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.enums import CreationModality
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.secrets import ResolvedSecret, SecretInventoryItem
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.plugins.sources.blob_rows import BlobRowsSource
from elspeth.plugins.sources.csv_source import CSVSource
from elspeth.web import interpretation_state
from elspeth.web.blobs.service import BlobServiceImpl, _row_to_blob_record
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer import audit, provider_gateway, tool_batch, tool_error_payloads
from elspeth.web.composer.diagnostic_evidence import ComposerDiagnosticEvidence
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.service import ComposerServiceImpl
from elspeth.web.composer.state import CompositionState, SourceSpec
from elspeth.web.composer.tool_admission import AdmissionCapture
from elspeth.web.composer.tools import _dispatch, wire_projection
from elspeth.web.composer.tools._common import ToolContext, _serialize_set_pipeline_node
from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME
from elspeth.web.composer.tools.blobs import WireBlobInlineRefArgumentsModel, _execute_wire_blob_inline_ref
from elspeth.web.composer.tools.sources import _options_with_source_blob_review, _source_authoring_options
from elspeth.web.execution import protocol, retained_inputs
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.secrets.service import ScopedSecretResolver
from elspeth.web.secrets.wiring_policy import SecretWiringRuleSettings
from elspeth.web.sessions import graph_recovery, models, prompt_file_review
from tests.fixtures.factories import make_source_context
from tests.helpers.app_session_engines import APP_SESSION_ENGINES
from tests.helpers.composer_effect_origins import composer_origin, effect_binder
from tests.helpers.secret_audit import recorded_scoped_secret_accesses
from tests.helpers.session_fences import acquire_compose_context
from tests.helpers.tool_calls import SESSION_SCOPE, begin_dispatch, execute_tool
from tests.unit.web.composer import test_blob_inline_tools as inline
from tests.unit.web.composer import test_file_inject_upload_only_tool_parity as parity
from tests.unit.web.composer import test_taught_tool_facts as facts
from tests.unit.web.composer import test_wire_ref_review_reconciliation as reviews
from tests.unit.web.composer._helpers import _clean_advisor_checkpoint, _make_llm_response
from tests.unit.web.composer.conftest import _make_settings
from tests.unit.web.composer.test_compose_loop_wire_decode import _settings_for
from tests.unit.web.composer.test_source_rebind_keeps_description import _execute
from tests.unit.web.composer.tool_contracts import test_contracts as read
from tests.unit.web.composer.tool_contracts import test_edits as edits
from tests.unit.web.composer.tool_contracts.test_contracts import Row
from tests.unit.web.composer.tool_dictionary import blocks, drafts, reference_sentences, snapshot
from tests.unit.web.composer.tool_dictionary import session_store as store
from tests.unit.web.composer.tool_dictionary import web_cases as web
from tests.unit.web.sessions import test_routes as routes

CREATE, DELETE = "create_blob", "delete_blob"
ONE, MANY = "set_source_from_blob", "set_source_from_blobs"
PROMPT, SECRET = "wire_blob_inline_ref", "wire_secret_ref"
ORIGINAL, COPY = edits.BLOB, edits.BOUND
NEW, TABLE, IMAGE, NOTE, FOREIGN, ABSENT, RUN, OTHER = (str(UUID(int=i, version=4)) for i in range(41, 49))
FIELD = "node:classify.options.prompt_template"
NAME = "DISPATCH_REFERENCE"
VALUE = "fixture-violet-63c48a09-cedar"
OLD = "OPENROUTER_API_KEY"
RULES = tuple(SecretWiringRuleSettings(secret=name, component_type="transform", plugin="llm", option_key="api_key") for name in (OLD, NAME))
# Provider calls, chat rows after the user, refusals, direct calls and direct file attempts.
COUNTS = {
    CREATE: (3, 12, 1, 2, 1),
    DELETE: (6, 28, 4, 5, 4),
    ONE: (6, 28, 4, 5, 0),
    MANY: (6, 28, 4, 5, 0),
    PROMPT: (6, 28, 4, 5, 0),
    SECRET: (4, 17, 2, 3, 0),
}
CSV = dict(edits.OBSERVED, delimiter="|", encoding="utf-8-sig")
FILES = {
    ORIGINAL: ("orders.csv", "text/csv", b"order,total\n1,9.50\n"),
    TABLE: ("incoming.csv", "text/csv", b"\xef\xbb\xbforder|total\n72|34.80\n"),
    IMAGE: ("scan.png", "image/png", b"\x89PNG\r\n\x1a\n" + bytes(16)),
    NOTE: ("rules.txt", "text/plain", "Classify café orders.\n".encode()),
    FOREIGN: ("elsewhere.csv", "text/csv", b"other\n5\n"),
    NEW: ("seed.csv", "text/csv", "city,total\r\nZürich,731\r\n".encode()),
}
EDIT: Row = {
    CREATE: {"filename": "seed.csv", "mime_type": "text/csv", "content": "city,total\r\nZürich,731\r\n", "description": "Seed amounts"},
    DELETE: {"blob_id": ORIGINAL},
    ONE: {"blob_id": TABLE, "source_name": "orders", "on_success": "main"},
    MANY: {"blob_ids": [IMAGE, ORIGINAL], "source_name": "orders", "on_success": "main"},
    PROMPT: {"field_path": FIELD, "blob_id": NOTE, "encoding": "utf-8"},
    SECRET: {"name": NAME, "target": "node", "target_id": "classify", "option_key": "api_key"},
}
AFFECTED = {ONE: ["source:orders"], MANY: ["source:orders"], PROMPT: ["classify"], SECRET: ["classify"]}
PENDING = (
    "The proposal is recorded and awaits human approval; it has not been applied. This result's "
    "validation describes the unchanged current pipeline and does not validate the proposed change. "
    "Send no further pipeline changes until the user accepts or rejects this proposal."
)


def calls(n: str) -> Row:
    args = EDIT[n]
    sends = {"extra": dict(args, extra=True)}
    if n in (DELETE, ONE, MANY, PROMPT):
        for key, target in (("unknown", ABSENT), ("foreign", FOREIGN)):
            sends[key] = dict(args, blob_ids=[IMAGE, target]) if n == MANY else dict(args, blob_id=target)
    if n == DELETE:
        sends["bound"] = {"blob_id": COPY}
    elif n == ONE:
        marker = {"blob_ref": TABLE, "mode": "inline_content", "sha256": identity(TABLE)["content_hash"]}
        sends["file_delimiter"] = dict(args, options=dict(CSV, delimiter=marker))
    elif n == MANY:
        sends["duplicate"] = dict(args, blob_ids=[ORIGINAL, COPY])
    elif n == PROMPT:
        sends["binary"] = dict(args, blob_id=IMAGE)
    elif n == SECRET:
        sends["denied"] = dict(args, option_key="other_key")
    return sends | {"edit": args}


def identity(key: str) -> Row:
    name, mime, data = FILES[key]
    return {"blob_id": key, "filename": name, "mime_type": mime, "size_bytes": len(data), "content_hash": sha256(data).hexdigest()}


def upload(c: Any, root: Path, sid: str, key: str, name: str, mime: str, data: bytes) -> None:
    path = root / "blobs" / sid / f"{key}_{name}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    # The proposal holds TABLE against deletion even though it belongs to the assistant.
    row = models.blobs_table.insert().values(
        created_by="assistant" if key == TABLE else "user", status="ready", created_at=datetime.now(UTC)
    )
    row = row.values(id=key, session_id=sid, filename=name, mime_type=mime, storage_path=str(path))
    c.execute(row.values(size_bytes=len(data), content_hash=sha256(data).hexdigest()))


def draft(s: Any, n: str) -> CompositionState:
    base = edits.draft(edits.FILE)
    sink = base.outputs[0]
    outputs = tuple(
        replace(sink, name=name, options=dict(sink.options, path=str(s.root / "outputs" / str(s.sid) / f"{name}.csv")))
        for name in (("main", "returns") if n in (ONE, MANY) else ("main",))
    )
    options = dict(edits.OBSERVED, path=str(s.folder / f"{COPY}_orders.csv"), blob_ref=COPY, mode="bind_source")
    source = SourceSpec("csv", "main", options, "discard")
    if n in (ONE, MANY):
        previous = dict(CSV, path=str(s.folder / "previous.csv"))
        orders = SourceSpec("csv", "main", previous, "returns", "Supplier totals")
        return replace(base, sources={"source": replace(source, on_success="returns"), "orders": orders}, outputs=outputs)
    if n not in (PROMPT, SECRET):
        return replace(base, sources={"source": source}, outputs=outputs)
    node = inline._structured_rating_node(inline._inline_ref_state().nodes[0])
    opts = deep_thaw(node.options)
    reviewed = reviews._llm_state_with_model_review(reviews._MODEL)
    terms = [inline._resolved_rating_slot(), reviewed.nodes[0].options["interpretation_requirements"][0]]
    anchor = interpretation_state.prompt_review_anchor_hash_from_options(opts)
    assert anchor
    terms.append(
        reviews._resolved(
            "prompt_template_review:classify",
            "llm_prompt_template",
            "llm_prompt_template:classify",
            draft=opts["prompt_template"],
            artifact_hash=anchor,
        )
    )
    opts["interpretation_requirements"] = [dict(term, event_id=str(UUID(int=i, version=4))) for i, term in enumerate(terms, 70)]
    first = replace(edits.draft("remove_node").nodes[0], input="start", on_success="rows", on_error="discard")
    nodes = (first, replace(node, options=opts, on_success="main"))
    return replace(base, sources={"source": replace(source, on_success="start")}, outputs=outputs, nodes=nodes)


def expected(s: Any, n: str) -> CompositionState:
    state: CompositionState = s.draft
    if n not in AFFECTED:
        return state
    if n in (ONE, MANY):
        if n == ONE:
            opts: Row = dict(CSV, path=str(s.folder / f"{TABLE}_incoming.csv"), blob_ref=TABLE, mode="bind_source")
            opts.update(_source_authoring_options(CreationModality.VERBATIM, identity(TABLE)["content_hash"], created_by="assistant"))
            opts = dict(_options_with_source_blob_review(opts, mime_type="text/csv", content=FILES[TABLE][2].decode()))
        else:
            entries = [identity(key) for key in (IMAGE, ORIGINAL)]
            for entry in entries:
                entry["payload_ref"] = entry.pop("content_hash")
            fields = ["blob_id", "blob_ref", "blob_filename", "blob_mime_type", "blob_size_bytes"]
            opts = {"blobs": entries, "schema": {"mode": "observed", "guaranteed_fields": fields}}
        source = SourceSpec("csv" if n == ONE else "blob_rows", "main", opts, "returns", "Supplier totals")
        return replace(state, version=2, sources={**state.sources, "orders": source})
    first, node = state.nodes
    options = deep_thaw(node.options)
    if n == SECRET:
        options["api_key"] = {"secret_ref": NAME}
        options["approved_prompt_artifact_hash"] = stable_hash(
            {
                "domain": "elspeth.approved-prompt-artifact.v1",
                "system_prompt": options["system_prompt"],
                "queries": [[None, "Give a 1 to 5"]],
            }
        )
    else:
        digest = identity(NOTE)["content_hash"]
        del options["prompt_template_parts"]
        options["prompt_template"] = {"blob_ref": NOTE, "mode": "inline_content", "sha256": digest}
        label = f"File-backed prompt pending full-content review:\nprompt_template: file {NOTE} (SHA-256 {digest})"
        label += "\n\nBeside the prompt text:\nThe prompt can read every field of the row."
        review = {"id": "prompt_template_review:classify", "kind": "llm_prompt_template", "user_term": "llm_prompt_template:classify"}
        empty = dict.fromkeys(("event_id", "accepted_value", "accepted_artifact_hash", "resolved_prompt_template_hash"))
        model = options["interpretation_requirements"][1]
        options["interpretation_requirements"] = [model, dict(review, draft=label, status="pending", **empty)]
    options["interpretation_requirements"].append(drafts.shield_review("classify", available=True))
    return replace(state, version=2, nodes=(first, replace(node, options=options)))


def seed(s: Any, n: str) -> None:
    edits.seed(s, assistant=n == DELETE)
    (s.root / "outputs" / str(s.sid)).mkdir(parents=True, exist_ok=True)
    (s.folder / "previous.csv").write_bytes(b"order|total\n63|17\n")
    with s.engine.begin() as c:
        now = datetime.now(UTC)
        if n in (PROMPT, SECRET):
            for req in s.draft.nodes[1].options["interpretation_requirements"]:
                c.execute(
                    models.interpretation_events_table.insert().values(
                        id=req["event_id"],
                        session_id=str(s.sid),
                        composition_state_id=s.head,
                        affected_node_id="classify",
                        tool_call_id=req["id"],
                        user_term=req["user_term"],
                        kind=req["kind"],
                        llm_draft=req["draft"],
                        accepted_value=req["draft"],
                        choice="accepted_as_drafted",
                        created_at=now,
                        resolved_at=now,
                        actor="composer-llm",
                        model_identifier="test",
                        model_version="1",
                        provider="test",
                        composer_skill_hash="a" * 64,
                        interpretation_source="user_approved",
                        surface_origin="composer_llm",
                    )
                )
        if n in (CREATE, SECRET):
            return
        other = models.sessions_table.insert().values(id=OTHER, user_id="alice", auth_provider_type="local", title="Other")
        c.execute(other.values(created_at=now, updated_at=now))
        for key in {DELETE: (), ONE: (TABLE,), MANY: (IMAGE,), PROMPT: (NOTE, IMAGE)}[n] + (FOREIGN,):
            upload(c, s.root, OTHER if key == FOREIGN else str(s.sid), key, *FILES[key])


@asynccontextmanager
async def session(root: Path, n: str, path: str) -> AsyncIterator[Any]:
    async with AsyncExitStack() as stack:
        app, ss = routes._make_app(root)
        stack.callback(APP_SESSION_ENGINES.remove, ss._engine)
        stack.callback(ss._engine.dispose)
        dialect = web._STRICT if path.endswith("strict") else ToolContractDialect.NONE
        settings = _make_settings(root, composer_model=_settings_for(dialect).composer_model, secret_wiring_allowlist=RULES)
        resolver = Mock(spec=ScopedSecretResolver)
        resolver.access_recorder.side_effect = lambda kind, run_id=None: recorded_scoped_secret_accesses(kind, run_id)
        resolver.list_refs.return_value = [SecretInventoryItem(key, "server", True, "env") for key in (OLD, NAME)]
        resolver.has_ref.side_effect = lambda user, name: user == "alice" and name in (OLD, NAME)
        resolver.resolve.side_effect = lambda user, name: ResolvedSecret(name, VALUE, "server", "a" * 64)
        files = BlobServiceImpl(ss._engine, root, session_operation_authority=ss.session_operation_authority)
        ss._inline_blob_read = lambda context, key: files.read_blob_content_sync(key, context)
        app.state.settings, app.state.blob_service, app.state.scoped_secret_resolver = settings, files, resolver
        composer = ComposerServiceImpl.for_trained_operator(
            catalog=app.state.catalog_service,
            settings=settings,
            sessions_service=ss,
            session_engine=ss._engine,
            secret_service=resolver,
            blob_service=files,
        )
        assert composer._planner_dialect is dialect
        client = await stack.enter_async_context(AsyncClient(transport=ASGITransport(app=app), base_url="http://test"))
        sid = UUID((await client.post("/api/sessions", json={"title": "Files"})).json()["id"])
        mode: Literal["explicit_approve", "auto_commit"] = "explicit_approve" if path.startswith("stage") else "auto_commit"
        await ss.update_composer_preferences(sid, trust_mode=mode, density_default="high", actor="alice")
        s = SimpleNamespace(sessions=ss, engine=ss._engine, sid=sid, client=client, root=root, composer=composer)
        s.folder = root / "blobs" / str(sid)
        full = app.state.catalog_service
        s.catalog = PolicyCatalogView.for_trained_operator(full, PluginAvailabilitySnapshot.for_trained_operator(full))
        s.path, s.provider, s.stage = path, path in edits.PROVIDERS, path.startswith("stage") and n != CREATE
        s.strict = n not in (ONE, MANY) if path.endswith("strict") else None
        model = {CREATE: "CreateBlob", ONE: "SetSourceFromBlob", SECRET: "_WireSecretRef"}.get(n)
        s.argument = f"{n} arguments" if model else "tool arguments"
        s.rule = f"object conforming to {model}ArgumentsModel" if model else "an object conforming to the declared argument schema"
        s.message_error = f"'{s.argument}' must be {s.rule}, got invalid_schema"
        s.options = {
            "session_engine": ss._engine,
            "data_dir": str(root),
            "session_id": str(sid),
            "user_id": "alice",
            "plugin_snapshot": s.catalog.snapshot,
            "session_operation_authority": ss.session_operation_authority,
            "secret_service": resolver,
            "secret_wiring_policy": composer._secret_wiring_policy,
            "composer_model_identifier": "test",
            "composer_model_version": "1",
            "composer_provider": "test",
            "composer_skill_hash": "a" * 64,
        }
        s.draft = draft(s, n)
        initial = await routes._save_test_composition_state(ss, sid, graph_recovery.checkpoint_data(s.draft), provenance="session_seed")
        s.head = str(initial.id)
        with ss._engine.begin() as c:
            store.add_rows(c, ss._engine, str(sid), s.head, root, finished=True)
        s.retired = store.record_retired_approvals(ss)
        seed(s, n)
        yield s


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [PROMPT, SECRET])
@pytest.mark.parametrize("existing", [False, True])
async def test_reviewed_file_echo(tmp_path: Path, name: str, existing: bool) -> None:
    async with session(tmp_path, name, "default") as s:
        state = interpretation_state.with_prompt_shield_reviews(s.draft, s.catalog.snapshot) if existing else s.draft
        args = calls(name)["edit"]
        async with acquire_compose_context(s.sessions, s.sid) as ctx:
            msg = await s.sessions.add_message(s.sid, "user", "Edit.", writer_principal="route_user_message", session_operation_context=ctx)
            result = execute_tool(
                name,
                args,
                state,
                s.catalog,
                admission=AdmissionCapture.for_call(name, state, session_scope=SESSION_SCOPE, plugin_snapshot=s.catalog.snapshot),
                current_state_id=s.head,
                user_message_id=str(msg.id),
                tool_arguments_hash=stable_hash(args),
                effect_origin=effect_binder(s.engine, ctx, name, str(msg.id)),
                session_operation_context=ctx,
                **s.options,
            )
        assert result.success
        node = result.updated_state.nodes[-1]
        assert sum(row["kind"] == "pipeline_decision" for row in node.options["interpretation_requirements"]) == 1
        assert result.to_dict()["applied_component"]["nodes"] == [_serialize_set_pipeline_node(node)]


async def direct(s: Any, n: str, k: str, args: Row, op: Any) -> tuple[Any, Any]:
    if (s.path, n, k) == ("default", PROMPT, "edit"):
        # Check the handler's review list before response admission can reject it.
        context = ToolContext(s.catalog, s.catalog.snapshot, session_engine=s.engine, session_id=str(s.sid))
        raw = _execute_wire_blob_inline_ref(WireBlobInlineRefArgumentsModel.model_validate(args), s.draft, context)
        assert raw.to_dict()["data"] == {
            "field_path": FIELD,
            "filename": FILES[NOTE][0],
            "superseded_review_ids": ["req-rating"],
        }
    admission = AdmissionCapture.for_call(n, s.draft, session_scope=SESSION_SCOPE, plugin_snapshot=s.catalog.snapshot)
    recorder = audit.BufferingRecorder()

    async def dispatch() -> Any:
        return execute_tool(
            n,
            args,
            s.draft,
            s.catalog,
            admission=admission,
            current_state_id=s.head,
            user_message_id=s.message,
            validate_arguments=s.path != "default",
            raise_schema_argument_errors=s.path in {"audited", "schema-raising"},
            tool_arguments_hash=stable_hash(args),
            effect_origin=effect_binder(s.engine, op, n, s.message),
            **s.options,
        )

    try:
        if s.path == "audited":
            record = begin_dispatch(k, n, args, version_before=1, actor="direct-audited", admission=admission)
            done = await audit.dispatch_with_audit(
                recorder=recorder,
                audit=record,
                do_dispatch=dispatch,
                version_after_provider=lambda x: x.updated_state.version,
                arg_error_payload_factory=lambda exc: tool_error_payloads.arg_error_payload(exc, n),
            )
            result = done.result
        else:
            result = await dispatch()
    except ToolArgumentError as exc:
        assert k == "extra" and s.path != "schema-returning" and type(exc) is ToolArgumentError
        assert (exc.argument, exc.expected, exc.actual_type) == (s.argument, s.rule, "invalid_schema")
        assert exc.code == "schema_validation" and exc.category is ToolArgumentErrorCategory.SCHEMA_SHAPE
        assert exc.safe_message == s.message_error
        assert exc.schema_violations == (SchemaViolation((), SchemaViolationCode("unexpected")),)
        wire = tool_error_payloads.arg_error_payload(exc, n)
    else:
        edits.same_draft(result.updated_state, expected(s, n) if k == "edit" else s.draft)
        wire = result.to_dict()
        if k == "extra":
            assert s.path == "schema-returning" and result.argument_error_category is ToolArgumentErrorCategory.SCHEMA_SHAPE
            assert wire["validation"]["errors"] == [edits.finding("rejected_mutation", answer(s, n, k)["error"], "schema_validation")]
            assert wire["success"] is False and wire["version"] == 1 and wire["affected_nodes"] == []
            wire = wire["data"]
    return recorder.invocations[0] if s.path == "audited" else None, wire


def refusal(n: str, k: str, staged: bool) -> Row:
    target = "source:orders" if n in (ONE, MANY) else None
    if k in ("unknown", "foreign"):
        key = FOREIGN if k == "foreign" else ABSENT
        msg = f"Blob {key} not found" if n == DELETE and not staged else f"Blob '{key}' not found."
        code = {DELETE: "", PROMPT: "inline_blob_missing"}.get(n, "source_blob_unavailable")
    elif k == "bound":
        msg = (
            f"Blob '{COPY}' is referenced by the current composition and cannot be deleted. "
            "Use create_blob for changed content and connect the new file. "
            "Delete the old file in a later turn once the saved pipeline no longer uses it."
        )
        code = "blob_bound_delete"
    elif k == "file_delimiter":
        msg = "A CSV delimiter cannot come from a file. Write the character into the source options."
        code = "plugin_options_invalid"
    elif k == "duplicate":
        msg = f"Blob '{COPY}' has the same content as blob '{ORIGINAL}'; entries must be unique documents."
        code = "source_blob_duplicate"
    elif k == "binary":
        msg = f"Blob '{IMAGE}' is not inline text. Upload or create the prompt as plain text (.txt or .md) and wire that file."
        code = "inline_blob_not_text"
    else:
        assert k == "denied"
        target, code = "node:classify", "unauthorized_secret_ref"
        msg = (
            f"Secret wiring denied: secret '{NAME}' is not authorized for transform plugin 'llm' option 'other_key'. Secret wiring "
            "is deny-by-default; the deployment's server-authored secret_wiring_allowlist must contain a rule matching this exact "
            "secret/component/plugin/option destination before it can be wired."
        )
    error = edits.finding("rejected_mutation", msg, code) | {"severity": "high"}
    return dict(error, rejected_component=target) if target else error


GUIDANCE = {
    "plugin_options_invalid": {
        "explanation": (
            "A component option failed its plugin schema. Read the validator's message in 'detail' or the validation "
            "error's 'message' field to identify the option and requirement."
        ),
        "suggested_fix": (
            "Preserve the user's explicit names, values, types and interface requirements when applying the validator's repair. "
            "A schema-valid spelling does not authorize changing those requirements. If the plugin cannot express them, report "
            "the concrete capability gap and supported alternatives instead of silently changing the request. "
            "If 'detail' or validation.errors[].message requires a deployment value, use the value the user supplied for this deployment "
            "or ask for it. If neither field identifies the option, call get_plugin_schema(<plugin_type>, <plugin_name>) "
            "for exact option shapes and allowed values, fix only the offending options, and re-emit. Common traps: an llm node "
            "must declare the row fields its template reads; [] is for intentional whole-row or computed-key reads and a "
            "field-scoped shield cannot credit it. Observed source schemas report lexical types; created fields use output "
            "declarations or derived types. Declarations use carried field names; template filters and tests must exist; "
            "the llm profile must be one of the enum aliases from get_plugin_schema."
        ),
    },
    "source_blob_unavailable": {
        "explanation": "The source artifact is missing, not ready, or has unavailable stored bytes.",
        "suggested_fix": (
            "Inspect the intended artifact's current readiness through authenticated blob discovery. Keep the requested "
            "binding and resolve its availability before retrying; do not fabricate a replacement or assume an empty input."
        ),
    },
    "source_blob_duplicate": {
        "explanation": "The plural binding repeats a blob identity or canonical document content. No source replacement was applied.",
        "suggested_fix": (
            "Remove the duplicate entries while preserving every distinct intended input and its order. Use authenticated "
            "blob discovery to select the intended artifacts; do not invent identities or change their content."
        ),
    },
    "unauthorized_secret_ref": {
        "explanation": "The deployment has not authorized this exact secret/component/plugin/option destination.",
        "suggested_fix": (
            "Preserve the intended graph and explain the destination refusal. An operator must authorize the exact "
            "destination through the server-authored secret wiring policy if it is required. Availability checks and "
            "repeated wiring attempts cannot grant that authority; do not silently remove or substitute the reference."
        ),
    },
}


def answer(s: Any, n: str, k: str) -> Row:
    if k == "extra":
        return {
            "success": False,
            "error_code": "schema_validation",
            "error": f"Tool '{n}' arguments do not match the declared schema.",
            "validation_errors": [{"loc": [], "type": "unexpected", "msg": "Unexpected value"}],
        }
    applied = k == "edit" and not s.stage
    changed = expected(s, n) if applied else s.draft
    errors = [] if k == "edit" else [refusal(n, k, s.stage)]
    validation = {
        "is_valid": not errors,
        "errors": errors,
        "warnings": [],
        "suggestions": [],
        "semantic_contracts": [],
        "graph_repair_suggestions": [],
    }
    if n in (PROMPT, SECRET):
        warning = (
            "LLM node 'classify' has no authorized prompt-injection shield in front of it — "
            "whoever wrote the text, even in an upload, could steer the model, but you can go on."
        )
        suggestion = (
            "Consider adding error routing to a retention output — failed rows are currently discarded rather than kept for review."
        )
        shield_warning = [edits.finding("node:classify", warning)]
        validation["warnings"] = [] if applied else shield_warning
        validation["suggestions"] = [edits.finding("pipeline", suggestion) | {"severity": "low"}]
    affected = AFFECTED.get(n, []) if applied else []
    result: Row = {"success": not errors, "affected_nodes": affected, "version": changed.version, "validation": validation}
    if errors:
        code = errors[0].get("error_code")
        codes = {code: GUIDANCE[code]} if code in GUIDANCE else {}
        guidance: Row = {"codes": codes}
        if n == PROMPT or k == "bound":
            guidance["explain_tool"] = (
                "To expand an entry not listed under 'validation_guidance.codes', pass its exact error_code as error_text "
                "to explain_validation_error."
            )
        return result if s.stage and n == DELETE else dict(result, validation_guidance=guidance)
    if s.stage:
        summary = f'Delete session file "{ORIGINAL}".' if n == DELETE else f"Apply composer tool {n}."
        return dict(
            result, data={"status": "APPROVAL_REQUIRED", "proposal_id": s.pid, "tool_name": n, "summary": summary, "message": PENDING}
        )
    result["draft_changes"] = []
    if n == MANY:
        result["draft_changes"].append('Source "orders", plugin: "csv" becomes "blob_rows".')
    if n in (ONE, MANY):
        result["draft_changes"].append('Source "orders": other settings change. Their values are hidden.')
    if n in (PROMPT, SECRET):
        result["draft_changes"].append('Node "classify": other settings change. Their values are hidden.')
    result["validation_delta"] = {
        "new_errors": [],
        "resolved_errors": [],
        "new_warnings": [],
        "resolved_warnings": shield_warning if n in (PROMPT, SECRET) else [],
    }
    data = {
        CREATE: dict(identity(NEW), blob_id=s.created if n == CREATE else NEW, originated_in="this_tool_call"),
        DELETE: {"blob_id": ORIGINAL, "deleted": True},
        ONE: {"source_blob": identity(TABLE)},
        MANY: {"source_blobs": [identity(IMAGE), identity(ORIGINAL)]},
        PROMPT: {"field_path": FIELD, "filename": FILES[NOTE][0], "superseded_review_ids": ["req-rating"]},
    }
    if n != SECRET:
        result["data"] = data[n]
    if n in (ONE, MANY):
        kept = "Source 'orders' kept its stored options (delimiter, encoding, schema); send options to replace them all."
        description = "Source 'orders' kept its stored description; it may still describe the earlier file."
        result["post_call_hints"] = [{"text": text, "requires_tools": []} for text in ([kept, description] if n == ONE else [description])]
        result["applied_component"] = edits.echo(changed, affected)
        if n == ONE:  # The source comes back as the model can send it again, without the server's own review fields.
            opts = result["applied_component"]["sources"]["orders"]["options"]
            del opts["source_authoring"]
            opts["interpretation_requirements"] = [
                {key: req[key] for key in ("kind", "user_term", "draft")} for req in opts["interpretation_requirements"]
            ]
    if n in (PROMPT, SECRET):
        echo = edits.echo(changed, affected)
        opts = echo["nodes"][0]["options"]
        requirements = opts["interpretation_requirements"]
        if n == SECRET:
            del opts["approved_prompt_artifact_hash"]
            opts["prompt_template"] = "Give a pending interpretation"
            echo["prompt_reviews"] = [{"node_id": "classify", "kind": "llm_prompt_template", "user_term": "llm_prompt_template:classify"}]
            requirements = [*requirements[:2], requirements[-1]]
        opts["interpretation_requirements"] = [{key: req[key] for key in ("kind", "user_term", "draft")} for req in requirements]
        result["applied_component"] = echo
    return result


async def send(s: Any, n: str, op: Any, patch: pytest.MonkeyPatch) -> Row:
    sends = calls(n)
    requests: list[Any] = []
    snapshots, records = [], []
    batch = s.composer._dispatch_tool_batch

    if n == SECRET:
        preflight = tool_batch._pending_review_runtime_findings

        async def check_preflight(*args: Any, **kw: Any) -> Any:
            # Wiring itself never resolves a reference. The separate review preflight checks the edited draft.
            s.composer._secret_service.resolve.assert_not_called()
            findings = await preflight(*args, **kw)
            s.composer._secret_service.resolve.assert_called_once_with("alice", NAME)
            return findings

        patch.setattr(tool_batch, "_pending_review_runtime_findings", check_preflight)

    async def capture(**kw: Any) -> Any:
        dispatch, used = await batch(**kw)
        if n == SECRET:
            assert s.composer._secret_service.resolve.call_args_list == ([call("alice", NAME)] if dispatch.state.version == 2 else [])
        records.append(dispatch)
        return dispatch, used

    async def reply(messages: Any, tools: Any, *, provider_custody: Any, **kw: Any) -> Any:
        i = len(requests)
        assert i < COUNTS[n][0]
        (offer,) = [tool for tool in tools if tool["function"]["name"] == n]
        declared = _DECLARATIONS_BY_NAME[n]
        schema = deep_thaw(declared.json_schema)
        function: Row = {"name": n, "description": declared.description, "parameters": schema}
        if s.strict is not None:
            function["strict"] = s.strict
        if s.strict and n != DELETE:
            optional = {CREATE: "description", PROMPT: "encoding", SECRET: "target_id"}[n]
            schema["required"].append(optional)
            if n == PROMPT:
                schema["properties"]["encoding"] = {
                    "anyOf": [{"type": "string", "enum": ["latin-1", "utf-16", "utf-8", "utf-8-sig"]}, {"type": "null"}],
                    "description": 'Text decoder used at runtime. Defaults to utf-8. Pass null to use the default ("utf-8").',
                }
            else:
                schema["properties"][optional]["type"] = ["string", "null"]
        assert offer == {"type": "function", "function": function}
        await provider_custody.admit(model=s.composer._model)
        provider_custody.mark_sdk_entered()
        requests.append(deepcopy(messages))
        snapshots.append(await edits.picture(s))
        if i == len(sends):
            return provider_gateway._admit_composer_llm_completion(_make_llm_response(content="Done."))
        key, args = list(sends.items())[i]
        return provider_gateway._admit_composer_llm_completion(_make_llm_response(tool_calls=[{"id": key, "name": n, "arguments": args}]))

    patch.setattr(s.composer._provider_gateway, "_call_llm", reply)
    patch.setattr(s.composer._advisor_checkpoint, "_run_advisor_checkpoint", _clean_advisor_checkpoint)
    patch.setattr(s.composer, "_dispatch_tool_batch", capture)
    result = await s.composer.compose(
        "Edit.",
        [],
        s.draft,
        session_operation_context=op,
        session_id=str(s.sid),
        current_state_id=s.head,
        user_id="alice",
        user_message_id=s.message,
    )
    final = await edits.picture(s)
    changed = n in AFFECTED and not s.stage
    pending = changed and n in REVIEW
    verdict = result.runtime_preflight
    assert result.repair_turns_used == 0 and result.raw_assistant_content == "Done."
    assert verdict is not None and verdict.readiness.completion_ready and verdict.readiness.authoring_valid
    assert verdict.is_valid is not pending and verdict.readiness.execution_ready is not pending
    assert [b.code for b in verdict.readiness.blockers] == (["interpretation_review_pending"] if pending else [])
    prefix = "Done.\n\n---\n\n[ELSPETH-SYSTEM] "
    if pending:
        prefix += (
            "Interpretation review cards are ready for this pipeline. Review the pending assumptions to continue. "
            "Approval does not establish execution readiness; remaining validation and required advisor checks must pass before execution.\n\n"
        )
    change = "are net authored changes" if changed else "is no net authored change"
    scope = f"Verified checkpoint evidence covers {int(changed)} saved draft revisions. There {change} from the starting draft."
    assert result.message == prefix + f"Checkpoint save status: {scope} Checkpoint evidence does not establish task completion."
    edits.same_draft(result.state, expected(s, n) if changed else s.draft)
    edits.same_draft(final[0], result.state)
    tail = {"chat_messages.added": 2, "sessions.updated_at": 0, ATTEMPTS: 0, LEDGER: 1}
    assert edits.changes(snapshots[-1], final) == (tail | REVIEW[n] if pending else tail)
    messages = await s.sessions.get_messages(s.sid, limit=None)
    controls = [r for r in messages if r.role == "audit" and r.tool_calls and r.tool_calls[0]["_kind"] == "composer_control_message"]
    if COUNTS[n][2] >= 3:
        (notice,) = controls
        text = (
            f"[ELSPETH-SYSTEM-HINT] Your last 3 calls to `{n}` "
            "all failed while sending different arguments. The error details and validation changes were not compared; "
            "these observations alone do not establish whether the repairs made progress. "
            "Use the actual tool results to decide the next step. When discussing them, "
            "reason only about field names, types, shapes, allowed keys, and cardinality; "
            "do not repeat, quote, summarize, or otherwise reproduce literal values from the failed payloads in assistant prose; "
            "(a) compare the last failed payloads structurally against the validator-named fields, "
            "(b) re-read the relevant schema or assistance result if the expected shape is unclear, "
            "(c) continue the repair justified by that evidence, or "
            "(d) surface a named gap if the requested shape is unsupported by the available tools."
        )
        envelope = {
            "_kind": "composer_control_message",
            "schema": "composer.control-message.v2",
            "origin": "anti_anchor",
            "provider_role": "user",
        }
        expected_hash = stable_hash(envelope | {"content": text})
        assert notice.content == text and list(notice.tool_calls) == [dict(envelope, content_hash=expected_hash)]
        assert requests[3][-1] == {"role": "user", "content": text}
    else:
        assert not controls
    saved = [
        ComposerDiagnosticEvidence.from_envelope(r.tool_calls[0], expected_session_id=str(s.sid))
        for r in messages
        if r.role == "audit" and r.tool_calls and r.tool_calls[0]["_kind"] == "composer_diagnostic_evidence"
    ]
    out = {}
    for i, (k, dispatch, item) in enumerate(zip(sends, records, [r for r in saved if r.status != "provider_request"], strict=True)):
        (inv,) = dispatch.private_invocations
        edits.same_draft(dispatch.state, expected(s, n) if changed and k == "edit" else s.draft)
        assert (item.tool_name, item.tool_call_id, item.status) == (n, k, inv.status.value)
        assert (item.result.content, item.result.retained_sha256) == (inv.result_canonical, inv.result_hash)
        assert item.arguments.content is not None and json.loads(item.arguments.content) == sends[k]
        out[k] = (snapshots[i], snapshots[i + 1], inv, json.loads(web._feedback(requests[i + 1], k)[0].text))
    assert len(requests) == len(result.llm_calls) == COUNTS[n][0]
    assert VALUE not in repr((requests, messages, result))
    return out


ATTEMPTS = "quota_provider_attempts.reserved_or_settled"
LEDGER = "token_usage_ledger.added"
REVIEW = {
    ONE: {"interpretation_events": 1},
    PROMPT: {"interpretation_events": 2, "prompt_review_snapshots": 1},
    SECRET: {"interpretation_events": 1},
}
GRAPH = {"composition_states": 1, "approvals": 0, "sessions.current_state_id": 0}


def file_effect(s: Any, n: str, before: Any, after: Any, event: Any = None) -> Row:
    files, kept = before[2].copy(), before[1].contents["stored_files"].copy()
    key = NEW if n == CREATE else ORIGINAL
    path = s.folder / f"{key}_{FILES[key][0]}"
    digest = identity(key)["content_hash"]
    size = len(FILES[key][2])
    if n == CREATE:
        (path,) = path.parent.glob("*_seed.csv")
        s.created = path.name.removesuffix("_seed.csv")
        assert UUID(s.created).version == 4 and path.read_bytes() == FILES[NEW][2]
        stamp = after[2][s.created]["created_at"]
        assert s.start <= stamp.replace(tzinfo=UTC) <= datetime.now(UTC)
        model, version = (s.composer._model, s.composer._model) if s.provider else ("test", "1")
        files[s.created] = {
            "id": s.created,
            "session_id": str(s.sid),
            "storage_path": str(path),
            "status": "ready",
            "filename": "seed.csv",
            "mime_type": "text/csv",
            "content_hash": digest,
            "size_bytes": size,
            "created_at": stamp,
            "created_by": "assistant",
            "creation_modality": "llm_generated",
            "source_description": "Seed amounts",
            "created_from_message_id": s.message,
            "creating_arguments_hash": stable_hash(EDIT[n]),
            "creating_model_identifier": model,
            "creating_model_version": version,
            "creating_provider": "test",
            "creating_composer_skill_hash": s.composer._composer_skill_hash if s.provider else "a" * 64,
            "custody_operation_id": None,
            "custody_operation_epoch": None,
            "custody_operation_kind": None,
        }
        key = s.created
    else:
        assert files.pop(key)["storage_path"] == str(path) and not path.exists()
    delta = 1 if n == CREATE else -1
    kept[repr((str(path.relative_to(s.root / "blobs")), digest))] += delta
    assert after[2] == files and after[1].contents["stored_files"] == kept
    table = models.proposal_blob_effect_receipts_table if event else models.composer_tool_effect_receipts_table
    with s.engine.connect() as c:
        receipt = c.execute(select(table)).one()
    assert (receipt.session_id, receipt.tool_name, receipt.blob_id, receipt.arguments_hash) == (str(s.sid), n, key, stable_hash(EDIT[n]))
    if event:
        assert (receipt.proposal_id, receipt.accepted_event_id, receipt.accepted_at) == (s.pid, event.id, event.created_at)
        assert (receipt.result_blob_snapshot["content_hash"], receipt.result_blob_snapshot["size_bytes"]) == (digest, size)
    else:
        snap = {"blob_id": key, "size_bytes": size, "content_hash": digest, "status": "ready" if n == CREATE else "deleted"}
        assert receipt.user_message_id == s.message and receipt.result_snapshot == snap and receipt.result_hash == stable_hash(snap)
    return {"blobs": delta, "stored_files": delta, table.name: 1}


async def accept(s: Any, n: str, before: Any) -> None:
    sid = str(s.sid)
    events = models.proposal_events_table
    with s.engine.connect() as c:
        row = c.execute(select(models.composition_proposals_table)).one()
        created = c.execute(select(events).where(events.c.event_type == "proposal.created")).one()
    assert (row.id, row.session_id, row.tool_name, row.base_state_id, row.status) == (s.pid, sid, n, s.head, "pending")
    assert row.arguments_json == EDIT[n] and row.tool_arguments_hash == stable_hash(EDIT[n])
    assert (created.proposal_id, created.actor) == (s.pid, "composer-web:user:alice")
    if n == ONE:
        await held(s, TABLE, f"referenced by pending proposal {s.pid}")
        before = await edits.picture(s)
    url = f"/api/sessions/{sid}/proposals/{s.pid}/accept"
    first = await s.client.post(url)
    assert first.status_code == 200, first.text
    after = await edits.picture(s)
    edits.same_draft(after[0], expected(s, n))
    with s.engine.connect() as c:
        event = c.execute(select(events).where(events.c.event_type == "proposal.accepted")).one()
        final = c.execute(select(models.composition_proposals_table)).one()
        states = models.composition_states_table
        ids = c.execute(select(states.c.id).where(states.c.id != s.head)).scalars().all()
    assert (event.session_id, event.actor, event.proposal_id) == (sid, "user:alice", s.pid)
    assert len(ids) == (0 if n == DELETE else 1)
    head = s.head if n == DELETE else ids[0]
    assert (final.id, final.status, final.committed_state_id, event.payload["committed_state_id"]) == (s.pid, "committed", head, head)
    assert str((await s.sessions.get_current_state(s.sid)).id) == head
    assert after[1].sessions[sid]["current_state_id"] == head
    wanted = {"id": s.pid, "session_id": sid, "status": "committed", "tool_name": n, "committed_state_id": head, "audit_event_id": event.id}
    writes = {"session_operation_fences": 0, "composition_proposals": 0, "proposal_events": 1}
    writes.update(file_effect(s, n, before, after, event) if n == DELETE else GRAPH)
    assert edits.changes(before, after) == (writes | REVIEW.get(n, {}))
    again = await s.client.post(url)
    assert again.status_code == (200 if n == DELETE else 409)
    for response in [first, again] if n == DELETE else [first]:
        assert {key: response.json()[key] for key in wanted} == wanted
    assert edits.changes(after, await edits.picture(s)) == {"session_operation_fences": 0}
    assert VALUE not in first.text + again.text


async def consume(s: Any, n: str) -> None:
    state = (await edits.picture(s))[0]
    if n == MANY:
        store_dir = FilesystemPayloadStore(s.root / "payload")
        for key in (IMAGE, ORIGINAL):
            assert store_dir.store(FILES[key][2]) == identity(key)["content_hash"]
        plugin = BlobRowsSource(dict(deep_thaw(state.sources["orders"].options), on_validation_failure="returns"))
        plugin.on_start(SimpleNamespace(payload_store=store_dir))
        emitted = list(plugin.load(make_source_context(plugin_name="blob_rows")))
        assert [r.source_row_index for r in emitted] == [0, 1]
        for item, key in zip(emitted, (IMAGE, ORIGINAL), strict=True):
            name, mime, data = FILES[key]
            assert item.row == {
                "blob_id": key,
                "blob_ref": identity(key)["content_hash"],
                "blob_filename": name,
                "blob_mime_type": mime,
                "blob_size_bytes": len(data),
            }
            assert store_dir.retrieve(item.row["blob_ref"]) == data
    if n in REVIEW:
        events = models.interpretation_events_table
        with s.engine.connect() as c:
            pending = c.execute(select(events).where(events.c.choice == "pending").order_by(events.c.kind)).all()
        assert len(pending) == REVIEW[n]["interpretation_events"]
        card = pending[-1]
        assert card.composition_state_id == str((await s.sessions.get_current_state(s.sid)).id)
        if n == ONE:
            assert (card.kind, card.affected_node_id, card.user_term) == ("invented_source", "source:orders", "inline_source_data")
            assert card.llm_draft == FILES[TABLE][2].decode()
        else:
            assert (card.kind, card.affected_node_id) == ("pipeline_decision", "classify")
            assert card.user_term == "prompt_injection_shield_recommendation"
            assert card.llm_draft == drafts.shield_review("classify", available=True)["draft"]
    if n not in (ONE, PROMPT):
        return
    key = NOTE if n == PROMPT else TABLE
    with s.engine.connect() as c:
        record = _row_to_blob_record(c.execute(select(models.blobs_table).where(models.blobs_table.c.id == key)).one())
    path = s.folder / f"{key}_{FILES[key][0]}"
    assert record.status == "ready" and path.read_bytes() == FILES[key][2]
    if n == ONE:
        config = state.to_dict()
        frozen = protocol.FrozenRunSettings(s.catalog.snapshot, config, config, None)
        run, inputs = retained_inputs.retain_execution_inputs(frozen, root=s.root / "retained", source_blobs={str(path): record})
        opts = deep_thaw(run.executable_config)["sources"]["orders"]["options"]
        assert opts["path"] == inputs[1].retained_path and retained_inputs.read_retained_input(inputs[1]) == FILES[TABLE][2]
        del opts["blob_ref"], opts["mode"], opts["source_authoring"], opts["interpretation_requirements"]
        csv = CSVSource(dict(opts, on_validation_failure="returns"))
        assert [r.row for r in csv.load(make_source_context())] == [{"order": "72", "total": "34.80"}]
        return
    with s.engine.connect() as c:
        event, _ = pending
        row = c.execute(select(models.prompt_review_snapshots_table)).one()
    assert event.composition_state_id == str((await s.sessions.get_current_state(s.sid)).id)
    assert (event.affected_node_id, event.kind, event.user_term) == ("classify", "llm_prompt_template", "llm_prompt_template:classify")
    assert row.session_id == event.session_id == str(s.sid) and row.event_id == event.id
    saved = prompt_file_review.verify_prompt_review_snapshot_payload(row.snapshot_json)
    assert (saved.session_id, saved.node_id, saved.anchor) == (s.sid, "classify", row.anchor)
    (binding,) = saved.bindings
    assert (binding.field_path, binding.blob_id, binding.text.encode()) == ("prompt_template", UUID(NOTE), FILES[NOTE][2])
    assert binding.content_sha256 == identity(NOTE)["content_hash"]
    path.write_bytes(b"Changed instructions.")
    with pytest.raises(prompt_file_review.PromptFileReviewStale):
        prompt_file_review.resolve_prompt_review_snapshot(
            session_id=s.sid, node_id="classify", options=state.nodes[1].options, read_blob=lambda uid: (record, path.read_bytes())
        )


async def held(s: Any, key: str, reason: str) -> None:
    async with acquire_compose_context(s.sessions, s.sid) as ctx:
        origin = composer_origin(s.engine, ctx, DELETE, s.message)
        before = await edits.picture(s)
        opts = dict(s.options, session_operation_context=ctx, effect_origin=lambda: origin)
        result = execute_tool(DELETE, {"blob_id": key}, before[0], s.catalog, **opts)
        assert not result.success and result.updated_state == before[0]
        assert result.validation.errors[0].message == f"Blob {key} is {reason} and cannot be deleted"
        assert not edits.changes(before, await edits.picture(s))


@pytest.mark.asyncio
@pytest.mark.parametrize("linked", [True, False])
async def test_active_run(tmp_path: Path, linked: bool) -> None:
    async with session(tmp_path, DELETE, "default") as s:
        s.message = None
        if not linked:
            source = dict(edits.OBSERVED, blob_ref=ORIGINAL, mode="bind_source", path=str(s.folder / f"{ORIGINAL}_orders.csv"))
            other = replace(s.draft, sources={"source": replace(s.draft.sources["source"], options=source)})
            await routes._save_test_composition_state(s.sessions, s.sid, graph_recovery.checkpoint_data(other), provenance="session_seed")
        with s.engine.begin() as c:
            run = models.runs_table.insert().values(id=RUN, session_id=str(s.sid), state_id=s.head, status="running")
            c.execute(run.values(started_at=datetime.now(UTC), rows_processed=0, rows_failed=0))
            if linked:
                c.execute(models.blob_run_links_table.insert().values(blob_id=ORIGINAL, run_id=RUN, direction="input"))
        await held(s, ORIGINAL if linked else COPY, f"linked to active run {RUN}")


@pytest.mark.asyncio
@pytest.mark.parametrize("n", EDIT)
@pytest.mark.parametrize("path", [*edits.PROVIDERS, *edits.DIRECT])
async def test_file_edit(n: str, path: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    async with session(tmp_path, n, path) as s:
        caplog.set_level(logging.DEBUG if n == SECRET else logging.WARNING)
        s.start = datetime.now(UTC)
        async with acquire_compose_context(s.sessions, s.sid) as ctx:
            msg = await s.sessions.add_message(s.sid, "user", "Edit.", writer_principal="route_user_message", session_operation_context=ctx)
            s.message, s.options["session_operation_context"] = str(msg.id), ctx
            start = await edits.picture(s)
            if s.provider:
                out = await send(s, n, ctx, monkeypatch)
            else:
                out = {}
                for k, args in calls(n).items():
                    before = await edits.picture(s)
                    inv, wire = await direct(s, n, k, args, ctx)
                    out[k] = (before, await edits.picture(s), inv, wire)
            end = await edits.picture(s)
        attempts, chat, refused, count, synthetic = COUNTS[n]
        assert list(out) == list(calls(n)) and len(out) == count
        for table, total in (("chat_messages", chat), ("composition_rejection_events", refused)):
            assert end[1].rows[table] - start[1].rows[table] == (total if s.provider else 0)
        for table in ("quota_provider_attempts", "token_usage_ledger"):
            assert end[1].rows[table] - start[1].rows[table] == (attempts if s.provider else synthetic)
        for i, (k, (before, after, inv, wire)) in enumerate(out.items()):
            writes: Row = {}
            if s.provider or (n in (CREATE, DELETE) and k != "extra"):
                writes.update({ATTEMPTS: 1, LEDGER: 1})
            if s.provider:
                writes.update({"sessions.updated_at": 0, "chat_messages.added": 6 if i == 2 and k != "edit" else 5})
                if k != "edit":
                    writes["composition_rejection_events"] = 1
                elif s.stage:
                    s.pid = inv.staged_proposal_id
                    writes.update(composition_proposals=1, proposal_events=1)
            applied = k == "edit" and not s.stage
            edits.same_draft(before[0], s.draft)
            edits.same_draft(after[0], expected(s, n) if applied and s.provider else s.draft)
            if applied and n in (CREATE, DELETE):
                writes.update(file_effect(s, n, before, after))
            elif applied and s.provider:
                edits.assert_published_edit(s, before, after)
                writes.update(GRAPH)
            assert edits.changes(before, after) == writes
            wanted = answer(s, n, k)
            visible = wanted
            if s.provider and "post_call_hints" in wanted:
                visible = dict(wanted, post_call_hints=[hint["text"] for hint in wanted["post_call_hints"]])
            assert wire == visible
            assert canonical_json(wire) == canonical_json(visible)
            if s.provider and k != "edit":
                rejections = models.composition_rejection_events_table
                with s.engine.connect() as c:
                    row = c.execute(select(rejections).where(rejections.c.tool_call_id == k)).one()
                assert (row.tool_name, row.composition_state_id) == (n, s.head)
                error = {"error_class": "ToolArgumentError", "error_message": s.message_error}
                assert json.loads(row.planner_payload) == (error if k == "extra" else wanted)
                issue = refusal(n, k, s.stage) if k != "extra" else {"error_code": "ToolArgumentError", "message": error["error_message"]}
                assert (row.message, row.error_code) == (issue["message"], issue.get("error_code"))
            if s.provider or path == "audited":
                status = "success" if k == "edit" else "arg_error" if k == "extra" else "failed"
                assert (inv.tool_name, inv.tool_call_id, inv.status.value, inv.version_before) == (n, k, status, 1)
                assert inv.version_after == (None if k == "extra" else wanted["version"])
                assert inv.strict_sent is s.strict and inv.wire_conformant is (k != "extra" if s.provider else None)
                assert not inv.cache_hit and inv.arguments_canonical == canonical_json(calls(n)[k])
                assert inv.arguments_hash == stable_hash(calls(n)[k])
                assert (inv.result_canonical, inv.result_hash) == (canonical_json(wanted), stable_hash(wanted))
        if s.stage:
            await accept(s, n, await edits.picture(s))
        if OTHER in start[1].sessions:
            assert (await edits.picture(s))[1].sessions[OTHER] == start[1].sessions[OTHER]
        if s.provider:
            await consume(s, n)
        assert len(s.retired) == int(s.provider and n in AFFECTED)
        if n == SECRET:
            s.composer._secret_service.has_ref.assert_any_call("alice", NAME)
            # Three final runtime checks, plus one pending-review preflight for an applied edit.
            expected_calls = [call("alice", OLD)] * 3 if s.stage else [call("alice", NAME)] * 4 if s.provider else []
            assert s.composer._secret_service.resolve.call_args_list == expected_calls
            assert VALUE not in repr((out, s.retired, (await edits.picture(s))[1].contents)) + caplog.text
            assert all(VALUE.encode() not in path.read_bytes() for path in s.folder.iterdir())
        if path == "web":
            record(s, n, out)


def record(s: Any, n: str, out: Row) -> None:
    registry = snapshot.snapshot_live_registrars()
    assert n in registry.web_none and n in registry.web_strict and n not in registry.mcp and n not in registry.planner_discovery
    assert (n in registry.proposal) is (n != CREATE)
    schema = _dispatch._closed_root_schema(n)
    extra = {ONE: {"options", "plugin", "on_validation_failure"}, MANY: {"options", "on_validation_failure"}}
    assert schema["additionalProperties"] is False and set(schema["properties"]) == set(EDIT[n]) | extra.get(n, set())
    optional = {"description", "source_name", "encoding", "target_id"}
    assert set(schema["required"]) == set(EDIT[n]) - optional
    texts = edits.teaching(n, registry)
    (offer,) = [t["function"] for t in wire_projection.wire_tool_definitions(web._STRICT) if t["function"]["name"] == n]
    for prop in offer["parameters"]["properties"].values():
        if "description" in prop:
            texts.extend(reference_sentences.sentences(prop["description"]))
    if n == MANY:
        texts.append(schema["properties"]["blob_ids"]["items"]["description"])
    labels = []
    for text in dict.fromkeys(texts):
        tag = ("open", "recorded, not proved")
        if text.startswith(("Stored delimiters and formats stay", "If refused, check the named setting")):
            tag = ("test_rebind_table", "Stored layout retained or refused with retry advice")
        elif text.startswith(("Create a new file", "Delete an unbound blob", "Returns the new blob", "Returns the deleted")):
            tag = ("file_effect", "Bytes, metadata, answer and receipt")
        elif text.startswith(("Blob ID to use", "Blob IDs in authoring", "Wire one or more READY", "Ready inline-text blob")):
            tag = ("consume", "Bound file, ordered payloads or reviewed prompt")
        elif text.startswith(
            ("Composer pins sha256", "Once applied, returns `field_path`", "Place a secret reference", "Top-level config option")
        ):
            tag = ("test_file_edit", "Named field, saved marker and answer")
        elif any(
            word in text
            for word in (
                "legacy single-source",
                "Files you wrote",
                "mixed formats need",
                "Some downstream consumer",
                "Node ID or output name",
                "keep its configured options",
                "kept settings",
                "review card",
            )
        ):
            tag = ("known", "Check the tool and skill wording")
        labels.append([text, *tag])
    steps = []
    for k, (before, after, inv, wire) in out.items():
        step = {"case": k, "arguments": calls(n)[k], "answer": wire, "receipt": read.receipt(inv), "changes": edits.changes(before, after)}
        for name, state in (("before", before[0]), ("after", after[0])):
            graph = state.to_dict()
            for component in [*graph["sources"].values(), *graph["outputs"]]:
                opts = component["options"]
                if "path" in opts:
                    opts["path"] = "<session>/" + Path(opts["path"]).name
            step[name] = graph
        if n == CREATE and k == "edit":
            step["answer"]["data"]["blob_id"] = step["receipt"]["result"]["data"]["blob_id"] = NEW
        steps.append(step)
    variants, shared = blocks.fold([{"steps": steps}])
    fresh = {"teaching": read.reviewed(n, labels), "web": {"variants": variants, "blocks": shared}}
    path = read.HERE / f"{n}.json"
    if not path.exists() or canonical_json(edits.document(n)) != canonical_json(fresh):
        candidate = s.root / path.name
        candidate.write_text(json.dumps(fresh, ensure_ascii=False, separators=(",", ":")) + "\n")
        pytest.fail(f"Review changed recording at {candidate}")


blob_env = inline.blob_env


@pytest.mark.parametrize("kind", ["tab", "jsonl", "column"])
def test_rebind(blob_env: Any, kind: str) -> None:
    layouts = {
        "tab": ("a.tsv", "text/csv", "b.csv", "text/csv", b"order\ttotal\n1\t29\n", {"delimiter": "\t"}),
        "jsonl": ("a.jsonl", "text/jsonl", "b.json", "application/json", b'{"n":4}\n{"n":6}\n', {"format": "jsonl"}),
        "column": ("a.csv", "text/csv", "b.csv", "text/csv", b"City, region\nBrisbane\n", {"delimiter": "|"}),
    }
    name, mime, other, replacement, data, option = layouts[kind]
    with blob_env["engine"].begin() as c:
        upload(c, Path(blob_env["data_dir"]), blob_env["session_id"], ORIGINAL, name, mime, data.replace(b"Brisbane", b"Perth"))
        upload(c, Path(blob_env["data_dir"]), blob_env["session_id"], TABLE, other, replacement, data)
    first = facts._bind(blob_env, ONE, ORIGINAL, inline._empty_state(), options=edits.OBSERVED | option)
    assert option.items() <= facts._options(first).items()
    args = {"blob_id": TABLE, "on_success": "rows", "on_validation_failure": "discard"}
    rebound = _execute(ONE, args, first.updated_state, blob_env)
    assert rebound.success, [error.message for error in rebound.validation.errors]
    assert facts._options(rebound)["blob_ref"] == TABLE
    assert option.items() <= facts._options(rebound).items()


@pytest.mark.parametrize(
    ("setting", "derived", "second", "expected"),
    [
        ("delimiter", False, b"id\tqty\n3\t4\n", "keep"),
        ("delimiter", False, b"id,qty\n3,4\n", "set delimiter to ','"),
        ("delimiter", True, b"id\tqty\n3\t4\n", "keep"),
        ("delimiter", True, b"id,qty\n3,4\n", "set delimiter to ','"),
        ("format", False, b'{"id":2}\n{"id":3}\n', "keep"),
        ("format", False, b'[{"id":2}]', "set format to 'json'"),
        ("format", True, b'{"id":2}\n{"id":3}\n', "keep"),
        ("format", True, b'[{"id":2}]', "set format to 'json'"),
        pytest.param(
            "format",
            True,
            json.dumps({"orders": [{"id": i} for i in range(3)], "total": 3}, indent=2).encode(),
            "Send data_key",
            id="export",
        ),
        pytest.param("format", True, b'{"rows": [\n{"id": 3},\n{"id": 4}\n]}', "Send data_key", id="wrapped"),
        pytest.param("format", True, b'{"rows":[{"id":3}]}', "keep", id="one-line-object"),
        pytest.param("format", True, b"[]", "keep", id="empty-list"),
        pytest.param("format", True, b'[\n{"id":3}\n{"id":4}\n]', "would lose rows", id="damaged"),
        pytest.param(
            "format",
            True,
            b'[{"id":3},\n{"id":4}\n{"id":5},\n{"id":6}]',
            "would lose rows",
            id="damaged-beside-the-bracket",
        ),
        pytest.param("delimiter", True, b"id,note\there,qty\n3,x,4\n", "set delimiter to ','", id="tab-in-header"),
        pytest.param("delimiter", True, b"id,qty\t\n3,4\n5,6\n", "set delimiter to ','", id="trailing-tab"),
        pytest.param("delimiter", True, b"id\tqty\n3\n", "keep", id="tab-only-in-header"),
        pytest.param("json", True, b'{"id":3\n', "keep", id="damaged-line"),
        pytest.param("json", True, b'[{"id":3},{"id":4}]', "keep", id="array-typed-lines"),
    ],
)
def test_rebind_table(blob_env: Any, setting: str, derived: bool, second: bytes, expected: str) -> None:
    if setting == "delimiter":
        name, mime, other, replacement = "a.tsv" if derived else "a.csv", "text/csv", "b.csv", "text/csv"
        old, new = "\t", ","
        first = b"id\tqty\n1\t2\n"
    elif setting == "json":
        setting, old, new = "format", "json", "jsonl"
        name, mime, other, replacement, first = "a.json", "application/json", "b.jsonl", "text/jsonl", b'[{"id":1}]'
    else:
        name, mime, other, replacement = "a.json", "text/jsonl" if derived else "application/json", "b.json", "application/json"
        old, new = "jsonl", "json"
        first = b'{"id":1}\n'
    with blob_env["engine"].begin() as c:
        upload(c, Path(blob_env["data_dir"]), blob_env["session_id"], ORIGINAL, name, mime, first)
        upload(c, Path(blob_env["data_dir"]), blob_env["session_id"], TABLE, other, replacement, second)
    bound = facts._bind(blob_env, ONE, ORIGINAL, inline._empty_state(), options=edits.OBSERVED | {setting: old})
    assert facts._options(bound)[setting] == old
    result = _execute(ONE, {"blob_id": TABLE, "on_success": "rows"}, bound.updated_state, blob_env)
    if expected != "keep":
        assert not result.success and result.updated_state is bound.updated_state
        (error,) = [entry for entry in result.validation.errors if entry.error_code == "source_options_file_mismatch"]
        assert setting in error.message and expected in error.message
        if expected.startswith("set "):
            retry = facts._bind(blob_env, ONE, TABLE, bound.updated_state, options=edits.OBSERVED | {setting: new})
            assert facts._options(retry)[setting] == new
        elif expected == "Send data_key":
            assert error.message == (
                "The file is one JSON object. Nothing was changed. "
                "Retry with all source options except blob_ref, including schema, and set format to 'json'. "
                "Send data_key for the list of rows."
                " If it holds none, this source cannot read it as rows."
            )
            options = edits.OBSERVED | {"format": "json", "data_key": next(iter(json.loads(second)))}
            retry = facts._bind(blob_env, ONE, TABLE, bound.updated_state, options=options)
            assert options.items() <= facts._options(retry).items()
        return
    assert result.success and facts._options(result)["blob_ref"] == TABLE
    notice = f"Source 'source' changed {setting} from {old!r} to {new!r}."
    hints = [hint.text for hint in result.post_call_hints]
    assert facts._options(result)[setting] == old
    assert notice not in hints and notice not in result.approval_notes


async def _store_csv(env: Any, filename: str, data: bytes, *, creator: BlobCreator = "user") -> str:
    service = BlobServiceImpl(env["engine"], Path(env["data_dir"]))
    with patch("elspeth.web.blobs.service.run_sync_in_worker", parity._run_on_this_thread):
        record = await service.create_blob(
            UUID(env["session_id"]),
            filename,
            data,
            "text/csv",
            created_by=creator,
            session_operation_context=env["operation"],
            origin=UserRequest(),
        )
    assert record.created_by == creator and record.status == "ready"
    return str(record.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("data", ["name\nZoë\n".encode("utf-16"), b"name\nAmy\n\xff\nSam\n"])
async def test_model_file_requires_utf8_on_both_bindings(blob_env: Any, data: bytes) -> None:
    blob = await _store_csv(blob_env, "saved.csv", data, creator="assistant")
    state = inline._empty_state()
    errors = []
    for tool, binding in ((ONE, {"blob_id": blob}), (MANY, {"blob_ids": [blob]})):
        result = _execute(tool, {**binding, "on_success": "rows", "on_validation_failure": "discard"}, state, blob_env)
        assert not result.success and result.updated_state is state
        error, *standing = result.validation.errors
        assert standing == list(state.validate().errors)
        assert error.error_code == "source_blob_encoding_invalid"
        errors.append(error.message)
    assert errors[0] == errors[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(("codec", "advice"), [("utf-8", "'utf-8'"), ("utf-16", "'utf-16'"), ("latin-1", "the file's encoding")])
async def test_rebind_unreadable_encoding(blob_env: Any, codec: str, advice: str) -> None:
    original = await _store_csv(blob_env, "original.csv", b"name\nAmy\n")
    table = await _store_csv(blob_env, "incoming.csv", "name\nZoë\n".encode(codec))
    bound = facts._bind(blob_env, ONE, original, inline._empty_state(), options=edits.OBSERVED | {"encoding": "ascii"})
    result = _execute(ONE, {"blob_id": table, "on_success": "rows"}, bound.updated_state, blob_env)
    assert not result.success and result.updated_state is bound.updated_state
    uncertainty = " The sample cannot identify the file's encoding." if codec == "latin-1" else ""
    assert result.validation.errors[0].message == (
        "The kept encoding cannot read the new file. Nothing was changed. "
        f"Retry with all source options except blob_ref, including schema, and set encoding to {advice}.{uncertainty}"
        " If the encoding is right and the file is damaged, send the same encoding."
    )
    retry = facts._bind(blob_env, ONE, table, bound.updated_state, options=edits.OBSERVED | {"encoding": codec})
    assert facts._options(retry)["encoding"] == codec


@pytest.mark.asyncio
async def test_explicit_encoding_can_confirm_damaged_data(blob_env: Any) -> None:
    original = await _store_csv(blob_env, "original.csv", b"name\nAmy\n")
    table = await _store_csv(blob_env, "incoming.csv", b"name\nAmy\n\xff\nSam\n")
    options = edits.OBSERVED | {"encoding": "utf-8"}
    state = facts._bind(blob_env, ONE, original, inline._empty_state(), options=options).updated_state
    refused = _execute(ONE, {"blob_id": table, "on_success": "rows"}, state, blob_env)
    assert not refused.success and refused.updated_state is state
    assert refused.validation.errors[0].message.endswith("If the encoding is right and the file is damaged, send the same encoding.")
    retry = facts._bind(blob_env, ONE, table, state, options=options)
    assert facts._options(retry)["encoding"] == "utf-8" and facts._options(retry)["blob_ref"] == table


@pytest.mark.parametrize("content", [b"id,qty\n2,30\n", b"id,qty\n2,3\n"])
def test_fixed_byte_order_misfit_is_not_a_schema_error(blob_env: Any, content: bytes) -> None:
    with blob_env["engine"].begin() as c:
        for key, data in ((ORIGINAL, "id,qty\n1,2\n".encode("utf-16-le")), (TABLE, content)):
            upload(c, Path(blob_env["data_dir"]), blob_env["session_id"], key, f"{key}.csv", "text/csv", data)
    options = {"schema": {"mode": "flexible", "fields": ["id: int", "qty: int"]}, "encoding": "utf-16-le"}
    state = facts._bind(blob_env, ONE, ORIGINAL, inline._empty_state(), options=options).updated_state
    refused = _execute(ONE, {"blob_id": TABLE, "on_success": "rows"}, state, blob_env)
    assert not refused.success and refused.updated_state is state
    assert refused.validation.errors[0].message.startswith("The kept encoding cannot read the new file.")
    retry = facts._bind(blob_env, ONE, TABLE, state, options=options | {"encoding": "utf-8"})
    assert facts._options(retry)["encoding"] == "utf-8" and facts._options(retry)["schema"] == options["schema"]
