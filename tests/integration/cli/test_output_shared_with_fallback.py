"""One output that a run writes to directly and as another output's fallback holds every row once.

The gate sends some rows to ``aux``. ``out`` cannot encode some of its rows and
names ``aux`` in ``on_write_failure``, so ``aux`` receives rows in two roles.
Whatever the file format, the write mode, the collision policy and the order
in which the settings name the two outputs, ``aux`` is one output: one file
with every row it accepted, once.
"""

from __future__ import annotations

import csv
import io
import itertools
import json
from pathlib import Path

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import runs_table, sink_effect_members_table, sink_effects_table
from tests.fixtures.delivered_rows import assert_delivered_rows_are_in_the_files_once
from tests.fixtures.diversion_time import assert_a_diverted_row_carries_the_true_start_time

runner = CliRunner()

_DIRECT = ("direct0", "direct1")
_WRITTEN = ("plain0", "plain1")
# ``out`` is an ASCII file, so it cannot hold these two.
_REFUSED = ("caf\u00e9", "\u00fcber")
_SUFFIX = {"csv": "csv", "jsonl": "jsonl", "json": "json"}
_MODES: tuple[tuple[str, str | None], ...] = (
    ("write", None),
    ("write", "fail_if_exists"),
    ("write", "auto_increment"),
    ("append", "append_or_create"),
)


def _settings(root: Path, fmt: str, mode: str, collision_policy: str | None, *, order: tuple[str, str], aux_options: str = "") -> Path:
    rows = [("aux", name) for name in _DIRECT] + [("out", name) for name in (*_WRITTEN, *_REFUSED)]
    (root / "in.csv").write_text(
        "id,dest,name\n" + "".join(f"{index},{dest},{name}\n" for index, (dest, name) in enumerate(rows)), encoding="utf-8"
    )
    options = [f"path: {root / ('aux.' + _SUFFIX[fmt])}", f"mode: {mode}"]
    if "schema:" not in aux_options:
        options.append("schema: {mode: observed}")
    if collision_policy is not None:
        options.append(f"collision_policy: {collision_policy}")
    if fmt != "csv":
        options.append(f"format: {fmt}")
    if aux_options:
        options.append(aux_options)
    sinks = {
        "aux": f"  aux:\n    plugin: {'csv' if fmt == 'csv' else 'json'}\n    on_write_failure: discard\n    options:\n"
        + "".join(f"      {option}\n" for option in options),
        "out": "  out:\n    plugin: csv\n    on_write_failure: aux\n    options:\n"
        + f"      path: {root / 'out.csv'}\n      encoding: ascii\n      schema: {{mode: observed}}\n",
    }
    settings = root / "settings.yaml"
    settings.write_text(
        f"""
sources:
  rows:
    plugin: csv
    on_success: gate_in
    options:
      path: {root / "in.csv"}
      schema: {{mode: fixed, fields: ["id: int", "dest: str", "name: str"]}}
      on_validation_failure: discard
gates:
  - name: split
    input: gate_in
    condition: "row['dest'] == 'aux'"
    on_error: discard
    routes:
      'true': aux
      'false': out
sinks:
"""
        + "".join(sinks[name] for name in order)
        + f"""landscape:
  url: sqlite:///{root / "audit.db"}
payload_store:
  base_path: {root / "payloads"}
"""
    )
    return settings


def _rows(path: Path, fmt: str) -> list[dict[str, str]]:
    text = path.read_text(encoding="utf-8")
    if fmt == "csv":
        return list(csv.DictReader(io.StringIO(text, newline="")))
    return json.loads(text) if fmt == "json" else [json.loads(line) for line in text.splitlines()]


def _cases() -> list[object]:
    return [
        pytest.param(fmt, mode, policy, order, id=f"{fmt}-{mode}-{policy or 'unset'}-{order[0]}_first")
        for fmt in ("csv", "jsonl", "json")
        for mode, policy in _MODES
        # A JSON array has no append mode.
        if (fmt, mode) != ("json", "append")
        for order in (("aux", "out"), ("out", "aux"))
    ]


@pytest.mark.parametrize(("fmt", "mode", "collision_policy", "order"), _cases())
def test_an_output_used_as_target_and_fallback_holds_every_row_once(
    tmp_path: Path, fmt: str, mode: str, collision_policy: str | None, order: tuple[str, str]
) -> None:
    settings = _settings(tmp_path, fmt, mode, collision_policy, order=order)

    result = runner.invoke(app, ["run", "--settings", str(settings), "--execute"])

    assert result.exit_code == 0, result.output
    assert sorted(path.name for path in tmp_path.glob("aux*")) == ["aux." + _SUFFIX[fmt]]
    rows = _rows(tmp_path / ("aux." + _SUFFIX[fmt]), fmt)
    assert sorted(row["name"] for row in rows) == sorted((*_DIRECT, *_REFUSED))
    for row in rows:
        assert row["dest"] == ("aux" if row["name"] in _DIRECT else "out")
        assert (row.get("__diverted_from") or None) == (None if row["name"] in _DIRECT else "out")
    assert [row["name"] for row in _rows(tmp_path / "out.csv", "csv")] == list(_WRITTEN)
    assert_delivered_rows_are_in_the_files_once(
        tmp_path / "audit.db",
        row_names=(*_DIRECT, *_WRITTEN, *_REFUSED),
        held={"aux": [row["name"] for row in rows], "out": [row["name"] for row in _rows(tmp_path / "out.csv", "csv")]},
    )
    db = LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}", create_tables=False)
    try:
        with db.connection() as conn:
            assert conn.execute(select(runs_table.c.status)).scalars().all() == ["completed"]
            effects = conn.execute(
                select(sink_effects_table.c.role, sink_effects_table.c.stream_id, sink_effects_table.c.stream_sequence)
                .join(sink_effect_members_table, sink_effect_members_table.c.effect_id == sink_effects_table.c.effect_id)
                .where(sink_effects_table.c.sink_node_id.like("%aux%"))
                .distinct()
                .order_by(sink_effects_table.c.stream_sequence)
            ).all()
    finally:
        db.close()
    # One chain, and each write still says in which role its rows came.
    assert len({effect.stream_id for effect in effects}) == 1
    assert [effect.stream_sequence for effect in effects] == [0, 1]
    assert [effect.role for effect in effects] == (["primary", "failsink"] if order[0] == "aux" else ["failsink", "primary"])


@pytest.mark.parametrize("order", list(itertools.permutations(("out", "aux", "out2"))), ids="-".join)
@pytest.mark.parametrize(("fmt", "mode"), [("csv", "write"), ("csv", "append"), ("jsonl", "write"), ("jsonl", "append"), ("json", "write")])
def test_a_fallback_shared_by_two_outputs_holds_every_row_once(tmp_path: Path, fmt: str, mode: str, order: tuple[str, ...]) -> None:
    """``out`` and ``out2`` both name ``aux``, which the gate also uses directly, wherever the settings name it."""
    rows = [("aux", "direct0"), ("out", "caf\u00e9"), ("out2", "\u00fcber"), ("out", "plain0"), ("out2", "plain1"), ("aux", "direct1")]
    rows += [("out2", "se\u00f1or"), ("out", "na\u00efve")]
    (tmp_path / "in.csv").write_text(
        "id,dest,name\n" + "".join(f"{index},{dest},{name}\n" for index, (dest, name) in enumerate(rows)), encoding="utf-8"
    )
    aux = tmp_path / f"aux.{_SUFFIX[fmt]}"
    options = f"path: {aux}, mode: {mode}, schema: {{mode: observed}}" + ("" if fmt == "csv" else f", format: {fmt}")
    sinks = {
        "aux": f"  aux:\n    plugin: {'csv' if fmt == 'csv' else 'json'}\n    on_write_failure: discard\n    options: {{{options}}}\n"
    } | {
        name: f"  {name}:\n    plugin: csv\n    on_write_failure: aux\n"
        f"    options: {{path: {tmp_path / name}.csv, encoding: ascii, schema: {{mode: observed}}}}\n"
        for name in ("out", "out2")
    }
    settings = tmp_path / "settings.yaml"
    settings.write_text(
        f"""
sources:
  rows:
    plugin: csv
    on_success: first
    options:
      path: {tmp_path / "in.csv"}
      schema: {{mode: fixed, fields: ["id: int", "dest: str", "name: str"]}}
      on_validation_failure: discard
gates:
  - name: direct
    input: first
    condition: "row['dest'] == 'aux'"
    on_error: discard
    routes: {{'true': aux, 'false': second}}
  - name: split
    input: second
    condition: "row['dest'] == 'out'"
    on_error: discard
    routes: {{'true': out, 'false': out2}}
sinks:
"""
        + "".join(sinks[name] for name in order)
        + f"""landscape:
  url: sqlite:///{tmp_path / "audit.db"}
payload_store:
  base_path: {tmp_path / "payloads"}
"""
    )

    result = runner.invoke(app, ["run", "--settings", str(settings), "--execute"])

    assert result.exit_code == 0, result.output
    held = {"aux": [row["name"] for row in _rows(aux, fmt)]}
    held |= {name: [row["name"] for row in _rows(tmp_path / f"{name}.csv", "csv")] for name in ("out", "out2")}
    assert (held["out"], held["out2"]) == (["plain0"], ["plain1"])
    assert_delivered_rows_are_in_the_files_once(tmp_path / "audit.db", row_names=[name for _dest, name in rows], held=held)


def test_a_diverted_row_carries_the_true_start_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """SQLite returns a time without its zone; it is UTC, not the time of the machine."""
    assert_a_diverted_row_carries_the_true_start_time(tmp_path, f"sqlite:///{tmp_path / 'audit.db'}", monkeypatch)
