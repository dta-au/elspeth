"""PostgreSQL keeps the order in which a draft names its sources, branches and routes."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import Engine
from sqlalchemy.engine import make_url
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

from elspeth.web.composer.pipeline_proposal import composition_content_hash
from elspeth.web.composer.yaml_importer import composition_state_from_runtime_yaml
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.sessions.converters import preview_stored_graph
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.routes.composer.state import require_draft_that_can_be_opened
from elspeth.web.sessions.schema import initialize_session_schema

pytestmark = pytest.mark.testcontainer


@pytest.fixture()
def session_engine(external_deployment_postgres_url: str) -> Iterator[Engine]:
    database = f"declared_order_{uuid4().hex}"
    control = create_session_engine(external_deployment_postgres_url, isolation_level="AUTOCOMMIT")
    try:
        with control.connect() as conn:
            conn.exec_driver_sql(f'CREATE DATABASE "{database}"')
        engine = create_session_engine(
            make_url(external_deployment_postgres_url).set(database=database).render_as_string(hide_password=False)
        )
        try:
            initialize_session_schema(engine)
            yield engine
        finally:
            engine.dispose()
            with control.connect() as conn:
                conn.exec_driver_sql(f'DROP DATABASE "{database}" WITH (FORCE)')
    finally:
        control.dispose()


@pytest.mark.asyncio
async def test_a_stored_draft_comes_back_in_its_order_and_reads_the_same(session_engine: Engine, tmp_path: Path) -> None:
    (tmp_path / "in").mkdir()
    (tmp_path / "outputs").mkdir()
    for name in ("zeta", "alpha"):
        (tmp_path / "in" / f"{name}.csv").write_text("kind\nz\n")
    catalog = create_catalog_service()
    state = submit(ordered_document(tmp_path, note="Keep the value of the branch that comes last. " * 200), catalog, tmp_path)

    reloaded = await stored_and_reloaded(state, session_engine)

    assert order_of(reloaded) == DECLARED_ORDER
    assert composition_content_hash(reloaded) == composition_content_hash(state)
    pages, _document = read_in_pages(state, catalog, tmp_path)
    assert len(pages) > 1
    assert read_in_pages(reloaded, catalog, tmp_path)[0] == pages


@pytest.mark.asyncio
async def test_import_preview_matches_postgres_json_with_escaped_characters(session_engine: Engine) -> None:
    draft = composition_state_from_runtime_yaml(
        r"""
sinks:
  main:
    plugin: json
    on_write_failure: discard
    options:
      note: {"z": "a\u0000b", "\ud83d\ude00": "\ud83d\ude00", "a": 1}
"""
    )
    require_draft_that_can_be_opened(draft, dialect=session_engine.dialect)
    preview = preview_stored_graph(draft, session_engine.dialect)
    reloaded = await stored_and_reloaded(draft, session_engine)
    assert list(reloaded.outputs[0].options["note"].items()) == [("z", "a\x00b"), ("😀", "😀"), ("a", 1)]
    assert reloaded.to_dict() == preview.to_dict()


_ORDER_ONLY = [("sources", "sources_order"), ("merge", "nodes.merge.branches_order"), ("union", "nodes.union.branches_order")]


@pytest.mark.asyncio
@pytest.mark.parametrize(("part", "field"), _ORDER_ONLY)
async def test_a_turn_that_changes_only_an_order_is_saved_and_verified(
    session_engine: Engine, tmp_path: Path, part: str, field: str
) -> None:
    for name in ("in", "outputs"):
        (tmp_path / name).mkdir()
    after = submit(ordered_document(tmp_path), create_catalog_service(), tmp_path)

    evidence = await saved_turn(in_another_order(after, part), after, session_engine)

    assert (evidence.effects.verification, evidence.effects.changed_fields) == ("verified", (field,))
    assert "no net authored change" not in evidence.render_saved_scope()
