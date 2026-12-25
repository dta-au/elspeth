"""Read virtual discard sink summaries from the Landscape audit database."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from sqlalchemy import and_, func, select

from elspeth.contracts import NodeStateStatus, NodeType
from elspeth.contracts.audit import DISCARD_SINK_NAME
from elspeth.contracts.database_url import parse_database_url
from elspeth.contracts.enums import TerminalPath
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import (
    node_states_table,
    nodes_table,
    token_outcomes_table,
    validation_errors_table,
)
from elspeth.core.landscape.transform_failure_summary import TRANSFORM_REASON_TEXT, read_transform_failures
from elspeth.web.config import WebSettings
from elspeth.web.execution.schemas import (
    DiscardedTransformRow,
    DiscardStage,
    DiscardStageSummary,
    DiscardSummary,
    TransformDetailsError,
    TransformDiscardStageSummary,
)

DISCARD_DESTINATION = "discard"


def load_discard_summaries_for_settings(
    settings: WebSettings,
    landscape_run_ids: Iterable[str | None],
) -> dict[str, DiscardSummary]:
    """Load discard summaries for run IDs using web runtime settings.

    Missing SQLite audit files return an empty result so session-list tests
    and fresh local deployments do not create empty audit databases while
    rendering runs that predate Landscape execution. Existing but invalid
    audit databases still raise through ``LandscapeDB.from_url``.
    """
    run_ids = _unique_run_ids(landscape_run_ids)
    if not run_ids:
        return {}

    landscape_url = settings.get_landscape_url()
    if _sqlite_database_file_missing(landscape_url):
        return {}

    with LandscapeDB.from_url(
        landscape_url,
        passphrase=settings.landscape_passphrase,
        create_tables=False,
        read_only=True,
    ) as db:
        return load_discard_summaries_from_db(db, run_ids)


def load_discard_summaries_from_db(
    db: LandscapeDB,
    landscape_run_ids: Iterable[str],
) -> dict[str, DiscardSummary]:
    """Load discard summaries from an already-open Landscape database."""
    run_ids = _unique_run_ids(landscape_run_ids)
    if not run_ids:
        return {}

    counts: dict[str, dict[str, int]] = {
        run_id: {
            "validation_errors": 0,
            "transform_errors": 0,
            "gate_errors": 0,
            "sink_discards": 0,
        }
        for run_id in run_ids
    }
    stages: dict[str, list[DiscardStage]] = {run_id: [] for run_id in run_ids}

    with db.read_only_connection() as conn:
        validation_query = (
            select(
                validation_errors_table.c.run_id,
                validation_errors_table.c.node_id,
                func.count().label("count"),
            )
            .where(validation_errors_table.c.run_id.in_(run_ids))
            .where(validation_errors_table.c.destination == DISCARD_DESTINATION)
            .group_by(validation_errors_table.c.run_id, validation_errors_table.c.node_id)
            .order_by(validation_errors_table.c.run_id.asc(), validation_errors_table.c.node_id.asc())
        )
        for run_id, node_id, count in conn.execute(validation_query):
            count_value = int(count)
            counts[run_id]["validation_errors"] += count_value
            stages[run_id].append(
                DiscardStageSummary(
                    stage="source_validation",
                    node_id=node_id,
                    count=count_value,
                )
            )

        # Tokens whose TERMINAL outcome is a transform-error discard, at the
        # node whose error decided it (elspeth-5887fb7928 ruling: counts derive
        # from terminal outcomes). A transform_errors row is one attempt's
        # evidence: a resumed attempt can write another row for the same token,
        # or succeed and deliver the row, and neither makes the token discarded
        # twice or at all. deciding_transform_errors keeps one row per
        # terminally failed token; a routed token (on_error names a sink)
        # failed but was not discarded, and its deciding row names that sink.
        transform_failures = read_transform_failures(conn, run_ids)
        for run_id, failures in transform_failures.items():
            counts[run_id]["transform_errors"] = failures.total
            for (transform_id, reason), count in sorted(failures.counts.items()):
                stages[run_id].append(
                    TransformDiscardStageSummary(
                        stage="transform_validation",
                        node_id=transform_id,
                        count=count,
                        reason=reason,
                        reason_text=TRANSFORM_REASON_TEXT[reason],
                        rows=tuple(
                            DiscardedTransformRow(row_id=row.row_id, source_row_index=row.source_row_index, token_id=row.token_id)
                            for row in failures.rows
                            if row.node_id == transform_id and row.reason == reason
                        ),
                    )
                )

        # One gate per discarded token. Every attempt is a state of its own,
        # and a row that was processed again can hold failed attempts at more
        # than one gate. It was discarded once, by the newest of them, and is
        # counted there. As for the sinks below, a join would count it once per
        # gate, and a discard with no failed gate state is counted without a
        # node.
        gate_node_id = (
            select(node_states_table.c.node_id)
            .select_from(
                node_states_table.join(
                    nodes_table,
                    and_(
                        node_states_table.c.run_id == nodes_table.c.run_id,
                        node_states_table.c.node_id == nodes_table.c.node_id,
                    ),
                )
            )
            # The token alone names its states (a token belongs to one run), so
            # the lookup reads one token's states and nothing that grows with
            # the run.
            .where(node_states_table.c.token_id == token_outcomes_table.c.token_id)
            .where(node_states_table.c.status == NodeStateStatus.FAILED)
            .where(nodes_table.c.node_type == NodeType.GATE)
            .order_by(
                node_states_table.c.completed_at.desc(),
                node_states_table.c.attempt.desc(),
                node_states_table.c.step_index.desc(),
                node_states_table.c.node_id.asc(),
            )
            .limit(1)
            .scalar_subquery()
            .label("node_id")
        )
        attributed_gate_errors = (
            select(
                token_outcomes_table.c.run_id.label("run_id"),
                token_outcomes_table.c.token_id.label("token_id"),
                gate_node_id,
            )
            .where(token_outcomes_table.c.run_id.in_(run_ids))
            .where(token_outcomes_table.c.path == TerminalPath.GATE_ERROR_DISCARDED)
            .where(token_outcomes_table.c.completed == 1)
            .subquery()
        )
        gate_error_query = select(
            attributed_gate_errors.c.run_id,
            attributed_gate_errors.c.node_id,
            func.count(func.distinct(attributed_gate_errors.c.token_id)).label("count"),
        ).group_by(attributed_gate_errors.c.run_id, attributed_gate_errors.c.node_id)
        gate_stages: dict[str, list[DiscardStageSummary]] = {run_id: [] for run_id in run_ids}
        for run_id, node_id, count in conn.execute(gate_error_query):
            count_value = int(count)
            counts[run_id]["gate_errors"] += count_value
            gate_stages[run_id].append(
                DiscardStageSummary(
                    stage="gate_evaluation",
                    node_id=node_id,
                    count=count_value,
                )
            )
        # Ordered here, as the sink stages are: the node can be absent.
        for run_id, run_gate_stages in gate_stages.items():
            run_gate_stages.sort(key=lambda stage: (stage.node_id is None, stage.node_id or ""))
            stages[run_id].extend(run_gate_stages)

        # Attribute each sink discard to the sink that refused the row, as every
        # other stage above does (elspeth-9595abb7b0: the only stage entry named
        # no node, so the summary could not even say which sink discarded).
        #
        # A correlated scalar subquery, not a join: the discard sentinel lives on
        # token_outcomes while the node lives on the token's FAILED sink state,
        # and nothing in the schema constrains a token to one of those. Joining
        # would emit one row per state and inflate the stage total past the
        # category count DiscardSummary cross-checks, turning an attribution
        # question into a rejected response. Reducing to one node per token keeps
        # the total exactly what the unattributed query returned, whatever the
        # states say. To be clear about how much is claimed: this is defensive,
        # not observed — a discarded token is terminal, so no such shape has been
        # reproduced. The ordering picks the deepest state and is therefore a
        # best-effort ATTRIBUTION; only the COUNT is exact.
        #
        # LEFT-join semantics (a NULL node_id when no failed sink state exists)
        # are deliberate for the same reason: a discard whose primary anchor is
        # missing must still be counted, unattributed, rather than dropped.
        discard_node_id = (
            select(node_states_table.c.node_id)
            .select_from(
                node_states_table.join(
                    nodes_table,
                    and_(
                        node_states_table.c.run_id == nodes_table.c.run_id,
                        node_states_table.c.node_id == nodes_table.c.node_id,
                    ),
                )
            )
            .where(node_states_table.c.run_id == token_outcomes_table.c.run_id)
            .where(node_states_table.c.token_id == token_outcomes_table.c.token_id)
            .where(node_states_table.c.status == NodeStateStatus.FAILED)
            .where(nodes_table.c.node_type == NodeType.SINK)
            .order_by(node_states_table.c.step_index.desc(), node_states_table.c.node_id.asc())
            .limit(1)
            .scalar_subquery()
            .label("node_id")
        )
        attributed_discards = (
            select(token_outcomes_table.c.run_id.label("run_id"), discard_node_id)
            .where(token_outcomes_table.c.run_id.in_(run_ids))
            .where(token_outcomes_table.c.sink_name == DISCARD_SINK_NAME)
            .where(token_outcomes_table.c.completed == 1)
            .subquery()
        )
        sink_query = select(
            attributed_discards.c.run_id,
            attributed_discards.c.node_id,
            func.count().label("count"),
        ).group_by(attributed_discards.c.run_id, attributed_discards.c.node_id)
        sink_stages: dict[str, list[DiscardStageSummary]] = {run_id: [] for run_id in run_ids}
        for run_id, node_id, count in conn.execute(sink_query):
            count_value = int(count)
            counts[run_id]["sink_discards"] += count_value
            sink_stages[run_id].append(
                DiscardStageSummary(
                    stage="sink_discard",
                    node_id=node_id,
                    count=count_value,
                )
            )
        # Ordered here rather than in SQL: node_id is now nullable, and backends
        # disagree on where NULL sorts, so an ORDER BY would make the projection
        # differ between SQLite and PostgreSQL.
        for run_id, run_sink_stages in sink_stages.items():
            run_sink_stages.sort(key=lambda stage: (stage.node_id is None, stage.node_id or ""))
            stages[run_id].extend(run_sink_stages)

    summaries: dict[str, DiscardSummary] = {}
    for run_id, run_counts in counts.items():
        total = run_counts["validation_errors"] + run_counts["transform_errors"] + run_counts["gate_errors"] + run_counts["sink_discards"]
        problem = transform_failures[run_id].error
        if total > 0 or problem is not None:
            summaries[run_id] = DiscardSummary(
                total=total,
                stages=tuple(stages[run_id]),
                transform_details_error=TransformDetailsError(error_type=problem.error_type, message=problem.message) if problem else None,
                **run_counts,
            )
    return summaries


def _unique_run_ids(landscape_run_ids: Iterable[str | None]) -> tuple[str, ...]:
    return tuple(sorted({run_id for run_id in landscape_run_ids if run_id}))


def _sqlite_database_file_missing(landscape_url: str) -> bool:
    parsed = parse_database_url(landscape_url)
    if not parsed.drivername.startswith("sqlite"):
        return False
    database = parsed.database
    if database is None or database == ":memory:":
        return False
    # A SQLite ``file:`` URI (``?uri=true`` connections) carries the real path
    # in the URI's path component; treating the whole ``file:...`` string as a
    # literal filename would spuriously report an existing DB as missing.
    if database.startswith("file:"):
        from urllib.parse import urlparse

        database = urlparse(database).path
    return not Path(database).exists()
