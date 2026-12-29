"""Compare deterministic terminal state evidence at the end of verification."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from hashlib import sha256
from itertools import chain, groupby
from operator import attrgetter
from typing import Any

from sqlalchemy import ColumnElement, Select, Text, and_, case, cast, exists, func, literal, or_, select, tuple_
from sqlalchemy.engine import Row
from sqlalchemy.sql.selectable import CTE, FromClause

from elspeth.contracts.enums import Determinism, NodeStateStatus, NodeType
from elspeth.contracts.errors import AuditIntegrityError, VerificationMismatchError
from elspeth.contracts.hashing import canonical_json, stable_hash
from elspeth.contracts.payload_dependencies import DependencyManifest
from elspeth.contracts.payload_store import EphemeralPayloadStore, IntegrityError, PayloadNotFoundError, PayloadStore
from elspeth.core.index_use import checked_only
from elspeth.core.landscape._database_ops import ReadOnlyDatabaseOps, ReadSnapshot
from elspeth.core.landscape.data_flow.tokens import _TokenEnvelope
from elspeth.core.landscape.schema import (
    aggregation_result_members_table,
    aggregation_results_table,
    coalesce_effect_members_table,
    coalesce_effects_table,
    edges_table,
    group_records_table,
    node_states_table,
    nodes_table,
    routing_events_table,
    rows_table,
    token_lineage_frames_table,
    token_parents_table,
    token_work_items_table,
    tokens_table,
)
from elspeth.core.payload_ledger.files import PayloadUnavailableError
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_ledger.uses import recorded_on, site_prefix, site_uses

_PAGE = 512
# Keep several payload pages before interrupting the cursor. A resumed
# query reads only a slice of source rows, even on very large runs.
_BUFFER = 8 * _PAGE


def _superseded() -> ColumnElement[bool]:
    """A reclaimed inline route supersedes both transforms and gates.

    superseded_call_ids only needs transforms on this route. Gates have
    states but no calls. Barrier completions have their own attempts.
    """
    state, node = node_states_table.c, nodes_table.c
    later = node_states_table.alias("later")
    work = token_work_items_table.c
    # A barrier can start new work behind the reclaimed part of the row.
    # Its downstream attempts have independent numbering.
    intervening_work = (
        select(1)
        .where(
            work.run_id == later.c.run_id,
            work.token_id == later.c.token_id,
            work.step_index > later.c.step_index,
            work.step_index <= state.step_index,
        )
        .correlate(later, node_states_table)
        .exists()
    )
    return (
        select(1)
        .where(
            later.c.token_id == state.token_id,
            later.c.claim_first_attempt > state.claim_first_attempt,
            later.c.step_index <= state.step_index,
            or_(later.c.step_index == state.step_index, and_(node.node_type.in_((NodeType.TRANSFORM, NodeType.GATE)), ~intervening_work)),
        )
        .correlate(node_states_table, nodes_table)
        .exists()
    )


def _token_paths(runs: tuple[str, str], window: CTE | None, batches: bool) -> CTE:
    """Address siblings by their ordinal path, including after frames have been popped.

    A token opens at most one group. A merge has one result and several
    parents. Follow its first parent once, and compare every parent's
    position and merged payload at the coalesce step itself.
    """
    t, p = tokens_table.c, token_parents_table.c
    root_filter = t.run_id.in_(runs)
    if window is not None:
        row_ids = select(window.c.row_id)
        root_filter = t.row_id.in_(row_ids)
        if batches:
            # A flush on this page may include siblings from another page.
            s, a, m = node_states_table.c, aggregation_results_table.c, aggregation_result_members_table.c
            batch_ids = (
                select(a.batch_id)
                .join(node_states_table, s.state_id == a.aggregation_state_id)
                .where(s.token_id.in_(select(window.c.token_id)))
            )
            members = select(m.token_id).where(m.batch_id.in_(batch_ids))
            root_filter = t.row_id.in_(row_ids.union(select(t.row_id).where(t.token_id.in_(members))))
    roots = (
        select(t.token_id, t.row_id, cast(literal(""), Text).label("path"))
        .where(root_filter, ~exists().where(p.token_id == t.token_id))
        .cte("token_paths", recursive=True)
    )
    return roots.union_all(
        select(t.token_id, t.row_id, roots.c.path + "/" + cast(p.ordinal, Text))
        .select_from(roots)
        .join(token_parents_table, p.parent_token_id == roots.c.token_id)
        .join(tokens_table, t.token_id == p.token_id)
        # Check the row after finding the child by ID. A row can have 100,000 siblings.
        .where(checked_only(t.row_id == roots.c.row_id), or_(t.join_group_id.is_(None), p.ordinal == 0))
    )


def _with_collector_outputs(query: Select[Any]) -> Select[Any]:
    """Attach release children to the flush on the opener, never to individual holds."""
    s, n = node_states_table.c, nodes_table.c
    opened = group_records_table.alias("opened")
    released = group_records_table.alias("released")
    child = tokens_table.alias("child")
    p = token_parents_table.c
    holds = node_states_table.alias("holds")
    frame = token_lineage_frames_table.c
    arrivals = (
        select(func.count(func.distinct(holds.c.token_id)))
        .select_from(holds)
        .join(token_lineage_frames_table, frame.token_id == holds.c.token_id)
        .where(frame.run_id == s.run_id, frame.group_id == opened.c.group_id, holds.c.node_id == s.node_id)
        .correlate(node_states_table, opened)
        .scalar_subquery()
    )
    return (
        query.outerjoin(
            opened,
            and_(
                n.node_type == NodeType.COLLECTOR,
                s.status == NodeStateStatus.COMPLETED,
                opened.c.run_id == s.run_id,
                opened.c.opener_token_id == s.token_id,
                opened.c.closes_group_id.is_(None),
            ),
        )
        .outerjoin(released, and_(released.c.run_id == s.run_id, released.c.closes_group_id == opened.c.group_id))
        .outerjoin(token_parents_table, p.parent_token_id == released.c.opener_token_id)
        .outerjoin(child, child.c.token_id == p.token_id)
        .add_columns(
            released.c.member_count.label("output_count"),
            # Count once per flush, including a release with no children.
            case((and_(released.c.group_id.is_not(None), or_(p.ordinal == 0, p.ordinal.is_(None))), arrivals)).label("arrivals"),
            func.coalesce(p.ordinal, -1).label("child_index"),
            child.c.token_id.label("child_id"),
            child.c.token_data_ref,
        )
    )


def _results(snapshot: ReadSnapshot, runs: tuple[str, str], window: CTE | None = None) -> Select[Any]:
    s, n, t, r = node_states_table.c, nodes_table.c, tokens_table.c, rows_table.c
    kinds = {
        NodeType(row.node_type)
        for row in snapshot.select_all(select(n.node_type).distinct().where(n.run_id.in_(runs), n.determinism == Determinism.DETERMINISTIC))
    }
    # The common linear pipeline needs neither traversal nor a materialized path table.
    branched = window is not None or snapshot.select_all(
        select(t.token_id).where(t.run_id.in_(runs), exists().where(token_parents_table.c.token_id == t.token_id)).limit(1)
    )
    paths = _token_paths(runs, window, NodeType.AGGREGATION in kinds) if branched else None
    path = paths.c.path if paths is not None else literal("")
    position = (s.attempt - s.claim_first_attempt).label("position")
    key = (r.ingest_sequence, r.source_node_id, r.source_row_index, s.step_index, s.node_id, path.label("path"), position)
    query = (
        select(*key, s.run_id, s.state_id, n.node_type, s.status, s.output_hash)
        .select_from(node_states_table)
        .join(nodes_table, and_(n.run_id == s.run_id, n.node_id == s.node_id))
        .join(tokens_table, t.token_id == s.token_id)
        .join(rows_table, r.row_id == t.row_id)
        .where(
            s.run_id.in_(runs) if window is None else and_(checked_only(s.run_id.in_(runs)), s.token_id.in_(select(window.c.token_id))),
            n.determinism == Determinism.DETERMINISTIC,
            s.status.in_((NodeStateStatus.COMPLETED, NodeStateStatus.FAILED)),
            ~_superseded(),
        )
    )
    if paths is not None:
        query = query.outerjoin(paths, paths.c.token_id == s.token_id)
    # A transform can record a diversion even when its failed state has no output.
    e, route = edges_table.c, routing_events_table.c
    query = (
        query.outerjoin(routing_events_table, and_(route.run_id == s.run_id, route.state_id == s.state_id))
        .outerjoin(edges_table, e.edge_id == route.edge_id)
        .add_columns(route.ordinal.label("route_index"), route.mode, e.label, e.to_node_id)
    )
    if NodeType.COALESCE in kinds:
        m, effect = coalesce_effect_members_table.c, coalesce_effects_table.c
        members: FromClause = coalesce_effect_members_table
        if window is not None:
            # The members key starts with effect_id. Restrict it before
            # SQLite builds its lookup by parent_state_id for the join.
            effects = select(effect.effect_id).where(effect.result_token_id.in_(select(window.c.token_id)))
            members = (
                select(m.ordinal, m.effect_id, m.parent_state_id)
                .where(m.effect_id.in_(effects))
                .cte("window_members")
                .prefix_with("MATERIALIZED", dialect="sqlite")
            )
        query = (
            query.outerjoin(members, members.c.parent_state_id == s.state_id)
            .outerjoin(coalesce_effects_table, effect.effect_id == members.c.effect_id)
            .add_columns(members.c.ordinal.label("parent_index"), effect.result_token_id, effect.expected_token_data_ref)
        )
    if NodeType.AGGREGATION in kinds:
        a, member = aggregation_results_table.c, aggregation_result_members_table.c
        token, row = tokens_table.alias("member_token"), rows_table.alias("member_row")
        query = (
            query.outerjoin(aggregation_results_table, a.aggregation_state_id == s.state_id)
            .outerjoin(aggregation_result_members_table, member.batch_id == a.batch_id)
            .outerjoin(token, token.c.token_id == member.token_id)
            .outerjoin(row, row.c.row_id == token.c.row_id)
            .add_columns(member.ordinal.label("member_index"), member.action, row.c.ingest_sequence.label("member_row"))
        )
        # Expanded siblings can share the same source row within a batch.
        if paths is not None:
            member_paths = paths.alias("member_paths")
            query = query.outerjoin(member_paths, member_paths.c.token_id == member.token_id).add_columns(
                member_paths.c.path.label("member_path")
            )
        else:
            query = query.add_columns(literal("").label("member_path"))
    if NodeType.COLLECTOR in kinds:
        query = _with_collector_outputs(query)
    else:
        query = query.add_columns(literal(-1).label("child_index"))
    return query


class _Release:
    """Validate the ID-bearing local collector receipt as its children arrive."""

    def __init__(self, first: Row[Any]) -> None:
        self.first = first
        self.recorded = sha256(b'{"member_count":' + canonical_json(first.arrivals).encode() + b',"ordered_outputs":[')
        self.count = 0

    def add(self, row: Row[Any]) -> None:
        if row.state_id != self.first.state_id:
            raise AuditIntegrityError("Ambiguous collector release")
        if row.child_id is None:
            return
        if row.child_index != self.count or row.token_data_ref is None:
            raise AuditIntegrityError("Invalid collector release order or missing child payload")
        if self.count:
            self.recorded.update(b",")
        self.recorded.update(canonical_json((row.child_id, row.token_data_ref)).encode())
        self.count += 1

    def check(self) -> None:
        self.recorded.update(b'],"released_count":' + canonical_json(self.count).encode() + b"}")
        if self.first.output_count != self.count or self.recorded.hexdigest() != self.first.output_hash:
            raise AuditIntegrityError(f"Collector state {self.first.state_id} disagrees with its release")


def _output(first: Row[Any], rest: Iterator[Row[Any]]) -> str | None:
    output: str | None = first.output_hash
    if first.status == NodeStateStatus.COMPLETED and output is None:
        raise AuditIntegrityError(f"Completed state {first.state_id} has no output hash")
    batch = first.node_type == NodeType.AGGREGATION and first.member_index is not None
    if first.route_index is not None or batch:
        digest = sha256(canonical_json(output).encode())
        for item in chain((first,), rest):
            if item.route_index is not None:
                digest.update(canonical_json((item.route_index, item.mode, item.label, item.to_node_id)).encode())
            if batch:
                # Two unknown members would compare as equal.
                if item.member_path is None:
                    raise AuditIntegrityError(f"Batch state {first.state_id} has a member without token lineage")
                digest.update(canonical_json((item.member_index, item.member_row, item.member_path, item.action)).encode())
        return digest.hexdigest()
    return output


type _Identity = tuple[int, str, int, int, str, str, int]
type _Token = tuple[str, str]
type _Comparison = tuple[_Identity, _Token, _Token]
_KEY = attrgetter("ingest_sequence", "source_node_id", "source_row_index", "step_index", "node_id", "path", "position")


type _Result = tuple[str, str | int | tuple[int, int] | None, _Token | None]


def _state_result(rest: Iterator[Row[Any]], releases: dict[str, _Release]) -> tuple[str, _Result]:
    state = next(rest)
    if state.node_type == NodeType.COALESCE and state.result_token_id is not None:
        if state.output_hash != stable_hash({"merged_into": state.result_token_id}):
            raise AuditIntegrityError(f"Coalesce state {state.state_id} disagrees with its merge")
        return state.run_id, (state.status, state.parent_index, (state.result_token_id, state.expected_token_data_ref))
    if state.node_type == NodeType.COLLECTOR and state.output_count is not None:
        if state.run_id not in releases:
            releases[state.run_id] = _Release(state)
        release = releases[state.run_id]
        release.add(state)
        token = None if state.child_id is None else (state.child_id, state.token_data_ref)
        return state.run_id, (state.status, (release.first.arrivals, state.output_count), token)
    return state.run_id, (state.status, _output(state, rest), None)


def _order(identity: _Identity) -> tuple[int, str, int, int, str, tuple[int, ...], int]:
    sequence, source, index, step, node, path, position = identity
    return sequence, source, index, step, node, tuple(int(part) for part in path.split("/") if part), position


@dataclass
class _Differences:
    count: int = 0
    first: _Identity | None = None
    last: _Identity | None = None

    def record(self, identity: _Identity) -> None:
        if self.last == identity:
            return
        self.count += 1
        self.last = identity
        if self.first is None or _order(identity) < _order(self.first):
            self.first = identity

    def report(self) -> None:
        if self.first is None:
            return
        _, source, index, step, node, path, position = self.first
        first = f"step {step} ({node}), source {source} row {index}, attempt {position + 1}"
        if path:
            first += f", member {path}"
        unit = "difference" if self.count == 1 else "differences"
        raise VerificationMismatchError(
            f"Verify deterministic step results: {self.count} {unit}. First at {first}. "
            "Only steps declared DETERMINISTIC are compared for status and output."
        )


def _data_hash(store: PayloadStore, token: _Token) -> str:
    token_id, digest = token
    envelope = _TokenEnvelope.decode(store.retrieve(digest), digest=digest, token_id=token_id)
    # The envelope must be valid, but the result is its row data, like a
    # transform output. Field order and contract metadata are not row values.
    return stable_hash(envelope.row.to_dict())


def _resolve(store: PayloadStore | None, runs: tuple[str, str], pending: list[_Comparison], differences: _Differences) -> None:
    """Authenticate both owners in bulk, then read only nonidentical envelopes."""
    if not pending:
        return
    unavailable = "Cannot verify deterministic step results: required token payload is unavailable or purged"
    if store is None:
        raise AuditIntegrityError(unavailable)
    page: AbstractContextManager[object] = nullcontext()
    try:
        if isinstance(store, RunPayloadStore):
            if (store.source_run_id, store.run_id) != runs:
                raise AuditIntegrityError("Token result owners differ from the verify run and its source")
            sites = {
                site
                for _, left, right in pending
                for run, (token_id, digest) in zip(runs, (left, right), strict=True)
                for site in site_uses(
                    namespace=store.binding.namespace,
                    run_id=run,
                    prefix=site_prefix(run_id=run, table="tokens", durable_key=token_id),
                    direct=(("token_data_ref", digest),),
                    manifest=DependencyManifest(),
                )
            }
            with store.db.read_only_connection() as conn:
                store.require_read_authority_on(conn)
                if recorded_on(conn, sites) != sites:
                    raise AuditIntegrityError(f"{unavailable} or its recorded site is inconsistent")
            page = store.reading_page({s.digest for s in sites})
        elif not isinstance(store, EphemeralPayloadStore):
            raise AuditIntegrityError(unavailable)
        with page:
            for identity, left, right in pending:
                if _data_hash(store, left) != _data_hash(store, right):
                    differences.record(identity)
    except (PayloadNotFoundError, PayloadUnavailableError, IntegrityError, OSError) as exc:
        raise AuditIntegrityError(unavailable) from exc
    except (ValueError, TypeError, KeyError) as exc:
        raise AuditIntegrityError("Invalid retained token envelope during deterministic step verification") from exc


def _window(snapshot: ReadSnapshot, runs: tuple[str, str], start: int) -> tuple[CTE, int] | None:
    """Seek each run by its ingest index, including gaps and one-sided tails."""
    r, t = rows_table.c, tokens_table.c
    starts = []
    for run in runs:
        page = snapshot.select_all(
            select(r.ingest_sequence).where(r.run_id == run, r.ingest_sequence >= start).order_by(r.ingest_sequence).limit(1)
        )
        if page:
            starts.append(page[0].ingest_sequence)
    if not starts:
        return None
    start = min(starts)
    end = start + _BUFFER - 1
    rows = select(r.row_id).where(r.run_id.in_(runs), r.ingest_sequence.between(start, end))
    return select(t.token_id, t.row_id).where(t.row_id.in_(rows)).cte("window_tokens"), end


def _slots(
    ops: ReadOnlyDatabaseOps, runs: tuple[str, str], store: PayloadStore | None, pending: list[_Comparison], differences: _Differences
) -> Iterator[tuple[_Identity, Iterator[Row[Any]]]]:
    """Stream finalized results. A full buffer switches to indexed windows.

    Payload admission needs a closed transaction. Resume strictly after the
    last complete pair, including within a wide release. Draining has ended
    and both runs' terminal results are immutable at this point.
    """
    after = None
    start: int | None = None
    finished = False
    while not finished:
        with ops.read_snapshot() as snapshot:
            window = None
            end: int | None = None
            if start is not None:
                bounds = _window(snapshot, runs, start)
                if bounds is None:
                    break
                window, end = bounds
            evidence = _results(snapshot, runs, window).subquery()
            c = evidence.c
            key = (*_KEY(c), c.child_index)
            ordinals = [c[name] for name in ("route_index", "member_index") if name in c]
            condition = literal(True) if after is None else tuple_(*key) > after
            query = select(evidence).where(condition).order_by(*key, c.run_id, c.state_id, *ordinals)
            with snapshot.stream_partitions(query, _PAGE) as pages:
                for (identity, child), slot in groupby(chain.from_iterable(pages), lambda row: (_KEY(row), row.child_index)):
                    if identity[5] is None:
                        raise AuditIntegrityError(f"Disconnected token lineage at step {identity[3]} of row {identity[2]}")
                    yield identity, slot
                    if len(pending) >= _BUFFER:
                        after = (*identity, child)
                        start = identity[0]
                        break
                else:
                    if end is None:
                        finished = True
                    else:
                        start = end + 1
                    after = None
        for offset in range(0, len(pending), _PAGE):
            _resolve(store, runs, pending[offset : offset + _PAGE], differences)
        pending.clear()


def assert_deterministic_results(ops: ReadOnlyDatabaseOps, source_run_id: str, current_run_id: str, store: PayloadStore | None) -> None:
    """Compare both directions, pairing release children before advancing to the next ordinal."""
    runs = (source_run_id, current_run_id)
    differences = _Differences()
    pending: list[_Comparison] = []
    releases: dict[str, _Release] = {}
    previous = None
    for identity, slot in _slots(ops, runs, store, pending, differences):
        if releases and previous != identity:
            for release in releases.values():
                release.check()
            releases.clear()
        previous = identity
        results: dict[str, _Result] = {}
        for _, evidence in groupby(slot, attrgetter("state_id")):
            run_id, result = _state_result(evidence, releases)
            if run_id in results:
                raise AuditIntegrityError(f"Ambiguous deterministic state at step {identity[3]} of row {identity[2]}")
            results[run_id] = result
        if len(results) != 2:
            differences.record(identity)
            continue
        left, right = results[source_run_id], results[current_run_id]
        if left[:2] != right[:2] or (left[2] is None) != (right[2] is None):
            differences.record(identity)
        elif left[2] is not None and right[2] is not None and left[2][1] != right[2][1]:
            pending.append((identity, left[2], right[2]))
    for release in releases.values():
        release.check()
    differences.report()
