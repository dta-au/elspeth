"""A real run whose output rows are payloads that no earlier record of the run has registered."""

from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path

import pytest
import yaml

from elspeth.core.canonical import canonical_json, stable_hash
from tests.unit.cli.test_reconcile_payloads_run import _cli, _deploy, _output, _sql

# More than two pages of an output write.
ROWS = 205


def assert_run_writes_new_output_payloads(tmp_path: Path, url: str, *, distinct: int) -> None:
    """The transform changes every row, so that the output write is the first record of its content."""
    base = tmp_path / "store"
    settings, env = _deploy(base, url)
    config = yaml.safe_load(settings.read_text())
    (source,) = config["sources"].values()
    output = source["on_success"]
    source["on_success"] = "changed"
    config["transforms"] = [
        {
            "name": "change",
            "plugin": "value_transform",
            "input": "changed",
            "on_success": output,
            "on_error": "discard",
            "options": {
                "schema": {"mode": "observed"},
                "operations": [
                    {"target": "id", "expression": "'any'"},
                    {"target": "name", "expression": "row['name'] + ' changed'"},
                ],
            },
        }
    ]
    settings.write_text(yaml.safe_dump(config))
    (base / "data.csv").write_text("id,name\n" + "".join(f"{index},name {index % distinct}\n" for index in range(ROWS)))
    ended = _cli(base, env, "run", "--managed", "run", "--execute", "--settings", str(settings))
    assert ended.returncode == 0, _output(base, "run")
    expected = [{"id": "any", "name": f"name {i % distinct} changed"} for i in range(ROWS)]
    assert [json.loads(line) for line in (base / "output.jsonl").read_text().splitlines()] == expected
    ((run_id, namespace, status),) = _sql(url, "SELECT run_id, payload_namespace, status FROM runs")
    assert status == "completed"
    members = _sql(url, "SELECT effect_id, payload_hash FROM sink_effect_members ORDER BY ordinal")
    assert [digest for _, digest in members] == [stable_hash(row) for row in expected]
    written = {digest for _, digest in members}
    assert len(members) == ROWS and len(written) == distinct
    # The case is real only if the whole output is one write and its content is new to the run.
    assert len({effect for effect, _ in members}) == 1
    assert not written & {digest for (digest,) in _sql(url, "SELECT source_data_ref FROM rows")}
    published = _sql(url, "SELECT namespace, owner_kind, owner_id, purpose, site, digest FROM payload_uses")
    assert {use for use in published if use[-1] in written} == {
        (
            namespace,
            "RUN",
            run_id,
            "CONTENT",
            stable_hash((run_id, "sink_effect_members", canonical_json((effect, i)))) + stable_hash("payload_hash"),
            stable_hash(row),
        )
        for i, ((effect, _), row) in enumerate(zip(members, expected, strict=True))
    }
    for digest in written:
        assert isinstance(digest, str)
        assert sha256((base / "payloads" / digest[:2] / digest).read_bytes()).hexdigest() == digest


@pytest.mark.parametrize("distinct", [ROWS, 7], ids=["each row new", "rows repeat new content"])
def test_run_writes_new_output_payloads_sqlite(tmp_path: Path, distinct: int) -> None:
    assert_run_writes_new_output_payloads(tmp_path, f"sqlite:///{tmp_path / 'store' / 'landscape.db'}", distinct=distinct)
