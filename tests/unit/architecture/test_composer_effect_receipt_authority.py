"""The receipt foundation admits one connection-bound insert authority and one settling-update authority."""

from pathlib import Path

from tests.unit.architecture.test_session_db_mutation_authority import (
    _REVIEWED_WRITERS,
    _repo_root,
    inventory_drift,
    scan_production_writers,
)

_RECEIPT_TABLE = "composer_tool_effect_receipts"
_SOURCE = "src/elspeth/web/sessions/composer_effect_receipts.py"


def test_receipt_insert_is_bound_to_the_reviewed_authority() -> None:
    root = _repo_root()
    live = scan_production_writers([root / _SOURCE], anchor=root)
    reviewed = [site for site in _REVIEWED_WRITERS if site.table == _RECEIPT_TABLE]

    assert len(live) == 2, live
    assert {(writer.table, writer.operation, writer.symbol, writer.authority) for writer in live} == {
        (_RECEIPT_TABLE, "insert", "insert_composer_effect_receipt", "SessionBlobMutationAuthority"),
        (_RECEIPT_TABLE, "update", "_settle_receipt", "SessionComposerMutationAuthority"),
    }
    assert all(writer.connection_escape is False for writer in live)
    assert inventory_drift(live, reviewed) == ([], [])


def test_receipt_inventory_detects_a_planted_alternate_writer(tmp_path: Path) -> None:
    source = tmp_path / _SOURCE
    source.parent.mkdir(parents=True)
    source.write_text(
        (_repo_root() / _SOURCE).read_text()
        + "\n\ndef alternate_writer(conn):\n    conn.execute(insert(composer_tool_effect_receipts_table))\n",
        encoding="utf-8",
    )
    live = scan_production_writers([source], anchor=tmp_path)
    reviewed = [site for site in _REVIEWED_WRITERS if site.table == _RECEIPT_TABLE]

    unexpected, stale = inventory_drift(live, reviewed)
    (alternate,) = unexpected
    assert (alternate.symbol, alternate.table, alternate.operation) == ("alternate_writer", _RECEIPT_TABLE, "insert")
    assert alternate.authority is None
    assert stale == []
