"""A Web run reads stored content that belongs to its user."""

from __future__ import annotations

import asyncio
import base64
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import httpx
import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from pydantic import SecretBytes
from sqlalchemy import insert

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import run_attributions_table
from elspeth.core.llm_profiles import LLMProfileSettings
from elspeth.core.payload_ledger.runtime import RunPayloadContext
from elspeth.plugins.transforms import web_scrape
from elspeth.plugins.transforms.aws import textract_inline_analysis
from elspeth.plugins.transforms.llm.transform import LLMTransform
from elspeth.web.app import create_app
from elspeth.web.config import WebSettings
from tests.fixtures.identities import wire_test_pipeline_user_authority
from tests.fixtures.process_watchdog import OwnedTestProcessWatchdog
from tests.unit.core.payload_ledger.test_runtime import promoted
from tests.unit.plugins.llm.test_image_binding_strategies import FakeProvider

_PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")
_UNKNOWN = sha256(b"content not stored by this installation").hexdigest()
_ORIGIN = "https://93.184.216.34"


class _Provider(FakeProvider):
    def runtime_preflight(self, **_kwargs: Any) -> None:
        return None


class _TextractSDK:
    def analyze_document(self, **_kwargs: Any) -> object:
        return {
            "DocumentMetadata": {"Pages": 1},
            "AnalyzeDocumentModelVersion": "test",
            "Blocks": [{"BlockType": "PAGE", "Id": "page-1", "Page": 1}],
            "ResponseMetadata": {
                "RequestId": "test-request",
                "RetryAttempts": 0,
                "HTTPStatusCode": 200,
                "HTTPHeaders": {},
            },
        }

    def close(self) -> None:
        return None


class _Call:
    request_ref = "test-request-ref"
    response_ref = "test-response-ref"


def _fetch_url(
    transform: Any,
    safe_request: Any,
    _ctx: Any,
    _request_json: Any = None,
    request_form: Any = None,
    request_multipart: Any = None,
    request_params: Any = None,
    request_headers: Any = None,
    *,
    parse: Any,
) -> tuple[httpx.Response, str, _Call]:
    del request_form, request_multipart, request_params, request_headers, parse
    request = httpx.Request(transform._method, safe_request.connection_url)
    response = httpx.Response(
        200,
        content=f"stored response for {safe_request.original_url}".encode(),
        headers={"content-type": "text/plain"},
        request=request,
    )
    return response, safe_request.original_url, _Call()


def _pdf(text: bytes) -> bytes:
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [4 0 R] /Count 1 >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 100] /Contents 5 0 R /Resources << /Font << /F1 3 0 R >> >> >>",
    ]
    stream = b"BT /F1 18 Tf 20 40 Td (" + text + b") Tj ET"
    objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    output = bytearray(b"%PDF-1.7\n")
    offsets = []
    for number, item in enumerate(objects, 1):
        offsets.append(len(output))
        output += b"%d 0 obj\n" % number + item + b"\nendobj\n"
    xref = len(output)
    output += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        output += b"%010d 00000 n \n" % offset
    output += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(output)


@dataclass(frozen=True)
class _Reader:
    plugin: str
    row: dict[str, Any]
    options: dict[str, Any]


def _readers(digests: dict[str, str]) -> dict[str, _Reader]:
    return {
        "blob_csv_expand": _Reader(
            "blob_csv_expand",
            {"blob_ref": digests["text"]},
            {"source": "blob", "blob_ref_field": "blob_ref", "schema": {"mode": "observed"}},
        ),
        "blob_json_expand": _Reader(
            "blob_json_expand",
            {"blob_ref": digests["json"]},
            {
                "source": "blob",
                "blob_ref_field": "blob_ref",
                "format": "json",
                "fields": ["phrase"],
                "schema": {"mode": "observed"},
            },
        ),
        "blob_text_expand": _Reader(
            "blob_text_expand",
            {"blob_ref": digests["fetched"]},
            {"blob_ref_field": "blob_ref", "output_field": "line", "schema": {"mode": "observed"}},
        ),
        "pdf_rasterize": _Reader(
            "pdf_rasterize",
            {"blob_ref": digests["pdf"]},
            {"blob_ref_field": "blob_ref", "extract_text": True, "schema": {"mode": "observed"}},
        ),
        "aws_textract_inline_analysis": _Reader(
            "aws_textract_inline_analysis",
            {"blob_ref": digests["page"]},
            {
                "region": "ap-southeast-2",
                "auth_mode": "default_chain",
                "document_format": "png",
                "feature_types": ["FORMS"],
                "text_field": "textract_text",
                "schema": {"mode": "observed"},
            },
        ),
        "web_scrape.request_multipart_field": _Reader(
            "web_scrape",
            {
                "parts": [
                    {
                        "name": "upload",
                        "blob_ref": digests["text"],
                        "filename": "content.txt",
                        "content_type": "text/plain",
                    }
                ]
            },
            {
                "url": f"{_ORIGIN}/receive",
                "method": "POST",
                "request_multipart_field": "parts",
                "format": "text",
                "content_field": "response",
                "fingerprint_field": "response_hash",
                "http": {
                    "abuse_contact": "local@example.test",
                    "scraping_reason": "local test",
                    "allowed_origins": [_ORIGIN],
                    "timeout": 5,
                },
                "schema": {"mode": "observed"},
            },
        ),
        "llm.image_inputs": _Reader(
            "llm",
            {"image_ref": digests["png"]},
            {
                "profile": "local-bedrock",
                "prompt_template": "Describe the image.",
                "required_input_fields": [],
                "image_inputs": [{"field": "image_ref", "format": "png"}],
                "schema": {"mode": "observed"},
            },
        ),
    }


def _reader_slug(name: str) -> str:
    return name.rsplit(".", maxsplit=1)[-1].replace(".", "_")


def _settings(root: Path) -> WebSettings:
    for name in ("runs", "outputs", "blobs", "payloads"):
        (root / name).mkdir(parents=True, mode=0o700)
    sample = dict.fromkeys(("text", "json", "pdf", "png", "fetched", "page"), "0" * 64)
    plugin_ids = sorted({f"transform:{reader.plugin}" for reader in _readers(sample).values()})
    return WebSettings(
        data_dir=root,
        landscape_url=f"sqlite:///{root / 'runs' / 'audit.db'}",
        payload_store_path=root / "payloads",
        composer_boot_probe_enabled=False,
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_planner_max_request_bytes=1_000_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_rate_limit_per_minute=100,
        secret_key="test-" + "x" * 32,
        shareable_link_signing_key=SecretBytes(b"0123456789abcdef0123456789abcdef"),
        plugin_allowlist=("source:blob_rows", *plugin_ids),
        default_llm_profile="local-bedrock",
        llm_profiles={
            "local-bedrock": LLMProfileSettings(
                provider="bedrock",
                model="bedrock/anthropic.claude-3-haiku-20240307-v1:0",
                region_name="ap-southeast-2",
            )
        },
    )


async def _login(client: AsyncClient, user: str) -> dict[str, str]:
    response = await client.post("/api/auth/login", json={"username": user, "password": "password123"})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def _session(client: AsyncClient, auth: dict[str, str], title: str) -> str:
    response = await client.post("/api/sessions", headers=auth, json={"title": title})
    assert response.status_code == 201, response.text
    return cast(str, response.json()["id"])


async def _upload(client: AsyncClient, auth: dict[str, str], session_id: str, name: str, body: bytes, mime_type: str) -> dict[str, Any]:
    response = await client.post(f"/api/sessions/{session_id}/blobs", headers=auth, files={"file": (name, body, mime_type)})
    assert response.status_code == 201, response.text
    return cast(dict[str, Any], response.json())


async def _import(client: AsyncClient, auth: dict[str, str], session_id: str, document: dict[str, Any], **bindings: object) -> None:
    response = await client.post(
        f"/api/sessions/{session_id}/state/yaml",
        headers=auth,
        json={"yaml": json.dumps(document), **bindings},
    )
    assert response.status_code == 200, response.text


async def _resolve_reviews(client: AsyncClient, auth: dict[str, str], session_id: str) -> None:
    pending = await client.get(f"/api/sessions/{session_id}/interpretations", headers=auth, params={"status": "pending"})
    assert pending.status_code == 200, pending.text
    for card in pending.json()["events"]:
        body: dict[str, Any] = {"choice": "accepted_as_drafted"}
        if card["kind"] == "llm_prompt_template":
            shown = await client.get(f"/api/sessions/{session_id}/interpretations/{card['id']}/prompt", headers=auth)
            assert shown.status_code == 200, shown.text
            body["reviewed_anchor"] = shown.json()["anchor"]
        response = await client.post(f"/api/sessions/{session_id}/interpretations/{card['id']}/resolve", headers=auth, json=body)
        assert response.status_code == 200, response.text


async def _execute(client: AsyncClient, auth: dict[str, str], session_id: str) -> tuple[str, dict[str, Any]]:
    started = await client.post(f"/api/sessions/{session_id}/execute", headers=auth)
    assert started.status_code == 202, started.text
    run_id = started.json()["run_id"]
    for _ in range(600):
        response = await client.get(f"/api/runs/{run_id}", headers=auth)
        assert response.status_code == 200, response.text
        run = response.json()
        if run["status"] in ("completed", "completed_with_failures", "failed", "empty", "cancelled"):
            return run_id, run
        await asyncio.sleep(0.1)
    raise TimeoutError(run_id)


def _json_sink() -> dict[str, Any]:
    return {
        "plugin": "json",
        "on_write_failure": "discard",
        "options": {"format": "jsonl", "mode": "write", "schema": {"mode": "observed"}},
    }


async def _outputs(client: AsyncClient, auth: dict[str, str], run_id: str) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]]]:
    response = await client.get(f"/api/runs/{run_id}/outputs", headers=auth)
    assert response.status_code == 200, response.text
    manifest = cast(dict[str, Any], response.json())
    outputs: dict[str, list[dict[str, Any]]] = {}
    for artifact in manifest["artifacts"]:
        if artifact["downloadable"]:
            downloaded = await client.get(f"/api/runs/{run_id}/outputs/{artifact['artifact_id']}/content", headers=auth)
            assert downloaded.status_code == 200, downloaded.text
            outputs[Path(artifact["path_or_uri"]).stem] = [json.loads(line) for line in downloaded.text.splitlines()]
    return manifest, outputs


async def _upload_reader_content(
    client: AsyncClient, auth: dict[str, str], session_id: str, shared_file: bytes
) -> tuple[dict[str, str], dict[str, str]]:
    content_files = {
        "text": (shared_file, "session.csv", "text/csv"),
        "json": (json.dumps([{"phrase": "READER-JSON"}]).encode(), "session.json", "application/json"),
        "pdf": (_pdf(b"READER-PDF"), "session.pdf", "application/pdf"),
        "png": (_PNG, "session.png", "image/png"),
        "fetched": (b"reader stored response\n", "response.txt", "text/plain"),
        "page": (_PNG + b"reader-page", "page.png", "image/png"),
    }
    blobs = {
        name: await _upload(client, auth, session_id, filename, body, mime_type)
        for name, (body, filename, mime_type) in content_files.items()
    }
    return (
        {name: cast(str, blob["content_hash"]) for name, blob in blobs.items()},
        {name: cast(str, blob["id"]) for name, blob in blobs.items()},
    )


def _store_foreign_content(settings: WebSettings, shared_file: bytes) -> tuple[dict[str, str], str]:
    contents = {
        "text": b"account,phrase\n1,OWNER-TEXT\n",
        "json": json.dumps([{"phrase": "OWNER-JSON"}]).encode(),
        "pdf": _pdf(b"OWNER-PDF"),
        "png": _PNG + b"owner",
        "fetched": b"stored response for owner\n",
        "page": _PNG + b"owner-page",
        "shared": shared_file,
    }
    landscape_url, payload_root = settings.landscape_url, settings.payload_store_path
    assert landscape_url is not None and payload_root is not None
    with LandscapeDB.from_url(landscape_url) as db:
        context = RunPayloadContext.stage(db, root=payload_root, run_id="foreign-content-run")
        digests = {name: context.store.store_as(content, field_name=name, critical=True) for name, content in contents.items()}
        promoted(context)
        with db.write_connection() as conn:
            conn.execute(
                insert(run_attributions_table).values(
                    run_id=context.run_id,
                    recorded_at=datetime.now(UTC),
                    initiated_by_user_id="owner",
                    auth_provider_type="local",
                )
            )
    return {name: digest for name, digest in digests.items() if name != "shared"}, digests["shared"]


def _reader_document(readers: dict[str, _Reader]) -> dict[str, Any]:
    sources: dict[str, Any] = {
        "owned_content": {
            "plugin": "blob_rows",
            "on_success": "stored_owned",
            "options": {"schema": {"mode": "observed"}, "on_validation_failure": "discard"},
        }
    }
    transforms: list[dict[str, Any]] = []
    sinks: dict[str, Any] = {"stored_owned": _json_sink()}
    for name, reader in readers.items():
        slug = _reader_slug(name)
        sources[f"input_{slug}"] = {
            "plugin": "json",
            "on_success": f"rows_{slug}",
            "options": {"format": "jsonl", "schema": {"mode": "observed"}, "on_validation_failure": "discard"},
        }
        transforms.append(
            {
                "name": f"read_{slug}",
                "plugin": reader.plugin,
                "input": f"rows_{slug}",
                "on_success": f"ok_{slug}",
                "on_error": f"failed_{slug}",
                "options": reader.options,
            }
        )
        sinks[f"ok_{slug}"] = _json_sink()
        sinks[f"failed_{slug}"] = _json_sink()
    return {"sources": sources, "transforms": transforms, "sinks": sinks}


async def _read_all(
    client: AsyncClient,
    auth: dict[str, str],
    shared_file: bytes,
    other: dict[str, str],
) -> tuple[str, str, dict[str, str], dict[str, Any], dict[str, list[dict[str, Any]]]]:
    session_id = await _session(client, auth, "read stored content")
    owned, owned_blob_ids = await _upload_reader_content(client, auth, session_id, shared_file)
    owned_readers = _readers(owned)
    other_readers = _readers(other)
    missing_readers = _readers(dict.fromkeys(owned, _UNKNOWN))
    document = _reader_document(owned_readers)
    source_blob_ids: dict[str, str] = {}
    for name, owned_reader in owned_readers.items():
        slug = _reader_slug(name)
        rows = [
            {"case": case, **reader.row}
            for case, reader in (
                ("owned", owned_reader),
                ("other", other_readers[name]),
                ("missing", missing_readers[name]),
            )
        ]
        blob = await _upload(
            client,
            auth,
            session_id,
            f"{slug}.jsonl",
            "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows).encode(),
            "application/jsonl",
        )
        source_blob_ids[f"input_{slug}"] = cast(str, blob["id"])
    await _import(
        client,
        auth,
        session_id,
        document,
        source_blob_rows={"owned_content": {"blob_ids": list(owned_blob_ids.values())}},
        source_blob_ids=source_blob_ids,
        sink_path_bindings={name: {"path": {"folder": "outputs", "relative_path": f"{name}.jsonl"}} for name in document["sinks"]},
    )
    await _resolve_reviews(client, auth, session_id)
    run_id, _run = await _execute(client, auth, session_id)
    manifest, outputs = await _outputs(client, auth, run_id)
    return session_id, run_id, owned, manifest, outputs


def _replace_digests(value: Any, digests: frozenset[str]) -> Any:
    if isinstance(value, str):
        for digest in digests:
            value = value.replace(digest, "<digest>")
        return value
    if isinstance(value, list):
        return [_replace_digests(item, digests) for item in value]
    if isinstance(value, dict):
        return {key: _replace_digests(item, digests) for key, item in value.items()}
    return value


def _row_digest(value: Any) -> str:
    found: set[str] = set()

    def visit(item: Any) -> None:
        if isinstance(item, str) and len(item) == 64 and all(character in "0123456789abcdef" for character in item):
            found.add(item)
        elif isinstance(item, list):
            for child in item:
                visit(child)
        elif isinstance(item, dict):
            for child in item.values():
                visit(child)

    visit(value)
    assert len(found) == 1, found
    return found.pop()


def _diagnostic_error(diagnostics: dict[str, Any], *, node_name: str, digest: str) -> dict[str, Any]:
    matches = [
        state["error"]
        for token in diagnostics["tokens"]
        for state in token["states"]
        if state["node_id"].startswith(f"transform_{node_name}_")
        and state["status"] == "failed"
        and digest in json.dumps(state["error"], sort_keys=True)
    ]
    assert len(matches) == 1, matches
    return cast(dict[str, Any], matches[0])


@pytest.mark.asyncio
@pytest.mark.integration
async def test_web_run_reads_stored_content_that_belongs_to_its_user(tmp_path: Path) -> None:
    shared_file = b"account,phrase\n1,SESSION-FILE\n"
    with (
        patch.object(textract_inline_analysis, "build_textract_sync_sdk_client", return_value=_TextractSDK()),
        patch.object(LLMTransform, "_create_provider", return_value=_Provider()),
        patch.object(web_scrape.WebScrapeTransform, "_fetch_url", _fetch_url),
    ):
        settings = _settings(tmp_path)
        app = create_app(settings=settings, process_watchdog_factory=OwnedTestProcessWatchdog)
        for user in ("owner", "reader"):
            app.state.auth_provider.create_user(user, "password123", display_name=user.title())
            wire_test_pipeline_user_authority(app, identity_id=user, engine=app.state.session_engine)
        async with (
            LifespanManager(app, startup_timeout=60, shutdown_timeout=60) as manager,
            AsyncClient(transport=ASGITransport(app=manager.app, raise_app_exceptions=False), base_url="http://test") as client,
        ):
            reader_auth = await _login(client, "reader")
            other, shared_digest = _store_foreign_content(settings, shared_file)

            session_id, run_id, owned, manifest, outputs = await _read_all(client, reader_auth, shared_file, other)
            assert owned["text"] == shared_digest
            status = await client.get(f"/api/runs/{run_id}", headers=reader_auth)
            diagnostics = await client.get(f"/api/runs/{run_id}/diagnostics", headers=reader_auth, params={"limit": 100})
            story = await client.get(f"/api/sessions/{session_id}/runs/{run_id}/audit-story", headers=reader_auth)
            audit_view = await client.get("/api/workflow/audit-view", headers=reader_auth)
            audit_export = await client.get(f"/api/sessions/{session_id}/audit-export", headers=reader_auth)
            for response in (status, diagnostics, story, audit_export):
                assert response.status_code == 200, response.text
            assert audit_view.status_code == 409, audit_view.text
            status_body = status.json()
            diagnostics_body = diagnostics.json()
            story_body = story.json()
            audit_view_body = {"status_code": audit_view.status_code, "body": audit_view.json()}
            audit_export_body = audit_export.json()
            assert status_body["status"] == "completed_with_failures"
            all_digests = frozenset((*owned.values(), *other.values(), _UNKNOWN))
            owned_readers = _readers(owned)
            other_readers = _readers(other)
            missing_readers = _readers(dict.fromkeys(owned, _UNKNOWN))

            for name in owned_readers:
                slug = _reader_slug(name)
                assert any(row["case"] == "owned" for row in outputs[f"ok_{slug}"]), name
                refused_rows = {row["case"]: row for row in outputs[f"failed_{slug}"]}
                assert set(refused_rows) == {"other", "missing"}, name
                answers: dict[str, Any] = {}
                for case, reader in (("other", other_readers[name]), ("missing", missing_readers[name])):
                    digest = _row_digest(reader.row)
                    error = _diagnostic_error(diagnostics_body, node_name=f"read_{slug}", digest=digest)
                    assert error["reason"] == "blob_not_found", (name, case, error)
                    answers[case] = _replace_digests(
                        {
                            "row_outcome": {**refused_rows[case], "case": "refused"},
                            "error_code": error["reason"],
                            "error_text": error.get("error"),
                            "diagnostic": error,
                            "run_status_page": status_body,
                            "audit_view": audit_view_body,
                            "audit_story": story_body,
                            "exports": {"manifest": manifest, "session_audit": audit_export_body},
                        },
                        all_digests,
                    )
                assert answers["other"] == answers["missing"], name
