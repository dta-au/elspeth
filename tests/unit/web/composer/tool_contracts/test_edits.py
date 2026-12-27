import json
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from tests.helpers.composer_effect_origins import effect_binder
from tests.helpers.proposal_admission import staged_admission
from tests.helpers.session_fences import acquire_compose_context
from tests.helpers.tool_calls import execute_tool
from tests.unit.web.composer import test_blob_inline_tools as inline
from tests.unit.web.composer._helpers import _clean_advisor_checkpoint, _make_llm_response
from tests.unit.web.composer.test_compose_loop_persistence import _tool_batch_response
from tests.unit.web.composer.tool_contracts import test_contracts as read
from tests.unit.web.composer.tool_contracts.test_contracts import Row
from tests.unit.web.composer.tool_dictionary import approval_cases as approval
from tests.unit.web.composer.tool_dictionary import blocks, snapshot
from tests.unit.web.composer.tool_dictionary import mcp_cases as mcp
from tests.unit.web.composer.tool_dictionary import metadata_cases as meta
from tests.unit.web.composer.tool_dictionary import observations as obs
from tests.unit.web.composer.tool_dictionary import reference_cases as direct
from tests.unit.web.composer.tool_dictionary import reference_sentences as language
from tests.unit.web.composer.tool_dictionary import session_store as store
from tests.unit.web.composer.tool_dictionary import web_cases as web
from tests.unit.web.composer.tool_dictionary.case_groups import INPUTS
from tests.unit.web.sessions import test_routes as routes

from elspeth.composer_mcp import server
from elspeth.composer_mcp.audit import events_sidecar_path
from elspeth.composer_mcp.session import SessionManager
from elspeth.contracts.composer_effect_receipts import ProposalAcceptance
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.canonical import stable_hash
from elspeth.web.blobs.service import _row_to_blob_record
from elspeth.web.composer import tool_batch
from elspeth.web.composer.diagnostic_evidence import ComposerDiagnosticEvidence
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.state import CompositionState, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.composer.tool_dictionary.eligibility import Carrier, EntryPath, eligibility_for
from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.records import ObservationRef
from elspeth.web.composer.tool_dictionary.yaml_contracts import _unique_json_object
from elspeth.web.composer.tool_error_payloads import arg_error_payload
from elspeth.web.composer.tools import _dispatch, blobs
from elspeth.web.composer.tools._common import ToolContext
from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME
from elspeth.web.composer.tools.mutation_responses import MutationResponseContract
from elspeth.web.interpretation_state import INTERPRETATION_REQUIREMENTS_KEY
from elspeth.web.sessions import models
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.routes.composer import proposals

FILE = "update_blob"
META = "set_metadata"
BLOB = str(UUID(int=11, version=4))
BOUND = str(UUID(int=15, version=4))
EDIT: Row = {META: {"patch": {"name": "Dispatch"}}, FILE: {"blob_id": BLOB, "content": "text\ncafé\n"}}
CALLS: Row = {
    META: {"blank": {"patch": {"name": "  "}}},
    FILE: {"unknown": dict(EDIT[FILE], blob_id=str(UUID(int=22, version=4))), "bound": dict(EDIT[FILE], blob_id=BOUND)},
}
for name, calls in CALLS.items():
    CALLS[name] = {"extra": dict(EDIT[name], extra=True), **calls, "edit": EDIT[name]}
CALLS[META].update(same=EDIT[META], clear={"patch": {"description": ""}})
DIRECT = ("default", "schema-raising", "schema-returning", "audited")
PROVIDERS = ("web", "web_strict", "stage", "stage_strict")
REJECT = ("extra", "blank")
FAIL = ("bound", "unknown")


def draft() -> CompositionState:
    schema = {"schema": {"mode": "observed"}}
    source = SourceSpec("csv", "main", dict(schema, blob_id=BOUND), "discard")
    sink = OutputSpec("main", "csv", dict(schema, mode="write", collision_policy="fail_if_exists"), "discard")
    metadata = PipelineMetadata(name="Orders", description="Keep")
    return CompositionState(version=1, nodes=(), edges=(), metadata=metadata, source=source, outputs=(sink,))


def seed(s: Any) -> None:
    with s.sessions._engine.begin() as c:
        row = c.execute(select(models.blobs_table)).one()._asdict()
        path = Path(row["storage_path"].replace(BLOB, BOUND))
        path.write_bytes(Path(row["storage_path"]).read_bytes())
        c.execute(models.blobs_table.insert().values(dict(row, id=BOUND, storage_path=str(path))))


async def picture(s: Any) -> Any:
    state = await store.stored_draft(s.sessions, s.sid)
    with s.sessions._engine.connect() as c:
        files = {r.id: r._asdict() for r in c.execute(select(models.blobs_table))}
        return state, store.held(c, s.root), files


def changes(before: Any, after: Any) -> Row:
    diff = store.counted(before[1], after[1], information=obs.Missing.ABSENT, attempt=obs.Missing.ABSENT)
    assert isinstance(diff.changed, tuple)
    return {k: b - a for k, a, b in diff.changed}


@pytest.fixture(scope="module")
def live() -> Any:
    return snapshot.snapshot_live_registrars(), read.starts()["ordinary"][1]


async def send(s: Any, n: str, path: str, sends: Row, patch: pytest.MonkeyPatch) -> Row:
    strict = path.endswith("strict")
    if not path.startswith("stage"):
        await s.sessions.update_composer_preferences(s.sid, trust_mode="auto_commit", density_default="high", actor="alice")
    snapshots, records = [], []
    requests: list[Any] = []

    async def reply(**kw: Any) -> Any:
        i = len(requests)
        requests.append(kw["messages"])
        snapshots.append(await picture(s))
        if i >= len(sends):
            return _make_llm_response(content="Done.")
        (offer,) = [t["function"] for t in kw["tools"] if t["function"]["name"] == n]
        description = _DECLARATIONS_BY_NAME[n].description
        if strict and n == META:
            description = description.replace(
                "Omit description to leave it unchanged. Pass an empty string to clear it.",
                "Send null for an unchanged patch field. Send an empty string for description to clear it.",
            )
            field = offer["parameters"]["properties"]["patch"]["properties"]["description"]
            assert field["description"] == "Send null to leave the description unchanged. Send an empty string to clear it."
        assert offer["description"] == description
        key, args = list(sends.items())[i]
        if strict and n == META:
            args = args | {"patch": {"name": None, "description": None} | args["patch"]}
        return _tool_batch_response((key, n, args))

    patch.setattr("litellm.acompletion", reply)
    patch.setattr(s.composer._advisor_checkpoint, "_run_advisor_checkpoint", _clean_advisor_checkpoint)
    patch.setattr(s.composer, "_session_engine", s.sessions._engine)
    batch = tool_batch.run_tool_batch

    async def capture(**kw: Any) -> Any:
        dispatch, used = await batch(**kw)
        records.append(dispatch)
        return dispatch, used

    patch.setattr(tool_batch, "run_tool_batch", capture)
    checks = read.admission(patch)
    async with acquire_compose_context(s.sessions, s.sid) as ctx:
        msg = await s.sessions.add_message(
            s.sid, "user", "Edit the draft.", writer_principal="route_user_message", session_operation_context=ctx
        )
        origin = {"session_id": str(s.sid), "current_state_id": s.base.head, "user_id": "alice", "user_message_id": str(msg.id)}
        result = await s.composer.compose(msg.content, [], s.draft, session_operation_context=ctx, **origin)
        final = await picture(s)
    assert result.state == final[0] == snapshots[len(sends)][0]
    rows = await s.sessions.get_messages(s.sid, limit=None)
    saved = [
        ComposerDiagnosticEvidence.from_envelope(r.tool_calls[0], expected_session_id=str(s.sid))
        for r in rows
        if r.role == "audit" and r.tool_calls and r.tool_calls[0]["_kind"] == "composer_diagnostic_evidence"
    ]
    out = {}
    for i, (k, dispatch, item) in enumerate(zip(sends, records, [r for r in saved if r.status != "provider_request"], strict=True)):
        (inv,) = dispatch.private_invocations
        assert inv.tool_call_id == item.tool_call_id == k and inv.status.value == item.status
        assert (item.result.content, item.result.retained_sha256) == (inv.result_canonical, inv.result_hash)
        assert dispatch.state == snapshots[i + 1][0]
        wire = json.loads(web._feedback(requests[i + 1], k)[0].text)
        out[k] = (snapshots[i], snapshots[i + 1], inv, wire)
    passes = 1 if n == FILE and path.startswith("stage") else 2
    assert checks[n] == [args for k, args in sends.items() for _ in range(1 if k == "extra" else passes)]
    tail = changes(snapshots[len(sends)], final)
    assert set(tail) == {
        "chat_messages.added",
        "quota_provider_attempts.reserved_or_settled",
        "sessions.updated_at",
        "token_usage_ledger.added",
    }
    return out


def teaching(n: str, live: Any) -> list[str]:
    texts = read.taught(n, live)

    def fields(schema: Any) -> None:
        if "description" in schema:
            texts.extend(language.sentences(schema["description"]))
        for child in schema.get("properties", {}).values():
            fields(child)

    fields(_dispatch._closed_root_schema(n))
    if n == META:
        repair = meta.REFUSALS["extra"].repair
        assert repair
        texts.extend(language.sentences(repair))
    return texts


def recording(out: Row) -> Row:
    steps = []
    for k, (before, after, inv, wire) in out.items():
        result = {"case": k, "arguments": json.loads(inv.arguments_canonical), "answer": wire, "receipt": read.receipt(inv)}
        steps.append(result | {"before": before[0].to_dict(), "after": after[0].to_dict(), "changes": changes(before, after)})
    variants, shared = blocks.fold([{"steps": steps}])
    return {"variants": variants, "blocks": shared}


def document(n: str) -> Row:
    return dict(json.loads((read.HERE / f"{n}.json").read_text(), object_pairs_hook=_unique_json_object))


async def python(s: Any, n: str, path: str, live: Any, patch: pytest.MonkeyPatch) -> Row:
    ss = s.sessions
    (surface,) = (
        r.surface
        for r in eligibility_for(live[0], n).rows
        if r.surface.member.path == EntryPath.DIRECT
        and ("audited" if r.surface.carrier == Carrier.AUDITED else r.surface.admission) == path
    )
    context = ToolContext(catalog=live[1], plugin_snapshot=live[1].snapshot, current_state_id=s.base.head)
    state = s.draft
    out = {}
    async with acquire_compose_context(ss, s.sid) as ctx:
        msg = await ss.add_message(s.sid, "user", "Edit.", writer_principal="route_user_message", session_operation_context=ctx)
        options = {"data_dir": str(s.root), "session_engine": ss._engine, "session_id": str(s.sid), "user_message_id": str(msg.id)}
        options.update(session_operation_authority=ss.session_operation_authority, session_operation_context=ctx)
        options.update(composer_model_identifier="test", composer_model_version="1", composer_provider="test", composer_skill_hash="a" * 64)
        options["effect_origin"] = effect_binder(ss._engine, ctx, n, str(msg.id))

        def execute(*a: Any, **kw: Any) -> Any:
            return execute_tool(*a, **(kw | options), tool_arguments_hash=stable_hash(a[1].to_wire()))

        patch.setattr(direct, "execute_tool", execute)
        checks = read.admission(patch)
        for k, args in CALLS[n].items():
            patch.setitem(INPUTS, (n, k), json.dumps(args))
            before = await picture(s)
            run = direct._execute(ObservationRef(ToolId(n), k, path), surface, state, context, k)
            assert (json.loads(run.admitted) if run.admitted else None) == (None if k in REJECT else args)
            state = run.after
            x = run.actual
            wire: Any = arg_error_payload(x, n) if isinstance(x, ToolArgumentError) else x.to_dict()
            after = await picture(s)
            assert state == expected(run.before, n, k)
            if k == "extra" and path == "schema-returning":
                assert wire["success"] is False
                wire = wire["data"]
            out[k] = (before, after, run.invocation, wire)
        assert checks[n] == list(CALLS[n].values())
    return out


async def sdk(root: Path, n: str, live: Any, patch: pytest.MonkeyPatch) -> Row:
    state = draft()
    out = {}
    checks = read.admission(patch)
    for k, args in CALLS[n].items():
        folder = root / k
        manager = SessionManager(folder)
        manager.save(mcp._SESSION, state)
        instance = server.create_server(live[1]._full, folder, runtime_preflight=None, runtime_preflight_settings_hash=None)
        async with mcp._client(instance) as ask:
            await mcp._load(ask)
            answer = mcp._result(await ask("tools/call", {"name": n, "arguments": args}))
            assert answer.isError is (k in REJECT)
            (block,) = answer.content
            assert block.type == "text"
            wire = json.loads(block.text)
            (inv,) = mcp._reload(events_sidecar_path(folder, mcp._SESSION), n)
            await mcp._save(ask)
        after = SessionManager(folder).checkout(mcp._SESSION).state
        assert mcp._recorded_tools(folder) == ["load_session", n, "save_session"]
        assert {p.name for p in folder.iterdir()} == {f"{mcp._SESSION}.json", f"{mcp._SESSION}.events.jsonl", f".{mcp._SESSION}.lock"}
        assert after == expected(state, n, k)
        out[k] = ((state,), (after,), inv, wire)
        state = after
    assert checks[n] == [args for k, args in CALLS[n].items() for _ in range(1 if k == "extra" else 2)]
    return out


def expected(state: CompositionState, n: str, k: str) -> CompositionState:
    if n == META and k not in REJECT:
        return replace(state, metadata=replace(state.metadata, **CALLS[n][k]["patch"]), version=state.version + 1)
    return state


def replacement(args: Row) -> Row:
    data = args["content"].encode()
    return {"size_bytes": len(data), "content_hash": sha256(data).hexdigest()}


async def effect(s: Any, n: str, k: str, path: str, before: Any, after: Any, writes: Row) -> None:
    applied = k not in (*REJECT, *FAIL) and not path.startswith("stage")
    initial, old, files = before
    current, new, changed = after
    saved = applied and path not in DIRECT
    assert current == (expected(initial, n, k) if saved else initial)
    if n == META and saved:
        writes["composition_states"] = 1
        if initial.version == 1:
            writes["approvals"] = 0
            with s.sessions._engine.connect() as c:
                assert c.execute(select(models.approvals_table.c.decision)).scalar_one() == "superseded"
    if n == FILE and applied:
        args = CALLS[n][k]
        target = args["blob_id"]
        row = changed[target]
        data = args["content"].encode()
        assert Path(files[target]["storage_path"]).read_bytes() == data
        details = replacement(args)
        keys = "created_from_message_id creating_model_identifier creating_model_version creating_provider creating_composer_skill_hash"
        provenance = {key: row[key] for key in keys.split()}
        assert all(provenance.values())
        authorship = {"created_by": "assistant", "creation_modality": "llm_generated", "creating_arguments_hash": stable_hash(args)}
        amended = files[target] | details | authorship | provenance
        bind = {"blob_id": target, "on_success": "main", "on_validation_failure": "discard", "options": {"schema": {"mode": "observed"}}}
        context = {"session_engine": s.sessions._engine, "session_id": str(s.sid), "data_dir": str(s.root)}
        async with acquire_compose_context(s.sessions, s.sid) as ctx:
            context.update(session_operation_context=ctx, session_operation_authority=s.sessions.session_operation_authority)
            result = inline.execute_tool("set_source_from_blob", bind, current, inline._catalog(), **context)
        assert result.success
        (review,) = result.updated_state.sources["source"].options[INTERPRETATION_REQUIREMENTS_KEY]
        assert review["status"] == "pending" and review["draft"] == args["content"]
        assert changed == files | {target: amended}
        assert new.contents["stored_files"] - old.contents["stored_files"] == {
            repr((str(Path(row["storage_path"]).relative_to(s.root / "blobs")), details["content_hash"])): 1
        }
        table = "proposal_blob_effect_receipts" if path == "accept" else "composer_tool_effect_receipts"
        writes.update(blobs=0, stored_files=0)
        writes[table] = 1
        with s.sessions._engine.connect() as c:
            receipt = c.execute(select(models.metadata.tables[table])).one()
        assert (receipt.tool_name, receipt.blob_id, receipt.arguments_hash) == (n, target, stable_hash(args))
        if path == "accept":
            assert receipt.accepted_event_id and receipt.accepted_at
            assert all(receipt.result_blob_snapshot[field] == value for field, value in details.items())
        else:
            assert receipt.result_snapshot == dict(details, blob_id=target, status="ready")
            assert receipt.result_hash == stable_hash(receipt.result_snapshot)
    for table in ("composition_states", "proposal_events", "composition_rejection_events"):
        assert old.contents[table] <= new.contents[table]
    assert changes(before, after) == writes


def answer(n: str, k: str, state: CompositionState, wire: Row) -> None:
    assert wire["success"] is (k not in (*REJECT, *FAIL))
    if k in REJECT:
        if n == META:
            assert wire == meta.REFUSALS["blank-name" if k == "blank" else k].body()
        else:
            assert wire["error_code"] == "schema_validation"
        return
    assert wire["version"] == expected(state, n, k).version and wire["affected_nodes"] == []
    if k in FAIL:
        (error,) = wire["validation"]["errors"]
        assert "not found" in error["message"] if k == "unknown" else error["error_code"] == "blob_bound_update"
        return
    contract = _DECLARATIONS_BY_NAME[n].response_contract
    assert isinstance(contract, MutationResponseContract)
    (model,) = contract.success
    model.model_validate(wire["data"])
    args = CALLS[n][k]
    if n == META:
        assert wire["data"] == meta.Edit(**args["patch"]).receipt(state.metadata)
    else:
        assert wire["data"] == dict(blob_id=args["blob_id"], filename="orders.csv", mime_type="text/csv", **replacement(args))


async def check(s: Any, n: str, path: str, out: Row, doc: Row) -> None:
    (variant,) = blocks.unfold(doc["web"])
    base = {step["case"]: step["answer"] for step in variant["steps"]}
    state = draft()
    provider = path in PROVIDERS
    stage = path.startswith("stage")
    for k, (before, after, inv, wire) in out.items():
        args = CALLS[n][k]
        waiting = stage and k == "edit"
        assert before[0] == (draft() if path in DIRECT else state)
        if path != "mcp":
            writes = {}
            if provider or (n == FILE and k != "extra"):
                writes = {"quota_provider_attempts.reserved_or_settled": 1, "token_usage_ledger.added": 1}
            if provider:
                writes.update({"chat_messages.added": 7 if k == "bound" else 6, "sessions.updated_at": 0})
                if k in (*REJECT, *FAIL):
                    writes["composition_rejection_events"] = 1
                if waiting:
                    writes.update(composition_proposals=1, proposal_events=1)
            await effect(s, n, k, path, before, after, writes)
        want = base[k].copy()
        if waiting:
            assert wire["data"]["status"] == "APPROVAL_REQUIRED" and wire["data"]["tool_name"] == n
            assert wire["data"]["proposal_id"] == inv.staged_proposal_id
            assert all(
                word in wire["data"]["message"] for word in ("has not been applied", "unchanged current pipeline", "accepts or rejects")
            )
            del want["validation_delta"]
            want.update(data=wire["data"], version=state.version)
        else:
            answer(n, k, state, wire)
            if stage and k in FAIL:
                del want["validation_guidance"]
            if path == "mcp":
                if k in REJECT:
                    args = read.REDACTED | {"field_count": len(args)}
                else:
                    want["state"] = after[0].to_dict()
        if inv is None:
            assert path in DIRECT[:-1]
        else:
            assert inv.tool_name == n and inv.version_before == state.version
            assert inv.version_after == (None if k in REJECT else wire["version"])
            status = "arg_error" if k in REJECT else "failed" if k in FAIL else "success"
            stamps = {"strict": True if path.endswith("strict") else None, "conform": k != "extra" if provider else None}
            receipt = {"args": args, "status": status, "result": wire, "hit": False, **stamps}
            assert obs._json(read.receipt(inv)) == obs._json(receipt)
            assert inv.result_hash == sha256(inv.result_canonical.encode()).hexdigest()
            assert inv.arguments_hash == sha256(inv.arguments_canonical.encode()).hexdigest()
        assert obs._json(wire) == obs._json(want)
        if not stage:
            state = expected(state, n, k)


@pytest.mark.asyncio
@pytest.mark.parametrize(("n", "path"), [(n, p) for n in CALLS for p in (*PROVIDERS, *DIRECT)] + [(META, "mcp")])
async def test_edit(n: str, path: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live: Any) -> None:
    doc = document(n)
    if path == "mcp":
        await check(None, n, path, await sdk(tmp_path, n, live, monkeypatch), doc)
        return
    monkeypatch.setattr(routes, "create_catalog_service", lambda: live[1]._full)
    async with approval.approval_session(tmp_path, web._STRICT if path.endswith("strict") else ToolContractDialect.NONE, draft()) as s:
        seed(s)
        if path in DIRECT:
            out = await python(s, n, path, live, monkeypatch)
        else:
            calls = {k: v for k, v in CALLS[n].items() if not path.startswith("stage") or k not in ("same", "clear")}
            with pytest.MonkeyPatch.context() as patch:
                out = await send(s, n, path, calls, patch)
        if path == "web" and obs._json(recording(out)) != obs._json(doc["web"]):
            candidate = tmp_path / f"{n}.json"
            candidate.write_text(json.dumps(doc | {"web": recording(out)}, ensure_ascii=False, indent=2) + "\n")
            pytest.fail(f"Review changed recording at {candidate}")
        await check(s, n, path, out, doc)
        if path == "stage":
            await decide(s, n, "twice", monkeypatch)
    if path == "stage_strict":
        await restart(s, n, tmp_path, monkeypatch)


async def decide(s: Any, n: str, case: str, patch: pytest.MonkeyPatch) -> None:
    rows, events = models.composition_proposals_table, models.proposal_events_table
    ss = s.sessions
    if case == "arguments":
        args = CALLS[n]["extra"]
        async with acquire_compose_context(ss, s.sid) as ctx:
            msg = await ss.add_message(s.sid, "user", "Edit.", writer_principal="route_user_message", session_operation_context=ctx)
        info: Row = {"tool_name": n, "tool_call_id": "edit", "summary": "Edit", "rationale": "Requested", "affects": ("graph",)}
        info.update(arguments_json=args, arguments_redacted_json={}, actor="composer-web:user:alice", base_state_id=UUID(s.base.head))
        info.update(user_message_id=msg.id, tool_arguments_hash=stable_hash(args), composer_skill_hash=stable_hash("test"))
        info.update(composer_model_identifier="test", composer_model_version="1", composer_provider="test")
        await routes._create_test_composition_proposal(ss, session_id=s.sid, **info)
    if case == "stale":
        await routes._save_test_composition_state(ss, s.sid, s.seed, provenance="session_seed")
    with ss._engine.begin() as c:
        row = c.execute(select(rows)).one()
        created = c.execute(select(events).where(events.c.event_type == "proposal.created")).one()
        if case == "row":
            c.execute(update(rows).values(arguments_json={"different": True}))
        if case == "event":
            c.execute(
                update(events).where(events.c.id == created.id).values(payload=created.payload | {"private_arguments_hash": "0" * 64})
            )
    stored = row.arguments_json
    assert row.base_state_id == s.base.head and row.tool_name == n and row.status == "pending"
    assert obs._json(stored) == obs._json(CALLS[n]["extra" if case == "arguments" else "edit"])
    assert row.tool_arguments_hash == stable_hash(stored)
    assert created.proposal_id == row.id and created.actor == "composer-web:user:alice"
    canonical = created.payload["admission"]["canonical"]
    digest = json.loads(canonical)["arguments_hash"]
    assert digest == staged_admission(n, stored, session_id=s.sid).arguments_hash
    calls = []
    execute = vars(proposals)["execute_tool"]

    def observe(name: str, received: Any, *a: Any, **kw: Any) -> Any:
        calls.append(name)
        assert name == n and obs._json(received.to_wire()) == obs._json(stored)
        assert kw["validate_arguments"] is True and kw["tool_arguments_hash"] == row.tool_arguments_hash
        assert kw["effect_origin"] == ProposalAcceptance(UUID(row.id))
        cap = kw["admission"]
        assert cap._expected.canonical == canonical and cap.operation is None
        result = execute(name, received, *a, **kw)
        assert (cap.operation.arguments_hash if cap.operation else None) == (None if case == "arguments" else digest)
        wire = result.to_dict()
        (base,) = blocks.unfold(document(n)["web"])
        reference = next(r["answer"] for r in base["steps"] if r["case"] == ("extra" if case == "arguments" else "edit"))
        assert obs._json(wire["data"] if case == "arguments" else wire) == obs._json(reference)
        if case != "arguments":
            answer(n, "edit", s.draft, wire)
        return result

    patch.setattr(proposals, "execute_tool", observe)
    url = f"/api/sessions/{s.sid}/proposals/{row.id}/accept"
    first = None
    for again in range(2 if case in ("twice", "arguments") else 1):
        before = await picture(s)
        try:
            reply = await s.client.post(url, json={"draft_hash": "unrelated"})
            code, body = reply.status_code, reply.json()
        except AuditIntegrityError:
            code, body = None, None
        after = await picture(s)
        with ss._engine.connect() as c:
            final = c.execute(select(rows)).one()
            history = c.execute(select(events).where(events.c.proposal_id == row.id).order_by(events.c.created_at)).all()
        assert final.arguments_json == ({"different": True} if case == "row" else stored)
        writes = {"session_operation_fences": 0}
        if case in ("row", "event", "stale"):
            assert final.status == "pending" and final.committed_state_id is None and len(history) == 1
            assert not calls
            if case == "stale":
                assert code == 409 and body["detail"]["error_type"] == "proposal_base_state_changed"
            else:
                assert code is None and body is None
        else:
            refused = case == "arguments"
            assert calls == [n]
            assert final.arguments_json == stored and final.status == ("rejected" if refused else "committed")
            original, event = history
            assert original == created
            expected_event = (
                ("proposal.rejected", "system:auto_reject_validation_failed:user:alice") if refused else ("proposal.accepted", "user:alice")
            )
            assert (event.event_type, event.actor) == expected_event
            if again:
                if n == FILE and not refused:
                    assert code == 200 and body == first
                else:
                    assert code == 409 and body == {"detail": "Only pending proposals can be accepted."}
            else:
                writes.update(composition_proposals=0, proposal_events=1)
                if refused:
                    assert code == 422 and final.committed_state_id is None
                    assert body["detail"]["validation_errors"][0]["error_code"] == "schema_validation"
                else:
                    assert code == 200 and body["audit_event_id"] == event.id and body["id"] == row.id
                    assert body["committed_state_id"] == final.committed_state_id == str((await ss.get_current_state(s.sid)).id)
                    assert json.loads(event.payload["admission"]["canonical"])["arguments_hash"] == digest
                first = body
        applied = case in ("twice", "restart") and not again
        await effect(s, n, "edit" if applied else "extra", "accept", before, after, writes)


@pytest.mark.asyncio
@pytest.mark.parametrize("n", CALLS)
@pytest.mark.parametrize("case", ["stale", "arguments", "row", "event"])
async def test_decision(n: str, case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live: Any) -> None:
    monkeypatch.setattr(routes, "create_catalog_service", lambda: live[1]._full)
    async with approval.approval_session(tmp_path, ToolContractDialect.NONE, draft()) as s:
        seed(s)
        if case != "arguments":
            with pytest.MonkeyPatch.context() as patch:
                await send(s, n, "stage", {"edit": EDIT[n]}, patch)
        await decide(s, n, case, monkeypatch)


async def restart(s: Any, n: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = create_session_engine(f"sqlite:///{tmp_path / 'route-sessions.db'}")
    try:
        app, ss = routes._session_app(tmp_path, engine, "alice", 10 * 1024 * 1024, False)
        store.record_retired_approvals(ss)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await decide(replace(s, client=client, sessions=ss), n, "restart", monkeypatch)
    finally:
        engine.dispose()


@pytest.mark.parametrize("n", CALLS)
def test_teaching(n: str, live: Any) -> None:
    registry = live[0]
    proofs = document(n)["teaching"]
    assert [text for text, _, _ in proofs] == teaching(n, registry)
    checks = [effect, effect, effect, answer, answer, answer, test_teaching, effect, effect, effect, answer, answer, test_teaching]
    if n == FILE:
        checks = [test_prompt, effect, answer, test_teaching, test_prompt, effect, effect]
    for (_, test, source), proof in zip(proofs, checks, strict=True):
        assert source.strip() and test == proof.__name__
    assert n in registry.proposal and (n in registry.mcp) == (n == META)
    bullet = next(text for text, _, _ in proofs if text.startswith("- **"))
    assert all(t in registry.flat for t in bullet.split("`")[1::2])
    assert set(_dispatch._closed_root_schema(n)["properties"]) == set(EDIT[n])


blob_env = inline.blob_env


def test_prompt(blob_env: Any) -> None:
    env = blob_env
    new = inline._create_blob(env, content="Assistant-authored prompt", llm_authored=True)
    with env["engine"].connect() as c:
        file = _row_to_blob_record(c.execute(select(models.blobs_table)).one())
    options = {"data_dir": env["data_dir"], "session_id": env["session_id"], "session_engine": env["engine"]}
    options.update(session_operation_context=env["operation"], session_operation_authority=env["authority"])
    args = {"blob_id": str(file.id), "field_path": "node:classify.options.prompt_template"}
    state = inline.execute_tool("wire_blob_inline_ref", args, inline._inline_ref_state(), inline._catalog(), **options).updated_state
    prompt = state.nodes[0].options
    assert new.success and prompt["prompt_template"]["blob_ref"] == str(file.id)
    assert any(r["kind"] == "llm_prompt_template" and r["status"] == "pending" for r in prompt[INTERPRETATION_REQUIREMENTS_KEY])
    path = Path(file.storage_path)
    before = path.read_bytes()
    options.update(user_message_id="user-message-1", user_message_content="new")
    refused = inline.execute_tool(FILE, {"blob_id": str(file.id), "content": "new"}, state, inline._catalog(), **options)
    assert not refused.success and path.read_bytes() == before
    for mime in ("application/pdf", "image/png"):
        assert blobs._blob_update_type_refusal(state, replace(file, mime_type=mime)) is not None
    arms = _dispatch._closed_root_schema("change_substring")["properties"]["target"]["anyOf"]
    assert [arm["properties"]["kind"]["const"] for arm in arms] == ["node_option", "prompt_part"]
