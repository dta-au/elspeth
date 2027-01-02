"""Observe permissions in Sessions and deliveries at a separate loopback service."""

import asyncio
import json
import multiprocessing
import os
import threading
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import boto3
import pytest
import structlog
from botocore.config import Config
from sqlalchemy import event, select
from tests.fixtures.identities import ensure_test_identity, grant_test_pipeline_user
from tests.helpers.execution_custody import ExecutionTestCustody
from tests.helpers.web_sources import upload_source
from tests.testcontainer.web.test_cross_process_execution_handoff_postgres import _execution
from tests.testcontainer.web.test_cross_process_run_reconciliation_postgres import _service
from tests.testcontainer.web.test_cross_process_run_reconciliation_postgres import recovery_databases as recovery_databases
from tests.unit.plugins.transforms.aws.test_guardrails_client import response

from elspeth.contracts.hashing import stable_hash
from elspeth.core.config import RateLimitSettings
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.payload_ledger.provisioning import provision_payload_root
from elspeth.plugins.transforms.llm.providers.bedrock import _LiteLLMSDKAdapter
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.coordination.contracts import SessionOperationKind
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.coordination.rate_limit_authority import _ADMIT_RUN_CALL, RepositoryRateLimitAuthority
from elspeth.web.interpretation_state import PROMPT_SHIELD_USER_TERM, PROMPT_SHIELD_WARNING_DRAFT, pipeline_decision_artifact_hash
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import rate_limit_events_table
from elspeth.web.sessions.protocol import CompositionStateData
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry

pytestmark = pytest.mark.testcontainer


@contextmanager
def receiver(delay=0):
    arrivals = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/model":
                text = body["prompt"]
                reply = {"content": "ok"}
            else:
                text = body["content"][0]["text"]["text"]
                reply = response()
                del reply["ResponseMetadata"]
            arrivals.append((time.monotonic(), text))
            if delay:
                time.sleep(delay)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(reply).encode())

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.05,))
        worker.start()
        try:
            yield server.server_port, arrivals
        finally:
            server.shutdown()
            worker.join()


@contextmanager
def _local_providers(port):
    session = boto3.Session(aws_access_key_id="test", aws_secret_access_key="test")

    def client(service, *, config, **kwargs):
        assert service == "bedrock-runtime"
        return session.client(service, endpoint_url=f"http://127.0.0.1:{port}", config=config.merge(Config(proxies={})), **kwargs)

    def complete(adapter, *, messages, model, **kwargs):
        conn = HTTPConnection("127.0.0.1", port, timeout=60)
        try:
            conn.request("POST", "/model", json.dumps({"prompt": messages[-1]["content"]}))
            content = json.loads(conn.getresponse().read())["content"]
        finally:
            conn.close()
        raw = {"model": model, "choices": [{"finish_reason": "stop", "message": {"content": content}}]}
        return SimpleNamespace(
            choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=content))],
            model=model,
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
            model_dump=lambda *args, **options: raw,
        )

    with patch.object(boto3, "client", client), patch.object(_LiteLLMSDKAdapter, "create", complete):
        yield


def _approved(state):
    """The cards of a model step as a user has approved them."""
    node = state.nodes[0]
    shield = pipeline_decision_artifact_hash(node, state, user_term=PROMPT_SHIELD_USER_TERM)
    cards = [
        {
            "id": f"{card}:{node.id}",
            "kind": card,
            "user_term": term,
            "status": "resolved",
            "draft": value,
            "event_id": f"approved-{card}",
            "accepted_value": value,
            "accepted_artifact_hash": artifact,
            "resolved_prompt_template_hash": None if artifact else stable_hash(value),
        }
        for card, term, value, artifact in (
            ("llm_prompt_template", f"llm_prompt_template:{node.id}", node.options["prompt_template"], None),
            ("llm_model_choice", f"llm_model_choice:{node.id}", node.options["model"], None),
            ("pipeline_decision", PROMPT_SHIELD_USER_TERM, PROMPT_SHIELD_WARNING_DRAFT, shield),
        )
    ]
    return replace(state, nodes=(replace(node, options={**node.options, "interpretation_requirements": cards}),))


def _draft(source, output, kind):
    schema = {"mode": "observed"}
    if kind == "model":
        plugin = "llm"
        options = {
            "provider": "bedrock",
            "model": "bedrock/anthropic.claude-3-haiku-20240307-v1:0",
            "region_name": "us-east-1",
            "max_capacity_retry_seconds": 30,
            "pool_size": 1,
            "required_input_fields": ["text"],
            "prompt_template": "Read {{ row.text }}",
        }
    else:
        assert kind == "filter"
        plugin = "aws_bedrock_prompt_shield"
        options = {"guardrail_identifier": "testguardrail", "guardrail_version": "1", "region": "us-east-1", "fields": ["text"]}
    state = CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="loaded",
            on_validation_failure="discard",
            options={"path": source.storage_path, "blob_ref": str(source.id), "schema": {"mode": "fixed", "fields": ["text: str"]}},
        ),
        nodes=(
            NodeSpec(
                id="check_text",
                node_type="transform",
                plugin=plugin,
                input="loaded",
                on_success="primary",
                on_error="discard",
                options={"schema": schema, **options},
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
        ),
        edges=(),
        outputs=(OutputSpec(name="primary", plugin="json", options={"path": str(output), "schema": schema}, on_write_failure="discard"),),
        metadata=PipelineMetadata(name="Check text", description="One call for each input"),
        version=1,
    )
    return (_approved(state) if kind == "model" else state).to_dict()


async def run_web(engine, urls, root, port, actor, rows, *, rate, kind="filter", shared=True, barrier=None, instrument=None):
    """Run through Web dispatch, worker and settlement with the test operator policy."""
    session_url, landscape_url = urls
    (root / "payloads").mkdir(mode=0o700, parents=True, exist_ok=True)
    owner = f"web-{uuid4()}"
    if engine.dialect.name == "postgresql":
        sessions = _service(engine, owner)
    else:
        sessions = SessionServiceImpl(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger(), owner_instance_id=owner)
    custody = ExecutionTestCustody(asyncio.get_running_loop(), root)
    grants = []
    try:
        execution, _ = _execution(sessions, engine, session_url, landscape_url, root, execution_fixture=custody)
        execution._settings = execution._settings.model_copy(
            update={"execution_rate_limit": RateLimitSettings(default_requests_per_minute=rate)}
        )
        authority = RepositoryRateLimitAuthority(engine, signing_key=b"r" * 32)
        if shared:
            execution._rate_limit_authority = authority
        if barrier is not None:

            @event.listens_for(authority._run_engine, "after_execute")
            def capture(conn, statement, multiparams, params, options, result):
                if statement is _ADMIT_RUN_CALL:
                    events = rate_limit_events_table.c
                    grant = conn.execute(select(events.occurred_at).where(events.event_id == params["event"])).scalar_one_or_none()
                    if grant is not None:
                        grants.append(grant)

        with engine.begin() as conn:
            ensure_test_identity(conn, identity_id=actor)
            grant_test_pipeline_user(conn, identity_id=actor)
        session = await sessions.create_session(actor, "Calls", "local")
        data = "text\n" + "".join(f"{actor}-{i}\n" for i in range(rows))
        source = await upload_source(engine, root, session.id, data.encode())
        output = root / "outputs" / str(session.id) / "result.json"
        output.parent.mkdir(parents=True)
        state = _draft(source, output, kind)
        compose = await SessionOperationLease.acquire(
            sessions.session_operation_authority,
            session_id=session.id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=owner,
            lease_seconds=300,
        )
        try:
            await sessions.save_composition_state(
                session.id,
                CompositionStateData(
                    sources=state["sources"],
                    nodes=state["nodes"],
                    edges=state["edges"],
                    outputs=state["outputs"],
                    metadata_=state["metadata"],
                    is_valid=True,
                    validation_errors=None,
                ),
                provenance="session_seed",
                session_operation_context=compose.context,
            )
        finally:
            await compose.close()
        if barrier is not None:
            await asyncio.to_thread(barrier.wait, 180)
        lease = await custody.acquire(
            execution.execution_lease_release_registry,
            sessions.session_operation_authority,
            session_id=session.id,
            owner_instance_id=owner,
            lease_seconds=300,
        )
        with _local_providers(port):
            finish = instrument(engine) if instrument is not None else None
            start = time.perf_counter()
            try:
                run_id = await execution.execute(session.id, session_operation_lease=lease, user_id=actor, auth_provider_type="local")
            except BaseException:
                # No run took the lease over; without this the clean-up below waits for it and hides the reason.
                await lease.close()
                raise
            async with asyncio.timeout(480):
                while (run := await sessions.get_run(run_id)).saga_state != "terminal" or execution.get_live_run_ids():
                    await asyncio.sleep(0.01)
            elapsed = time.perf_counter() - start
            if finish is not None:
                finish()
            assert run.status == "completed" and run.saga_state == "terminal", (run.status, run.saga_state, run.error)
            assert (run.rows_processed, run.rows_succeeded, run.rows_failed) == (rows, rows, 0)
        await custody.shutdown_service(execution)
        return elapsed, grants
    finally:
        await custody.close()


def _worker(urls, root, port, actor, barrier):
    engine = create_session_engine(urls[0])
    try:
        _, grants = asyncio.run(run_web(engine, urls, root, port, actor, 31, rate=30, barrier=barrier))
        return os.getpid(), grants
    finally:
        engine.dispose()


def test_two_web_workers_share_every_rolling_minute(request, tmp_path, monkeypatch, record_property):
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-web-call-counter")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    urls = request.getfixturevalue("recovery_databases")
    engine = create_session_engine(urls[0])
    try:
        initialize_session_schema(engine)
        # As in an installation: one folder for both processes, registered before either of them runs.
        (tmp_path / "payloads").mkdir(mode=0o700)
        with LandscapeDB.from_url(urls[1]) as landscape:
            provision_payload_root(landscape, tmp_path / "payloads")
    finally:
        engine.dispose()
    actors = ("alice", "bob")
    context = multiprocessing.get_context("spawn")
    with receiver() as (port, arrivals), context.Manager() as manager, ProcessPoolExecutor(2, mp_context=context) as workers:
        barrier = manager.Barrier(2)
        jobs = [workers.submit(_worker, urls, tmp_path, port, actor, barrier) for actor in actors]
        results = [job.result(timeout=720) for job in jobs]
    assert len({pid for pid, _ in results}) == 2
    assert sorted(text for _, text in arrivals) == sorted(f"{actor}-{i}" for actor in actors for i in range(31))
    # Network delay can move a delivery across the boundary of a grant window.
    receipts = sorted(stamp for stamp, _ in arrivals)
    record_property("deliveries_per_minute", [sum(start <= stamp < start + 60 for stamp in receipts) for start in receipts])
    grants = sorted(stamp for _, issued in results for stamp in issued)
    assert len(grants) == len(arrivals) == 62
    assert all(end - start >= timedelta(minutes=1) for start, end in zip(grants, grants[30:], strict=False))


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat", [False, True])
async def test_frozen_aws_worker_checks_the_fence_on_return(request, repeat):
    from contextlib import closing

    from tests.testcontainer.web.test_global_run_recovery_postgres import _expire_instance
    from tests.unit.plugins.transforms.aws.test_sdk_attempts import _invoke, aws_endpoint, build_sdk, recorded_row

    from elspeth.contracts.config.runtime import RuntimeRateLimitConfig
    from elspeth.core.rate_limit import RateLimitRegistry
    from elspeth.web.coordination.contracts import SessionOperationFenceLost
    from elspeth.web.execution.service import _run_counter

    url, _ = request.getfixturevalue("recovery_databases")
    engine = create_session_engine(url)
    trace = []

    async def exercise(phase, takeover):
        name = f"{phase}-{int(takeover)}"
        owner = f"worker-{name}"
        with engine.begin() as conn:
            ensure_test_identity(conn, identity_id=name)
        sessions = _service(engine, owner)
        session = await sessions.create_session(name, "Worker", "local")
        fences = sessions.session_operation_authority
        lease = await SessionOperationLease.acquire(
            fences, session_id=session.id, operation_kind=SessionOperationKind.EXECUTE, owner_instance_id=owner, lease_seconds=30
        )
        authority = RepositoryRateLimitAuthority(engine, signing_key=b"w" * 32)
        stopped = threading.Event()
        resume = threading.Event()
        entered = threading.Event()
        attempts = []

        def freeze(place):
            if place == phase and len(attempts) == int(repeat):
                entered.set()
                assert resume.wait(180)

        @event.listens_for(authority._run_engine, "commit")
        def committing(conn):
            freeze("during")

        def admit(service, rate, *, stop):
            freeze("before")
            result = authority.admit_run_call(service, rate, stop=stop)
            freeze("after")
            attempts.append(result.allowed)
            return result

        counter = _run_counter(SimpleNamespace(admit_run_call=admit), lease, stopped)
        registry = RateLimitRegistry(RuntimeRateLimitConfig(True, 30, None, {}), counter=counter)
        sdk = build_sdk("prompt")

        def send():
            with closing(sdk), closing(registry), recorded_row() as (ctx, factory):
                with pytest.raises(SessionOperationFenceLost):
                    _invoke("prompt", sdk, registry.for_run(stopped).get_limiter(name), [], ctx, factory)
                if repeat:
                    (call,) = factory.query.get_calls(ctx.state_id)
                    assert call.settled_at
                    assert factory.execution.get_call_response_data(call.call_id).data["attempts"] == 1

        work = asyncio.get_running_loop().run_in_executor(workers, send)
        replacement = None
        try:
            assert await asyncio.to_thread(entered.wait, 120)
            await lease._stop_and_join_renewal()
            # The fault injection holds the worker for 45 seconds with renewal stopped.
            await asyncio.sleep(45)
            assert lease.seconds_left() <= 0
            if takeover:
                _expire_instance(engine, owner)
                peer = f"peer-{name}"
                other = _service(engine, peer).session_operation_authority
                replacement = other.acquire(
                    session_id=session.id, operation_kind=SessionOperationKind.EXECUTE, owner_instance_id=peer, lease_seconds=300
                )
                assert replacement.fence.operation_epoch > lease.context.fence.operation_epoch
        finally:
            resume.set()
            await work
            with pytest.raises(SessionOperationFenceLost):
                await lease.close()
            if replacement is not None:
                other.compare_and_swap(replacement)
                other.release(replacement)
        assert attempts == [True] * (1 + int(repeat))

    try:
        initialize_session_schema(engine)
        with aws_endpoint(["UnknownServiceError"] * 6, trace), ThreadPoolExecutor(6) as workers:
            async with asyncio.TaskGroup() as tasks:
                for phase in ("before", "during", "after"):
                    for takeover in (False, True):
                        tasks.create_task(exercise(phase, takeover))
        assert trace == ["arrival"] * (6 if repeat else 0)
    finally:
        engine.dispose()
