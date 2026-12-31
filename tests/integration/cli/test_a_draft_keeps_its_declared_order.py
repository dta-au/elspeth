"""A draft that is read in pages and submitted unchanged, or saved and loaded, runs as it was declared.

The order of the sources is the order in which they are read. In a merge
``union`` the last branch gives the value, so a draft whose branches come back
in another order runs to its end and gives other values.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
import yaml
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.composer_mcp.server import _dispatch_tool
from elspeth.composer_mcp.session import SessionManager
from elspeth.contracts.composer_paths import McpConfiguredRootAuthority
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import rows_table
from elspeth.web.catalog.protocol import CatalogService
from elspeth.web.composer.pipeline_proposal import composition_content_hash
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.yaml_generator import generate_yaml
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.schema import initialize_session_schema
from tests.helpers.ordered_draft import (
    DECLARED_ORDER,
    in_another_order,
    order_of,
    ordered_document,
    read_in_pages,
    saved_turn,
    stored_and_reloaded,
    submit,
)

pytestmark = pytest.mark.integration

_LONG_NOTE = "Keep the value of the branch that comes last. " * 200


def _read_and_submitted(state: CompositionState, catalog: CatalogService, root: Path) -> CompositionState:
    pages, document = read_in_pages(state, catalog, root)
    assert len(pages) > 1, "the draft is too short to be read in pages"
    return submit(document, catalog, root)


def _saved_and_loaded(state: CompositionState, catalog: CatalogService, root: Path) -> CompositionState:
    manager = SessionManager(root / "sessions")
    session_id, _empty = manager.new_session()
    manager.save(session_id, state)
    return SessionManager(root / "sessions").load(session_id)


_WAYS = [
    pytest.param(_read_and_submitted, id="read in pages and submitted"),
    pytest.param(_saved_and_loaded, id="saved and loaded"),
]
_Way = Callable[[CompositionState, CatalogService, Path], CompositionState]


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "in").mkdir()
    (tmp_path / "outputs").mkdir()
    (tmp_path / "in" / "zeta.csv").write_text("kind\nz\na\n")
    (tmp_path / "in" / "alpha.csv").write_text("kind\nx\n")
    return tmp_path


def _run(state: CompositionState, root: Path) -> tuple[list[str], list[str]]:
    """The value of ``v`` in the merged rows, and the sources in the order of their first row."""
    settings = yaml.safe_load(generate_yaml(state))
    settings["landscape"] = {"url": f"sqlite:///{root / 'audit.db'}"}
    (root / "payloads").mkdir(mode=0o700)
    settings["payload_store"] = {"backend": "filesystem", "base_path": str(root / "payloads")}
    path = root / "settings.yaml"
    path.write_text(yaml.safe_dump(settings, sort_keys=False))
    ended = CliRunner().invoke(app, ["run", "--settings", str(path), "--execute"])
    assert ended.exit_code == 0, ended.output

    text = (root / "outputs" / "merged.json").read_text()
    merged = json.loads(text) if text.startswith("[") else [json.loads(line) for line in text.splitlines()]
    db = LandscapeDB.from_url(settings["landscape"]["url"], create_tables=False)
    try:
        with db.connection() as conn:
            nodes = conn.execute(select(rows_table.c.source_node_id).order_by(rows_table.c.ingest_sequence)).scalars().all()
    finally:
        db.close()
    read = [name for node in dict.fromkeys(nodes) for name in DECLARED_ORDER["sources"] if name in node]
    return [row["v"] for row in merged], read


@pytest.mark.parametrize("way", _WAYS)
def test_the_draft_comes_back_as_it_was(way: _Way, root: Path) -> None:
    catalog = create_catalog_service()
    state = submit(ordered_document(root, note=_LONG_NOTE), catalog, root)
    assert order_of(state) == DECLARED_ORDER

    returned = way(state, catalog, root)

    assert order_of(returned) == DECLARED_ORDER
    assert composition_content_hash(returned) == composition_content_hash(state)


@pytest.mark.parametrize("way", [pytest.param(lambda state, _catalog, _root: state, id="as drafted"), *_WAYS])
def test_the_run_gives_what_the_draft_declares(way: _Way, root: Path) -> None:
    catalog = create_catalog_service()
    state = way(submit(ordered_document(root, note=_LONG_NOTE, row_union=False), catalog, root), catalog, root)

    values, sources = _run(state, root)

    assert values == ["n_a"], "the last branch that the draft names gives the value"
    assert sources == ["zeta", "alpha"]


def test_a_page_holds_the_characters_of_the_draft(root: Path) -> None:
    """Written as escapes, a prompt in Japanese would be six times as long for the model."""
    text = "日本語 é 😀 "
    catalog = create_catalog_service()
    state = submit(ordered_document(root, note=text * 800), catalog, root)

    pages, document = read_in_pages(state, catalog, root)

    assert len(pages) > 1
    assert text * 100 in pages[0]["content"] + pages[1]["content"]
    assert composition_content_hash(submit(document, catalog, root)) == composition_content_hash(state)


def test_a_reading_does_not_go_on_in_a_draft_of_another_order(root: Path) -> None:
    catalog = create_catalog_service()
    state = submit(ordered_document(root, note=_LONG_NOTE), catalog, root)
    first = read_in_pages(state, catalog, root)[0][0]
    reordered = replace(state, sources=dict(reversed(state.sources.items())))

    result = _dispatch_tool(
        "get_pipeline_state",
        {
            "component": "set_pipeline_arguments",
            "field_path": "",
            "offset_chars": first["next_offset_chars"],
            "expected_sha256": first["sha256"],
        },
        reordered,
        catalog,
        root,
        mcp_root_authority=McpConfiguredRootAuthority(root),
    )

    assert result["success"] is False


@pytest.mark.asyncio
async def test_two_readings_of_a_draft_give_the_same_text(root: Path) -> None:
    catalog = create_catalog_service()
    state = submit(ordered_document(root, note=_LONG_NOTE), catalog, root)
    pages, _document = read_in_pages(state, catalog, root)

    text = "".join(page["content"] for page in pages)
    assert {page["sha256"] for page in pages} == {hashlib.sha256(text.encode("utf-8")).hexdigest()}
    assert read_in_pages(state, catalog, root)[0] == pages

    engine = create_session_engine(f"sqlite:///{root / 'sessions.db'}")
    try:
        initialize_session_schema(engine)
        reloaded = await stored_and_reloaded(state, engine)
    finally:
        engine.dispose()
    assert order_of(reloaded) == DECLARED_ORDER
    assert read_in_pages(reloaded, catalog, root)[0] == pages


_ORDER_ONLY = [("sources", "sources_order"), ("merge", "nodes.merge.branches_order"), ("union", "nodes.union.branches_order")]


@pytest.mark.asyncio
@pytest.mark.parametrize(("part", "field"), _ORDER_ONLY)
async def test_a_turn_that_changes_only_an_order_is_saved_and_verified(root: Path, part: str, field: str) -> None:
    """The saved row has the order of ``after``, which is not alphabetical; the turn before it had the other one."""
    after = submit(ordered_document(root), create_catalog_service(), root)
    engine = create_session_engine(f"sqlite:///{root / 'sessions.db'}")
    try:
        initialize_session_schema(engine)
        evidence = await saved_turn(in_another_order(after, part), after, engine)
    finally:
        engine.dispose()

    assert (evidence.effects.verification, evidence.effects.changed_fields) == ("verified", (field,))
    assert "no net authored change" not in evidence.render_saved_scope()
