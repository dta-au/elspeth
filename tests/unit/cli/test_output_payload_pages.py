"""A real run whose output rows are payloads that no earlier record of the run has registered."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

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
    assert len((base / "output.jsonl").read_text().splitlines()) == ROWS
    members = _sql(url, "SELECT effect_id, payload_hash FROM sink_effect_members")
    written = {digest for _, digest in members}
    assert len(members) == ROWS and len(written) == distinct
    # The case is real only if the whole output is one write and its content is new to the run.
    assert len({effect for effect, _ in members}) == 1
    assert not written & {digest for (digest,) in _sql(url, "SELECT source_data_ref FROM rows")}
    published = _sql(
        url,
        "SELECT o.sha256 FROM payload_publications p JOIN payload_obligations o ON o.publication_id = p.publication_id "
        "WHERE p.owner_table = 'sink_effect_members'",
    )
    assert len(published) == ROWS and {digest for (digest,) in published} == written
    kept = _sql(
        url,
        "SELECT d.sha256 FROM payload_digests d JOIN payload_claims c ON c.sha256 = d.sha256 AND c.incarnation = d.incarnation "
        "WHERE d.state = 'ACTIVE' AND d.byte_receipt IS NOT NULL AND c.state = 'SEALED'",
    )
    assert written <= {digest for (digest,) in kept}


@pytest.mark.parametrize("distinct", [ROWS, 7], ids=["each row new", "rows repeat new content"])
def test_run_writes_new_output_payloads_sqlite(tmp_path: Path, distinct: int) -> None:
    assert_run_writes_new_output_payloads(tmp_path, f"sqlite:///{tmp_path / 'store' / 'landscape.db'}", distinct=distinct)
