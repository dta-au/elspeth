"""A whole run on PostgreSQL keeps each row's payload decision in replay and verify."""

from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, make_url
from tests.fixtures.payload_postgres import postgres_url as postgres_url
from tests.integration.pipeline.payload_reference_harness import PayloadPipeline
from tests.integration.pipeline.test_payload_row_references import (
    exercise_batch_refusal,
    exercise_fetch_handoff,
    exercise_replayed_refusals,
    exercise_replayed_row_decisions,
)

pytestmark = pytest.mark.testcontainer


@pytest.fixture
def pipeline_url(request: pytest.FixtureRequest) -> str:
    url_base = request.getfixturevalue("postgres_url")
    schema = f"replay_{uuid4().hex}"
    admin = create_engine(url_base)
    try:
        with admin.begin() as conn:
            conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
    finally:
        admin.dispose()
    url = make_url(url_base).update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(hide_password=False)
    return url


@pytest.fixture
def pipeline(pipeline_url: str, tmp_path: Path) -> PayloadPipeline:
    return PayloadPipeline.create(tmp_path, sinks=("out", "failed"), database_url=pipeline_url)


@pytest.mark.parametrize("registered_later", [False, True])
@pytest.mark.parametrize("mode", ["replay", "verify"])
def test_replay_gives_the_refused_row_its_recorded_error(pipeline: PayloadPipeline, mode: str, registered_later: bool) -> None:
    exercise_replayed_refusals(pipeline, mode, registered_later=registered_later)


@pytest.mark.parametrize("mode", ["replay", "verify"])
def test_batch_refusal_preserves_an_earlier_read(pipeline: PayloadPipeline, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    exercise_batch_refusal(pipeline, monkeypatch, mode)


@pytest.mark.parametrize("mode", ["replay", "verify"])
def test_replay_keeps_each_rows_own_decision_about_one_reference(
    pipeline: PayloadPipeline, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    exercise_replayed_row_decisions(pipeline, monkeypatch, mode)


@pytest.mark.parametrize("mode", ["replay", "verify"])
def test_fetch_handoff(pipeline_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    pipeline = PayloadPipeline.create(tmp_path, sinks=("out", "raw"), database_url=pipeline_url)
    exercise_fetch_handoff(pipeline, monkeypatch, mode)
