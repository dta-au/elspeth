"""Check local append targets before work and again when publishing rows."""

import csv
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest
import yaml
from pydantic import TypeAdapter, ValidationError

FIELDS = ("id", "dest", "name")


def row(number, dest, name, **extras):
    return {"id": number, "dest": dest, "name": name, **extras}


def sink(path, *, fail="discard", append=False, **options):
    fmt = path.suffix[1:]
    if fmt == "jsonl":
        options["format"] = fmt
    if fmt == "text":
        options["field"] = "name"
    if append:
        options.update(mode="append", collision_policy="append_or_create")
    return {
        "plugin": "json" if fmt == "jsonl" else fmt,
        "on_write_failure": fail,
        "options": {"path": str(path), "schema": {"mode": "observed"}, **options},
    }


def config(root, rows, *, fmt="csv", append=False, **options):
    root.mkdir(exist_ok=True)
    inputs = {"schema": {"mode": "observed"}, "on_validation_failure": "discard", "snapshot_for_resume": True}
    source = root / "input.jsonl"
    source.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    inputs["format"] = "jsonl"
    inputs["path"] = str(source)
    return {
        "sources": {"rows": {"plugin": "json", "on_success": "g", "options": inputs}},
        "gates": [
            {"name": "split", "input": "g", "condition": "row['dest']", "on_error": "discard", "routes": {"aux": "aux", "out": "out"}}
        ],
        "sinks": {"aux": sink(root / f"aux.{fmt}", append=append, **options), "out": sink(root / "out.csv", fail="aux", encoding="ascii")},
        "landscape": {"url": f"sqlite:///{root / 'audit.db'}"},
        "payload_store": {"base_path": str(root / "payloads")},
        "concurrency": {"max_workers": 1},
    }


def run(root, cfg, *, resume=None, dry_run=False):
    from typer.testing import CliRunner

    from elspeth.cli import app

    settings = root / "settings.yaml"
    settings.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    args = ["resume", resume] if resume else ["run"]
    return CliRunner().invoke(app, ["--no-dotenv", *args, "--dry-run" if dry_run else "--execute", "--settings", str(settings)])


def audit(root):
    path = root / "audit.db"
    if not path.exists():
        return {}
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("select 1 from sqlite_master where name='runs'").fetchone():
            return {}
        result = {}
        for key, status in db.execute("select run_id, status from runs order by started_at"):
            outcomes = db.execute(
                """
                select r.row_index, o.outcome, o.path, o.sink_name from rows r
                join tokens t on t.row_id=r.row_id
                left join token_outcomes o on o.token_id=t.token_id and o.completed=1
                where r.run_id=? order by r.row_index
            """,
                (key,),
            ).fetchall()
            work = db.execute(
                """
                select n.node_type, s.status, count(*) from node_states s join nodes n
                on n.run_id=s.run_id and n.node_id=s.node_id where s.run_id=?
                group by n.node_type, s.status order by 1,2
            """,
                (key,),
            ).fetchall()
            result[key] = (status, outcomes, work)
    return result


def read(path):
    with path.open(newline="", encoding="utf-8-sig", errors="surrogateescape") as stream:
        header, *records = csv.reader(stream, strict=True)
    assert len(set(header)) == len(header)
    return [dict(zip(header, record, strict=True)) for record in records]


def seed_csv(root, rows, fields=FIELDS):
    # Use the actual cell, quoting and heading writer without 4,001 unrelated database deliveries.
    from elspeth.plugins.sinks.csv_sink import CSVSink

    target = root / "aux.csv"
    writer = CSVSink(sink(target)["options"])
    with target.open("wb") as stream:
        for index, item in enumerate(rows):
            stream.write(writer._row_text(item, fields, fields if index == 0 else ()).encode("utf-8"))
    return target


def resume_after_failure(root, cfg, key):
    from tests.integration.cli.test_an_earlier_file_never_blocks_a_replacement import _release_leases

    assert _release_leases(root) == key
    return run(root, cfg, resume=key)


def route_failure(cfg, route):
    """A source declaration miss or an arithmetic error reaches aux without a sink refusal."""
    src = cfg["sources"]["rows"]
    if route == "source":
        src["options"].update(
            schema={"mode": "fixed", "fields": ["id: int", "dest: str", "name: str"]},
            on_validation_failure="aux",
        )
        return
    src["on_success"] = "first"
    cfg["transforms"] = [
        {
            "name": "divide",
            "plugin": "value_transform",
            "input": "first",
            "on_success": "g",
            "on_error": "aux",
            "options": {
                "schema": {"mode": "observed"},
                "operations": [{"target": "inverse", "expression": "1 / row['id']"}],
            },
        }
    ]


ROWS = [row(1, "aux", "d1"), row(2, "out", "é", colb="b"), row(3, "aux", "d3"), row(4, "out", "ok")]
OLD = row(0, "aux", "old")


def early(root, path, before, result, reason):
    evidence = audit(root)
    message = result.output
    assert not evidence and path.read_bytes() == before and not (root / "out.csv").exists(), (
        f"work started or old file changed: exit={result.exit_code} audit={evidence} "
        f"target tail={path.read_bytes()[-120:]!r}\n{message[-700:]}"
    )
    assert result.exit_code == 1 and "Traceback" not in message, message
    assert path.name in message and reason in message, message
    assert "Repair the file or choose another output." in message and "resume the same run" not in message, message


def delivered(root):
    aux = read(root / "aux.csv")
    assert [r["id"] for r in aux[-3:]] == ["1", "3", "2"]
    assert [r["name"] for r in aux[-3:]] == ["d1", "d3", "é"]
    assert aux[-1]["colb"] == "b" and aux[-1]["__diverted_from"] == "out"
    assert [r["id"] for r in read(root / "out.csv")] == ["4"]
    ((status, outcomes, _),) = audit(root).values()
    assert status == "completed"
    assert [(i, dest) for i, _, _, dest in outcomes] == [(0, "aux"), (1, "aux"), (2, "aux"), (3, "out")]


@pytest.mark.parametrize("fail", ["discard", "aux"])
@pytest.mark.parametrize("after_start", [False, True])
def test_ordinary_append_keeps_trailing_comma(tmp_path, monkeypatch, fail, after_start):
    from elspeth.plugins.sinks.csv_sink import CSVSink
    from tests.integration.cli.test_csv_append_line_ending import _csv_append_settings, _damage_at_inspection

    cfg = yaml.safe_load(_csv_append_settings(tmp_path).read_text())
    cfg["sources"]["rows"]["options"]["schema"] = {"mode": "observed"}
    cfg["sinks"]["out"]["on_write_failure"] = fail
    if fail == "aux":
        cfg["sinks"]["aux"] = sink(tmp_path / "aux.csv")
    path = tmp_path / "out.csv"
    writer = CSVSink(cfg["sinks"]["out"]["options"])
    fields = ("id", "name")

    def record(number, name):
        return writer._row_text({"id": number, "name": name}, fields, fields).encode().replace(b"\r\n", b"\n")

    (tmp_path / "in.csv").write_bytes(record(1, "new"))
    original = record(8, "old")
    wide = original.replace(b"old", b"old,")
    if after_start:
        path.write_bytes(original)
        _damage_at_inspection(monkeypatch, path, wide)
    else:
        path.write_bytes(wide)
    result = run(tmp_path, cfg)
    assert result.exit_code == 0, result.output
    assert path.read_bytes() == wide + b"1,new\r\n"


@pytest.mark.parametrize("can_widen", [False, True])
def test_resume_before_first_append_uses_incoming_routes(tmp_path, can_widen):
    from tests.integration.cli.test_resume_output_content import _NOTHING_PUBLISHED, _cut_run

    cfg = config(tmp_path, [ROWS[0]], append=True)
    if not can_widen:
        cfg["sinks"]["out"]["on_write_failure"] = "discard"
    path = seed_csv(tmp_path, [OLD])
    settings = tmp_path / "settings.yaml"
    settings.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    key = _cut_run(tmp_path, settings, _NOTHING_PUBLISHED)
    wide = path.read_bytes().replace(b"old", b"old,")
    path.write_bytes(wide)
    result = run(tmp_path, cfg, resume=key)
    if can_widen:
        assert result.exit_code != 0 and "record 2 has more cells" in result.output, result.output
        assert path.read_bytes() == wide
    else:
        assert result.exit_code == 0, result.output
        assert path.read_bytes() == wide + b"1,aux,d1\r\n"


@pytest.mark.parametrize("extra", [b",", b",extra"])
def test_wide_record(tmp_path, extra):
    cfg = config(tmp_path, ROWS, append=True)
    path = seed_csv(tmp_path, [OLD])
    good = path.read_bytes()
    before = good.replace(b"old", b"old" + extra)
    path.write_bytes(before)
    result = run(tmp_path, cfg)
    early(tmp_path, path, before, result, "record 2 has more cells")
    assert (
        f"Sink effect preflight failed: Cannot append to {path}: record 2 has more cells than its header "
        "and cannot get further columns. Repair the file or choose another output."
    ) in result.stderr.splitlines()
    path.write_bytes(good)
    result = run(tmp_path, cfg)
    assert result.exit_code == 0, result.output
    delivered(tmp_path)


@pytest.mark.parametrize("widen", [False, True])
def test_record_4001(tmp_path, widen):
    cfg = config(tmp_path, ROWS if widen else [ROWS[0], *ROWS[2:]], append=True)
    old = [row(i, "aux", f"earlier row {i}") for i in range(1000, 5000)]
    path = seed_csv(tmp_path, [*old, row(9, "aux", "café")])
    before = path.read_bytes().replace(b"\r\n", b"\n").replace("café".encode(), b"caf\xe9")
    path.write_bytes(before)
    result = run(tmp_path, cfg)
    assert result.exit_code == 0, result.output
    if not widen:
        assert path.read_bytes().startswith(before)
        assert [r["id"] for r in read(path)[-2:]] == ["1", "3"]
        return
    delivered(tmp_path)
    header, *body = path.read_bytes().splitlines(keepends=True)
    assert header.startswith(b"id,dest,name,") and header.endswith(b"\n")
    assert body[:4001] == [line + b",,,,\n" for line in before.splitlines()[1:]]


@pytest.mark.parametrize("route", ["source", "on_error"])
@pytest.mark.parametrize("broken", [False, True])
def test_error_route_adds_one_column(tmp_path, route, broken):
    bad_id = "bad" if route == "source" else 0
    cfg = config(tmp_path, [row(4, "out", "ok"), row(bad_id, "aux", "held", extra="keep")], append=True)
    route_failure(cfg, route)
    path = seed_csv(tmp_path, [OLD])
    if broken:
        path.write_bytes(path.read_bytes().replace(b"old", b"old,extra"))
    before = path.read_bytes()
    result = run(tmp_path, cfg)
    if broken:
        early(tmp_path, path, before, result, "more cells")
        return
    assert result.exit_code == 1, result.output
    first, second = read(path)
    assert first["extra"] == "" and second == {"id": str(bad_id), "dest": "aux", "name": "held", "extra": "keep"}
    assert [r["id"] for r in read(tmp_path / "out.csv")] == ["4"]
    assert next(iter(audit(tmp_path).values()))[1][1][2] == ("quarantined_at_source" if route == "source" else "on_error_routed")


@pytest.mark.parametrize(
    "damage,reason",
    [
        ("duplicate", "unique"),
        ("open", "quoted cell"),
        ("cut", "middle of a character"),
        ("header", "not valid utf-8"),
        ("fixed", "headers do not match schema"),
        ("unused", "quoted cell"),
    ],
)
def test_fresh_refusal(tmp_path, damage, reason):
    cfg = config(tmp_path, [ROWS[-1]] if damage == "unused" else ROWS, append=True)
    path = seed_csv(tmp_path, [row(0, "aux", "é")])
    good = path.read_bytes()
    if damage == "fixed":
        cfg["sinks"]["aux"]["options"]["schema"] = {"mode": "fixed", "fields": ["id: int", "dest: str", "name: str"]}
    before = {
        "duplicate": good.replace(b"name", b"id"),
        "open": good.replace(b",\xc3", b',"\xc3'),
        "cut": good[:-3],
        "header": good.replace(b"name", b"nam\xff"),
        "fixed": good.replace(b"name", b"other"),
        "unused": good.replace(b",\xc3", b',"\xc3'),
    }[damage]
    path.write_bytes(before)
    early(tmp_path, path, before, run(tmp_path, cfg), reason)


@pytest.mark.parametrize("damage", ["duplicate", "move", "wide", "open", "cut"])
def test_changed_after_start(tmp_path, monkeypatch, damage):
    from elspeth.plugins.sinks.csv_sink import CSVSink

    cfg = config(tmp_path, ROWS, append=True)
    path = seed_csv(tmp_path, [OLD])
    original = path.read_bytes()
    bad = {
        "duplicate": original.replace(b"name", b"id"),
        "move": original.replace(b"name", b"id"),
        "wide": original.replace(b"old", b"old,extra"),
        "open": original.replace(b"old", b'"old'),
        "cut": original[:-2] + "é".encode()[:1],
    }[damage]
    inspect = CSVSink.inspect_effect
    changed = []

    def change(self, request, ctx):
        if not changed and self.write_target().display == str(path):
            changed.append(True)
            path.write_bytes(bad)
        return inspect(self, request, ctx)

    monkeypatch.setattr(CSVSink, "inspect_effect", change)
    result = run(tmp_path, cfg)
    assert changed and result.exit_code != 0, result.output
    (key,) = audit(tmp_path)
    assert path.read_bytes() == bad, "the first append bound damaged records before widening"
    if damage == "move":
        path.rename(tmp_path / "moved.csv")
    else:
        path.write_bytes(original)
    resumed = resume_after_failure(tmp_path, cfg, key)
    assert resumed.exit_code == 0, resumed.output
    delivered(tmp_path)
    assert len(read(path)) == (3 if damage == "move" else 4)


def test_multiline_short_and_empty_headings(tmp_path):
    cfg = config(tmp_path, ROWS, append=True)
    path = seed_csv(tmp_path, [row(0, "aux", 'a\nb,"c"')])
    path.write_bytes(path.read_bytes().replace(b"name\r\n", b"name,,\r\n"))
    result = run(tmp_path, cfg)
    assert result.exit_code == 0, result.output
    with path.open(newline="") as stream:
        header, old, *body = csv.reader(stream, strict=True)
    assert header[3:5] == ["", ""] and old[:3] == ["0", "aux", 'a\nb,"c"']
    assert all(len(r) == len(header) for r in [old, *body])
    assert [r[0] for r in body] == ["1", "3", "2"]


@pytest.mark.parametrize("fmt", ["jsonl", "text"])
def test_other_append_targets(tmp_path, fmt):
    cfg = config(tmp_path, [row(1, "aux", "ok")], fmt=fmt)
    cfg["sinks"]["out"]["on_write_failure"] = "discard"
    result = run(tmp_path, cfg)
    assert result.exit_code == 0, result.output
    path = tmp_path / f"aux.{fmt}"
    before = path.read_bytes().rstrip(b"\n")
    path.write_bytes(before)
    root = tmp_path / "next"
    cfg = config(root, [row(1, "aux", "ok")], fmt=fmt, append=True)
    cfg["sinks"]["out"]["on_write_failure"] = "discard"
    cfg["sinks"]["aux"]["options"]["path"] = str(path)
    early(root, path, before, run(root, cfg), "LF record boundary")


def test_widen_preserves_noncanonical_utf7_text(tmp_path):
    cfg = config(tmp_path, ROWS, append=True, encoding="utf-7")
    path = seed_csv(tmp_path, [row(0, "aux", "ab")])
    before = path.read_bytes().replace(b",ab", b",+AGE-b")
    assert before.decode("utf-7") == path.read_text(encoding="utf-7", newline="")
    path.write_bytes(before)
    result = run(tmp_path, cfg)
    assert result.exit_code == 0, result.output
    with path.open(encoding="utf-7", newline="") as stream:
        original, first, third, fallback = csv.DictReader(stream, strict=True)
    assert [original[field] for field in FIELDS] == ["0", "aux", "ab"]
    assert original["colb"] == original["__diverted_from"] == ""
    assert [first["id"], third["id"], fallback["id"]] == ["1", "3", "2"]
    assert fallback["name"] == "é" and fallback["colb"] == "b" and fallback["__diverted_from"] == "out"


@pytest.mark.parametrize("after_start", [False, True])
def test_damaged_shifted_file_cannot_gain_columns(tmp_path, monkeypatch, after_start):
    from tests.integration.cli.test_csv_append_line_ending import _damage_at_inspection

    cfg = config(tmp_path, [row(1, "out", "雪")], append=True, encoding="iso2022_jp")
    path = seed_csv(tmp_path, [row(0, "aux", "名")])
    good = path.read_text(encoding="utf-8", newline="").encode("iso2022_jp")
    damaged = good.replace(b"\x1b$BL>", b"\x1b$B\x16>")
    assert damaged != good
    reason = "the file holds damaged characters and cannot get further columns"
    if after_start:
        path.write_bytes(good)
        _damage_at_inspection(monkeypatch, path, damaged)
        result = run(tmp_path, cfg)
        assert result.exit_code != 0 and audit(tmp_path), result.output
        assert f"{reason}. Restore the complete file and resume the same run with unchanged settings." in result.stderr
        assert path.read_bytes() == damaged
    else:
        path.write_bytes(damaged)
        early(tmp_path, path, damaged, run(tmp_path, cfg), reason)


@pytest.mark.skipif(os.environ.get("JUDGE_GB") != "1", reason="1 GB admission measurement is opt-in")
def test_large_admission(tmp_path):
    resource = pytest.importorskip("resource")
    cfg = config(tmp_path, [ROWS[-1]], append=True)
    path = seed_csv(tmp_path, [OLD])
    prefix = path.read_bytes()[:-2]
    block = b"x" * 1_000_000
    with path.open("wb") as stream:
        stream.write(prefix)
        for _ in range(999):
            stream.write(block)
        stream.write(block[: len(block) - len(prefix) - 2] + b"\r\n")
    start = time.monotonic()
    result = run(tmp_path, cfg)
    print(
        "1 GB one-record admission, whole CLI seconds",
        time.monotonic() - start,
        "process peak KiB",
        resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
    )
    assert result.exit_code == 0, result.output
    assert path.stat().st_size == 1_000_000_000


_DIES_WHILE_WIDENING = """
import os, sys
from elspeth.cli import app
from elspeth.plugins.sinks import csv_sink

widen = csv_sink._widened_records
def cut(target, *, added, **options):
    pieces = widen(target, added=added, **options)
    if added == ("x",):
        return (yield from pieces)
    for count, piece in enumerate(pieces):
        if count == 3:
            os._exit(137)
        yield piece
csv_sink._widened_records = cut
app(sys.argv[1:])
"""


def test_a_process_that_dies_while_widening_leaves_the_old_file(tmp_path):
    import elspeth

    cfg = config(tmp_path, ROWS, append=True)
    path = seed_csv(tmp_path, [row(number, "aux", 'old "quoted",\ncell') for number in range(50)])
    before = path.read_bytes()
    settings = tmp_path / "settings.yaml"
    settings.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(Path(elspeth.__file__).parents[1]), os.environ.get("PYTHONPATH", "")]))
    command = [sys.executable, "-c", _DIES_WHILE_WIDENING, "--no-dotenv", "run", "--execute", "--settings", str(settings)]
    died = subprocess.run(command, env=env, capture_output=True, text=True, check=False)
    assert died.returncode == 137, died.stderr
    assert path.read_bytes() == before + b"1,aux,d1\r\n3,aux,d3\r\n"  # appended before a row needed more columns
    ((key, (status, _, _)),) = audit(tmp_path).items()
    assert status == "running"
    resumed = resume_after_failure(tmp_path, cfg, key)
    assert resumed.exit_code == 0, resumed.output
    records = read(path)
    assert [record["name"] for record in records[:50]] == ['old "quoted",\ncell'] * 50
    assert sorted(record["id"] for record in records[50:]) == ["1", "2", "3"]


def test_ordinary_utf7_append_keeps_noncanonical_bytes(tmp_path):
    cfg = config(tmp_path, [ROWS[0]], append=True, encoding="utf-7")
    cfg["sinks"]["out"]["on_write_failure"] = "discard"
    path = seed_csv(tmp_path, [row(0, "aux", "ab")])
    before = path.read_bytes().replace(b",ab", b",+AGE-b")
    path.write_bytes(before)
    result = run(tmp_path, cfg)
    assert result.exit_code == 0, result.output
    assert path.read_bytes() == before + b"1,aux,d1\r\n"


@pytest.mark.parametrize("route", ["source", "on_error"])
def test_shifted_append_routes_depend_on_schema(tmp_path, route):
    cfg = config(tmp_path, [ROWS[-1]], append=True, encoding="utf-7")
    cfg["sinks"]["out"]["on_write_failure"] = "discard"
    route_failure(cfg, route)
    path = seed_csv(tmp_path, [OLD])
    original = path.read_bytes()
    before = original.replace(b"old", b"old,extra")
    path.write_bytes(before)
    early(tmp_path, path, before, run(tmp_path, cfg), "more cells")
    path.write_bytes(original)
    result = run(tmp_path, cfg)
    assert result.exit_code == 0, result.output
    assert path.read_bytes() == original
    path.write_bytes(before)
    cfg["sinks"]["aux"]["options"]["schema"] = {"mode": "fixed", "fields": ["id: int", "dest: str", "name: str"]}
    cfg["gates"][0]["routes"]["aux"] = "out"  # only refused rows can reach the fixed output
    for step in cfg.get("transforms", []):
        step["options"]["schema"]["guaranteed_fields"] = ["id", "dest", "name"]
    result = run(tmp_path, cfg)
    assert result.exit_code == 0, result.output
    assert path.read_bytes() == before


@pytest.mark.parametrize("depth", [0, 1])
def test_refusal_precedes_dependency_work_at_each_level(tmp_path, depth):
    child = tmp_path / "child"
    grandchild = child / "grandchild"
    parent_cfg = config(tmp_path, [ROWS[-1]], append=True)
    child_cfg = config(child, [ROWS[-1]], append=True)
    leaf_cfg = config(grandchild, [ROWS[-1]])
    parent_cfg["depends_on"] = [{"name": "child", "settings": "child/settings.yaml"}]
    child_cfg["depends_on"] = [{"name": "leaf", "settings": "grandchild/settings.yaml"}]
    (grandchild / "settings.yaml").write_text(yaml.safe_dump(leaf_cfg))
    (child / "settings.yaml").write_text(yaml.safe_dump(child_cfg))
    path = seed_csv((tmp_path, child)[depth], [OLD])
    before = path.read_bytes().replace(b"old", b"old,extra")
    path.write_bytes(before)
    dry = run(tmp_path, parent_cfg, dry_run=True)
    assert dry.exit_code == 0, dry.output
    early(tmp_path, path, before, run(tmp_path, parent_cfg), "more cells")
    for root in (child, grandchild):
        assert not audit(root) and not (root / "out.csv").exists()


@pytest.mark.parametrize("fmt", ["csv", "jsonl"])
def test_existing_original_names_resolve_at_write(tmp_path, fmt):
    from tests.integration.cli.test_resume_output_content import _FIXED, _settings, _uncut_run

    settings = _settings(tmp_path, fmt, "append", "append_or_create", sink_schema=_FIXED, original_headers=True)
    first, outputs = _uncut_run(tmp_path, settings)
    assert first == 0, outputs
    second, appended = _uncut_run(tmp_path, settings)
    assert second == 0, appended
    path = f"out.{fmt}"
    assert appended[path].startswith(outputs[path]) and appended[path].count(b"new0") == 2


def test_every_local_output_that_can_append_is_checked_at_the_start(tmp_path):
    from elspeth.plugins.infrastructure.config_base import LocalFileSinkConfig
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

    def can_append(model):
        try:
            TypeAdapter(model.model_fields["mode"].annotation).validate_python("append")
        except ValidationError:
            return False
        return True

    local = {
        sink.name: can_append(sink.config_model)
        for sink in get_shared_plugin_manager().get_sinks()
        if issubclass(sink.config_model, LocalFileSinkConfig)
    }
    files = {"csv": "csv", "json": "jsonl", "text": "text"}
    # A new output that appends belongs in check_fresh_append_targets and in this table.
    assert {name for name, appends in local.items() if appends} == set(files)
    assert "document" in local
    for name, fmt in files.items():
        root = tmp_path / name
        cfg = config(root, [ROWS[-1]], fmt=fmt, append=True)
        path = root / f"aux.{fmt}"
        path.write_bytes(b'"open')
        early(root, path, b'"open', run(root, cfg), "Cannot append to")


@pytest.mark.parametrize("mode", [None, "write", "${WRITE_MODE:-write}"])
def test_a_file_that_a_dependency_replaces_does_not_stop_the_run(tmp_path, mode):
    child = tmp_path / "child"
    child_cfg = config(child, [row(0, "aux", "fresh", added="x")])
    if mode:
        child_cfg["sinks"]["aux"]["options"]["mode"] = mode
    shared = child / "aux.csv"
    (child / "settings.yaml").write_text(yaml.safe_dump(child_cfg, sort_keys=False), encoding="utf-8")
    cfg = config(tmp_path, [row(1, "aux", "new", added="y")], append=True)
    cfg["sinks"]["aux"]["options"]["path"] = str(shared)
    cfg["depends_on"] = [{"name": "child", "settings": "child/settings.yaml"}]
    shared.write_bytes(b'"open')
    result = run(tmp_path, cfg)
    assert result.exit_code == 0, result.output
    assert [record["name"] for record in read(shared)] == ["fresh", "new"]


@pytest.mark.parametrize(
    "options",
    [
        {"mode": "append"},
        {"mode": "${WRITE_MODE:-append}"},
        {"collision_policy": "auto_increment"},
        {"collision_policy": "${WRITE_POLICY:-auto_increment}"},
    ],
)
def test_a_dependency_that_keeps_the_file_does_not_excuse_it(tmp_path, options):
    first, child = tmp_path / "first", tmp_path / "child"
    first_cfg = config(first, [row(0, "aux", "first", added="x")])
    (first / "settings.yaml").write_text(yaml.safe_dump(first_cfg, sort_keys=False), encoding="utf-8")
    child_cfg = config(child, [row(0, "aux", "fresh", added="x")])
    child_cfg["sinks"]["aux"]["options"].update(options)
    shared = child / "aux.csv"
    (child / "settings.yaml").write_text(yaml.safe_dump(child_cfg, sort_keys=False), encoding="utf-8")
    cfg = config(tmp_path, [row(1, "aux", "new", added="y")], append=True)
    cfg["sinks"]["aux"]["options"]["path"] = str(shared)
    cfg["depends_on"] = [{"name": name, "settings": f"{name}/settings.yaml"} for name in ("first", "child")]
    shared.write_bytes(b'"open')
    early(tmp_path, shared, b'"open', run(tmp_path, cfg), "inside a quoted cell")
    assert not (first / "aux.csv").exists() and sorted(child.glob("aux*.csv")) == [shared]
