"""Check that CSV, JSON and text reads agree through each cut and at the end across interpreter hash seeds.

Every reading of a case uses the same configuration and path, and the tests cover no cloud sources.
"""

from __future__ import annotations

import json
import os
import random
import subprocess
import sys
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict
from itertools import product
from pathlib import Path
from types import GeneratorType
from typing import Any

import pytest

import elspeth
import elspeth_lints
from elspeth.contracts import Determinism, NodeType, SourceRow
from elspeth.contracts.audit import ValidationErrorRecord, ValidationErrorSchemaMode
from elspeth.contracts.errors import ContractViolation
from elspeth.contracts.hashing import CANONICAL_VERSION
from elspeth.contracts.plugin_context import PluginContext, ValidationErrorToken
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import SchemaContract
from elspeth.contracts.source_end import SourceNotReadToEndError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.quarantine_storable import storable_quarantine_row
from elspeth.plugins.infrastructure.base import BaseSource
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.infrastructure.manager import PluginManager
from elspeth.plugins.sources.csv_source import CSVSource
from elspeth.plugins.sources.json_source import JSONSource
from elspeth.plugins.sources.text_source import TextSource
from tests.fixtures.landscape import leader_coordination_token, make_factory

_ROOT = Path(__file__).resolve().parents[4]
_READERS = {"csv": CSVSource, "json": JSONSource, "text": TextSource}
_DESTINATIONS = ("discard", "bad")
_CUTS = (1, 7, 41)
type Event = dict[str, Any]
type Trace = list[Event]
type Cases = dict[str, tuple[str, dict[str, Any]]]
type Probes = list[tuple[int, str, Any]]
type Readings = dict[str, tuple[Trace, Probes]]


def _check_imports() -> None:
    assert Path(elspeth.__file__).resolve() == _ROOT / "src/elspeth/__init__.py"
    assert Path(elspeth_lints.__file__).resolve() == _ROOT / "elspeth-lints/src/elspeth_lints/__init__.py"


def _schemas(*fields: str) -> dict[str, Any]:
    return {"observed": {"mode": "observed"}, **{mode: {"mode": mode, "fields": list(fields)} for mode in ("flexible", "fixed")}}


def _inputs(folder: Path) -> tuple[Cases, set[str]]:
    cases: Cases = {}
    csv = _schemas("id: int", "name: str", "amount: int?")
    numbers = _schemas("id: int")
    text = _schemas("line: str")
    text["fixed number"] = {"mode": "fixed", "fields": ["line: int"]}

    def add(kind: str, plugin: str, label: str, data: bytes, modes: dict[str, Any], suffix: str = ".dat", **options: Any) -> None:
        path = folder / f"{len(cases)}{suffix}"
        path.write_bytes(data)
        path.chmod(0o444)
        for (mode, schema), dest in product(modes.items(), _DESTINATIONS):
            name = f"{kind} | {label} | {mode} | {dest}"
            assert name not in cases, name
            cases[name] = plugin, {"path": str(path), "schema": schema, "on_validation_failure": dest, **options}

    header = "id,name,amount\n"
    plain = header + "".join(f"{i},n{i % 7},{i * 3}\n" for i in range(300))
    tables = {
        "plain": plain.encode(),
        "equal lines": (header + "1,a,5\n" * 60).encode(),
        "broken": (header + "1,a,5\nx,a\n2,b,no\n2,b,no\nx,a\n3,c,4,5,6\n\n" * 20).encode(),
        "only broken": (header + "x,a\n" * 30).encode(),
        "first good row late": (header + "x\n" * 200 + "1,a,2\n").encode(),
        "quoted breaks": b'id,name,amount\n1,"two\nlines, ""q""",3\n2,"a\r\nb",4\n',
        "names that meet": "Id,ID ,na me,na-me,amount,ämount\n1,2,3,4,5,6\n2,3,4,5,6,7\n".encode(),
        "odd names": ("Kunden Nr.,ÄÖÜ ß,class,2nd,  pad  ,id,name,amount\n" + "1,2,3,4,5,6,7,8\n1,2,3,4,5,x,7,8\n" * 5).encode(),
        "open quote": b'id,name,amount\n1,a,2\n2,"never closed,3\n4,b,5\n',
        "empty": b"",
        "head only": header.encode(),
        "mark at start": b"\xef\xbb\xbf" + plain.encode(),
        "bad bytes": b"id,name,amount\n1,a,2\n2,\xff\xfe,3\n2,\xff\xfe,3\n4,b,5\n",
        "null byte": b"id,name,amount\n1,a\x00,2\n2,b,3\n",
    }
    for label, data in tables.items():
        add("csv", "csv", label, data, csv)
    for label in ("plain", "broken", "quoted breaks"):
        add("csv no head", "csv", label, tables[label], csv, columns=["id", "name", "amount"], skip_rows=1)
    add("csv utf-16", "csv", "plain", plain.encode("utf-16"), csv, encoding="utf-16")
    add("csv latin-1", "csv", "bad bytes", tables["bad bytes"], csv, encoding="latin-1")

    rng = random.Random(823)
    mixed = [
        {
            "id": i,
            "Name Of": rng.choice(("a", "ä é", "x" * 40, "", " pad ")),
            "amount": rng.choice((1, 2.5, 1e22, "7", None, True, 12345678901234567890)),
        }
        for i in range(120)
    ]
    growing = [{"id": i, **({f"New {i // 10}": [i, {"b": 1, "a": None}]} if i > 5 else {})} for i in range(60)]
    duplicate = '{"id": 1, "id": 2, "name": "twice"}'
    nonfinite = '{"id": NaN}'
    nested = '{"id": "x", "amount": {"deep": [1.0, 1, 100000000000000000000000]}}'
    more = '{"id": 3, "z": 1, "a": 2, "m": 3}'
    malformed = [duplicate, nonfinite, "{broken", "[1, 2]", "7", '{"id": 1e999}', nested, "", more, "{broken"]
    lines = {
        "mixed": [json.dumps(row, ensure_ascii=False) for row in mixed],
        "growing": [json.dumps(row) for row in growing],
        "broken": malformed * 6,
        "equal lines": ['{"id": 1, "b": 2, "a": 3}'] * 40,
        "deep": ['{"id": 1, "n": ' + "[" * 400 + "]" * 400 + "}", '{"id": 2}'],
    }
    for label, entries in lines.items():
        add("jsonl", "json", label, "\n".join(entries).encode(), numbers, format="jsonl")
    add("jsonl", "json", "bad bytes", b'{"id": 1}\n{"id": "\xff\xfe"}\n{"id": 2}\n', numbers, format="jsonl")
    add("jsonl", "json", "empty", b"", numbers, format="jsonl")
    lines["broken"] = [malformed[i] for i in (0, 1, 3, 4, 5, 6, 8)] * 6
    arrays = {key: ("[" + ",\n".join(values) + "]").encode() for key, values in lines.items()}
    arrays.update(
        {
            "broken rows": ("[" + ", ".join([duplicate, "[1, 2]", "7", nested, more] * 6) + "]").encode(),
            "cut off": b'[{"id": 1}, {"id": 2',
            "not a list": b'{"id": 1}',
            "empty": b"",
            "empty list": b"[]",
        }
    )
    for label, data in arrays.items():
        add("json array", "json", label, data, numbers, format="json")
    for label in ("mixed", "growing", "broken rows"):
        add("json key", "json", label, b'{"meta": 1, "data": ' + arrays[label] + b"}", numbers, format="json", data_key="data")

    texts = {
        "plain": b"one\n two \n\nthree\r\nfour\n",
        "equal lines": b"same\n" * 50,
        "bad bytes": b"one\n\xff\xfe\ntwo\n\xff\xfe\n",
        "null byte": b"a\x00b\nc\n",
        "empty": b"",
    }
    original_text = {k: text[k] for k in ("observed", "fixed", "fixed number")}
    for (label, data), blank in product(texts.items(), (True, False)):
        add(f"text blank={blank}", "text", label, data, original_text, column="line", skip_blank_lines=blank, strip_whitespace=blank)

    groups = {
        "csv": tables,
        "csv no head": ("plain", "broken", "quoted breaks"),
        "csv utf-16": ("plain",),
        "csv latin-1": ("bad bytes",),
        "jsonl": (*lines, "bad bytes", "empty"),
        "json array": arrays,
        "json key": ("mixed", "growing", "broken rows"),
    }
    original = {
        f"{group} | {label} | {mode} | {dest}"
        for group, labels in groups.items()
        for label, mode, dest in product(labels, ("observed", "flexible", "fixed"), _DESTINATIONS)
    }
    original.update(
        f"text blank={blank} | {label} | {mode} | {dest}"
        for blank, label, mode, dest in product((True, False), texts, original_text, _DESTINATIONS)
    )
    assert len(original) == 294 and cases.keys() == original
    assert Counter(plugin for plugin, _ in cases.values()) == {"csv": 114, "json": 120, "text": 60}

    add("csv", "csv", "delimiter", b'prologue\n\nid;name;amount\n1;"a;b";5\n', csv, delimiter=";", skip_rows=1)
    add("csv", "csv", "rejected headers", b"ID,Name,Amount\nx,a,5\nx,a,5\n", csv)
    for n in (1, 2):
        add("csv", "csv", f"skip {n}", b"preamble\n", csv, skip_rows=n)
    doc = b'[{"id":1},{"id":2}]'
    add("json", "json", "elements", b'[{"id":1},7,7,{"id":2}]', numbers)
    add("json", "json", "duplicate", f"[{duplicate}]".encode(), numbers)
    add("json", "json", "NaN", f"[{nonfinite}]".encode(), numbers)
    add("json", "json", "numbers", b'[{"id":1,"values":[5,5.0,true,"1",{"b":2,"a":1}]}]', numbers)
    add("json", "json", "inferred", b'{"id":1}\n\n{"id":2}\n', numbers, ".jsonl")
    add("json", "json", "upper", doc, numbers, ".JSONL")
    add("json", "json", "document", doc, numbers, ".jsonl")
    add("json", "json", "override", doc, numbers, ".jsonl", format="json")
    add("json", "json", "valid key", b'{"data":' + doc + b"}", numbers, ".jsonl", format="json", data_key="data")
    add("json", "json", "missing key", b'{"other":[]}', numbers, data_key="data")
    add("json", "json", "scalar key", b'{"data":7}', numbers, data_key="data")
    add("json", "json", "list root", doc, numbers, data_key="data")
    add("invalid", "json", "explicit", doc, numbers, format="jsonl", data_key="data")
    add("invalid", "json", "inferred", doc, numbers, ".jsonl", data_key="data")
    for strip, skip in product((True, False), repeat=2):
        options = {"strip_whitespace": strip, "skip_blank_lines": skip}
        for label, data in texts.items():
            modes = {"flexible": text["flexible"]} if strip == skip else text
            add(f"text {strip} {skip}", "text", label, data, modes, column="line", **options)
        add("text", "text", f"spaces {strip} {skip}", b" a \r\n \t \n\nb\n", _schemas("item: str"), column="item", **options)
    add("text", "text", "tail", "one\n\nlast".encode("utf-16")[:-1], text, encoding="utf-16", column="line")
    assert Counter(plugin for name, (plugin, _) in cases.items() if name not in original) == {"csv": 24, "json": 84, "text": 132}

    # Non-object elements reach the writer intact, before any schema coercion.
    for label, value in (("original", {"b": 5, "a": 1}), ("reordered", {"a": 1, "b": 5}), ("float", {"b": 5.0, "a": 1})):
        data = json.dumps([[value], [10**200], {"id": 1}]).encode()
        add("json refused lists", "json", label, data, {"observed": numbers["observed"]})
    return cases, original


_REFUSALS = {
    f"invalid | {label} | {schema} | {dest}"
    for label, schema, dest in product(("explicit", "inferred"), _schemas("id: int"), _DESTINATIONS)
}


def _typed(value: Any) -> Any:
    if isinstance(value, Mapping):
        return ["mapping", [[_typed(key), _typed(item)] for key, item in value.items()]]
    if isinstance(value, (list, tuple)):
        return [type(value).__name__, [_typed(item) for item in value]]
    return [type(value).__name__, repr(value)]


def _checkpoint(contract: SchemaContract | None) -> str | None:
    return None if contract is None else json.dumps(contract.to_checkpoint_format())


def _resolution(source: BaseSource) -> Event:
    resolution = source.get_field_resolution()
    if resolution is None:
        return {"names": None, "normalization": None}
    mapping, version = resolution
    return {"names": list(map(list, mapping.items())), "normalization": version}


def _stored(record: ValidationErrorRecord) -> Event:
    # Keep every decision field, including the escaped strings exactly as stored.
    evidence = asdict(record)
    for key in ("run_id", "node_id", "error_id", "created_at"):
        del evidence[key]
    return evidence


class _Observer(PluginContext):
    def __init__(self, factory: RecorderFactory, source: BaseSource, *, probe: bool, change_error: bool) -> None:
        self.source = source
        self.awaiting_first_valid = True
        self.probe = probe
        self.events: Trace = []
        self.calls: dict[str, int] = {}
        self.probes: Probes = []
        self.change_error = change_error
        run = factory.run_lifecycle.begin_run(
            config={"source": source.config},
            canonical_version=CANONICAL_VERSION,
            openrouter_catalog_sha256="0" * 64,
            openrouter_catalog_source="bundled",
        )
        token = leader_coordination_token(factory, run.run_id)
        node = factory.data_flow.register_node(
            coordination_token=token,
            plugin_name=source.name,
            plugin_version=source.plugin_version,
            node_type=NodeType.SOURCE,
            determinism=source.determinism,
            source_file_hash=source.source_file_hash,
            config=source.config,
            schema_config=SchemaConfig.from_dict(source.config["schema"]),
        )
        super().__init__(
            run_id=run.run_id, config=source.config, node_id=node.node_id, landscape=factory.plugin_audit_writer(), coordination_token=token
        )

    def record_validation_error(
        self,
        row: Any,
        error: str,
        schema_mode: ValidationErrorSchemaMode,
        destination: str,
        *,
        contract_violation: ContractViolation | None = None,
    ) -> ValidationErrorToken:
        raw = _typed(row)
        if self.change_error and not self.calls:
            error += " (changed)"
        token = super().record_validation_error(row, error, schema_mode, destination, contract_violation=contract_violation)
        assert token.error_id is not None and token.error_id not in self.calls
        assert token.node_id == self.node_id
        self.calls[token.error_id] = len(self.calls)
        self.events.append({"kind": "call", "number": self.calls[token.error_id], "raw": raw, **_resolution(self.source)})
        return token

    def delivery(self, item: SourceRow, *, last: bool = False) -> Event:
        assert item.validation_error_id is None
        association = None
        evidence: Event = {}
        if item.is_quarantined:
            error_id = self.pop_pending_quarantine_validation_error_id(item.row)
            assert error_id is not None
            association = self.calls[error_id]
            prepared = storable_quarantine_row(item.row)
            evidence["prepared"] = _typed(prepared.value)
            evidence["substitutions"] = [asdict(entry) for entry in prepared.substitutions]
        elif self.awaiting_first_valid:
            evidence["first_contract"] = _checkpoint(self.source.get_schema_contract())
            self.awaiting_first_valid = False
        raw = item.row
        if self.probe and not last and isinstance(raw, dict) and len(raw) > 1:
            through_set = {key: raw[key] for key in set(raw)}
            self.probes.append((len(self.events), "value", _typed(through_set)))
        return {
            "kind": "last" if last else "yield",
            "position": item.source_row_index,
            "value": _typed(raw),
            "quarantine": item.is_quarantined,
            "message": item.quarantine_error,
            "destination": item.quarantine_destination,
            "association": association,
            **evidence,
            "header": _checkpoint(item.quarantine_header_contract),
            "contract": _checkpoint(item.contract),
            **_resolution(self.source),
        }

    def read_back(self, factory: RecorderFactory) -> None:
        records = factory.data_flow.get_validation_errors_for_run(self.run_id)
        by_id = {record.error_id: record for record in records}
        assert len(records) == len(by_id) and by_id.keys() == self.calls.keys()
        positions = [i for i, event in enumerate(self.events) if event["kind"] == "call"]
        for error_id, index in zip(self.calls, positions, strict=True):
            record = by_id[error_id]
            assert (record.run_id, record.node_id, record.row_id) == (self.run_id, self.node_id, None)
            if self.probe:
                self.probes.append((index, "error", f"{record.error} at {id(record):x}"))
            self.events[index].update(_stored(record))


def _read(
    factory: RecorderFactory, name: str, case: tuple[str, dict[str, Any]], cut: int, *, change_error: bool = False
) -> tuple[Trace, Probes]:
    plugin, config = case
    if name in _REFUSALS:
        with pytest.raises(PluginConfigError) as caught:
            _READERS[plugin](config)
        assert caught.value.plugin_name == plugin
        return [{"kind": "refused", "reason": str(caught.value)}], []

    source = _READERS[plugin](config)
    ctx = _Observer(factory, source, probe=not cut and not change_error, change_error=change_error)
    rows = source.load(ctx)
    assert isinstance(rows, GeneratorType)
    try:
        for count, row in enumerate(rows, 1):
            ctx.events.append(ctx.delivery(row))
            if count == cut:
                rows.close()
                ctx.events.append({"kind": "closed"})
                break
        else:
            ctx.events.append({"kind": "end", "contract": _checkpoint(source.require_schema_contract()), **_resolution(source)})
    except SourceNotReadToEndError as exc:
        number = ctx.calls[exc.stop.error_id]
        assert number == len(ctx.calls) - 1
        assert (exc.last_row is None) == (config["on_validation_failure"] == "discard")
        last = None if exc.last_row is None else ctx.delivery(exc.last_row, last=True)
        if last is not None:
            assert last["association"] == number
        ctx.events.append(
            {
                "kind": "stop",
                "reason": exc.stop.reason,
                "number": number,
                "last": last,
                "contract": _checkpoint(source.get_schema_contract()),
                **_resolution(source),
            }
        )
    finally:
        source.close()
    ctx.read_back(factory)
    return ctx.events, ctx.probes


def _prefix(full: Trace, cut: int) -> Trace:
    count = 0
    for index, event in enumerate(full):
        if event["kind"] == "yield":
            count += 1
            if count == cut:
                return [*full[: index + 1], {"kind": "closed"}]
    return full


def _worker(folder: Path, seed: int) -> None:
    from elspeth.engine.orchestrator.bootstrap import prepare_for_run

    _check_imports()
    assert os.environ["PYTHONHASHSEED"] == str(seed)
    prepare_for_run()
    cases = json.loads((folder / "cases.json").read_text())
    with LandscapeDB.in_memory() as db:
        factory = make_factory(db)
        for cut in _CUTS if seed == 5 else (0,):
            with (folder / f"{seed}-{cut}.jsonl").open("x") as stream:
                completed = 0
                for name, case in cases.items():
                    try:
                        events, probes = _read(factory, name, case, cut)
                    except AssertionError as exc:
                        exc.add_note(name)
                        raise
                    print(json.dumps([name, events, probes]), file=stream)
                    completed += 1
                print(json.dumps({"completed": completed}), file=stream)
        if seed == 1:
            name = "json | elements | observed | bad"
            changed, _ = _read(factory, name, cases[name], 0, change_error=True)
            (folder / "changed.json").write_text(json.dumps(changed))


def _manifest(names: set[str], entries: list, end: dict) -> Readings:
    found = {name: (events, probes) for name, events, probes in entries}
    if len(found) != len(entries):
        raise AssertionError("duplicate case")
    if names != found.keys():
        raise AssertionError("case membership", names ^ found.keys())
    if end != {"completed": len(entries)}:
        raise AssertionError("completion count")
    for name, (events, _) in found.items():
        assert events and events[-1]["kind"] in ("closed", "end", "refused", "stop"), name
        assert all(event["kind"] in ("yield", "call") for event in events[:-1]), name
    return found


def _results(folder: Path, seed: int, cut: int, names: set[str]) -> Readings:
    with (folder / f"{seed}-{cut}.jsonl").open() as stream:
        entries = [json.loads(line) for line in stream]
    end = entries.pop()
    return _manifest(names, entries, end)


def _compare(expected: Trace, actual: Trace) -> None:
    if len(expected) != len(actual):
        raise AssertionError("length", len(expected), len(actual))
    for index, (left, right) in enumerate(zip(expected, actual, strict=True)):
        if left != right:
            fields = (left.keys() ^ right.keys()) | {key for key in left.keys() & right.keys() if left[key] != right[key]}
            raise AssertionError("event", index, fields, left, right)


def _compare_reading(full: Trace, actual: Trace, cut: int) -> None:
    _compare(_prefix(full, cut) if cut else full, actual)


def _totals(readings: Readings, names: set[str]) -> Counter:
    totals = Counter(dict.fromkeys(("yield", "quarantine", "call", "end", "stop", "last", "refused", "closed"), 0))
    totals["cases"] = len(names)
    for name in names:
        events, _ = readings[name]
        for event in events:
            totals[event["kind"]] += 1
            if event["kind"] == "yield":
                totals["quarantine"] += event["quarantine"]
            if event["kind"] == "stop":
                totals["last"] += event["last"] is not None
    return totals


def _check_examples(full: Readings) -> None:
    def example(label: str) -> Trace:
        return full[label + " | observed | bad"][0]

    def kinds(label: str) -> list[str]:
        return [event["kind"] for event in example(label)]

    for label in ("duplicate", "NaN", "missing key", "scalar key", "list root"):
        assert kinds("json | " + label) == ["call", "stop"]
    assert kinds("json | elements") == ["yield", "call", "yield", "call", "yield", "yield", "end"]
    assert [event["quarantine"] for event in example("json | elements") if event["kind"] == "yield"] == [False, True, True, False]
    assert [event["position"] for event in full["json | elements | observed | discard"][0] if event["kind"] == "yield"] == [0, 3]
    assert kinds("json | document") == ["call", "yield", "end"]
    for label in ("upper", "override", "inferred", "valid key"):
        assert kinds("json | " + label) == ["yield", "yield", "end"]
    assert [event["position"] for event in example("json | inferred")[:-1]] == [0, 2]
    assert kinds("csv | delimiter") == ["yield", "end"]
    for n in (1, 2):
        label = f"csv | skip {n}"
        assert kinds(label) == ["call", "end"]
        decision = example(label)[0]
        assert decision["destination"] == "bad"
        payload = json.loads(decision["row_data_json"])
        assert payload["skip_rows"] == n
        assert ("rows_skipped" in payload) == (n == 2)
    assert kinds("text | tail") == ["yield", "call", "call", "stop"]
    for strip, skip in product((True, False), repeat=2):
        events = example(f"text | spaces {strip} {skip}")
        blanks = int(skip) * (1 + int(strip))
        expected = ["a" if strip else " a ", "" if strip else " \t ", "", "b"]
        rows = [event["value"] for event in events if event["kind"] == "yield"]
        assert rows == [_typed({"item": value}) for value in expected if value or not skip]
        calls = [event for event in events if event["kind"] == "call"]
        assert len(calls) == int(skip)
        if skip:
            assert calls[0]["destination"] == "discard"
            assert json.loads(calls[0]["row_data_json"])["__skipped_blank_lines__"] == blanks


def _only(expected: Trace, actual: Trace, field: str) -> None:
    """The normal comparison must fail. Omitting just this field must make it pass."""
    with pytest.raises(AssertionError) as error:
        _compare_reading(expected, actual, 0)
    assert error.value.args[0] == "event"
    assert error.value.args[2] == {field}

    def omit(events: Trace) -> Trace:
        return [{key: value for key, value in event.items() if key != field} for event in events]

    _compare_reading(omit(expected), omit(actual), 0)


def _check_mutations(full: Readings, changed_error: Trace) -> None:
    plain = full["csv | plain | fixed | bad"][0]
    elements = full["json | elements | observed | bad"][0]
    stop = full["json | duplicate | observed | bad"][0]
    rejected = full["csv | rejected headers | fixed | bad"][0]
    _only(elements, changed_error, "error")
    assert elements[1]["row_hash"] == elements[3]["row_hash"]
    assert elements[1]["row_data_json"] == elements[3]["row_data_json"]
    assert elements[2]["association"] == 0 and elements[4]["association"] == 1
    swapped = list(elements)
    swapped[2] = elements[2] | {"association": 1}
    swapped[4] = elements[4] | {"association": 0}
    _only(elements, swapped, "association")

    def change(event: Event, field: str, value: Any) -> None:
        assert field in event
        _only([event], [event | {field: value}], field)

    discarded = full["json refused lists | original | observed | discard"][0]
    assert [event["kind"] for event in discarded] == ["call", "call", "yield", "end"]
    assert all(call["destination"] == "discard" for call in discarded[:2])
    assert discarded[0]["raw"] == _typed([{"b": 5, "a": 1}])
    for label in ("reordered", "float"):
        variant = full[f"json refused lists | {label} | observed | discard"][0]
        _only(discarded, variant, "raw")

    delivered = full["json refused lists | original | observed | bad"][0]
    assert [event["kind"] for event in delivered] == ["call", "yield", "call", "yield", "yield", "end"]
    oversized = delivered[3]
    assert oversized["value"] == _typed([10**200])
    assert oversized["prepared"] == _typed([None])
    (substitution,) = oversized["substitutions"]
    assert substitution["path"] == "/0" and substitution["repr"]
    change(oversized, "substitutions", [substitution | {"repr": "changed"}])
    change(oversized, "prepared", oversized["value"])
    assert "first_contract" not in delivered[1] and "first_contract" not in oversized
    assert delivered[4]["first_contract"] is not None
    change(delivered[4], "first_contract", None)

    first = plain[0]
    assert first["contract"] and first["names"] and len(first["names"]) > 1
    change(first, "names", first["names"][::-1])
    row = {"id": 0, "name": "n0", "amount": 0}
    assert first["value"] == _typed(row)
    change(first, "value", _typed(dict(reversed(row.items()))))
    change(first, "normalization", "changed")
    change(first, "position", 1)
    change(first, "contract", None)
    change(plain[-1], "contract", None)
    assert rejected[1]["quarantine"] and rejected[1]["header"] is not None
    change(rejected[1], "header", None)
    change(elements[2], "quarantine", False)
    change(elements[2], "message", "changed")
    change(elements[2], "destination", "other")
    for field in (
        "row_hash",
        "row_data_json",
        "error",
        "schema_mode",
        "destination",
        "violation_type",
        "original_field_name",
        "normalized_field_name",
        "expected_type",
        "actual_type",
    ):
        change(elements[1], field, "changed")
    change(stop[-1], "reason", "changed")
    change(stop[-1], "number", 1)
    change(stop[-1], "last", None)
    change(stop[-1], "last", stop[-1]["last"] | {"position": 12})

    # Exchange the payloads without changing their positions or contracts.
    exchanged = [first | {"value": plain[1]["value"]}, plain[1] | {"value": first["value"]}]
    _only(plain[:2], exchanged, "value")
    reordered_rows = [plain[2], plain[1]]
    with pytest.raises(AssertionError) as reordered:
        _compare_reading(plain[1:3], reordered_rows, 0)
    assert reordered.value.args[:3] == ("event", 0, {"position", "value"})
    _compare_reading(plain[1:3], sorted(reordered_rows, key=lambda event: event["position"]), 0)
    assert elements[0]["value"] == _typed({"id": 1})
    for value in (True, 1.0, "1"):
        change(elements[0], "value", _typed({"id": value}))
    nested = full["json | numbers | observed | bad"][0][0]
    assert nested["value"] == _typed({"id": 1, "values": [5, 5.0, True, "1", {"b": 2, "a": 1}]})
    change(nested, "value", _typed({"id": 1, "values": [5, 5.0, True, "1", {"a": 1, "b": 2}]}))

    entries = [(name, *reading) for name, reading in full.items()]
    for damaged, count, reason in (
        (entries[:-1], len(entries) - 1, "case membership"),
        ([*entries, entries[0]], len(entries) + 1, "duplicate case"),
        (entries, len(entries) - 1, "completion count"),
    ):
        with pytest.raises(AssertionError) as error:
            _manifest(set(full), damaged, {"completed": count})
        assert error.value.args[0] == reason


def _probe(reading: tuple[Trace, Probes], field: str) -> Trace:
    events, probes = reading
    result = list(events)
    for index, key, value in probes:
        if key == field:
            result[index] = events[index] | {key: value}
    return result


def _compare_table(full: Readings, other: Readings, seed: int, cut: int, original: set[str]) -> None:
    differences = {}
    for name, (events, _) in full.items():
        try:
            _compare_reading(events, other[name][0], cut)
        except AssertionError as exc:
            differences[name] = exc
    if differences:
        name = next(iter(differences))
        raise AssertionError(name, seed, cut, list(differences)) from differences[name]
    print(f"seed={seed} cut={cut} differences={len(differences)}")
    if cut:
        return
    for field in ("value", "error"):
        detected = []
        for name, reading in other.items():
            a, b = _probe(full[name], field), _probe(reading, field)
            if a != b:
                _only(a, b, field)
                detected.append(name)
        print(f"seed={seed} control={field} original={len(original.intersection(detected))} total={len(detected)}", detected)
        if field == "value":
            assert detected
        # Addresses can coincide across interpreters. The address-bearing view must
        # still differ from the unmodified audit text wherever a call was recorded.
        else:
            for events, probes in other.values():
                if any(event["kind"] == "call" for event in events):
                    _only(events, _probe((events, probes), "error"), "error")


def _check_short_cuts(full: Readings, readings: Readings, original: set[str]) -> None:
    name = "csv | first good row late | observed | discard"
    events, probes = readings[name]
    assert not probes and [event["kind"] for event in events[-2:]] == ["yield", "closed"]
    for short in (events[:-1], [*events[:-2], events[-1]], [], [events[-1]]):
        with pytest.raises(AssertionError) as error:
            _compare_table(full, readings | {name: (short, probes)}, 5, 1, original)
        assert error.value.args == (name, 5, 1, [name])
        cause = error.value.__cause__
        assert isinstance(cause, AssertionError) and cause.args == ("length", len(events), len(short))


def test_complete_and_interrupted_readings(tmp_path: Path) -> None:
    _check_imports()
    cases, original = _inputs(tmp_path)
    assert cases.keys() >= _REFUSALS
    assert set(_READERS) == {plugin for name, (plugin, _) in cases.items() if name not in _REFUSALS}
    (tmp_path / "cases.json").write_text(json.dumps(cases))
    roots = (_ROOT, _ROOT / "src", _ROOT / "elspeth-lints/src")
    for seed in (1, 2, 77, 5):
        env = {
            **os.environ,
            "PYTHONHASHSEED": str(seed),
            "PYTHONPATH": os.pathsep.join(map(str, roots)),
            "LITELLM_LOCAL_MODEL_COST_MAP": "True",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        subprocess.run([sys.executable, str(Path(__file__).resolve()), str(tmp_path), str(seed)], cwd=tmp_path, env=env, check=True)
        for cut in _CUTS if seed == 5 else (0,):
            readings = _results(tmp_path, seed, cut, set(cases))
            totals = _totals(readings, original)
            additional = _totals(readings, set(cases) - original)
            print(f"seed={seed} cut={cut} total={len(cases)} original={totals} additional={additional}")
            assert additional["refused"] == len(_REFUSALS)
            if seed == 1:
                full = readings
                assert (totals["yield"], totals["quarantine"], totals["call"], totals["stop"]) == (13080, 2256, 4572, 54)
                _check_examples(full)
                _check_mutations(full, json.loads((tmp_path / "changed.json").read_text()))
            else:
                _compare_table(full, readings, seed, cut, original)
                if cut == 1:
                    _check_short_cuts(full, readings, original)


def _classify(sources: list, classified: dict) -> None:
    actual = {(cls.name, cls) for cls in sources if cls.determinism is Determinism.IO_READ}
    if actual != set(classified.items()):
        raise AssertionError(actual ^ set(classified.items()))


def test_file_reader_classification() -> None:
    from elspeth.plugins.infrastructure.discovery import create_dynamic_hookimpl
    from elspeth.plugins.sources.aws_s3_source import AWSS3Source
    from elspeth.plugins.sources.azure_blob_source import AzureBlobSource
    from elspeth.plugins.sources.blob_rows import BlobRowsSource
    from elspeth.plugins.sources.null_source import NullSource

    _check_imports()
    manager = PluginManager()
    manager.register_builtin_plugins()
    sources = manager.get_sources()
    deferred = {"aws_s3": AWSS3Source, "azure_blob": AzureBlobSource, "blob_rows": BlobRowsSource}
    classified = _READERS | deferred
    assert NullSource in sources and NullSource.determinism is not Determinism.IO_READ
    _classify(sources, classified)
    _classify([cls for cls in sources if cls is not NullSource], classified)

    class AnotherReader(CSVSource):
        name = "another_reader"
        determinism = Determinism.IO_READ

    with pytest.raises(AssertionError) as missing:
        _classify(sources, {key: cls for key, cls in classified.items() if key != "csv"})
    assert missing.value.args == ({("csv", CSVSource)},)
    manager.register(create_dynamic_hookimpl([AnotherReader], "elspeth_get_source"))
    with pytest.raises(AssertionError) as added:
        _classify(manager.get_sources(), classified)
    assert added.value.args == ({("another_reader", AnotherReader)},)
    _classify(manager.get_sources(), classified | {"another_reader": AnotherReader})


if __name__ == "__main__":
    _worker(Path(sys.argv[1]), int(sys.argv[2]))
