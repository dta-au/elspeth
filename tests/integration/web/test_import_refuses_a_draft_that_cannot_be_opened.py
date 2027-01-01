"""The YAML import and the library store no draft that ``GET .../state`` would then refuse to open."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from sqlalchemy import func, select

from elspeth.web.composer.graph_recovery import EditableCheckpointQualification
from elspeth.web.sessions.models import metadata as sessions_metadata
from tests.integration.web.test_start_refuses_names_that_differ_only_in_capitals import (
    ROWS,
    SCHEMA,
    rows_written,
    signed_in,
    start_and_wait,
)

pytestmark = pytest.mark.integration

type Document = dict[str, Any]
type Edit = Callable[[Document], Any]

LAST = "Correct the YAML file and import it again."


def _document(session_id: str) -> Document:
    def source(**options: str) -> Document:
        return {"plugin": "csv", "on_success": "main", "options": {"schema": SCHEMA, "on_validation_failure": "discard", **options}}

    path = f"outputs/{session_id}/main.jsonl"
    output = {"path": path, "schema": SCHEMA, "collision_policy": "auto_increment"}
    return {
        "sources": {"first_orders": source(delimiter=";"), "orders": source(encoding="latin-1")},
        "sinks": {"main": {"plugin": "json", "on_write_failure": "discard", "options": output}},
    }


def _rename(section: str, name: str, new: str) -> Edit:
    return lambda document: document[section].update({new: document[section].pop(name)})


def _second_output(document: Document) -> None:
    document["sinks"]["MAIN"] = json.loads(json.dumps(document["sinks"]["main"]).replace("main.jsonl", "other.jsonl"))


def _both(document: Document) -> None:
    _rename("sources", "first_orders", "Orders")(document)
    _second_output(document)


REFUSED = {
    "a source beside its other spelling": (_rename("sources", "first_orders", "Orders"), ["Source name 'Orders' must be lowercase."]),
    "one source in capitals": (_rename("sources", "orders", "ORDERS"), ["Source name 'ORDERS' must be lowercase."]),
    "an output beside its other spelling": (_second_output, ["Output name 'MAIN' must be lowercase."]),
    "all names at once": (_both, ["Source name 'Orders' must be lowercase.", "Output name 'MAIN' must be lowercase."]),
}
# Faulty or unfinished, and still a draft the user can open and repair.
OPENED = {
    "lawful": lambda document: None,
    "a source leads nowhere": lambda document: document["sources"]["orders"].update(on_success="nowhere"),
    "an output nobody sends to": lambda document: document["sinks"].update(spare=dict(document["sinks"]["main"])),
    "a step without its input": lambda document: document.update(
        gates=[{"name": "gate", "input": "nobody", "condition": "True", "on_error": "discard", "routes": {"true": "main", "false": "main"}}]
    ),
}


def _stored(app: FastAPI, folder: Path) -> dict[str, Any]:
    """Every row count of the session store except its leases, and every file of the user."""
    with app.state.session_engine.connect() as connection:
        counts = {
            table.name: connection.execute(select(func.count()).select_from(table)).scalar_one()
            for table in sessions_metadata.tables.values()
            if "operation" not in table.name
        }
    files = sorted(str(path) for root in ("blobs", "outputs") for path in (folder / root).rglob("*") if path.is_file())
    return {"rows": counts, "files": files}


async def _upload(client: Any, headers: dict[str, str], session: str, names: list[str]) -> dict[str, str]:
    uploads = {}
    for name, rows in zip(names, ROWS.values(), strict=True):
        files = {"file": (f"{len(uploads)}.csv", rows.encode(), "text/csv")}
        uploads[name] = (await client.post(f"{session}/blobs", headers=headers, files=files)).json()["id"]
    return uploads


@pytest.mark.asyncio
async def test_a_refused_import_leaves_the_present_draft_and_names_every_name(tmp_path: Path) -> None:
    """Afterwards the corrected file is imported, and every row of both sources arrives."""
    answers: dict[str, Any] = {}
    async with signed_in(tmp_path) as (app, client, headers, session_id):
        session = f"/api/sessions/{session_id}"
        uploads = await _upload(client, headers, session, ["first_orders", "orders"])
        first = await client.post(
            f"{session}/state/yaml", headers=headers, json={"yaml": json.dumps(_document(session_id)), "source_blob_ids": uploads}
        )
        before = _stored(app, tmp_path)
        for label, (edit, _) in REFUSED.items():
            document = _document(session_id)
            edit(document)
            blobs = dict(zip(document["sources"], uploads.values(), strict=True))
            answers[label] = await client.post(
                f"{session}/state/yaml", headers=headers, json={"yaml": json.dumps(document), "source_blob_ids": blobs}
            )
        after = _stored(app, tmp_path)
        present = await client.get(f"{session}/state", headers=headers)
        again = await client.post(
            f"{session}/state/yaml", headers=headers, json={"yaml": json.dumps(_document(session_id)), "source_blob_ids": uploads}
        )
        started, run = await start_and_wait(client, headers, session)

    assert first.status_code == 200, first.text
    for label, (_, sentences) in REFUSED.items():
        assert answers[label].status_code == 400, (label, answers[label].text)
        detail = answers[label].json()["detail"]
        assert all(sentence in detail for sentence in sentences), (label, detail)
        assert detail.endswith(LAST)
    assert after == before
    assert (present.status_code, present.json()["id"]) == (200, first.json()["id"])

    assert (again.status_code, started.status_code, run.get("status")) == (200, 202, "completed"), started.text
    assert rows_written(tmp_path, session_id) == ["a", "b", "c"]


@pytest.mark.asyncio
async def test_a_faulty_draft_that_can_be_opened_is_imported(tmp_path: Path) -> None:
    answers = {}
    async with signed_in(tmp_path) as (_, client, headers, session_id):
        session = f"/api/sessions/{session_id}"
        uploads = await _upload(client, headers, session, ["first_orders", "orders"])
        for label, edit in OPENED.items():
            document = _document(session_id)
            edit(document)
            imported = await client.post(
                f"{session}/state/yaml", headers=headers, json={"yaml": json.dumps(document), "source_blob_ids": uploads}
            )
            opened = await client.get(f"{session}/state", headers=headers)
            answers[label] = (
                imported.status_code,
                imported.json().get("is_valid"),
                opened.status_code,
                opened.json().get("id") == imported.json().get("id"),
            )
    assert answers == {label: (200, label == "lawful", 200, True) for label in OPENED}


@pytest.mark.asyncio
async def test_the_import_asks_the_check_that_opening_a_draft_asks(tmp_path: Path) -> None:
    """Whatever that check refuses is not imported, also when it names no part of the draft."""
    no = EditableCheckpointQualification(False, ("checkpoint_not_representable",))
    async with signed_in(tmp_path) as (_, client, headers, session_id):
        session = f"/api/sessions/{session_id}"
        uploads = await _upload(client, headers, session, ["first_orders", "orders"])
        with patch("elspeth.web.sessions.routes.composer.state.qualify_editable_checkpoint", return_value=no):
            refused = await client.post(
                f"{session}/state/yaml", headers=headers, json={"yaml": json.dumps(_document(session_id)), "source_blob_ids": uploads}
            )
    assert refused.status_code == 400, refused.text
    assert "Its content cannot be stored as it is written." in refused.json()["detail"]
