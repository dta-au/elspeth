from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import insert, update

from elspeth.web.sessions.models import composition_states_table, metadata
from elspeth.web.sessions.state_envelope import envelope_state_column
from tests.unit.web.composer.conftest import build_test_sessions_service
from tests.unit.web.composer.test_pipeline_planner import _ScriptedCompletion
from tests.unit.web.composer.tool_dictionary import session_store
from tests.unit.web.composer.tool_dictionary.observations import Missing
from tests.unit.web.composer.tool_dictionary.planner_cases import run_planner_case
from tests.unit.web.composer.tool_dictionary.session_store import STORED_FILES, TABLES
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars
from tests.unit.web.composer.tool_dictionary.surfaces import RegistrarSnapshot, ToolId

_GRAMMAR = ToolId("get_expression_grammar")


@pytest.fixture(scope="module")
def live() -> RegistrarSnapshot:
    return snapshot_live_registrars()


def test_the_tables_come_from_the_live_schema() -> None:
    assert set(TABLES) == {*metadata.tables, STORED_FILES}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["extra", "array"], ids=["refused", "unreadable"])
async def test_a_refused_planner_call_that_changes_the_saved_draft_is_seen(
    live: RegistrarSnapshot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """The recorder reads the draft from the store. It never writes down the draft before the call as the one after it."""
    reply = _ScriptedCompletion.__call__

    async def changes_the_draft_too(self: Any, **kwargs: Any) -> Any:
        """While the planner handles the call of this reply, the saved draft gets another name."""
        response = await reply(self, **kwargs)
        if any(call.id == "call_0" for call in response.choices[0].message.tool_calls or ()):
            with self._sessions._engine.begin() as connection:
                connection.execute(
                    update(composition_states_table).values(metadata_=envelope_state_column({"name": "Another", "description": ""}))
                )
        return response

    async def judged() -> None:
        observed = tuple(run.observation() for run in await run_planner_case(live, tmp_path, _GRAMMAR, case))
        assert observed
        for run in observed:
            for step in run.steps:
                assert step.state.before_json == step.state.after_json, "the draft changed"

    await judged()
    monkeypatch.setattr(_ScriptedCompletion, "__call__", changes_the_draft_too)
    with pytest.raises(AssertionError, match="the draft changed"):
        await judged()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("table", "column", "value"),
    [
        ("sessions", "title", "Renamed by the call"),
        ("sessions", "trust_mode", "explicit_approve"),
        ("chat_messages", "created_at", session_store._MADE),
        ("quota_provider_attempts", "started_at", session_store._MADE),
        ("quota_provider_attempts", "settled_at", session_store._MADE),
    ],
)
async def test_a_read_cannot_rewrite_an_existing_row_during_a_turn(
    live: RegistrarSnapshot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, table: str, column: str, value: object
) -> None:
    reply = _ScriptedCompletion.__call__
    changed: list[int] = []

    async def rewrite(self: Any, **kwargs: Any) -> Any:
        response = await reply(self, **kwargs)
        if any(call.id == "call_0" for call in response.choices[0].message.tool_calls or ()):
            with self._sessions._engine.begin() as connection:
                target = metadata.tables[table]
                statement = update(target).values({column: value})
                if column == "settled_at":
                    statement = statement.where(target.c.settled_at.is_not(None))
                changed.append(connection.execute(statement).rowcount)
        return response

    monkeypatch.setattr(_ScriptedCompletion, "__call__", rewrite)
    observed = tuple(run.observation() for run in await run_planner_case(live, tmp_path, _GRAMMAR, "read"))
    assert sum(changed) > 0
    for run, rows in zip(observed, changed, strict=True):
        (step,) = run.steps
        assert not isinstance(step.resources.changed, Missing)
        # A first request may have no settled attempt yet. Only a later request can rewrite one.
        expected = f"sessions.{column}" if table == "sessions" else table
        assert (expected in {name for name, _, _ in step.resources.changed}) is (rows > 0), run.ref


def test_a_new_usage_entry_cannot_hide_a_change_to_an_earlier_entry(tmp_path: Path) -> None:
    engine = build_test_sessions_service(data_dir=tmp_path)._engine
    ledger = metadata.tables["token_usage_ledger"]
    entry = insert(ledger).values(source="system", model="test/model", recorded_at=session_store._MADE)
    try:
        with engine.begin() as connection:
            connection.execute(entry.values(entry_id="first"))
            before = session_store.held(connection, tmp_path)
            connection.execute(entry.values(entry_id="second"))
            added = session_store.held(connection, tmp_path)
            connection.execute(update(ledger).where(ledger.c.entry_id == "first").values(model="other/model"))
            edited = session_store.held(connection, tmp_path)
    finally:
        engine.dispose()
    for after, change in ((added, "token_usage_ledger.added"), (edited, "token_usage_ledger")):
        observed = session_store.counted(before, after, information=Missing.ABSENT, attempt=Missing.ABSENT)
        assert observed.changed == ((change, 1, 2),)


def test_the_files_are_compared_by_their_content(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "b.csv").write_bytes(b"1")
    before = session_store._files(tmp_path)
    (tmp_path / "a" / "b.csv").write_bytes(b"2")
    assert len(before) == len(session_store._files(tmp_path)) == 1 and before != session_store._files(tmp_path)
