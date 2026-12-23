"""File and object outputs never drop a value of a row they report as written.

Rows of one output can have different fields: an observed schema admits them,
and so do the rows that validation or a transform's ``on_error`` sends there.
Every row must either come back whole from the published file or be refused
with a recorded reason. The database output has its own test for the same rule
(``test_database_sink_mixed_fields.py``).
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Callable
from itertools import permutations
from pathlib import Path
from typing import Any

import pytest

from elspeth.contracts.sink_effects import SinkEffectCommitResult
from elspeth.plugins.sinks.csv_sink import CSVSink
from elspeth.plugins.sinks.json_sink import JSONSink
from tests.fixtures.base_classes import inject_write_failure
from tests.unit.plugins.sinks import test_local_file_sink_effects as local
from tests.unit.plugins.sinks import test_remote_object_sink_effects as remote

type Row = dict[str, object]
type Publish = Callable[[Any, str, list[Row], list[Row], Any], SinkEffectCommitResult]

_FIELD_SETS: tuple[Row, ...] = (
    {"id": "1"},
    {"id": "2", "amount": "two"},
    {"note": "three", "id": "3"},
    {"id": "4", "note": "four", "amount": "4"},
)
_ORDERS = [list(rows) for rows in permutations(_FIELD_SETS)]


def _publish_local(sink: Any, effect_id: str, before: list[Row], rows: list[Row], predecessor: Any) -> SinkEffectCommitResult:
    plan = local._prepare(sink, effect_id=effect_id, rows=rows, predecessor=predecessor, predecessor_rows=before)
    return sink.commit_effect(plan, local._CTX)


def _publish_remote(sink: Any, effect_id: str, before: list[Row], rows: list[Row], predecessor: Any) -> SinkEffectCommitResult:
    current = tuple(remote._member(ordinal, row, identity=len(before) + ordinal) for ordinal, row in enumerate(rows))
    earlier = tuple(remote._member(ordinal, row) for ordinal, row in enumerate(before))
    snapshot = (*earlier, *(remote._member(len(before) + ordinal, row) for ordinal, row in enumerate(rows)))
    plan = remote._prepare(sink, effect_id=effect_id, current=current, target_snapshot=snapshot, predecessor=predecessor)
    return sink.commit_effect(plan, remote._CTX)


def _parse(content: str, format_name: str) -> list[Row]:
    if format_name == "csv":
        return [dict(row) for row in csv.DictReader(io.StringIO(content, newline=""))]
    return json.loads(content) if format_name == "json" else [json.loads(line) for line in content.splitlines()]


def _output(kind: str, format_name: str, root: Path) -> tuple[Callable[[], Any], Publish, Callable[[], str]]:
    if kind == "local":
        path = root / f"out.{format_name}"
        if format_name == "csv":
            return (
                lambda: inject_write_failure(CSVSink({"path": str(path), "schema": {"mode": "observed"}})),
                _publish_local,
                path.read_text,
            )
        config = {"path": str(path), "format": format_name, "schema": {"mode": "observed"}}
        return lambda: inject_write_failure(JSONSink(config)), _publish_local, path.read_text
    store: Any = remote._S3Store() if kind == "s3" else remote._AzureStore()
    factory: Any = remote._s3 if kind == "s3" else remote._azure
    return lambda: factory(store, format=format_name), _publish_remote, lambda: store.value.body.decode()


_OUTPUTS = [(kind, format_name) for kind in ("local", "s3", "azure") for format_name in ("csv", "json", "jsonl")]


def _refuses_new_fields(kind: str, format_name: str) -> bool:
    # A local CSV file takes its columns from its first row and refuses later
    # rows that have others. Every other output holds rows of any shape.
    return (kind, format_name) == ("local", "csv")


def _without_empty(row: Row) -> Row:
    """Drop the cells a CSV file has for fields the row did not have."""
    return {name: value for name, value in row.items() if value not in ("", None)}


@pytest.mark.parametrize(("kind", "format_name"), _OUTPUTS)
def test_one_write_returns_every_value_of_every_accepted_row(tmp_path: Path, kind: str, format_name: str) -> None:
    for number, rows in enumerate(_ORDERS):
        root = tmp_path / str(number)
        root.mkdir()
        make, publish, read = _output(kind, format_name, root)
        sink = make()

        result = publish(sink, "a" * 64, [], rows, None)

        fits = [ordinal for ordinal, row in enumerate(rows) if not _refuses_new_fields(kind, format_name) or set(row) <= set(rows[0])]
        assert result.accepted_ordinals == tuple(fits)
        assert [_without_empty(row) for row in _parse(read(), format_name)] == [rows[ordinal] for ordinal in fits]
        refused = {diversion.row_index: diversion.reason for diversion in sink._get_diversions()}
        assert sorted(refused) == list(result.diverted_ordinals) == sorted(set(range(len(rows))) - set(fits))
        for ordinal, reason in refused.items():
            assert reason == "CSV row contains fields outside the established columns: " + ", ".join(
                sorted(set(rows[ordinal]) - set(rows[0]))
            )


@pytest.mark.parametrize(("kind", "format_name"), _OUTPUTS)
def test_a_later_write_returns_every_value_of_every_accepted_row(tmp_path: Path, kind: str, format_name: str) -> None:
    make, publish, read = _output(kind, format_name, tmp_path)
    before, rows = [dict(_FIELD_SETS[1])], [dict(_FIELD_SETS[2]), dict(_FIELD_SETS[0])]
    first = publish(make(), "a" * 64, [], before, None)
    sink = make()

    result = publish(sink, "b" * 64, before, rows, first.descriptor)

    accepted = [rows[1]] if _refuses_new_fields(kind, format_name) else rows
    assert [rows[ordinal] for ordinal in result.accepted_ordinals] == accepted
    assert [_without_empty(row) for row in _parse(read(), format_name)] == [*before, *accepted]
    assert [diversion.row_index for diversion in sink._get_diversions()] == list(result.diverted_ordinals)
