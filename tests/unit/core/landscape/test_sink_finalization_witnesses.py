"""Current sink witnesses are bounded by accepted tokens, including on resume."""

from dataclasses import replace

import pytest
from sqlalchemy import delete, event, literal, select

from elspeth.contracts import NodeStateStatus
from elspeth.core.landscape.bind_budget import BIND_BUDGET_PER_STATEMENT
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.execution.sink_effect_finalization import SinkEffectFinalization
from elspeth.core.landscape.schema import node_states_table, sink_effects_table
from tests.fixtures.landscape import make_factory, make_landscape_db
from tests.unit.core.landscape.test_sink_effect_finalization import _prepared, _request


def test_current_witness_reads_are_chunked_and_keep_accepted_ordinal_identity() -> None:
    with make_landscape_db() as db:
        factory = make_factory(db)
        effect, members, lease = _prepared(factory, count=BIND_BUDGET_PER_STATEMENT + 2)
        request = _request(factory, effect, members, lease)
        accepted = (0, *range(2, len(members)))
        request = replace(request, accepted_ordinals=accepted, diverted_ordinals=(1,), members=tuple(request.members[i] for i in accepted))
        with db.engine.begin() as conn:
            durable = SinkEffectFinalization._load_members(conn, request.effect_id)
            header = conn.execute(select(sink_effects_table)).one()
            states = node_states_table.c
            conn.execute(delete(node_states_table).where(states.token_id == durable[1].token_id))
            expected = dict(conn.execute(select(states.token_id, states.state_id)).tuples().all())
            reads: list[int] = []

            def count_read(_conn: object, _cursor: object, _statement: str, parameters: tuple[object, ...], *_args: object) -> None:
                reads.append(len(parameters))

            event.listen(conn, "before_cursor_execute", count_read)
            result = SinkEffectFinalization._resolve_current_states(conn, request, header, durable)
            assert result == tuple((i, expected[durable[i].token_id]) for i in accepted)
            assert len(reads) == 2
            assert max(reads) <= 999


@pytest.mark.parametrize("case", ["newer", "terminal", "hash", "missing", "other_run", "other_node"])
def test_current_witness_requires_latest_exact_sink_attempt(case: str) -> None:
    with make_landscape_db() as db:
        factory = make_factory(db)
        effect, members, lease = _prepared(factory, count=1)
        request = _request(factory, effect, members, lease)
        with db.engine.begin() as conn:
            durable = SinkEffectFinalization._load_members(conn, request.effect_id)
            header = conn.execute(select(sink_effects_table)).one()
            state = conn.execute(select(node_states_table)).one()
            resolve = SinkEffectFinalization._resolve_current_states
            assert resolve(conn, request, header, durable) == ((0, state.state_id),)
            if case == "missing":
                conn.execute(delete(node_states_table))
            elif case in ("other_run", "other_node"):
                run = "other" if case == "other_run" else header.run_id
                node = "other" if case == "other_node" else header.sink_node_id
                header = conn.execute(select(literal(run).label("run_id"), literal(node).label("sink_node_id"))).one()
            else:
                # Leave an older matching OPEN attempt. Filtering before ranking would accept it.
                latest = dict(state._mapping)
                latest.update(state_id="!latest", attempt=state.attempt + 1)
                if case == "terminal":
                    latest["status"] = NodeStateStatus.FAILED.value
                if case == "hash":
                    latest["input_hash"] = "a" * 64
                conn.execute(node_states_table.insert().values(latest))
            if case == "newer":
                assert resolve(conn, request, header, durable) == ((0, "!latest"),)
                return
            message = "input does not match" if case == "hash" else "ordinal 0 has no current open state witness"
            with pytest.raises(LandscapeRecordError, match=message):
                resolve(conn, request, header, durable)
