"""Read back the CSV bytes a remote object sink publishes."""

import csv
import io
import json
from typing import Any

import pytest

from tests.unit.plugins.sinks.test_remote_object_sink_effects import _CTX, _azure, _AzureStore, _member, _prepare, _s3, _S3Store


@pytest.mark.parametrize("factory", [_s3, _azure])
@pytest.mark.parametrize("nested", [False, True])
def test_remote_csv_keeps_sparse_rows_and_nested_cells(factory: Any, nested: bool) -> None:
    store = _S3Store() if factory is _s3 else _AzureStore()
    sink = factory(store, format="csv")
    values = [{"city": "Zürich", "tags": ["a,b", True]}, [None, {"name": "Ada"}]]
    members = (
        _member(0, {"id": "bad", "name": "first"}),
        _member(1, {"raw": values[0] if nested else "wide"}),
        _member(2, {"raw": values[1] if nested else "short"}),
        _member(3, {"id": "wrong", "name": "last"}),
    )
    plan = _prepare(sink, effect_id="a" * 64, current=members, target_snapshot=members)
    sink.commit_effect(plan, _CTX)
    assert store.value is not None
    rows = list(csv.reader(io.StringIO(store.value.body.decode()), strict=True))
    assert rows == [
        ["id", "name", "raw"],
        ["bad", "first", ""],
        ["", "", json.dumps(values[0]) if nested else "wide"],
        ["", "", json.dumps(values[1]) if nested else "short"],
        ["wrong", "last", ""],
    ]
