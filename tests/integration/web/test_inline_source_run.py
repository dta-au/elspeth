"""Source option files are resolved, recorded and used by the same Web run."""

from __future__ import annotations

import csv
import sqlite3
from pathlib import Path
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from elspeth.web.app import create_app
from elspeth.web.composer.state import CompositionState, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.config import WebSettings
from elspeth.web.sessions.models import blob_inline_resolutions_table
from elspeth.web.sessions.protocol import CompositionStateData
from tests.fixtures.identities import grant_test_pipeline_user
from tests.fixtures.process_watchdog import OwnedTestProcessWatchdog
from tests.helpers.web_sources import upload_source
from tests.integration.web.conftest import _save_composition_state_with_compose_authority
from tests.integration.web.test_a_promised_column_costs_only_its_rows import _Session
from tests.integration.web.test_execute_refuses_file_reference_paths import _settings


async def check_inline_source_run(settings: WebSettings, dialect: str) -> None:
    app = create_app(settings=settings, process_watchdog_factory=OwnedTestProcessWatchdog)
    async with app.router.lifespan_context(app), AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        engine = app.state.session_engine
        assert engine.dialect.name == dialect
        provider = app.state.auth_provider
        provider.create_user("reader", "local test passphrase", display_name="Reader")
        token = await provider.login("reader", "local test passphrase")
        principal = await provider.authenticate(token)
        with engine.begin() as conn:
            grant_test_pipeline_user(conn, identity_id=principal.user_id)
        headers = {"Authorization": f"Bearer {token}"}
        created = await client.post("/api/sessions", headers=headers, json={"title": "Source option files"})
        assert created.status_code == 201, created.text
        session_id = created.json()["id"]
        session = _Session(app, client, headers, session_id)
        output = settings.data_dir / "outputs" / session_id
        output.mkdir(parents=True, exist_ok=True)
        schema = {"mode": "fixed", "fields": ["id: int", "name: str"]}
        expected = {}

        async def source(name: str, sink: str, separator: str, value: str) -> SourceSpec:
            data = f"id{separator}name\n1{separator}{value}\n".encode()
            rows = await upload_source(engine, settings.data_dir, session_id, data, filename=f"{name}.csv")
            option = await upload_source(engine, settings.data_dir, session_id, separator.encode(), filename=f"{name}.txt")
            expected[f"source:{name}.options.delimiter"] = (str(option.id), option.content_hash, 1, "text/plain", "utf-8", 1)
            return SourceSpec(
                plugin="csv",
                on_success=sink,
                on_validation_failure="discard",
                options={
                    "path": rows.storage_path,
                    "blob_ref": str(rows.id),
                    "schema": schema,
                    "delimiter": {"mode": "inline_content", "blob_ref": str(option.id), "sha256": option.content_hash},
                },
            )

        state = CompositionState(
            source=await source("source", "first", "|", "Ada"),
            nodes=(),
            edges=(),
            outputs=tuple(
                OutputSpec(
                    name=sink, plugin="csv", options={"path": str(output / f"{sink}.csv"), "schema": schema}, on_write_failure="discard"
                )
                for sink in ("first", "second")
            ),
            metadata=PipelineMetadata(name="Two delimited files"),
            version=1,
        )
        draft = state.with_named_source("orders", await source("orders", "second", ";", "Grace")).to_dict()
        await _save_composition_state_with_compose_authority(
            app.state.session_service,
            UUID(session_id),
            CompositionStateData(
                sources=draft["sources"],
                nodes=draft["nodes"],
                edges=draft["edges"],
                outputs=draft["outputs"],
                metadata_=draft["metadata"],
                is_valid=True,
                validation_errors=None,
            ),
            provenance="session_seed",
        )

        run = await session.finished_run()
        assert run["status"] == "completed", run
        assert run["accounting"]["source"]["rows_processed"] == 2
        assert run["accounting"]["tokens"]["failed"] == 0
        for sink, value in (("first", "Ada"), ("second", "Grace")):
            with (output / f"{sink}.csv").open(encoding="utf-8-sig", newline="") as handle:
                assert list(csv.DictReader(handle)) == [{"id": "1", "name": value}]

        table = blob_inline_resolutions_table
        with engine.connect() as conn:
            rows = conn.execute(select(table).where(table.c.run_id == run["run_id"])).all()
            assert len(rows) == len(expected)
            assert {r.field_path: (r.blob_id, r.content_hash, r.byte_length, r.mime_type, r.encoding, r.attempt) for r in rows} == expected
            # Change just one field of the writer's row in this rollback-only transaction.
            with pytest.raises(IntegrityError) as caught:
                conn.execute(
                    update(table)
                    .where(table.c.run_id == run["run_id"], table.c.field_path == "source:source.options.delimiter")
                    .values(field_path="source.options.delimiter")
                )
            if dialect == "sqlite":
                assert caught.value.orig.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_CHECK
            else:
                assert caught.value.orig.diag.constraint_name == "ck_blob_inline_resolutions_field_path"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_inline_source_run(tmp_path: Path) -> None:
    await check_inline_source_run(_settings(tmp_path), "sqlite")
