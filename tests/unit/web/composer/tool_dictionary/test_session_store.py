"""The session store is compared as a whole, and a table that shows nothing is listed as such."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import insert, update

from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.eligibility import EntryPath
from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.records import RequirementKind
from elspeth.web.composer.tool_dictionary.yaml_contracts import WITNESS_ROOT
from elspeth.web.sessions.models import composition_states_table, metadata
from elspeth.web.sessions.state_envelope import envelope_state_column
from tests.unit.web.composer.conftest import build_test_sessions_service
from tests.unit.web.composer.test_pipeline_planner import _ScriptedCompletion
from tests.unit.web.composer.tool_dictionary import session_store
from tests.unit.web.composer.tool_dictionary.approval_cases import run_staged_case
from tests.unit.web.composer.tool_dictionary.binder import RULES
from tests.unit.web.composer.tool_dictionary.claim_rules import COMPARED, EVERY_TURN, WITH_STORE, reads_only
from tests.unit.web.composer.tool_dictionary.claim_samples import altered, assess_sample, leaves, sample_entry, stores
from tests.unit.web.composer.tool_dictionary.evidence import Run, approved_runs, decode_runs
from tests.unit.web.composer.tool_dictionary.observations import REVISION, Missing, case_bytes
from tests.unit.web.composer.tool_dictionary.planner_cases import run_planner_case
from tests.unit.web.composer.tool_dictionary.session_store import STORED_FILES, TABLES
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars
from tests.unit.web.composer.tool_dictionary.web_cases import run_web_case

_REPO = Path(__file__).parents[5]
_GRAMMAR, _METADATA = ToolId("get_expression_grammar"), ToolId("set_metadata")
_RECORDED = tuple(ToolId(path.name) for path in sorted((_REPO / WITNESS_ROOT).iterdir()))
# No recorded session has a row of these before a call. The runs show nothing of them: a call that emptied one would not be
# seen. A call that adds a row is. A new table of the schema has to be listed here, or a run has to fill it.
NOT_SHOWN = frozenset(
    {
        "approval_decisions",
        "audit_access_log",
        "auth_session_families",
        "blob_deletion_cleanups",
        "blob_inline_resolutions",
        "blob_replacement_cleanups",
        "blob_run_links",
        "composer_async_operations",
        "composer_completion_events",
        "composer_inflight_requests",
        "composer_progress_snapshots",
        "composer_tool_effect_receipts",
        "composition_graph_parks",
        "identity_relationships",
        "library_entries",
        "message_ingress_receipts",
        "output_storage_reservations",
        "prompt_file_approvals",
        "prompt_review_snapshots",
        "proposal_blob_effect_receipts",
        "quota_policies",
        "rate_limit_buckets",
        "rate_limit_events",
        "review_attestations",
        "review_requests",
        "run_events",
        "run_execution_inputs",
        "run_start_permits",
        "runs",
        "session_operation_receipt_events",
        "session_operation_receipts",
        "session_read_admissions",
        "sessions_cleanup_claims",
        "shared_import_attempts",
        "shared_import_files",
        "shared_imports",
        "sso_handoffs",
        "user_preferences",
        "user_secrets",
        "web_instances",
        "websocket_tickets",
    }
)


@pytest.fixture(scope="module")
def live() -> RegistrarSnapshot:
    return snapshot_live_registrars()


@pytest.fixture(scope="module")
def stored() -> tuple[Run, ...]:
    """Every approved run on a path that keeps a session store."""
    runs = tuple(run for tool in _RECORDED for run in approved_runs(_REPO, tool))
    return tuple(run for run in runs if run.surface.member.path in WITH_STORE)


def test_the_tables_come_from_the_live_schema() -> None:
    assert set(TABLES) == {*metadata.tables, STORED_FILES}
    assert set(TABLES) >= COMPARED | {change.partition(".")[0] for change in EVERY_TURN}
    assert set(TABLES).isdisjoint(EVERY_TURN)


def test_every_table_is_shown_or_listed_as_not_shown(stored: tuple[Run, ...]) -> None:
    shown = {name for run in stored for step in run.steps for name in step.resources["held"]}
    assert set(TABLES) - shown == NOT_SHOWN


def test_what_every_turn_writes_is_no_wider_than_the_runs_show(stored: tuple[Run, ...]) -> None:
    """A table that no run changes has no place in that list. It would hide the first call that does."""
    changed = {name for run in stored for step in run.steps for name, *_ in step.resources["changed"]}
    assert set(EVERY_TURN) <= changed and all(reason.strip() for reason in EVERY_TURN.values())


@pytest.mark.parametrize("name", ["held", "changed"])
def test_no_rule_takes_a_value_that_nobody_measured(stored: tuple[Run, ...], name: str) -> None:
    """The binder refuses such a recording first. A rule that is asked alone refuses it too."""
    run = stored[0]
    (unsaid,) = altered((run,), run.ref.case_id, run.ref.variant_id, lambda step: step["resources"].update({name: "not-measured"}))
    with pytest.raises(AssertionError, match=f"nobody measured {name}"):
        RULES[reads_only.__name__].every(unsaid)


async def _edits(live: RegistrarSnapshot, root: Path) -> tuple[Run, ...]:
    """An edit and a refused call, applied at once and while the user approves each change."""
    runs: list[Run] = []
    for case in ("rename", "extra"):
        applied = tuple(run.observation() for run in await run_web_case(live, _METADATA, case))
        observed = (*applied, *await run_staged_case(live, root / case, case))
        runs.extend(decode_runs(case_bytes(_METADATA, case, REVISION, observed), _METADATA, case))
    return tuple(runs)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(name for name, rule in RULES.items() if rule.kind is RequirementKind.EFFECTS))
async def test_each_claim_on_effects_holds_the_whole_store_in_every_run(
    live: RegistrarSnapshot, stored: tuple[Run, ...], tmp_path: Path, name: str
) -> None:
    """One table more, one less, another number of rows, and other rows of the same number: each is an error, on every run."""
    # A new rule on effects has to say here which runs it is asked about.
    of_tool = {"reads_only": _GRAMMAR, "edits_metadata_only": _METADATA, "stages_an_edit": _METADATA}[name]
    runs = await _edits(live, tmp_path) if of_tool == _METADATA else tuple(run for run in stored if run.ref.tool == of_tool)
    every = RULES[name].every
    lost = 0
    for run in runs:
        every(run)
        for table in ("interpretation_events", "blobs", "a_table_of_tomorrow"):
            for rows in ((1, 1), (0, 1)):
                (changed,) = altered((run,), run.ref.case_id, run.ref.variant_id, stores(table, *rows))
                with pytest.raises(AssertionError, match=f"changed what no claim names: .'{table}'"):
                    every(changed)
        for table, *_ in run.steps[0].resources["changed"]:
            if table not in EVERY_TURN:
                (changed,) = altered((run,), run.ref.case_id, run.ref.variant_id, leaves(table))
                with pytest.raises(AssertionError, match=f"names what the call did not change: .'{table}'"):
                    every(changed)
                (changed,) = altered((run,), run.ref.case_id, run.ref.variant_id, stores(table, 1, 9))
                with pytest.raises(AssertionError, match="changed other numbers of rows"):
                    every(changed)
                lost += 1
    assert runs and lost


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
        runs = decode_runs(case_bytes(_GRAMMAR, case, REVISION, observed), _GRAMMAR, case)
        assess_sample(live, runs, sample_entry(_GRAMMAR, runs, {reads_only.__name__: (case,)}))

    await judged()
    monkeypatch.setattr(_ScriptedCompletion, "__call__", changes_the_draft_too)
    with pytest.raises(ValueError, match=rf"get_expression_grammar/{case}/planner\.none: .*the draft changed"):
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
    changed = 0

    async def rewrite(self: Any, **kwargs: Any) -> Any:
        nonlocal changed
        response = await reply(self, **kwargs)
        if any(call.id == "call_0" for call in response.choices[0].message.tool_calls or ()):
            with self._sessions._engine.begin() as connection:
                target = metadata.tables[table]
                statement = update(target).values({column: value})
                if column == "settled_at":
                    statement = statement.where(target.c.settled_at.is_not(None))
                changed += connection.execute(statement).rowcount
        return response

    monkeypatch.setattr(_ScriptedCompletion, "__call__", rewrite)
    observed = tuple(run.observation() for run in await run_planner_case(live, tmp_path, _GRAMMAR, "read"))
    assert changed > 0
    runs = decode_runs(case_bytes(_GRAMMAR, "read", REVISION, observed), _GRAMMAR, "read")
    with pytest.raises(ValueError, match=rf"changed what no claim names: .*'{table}'"):
        assess_sample(live, runs, sample_entry(_GRAMMAR, runs, {"reads_only": ("read",)}))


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
    assert EntryPath.MCP not in WITH_STORE
