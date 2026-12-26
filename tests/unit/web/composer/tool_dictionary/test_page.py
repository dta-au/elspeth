"""The public tool list follows the live tools and the computed verdicts."""

from __future__ import annotations

import re
from dataclasses import replace

import pytest
from scripts.cicd import composer_tool_page as page

from elspeth.composer_mcp.session_tools import SESSION_TOOL_NAMES
from elspeth.web.composer.tool_dictionary.checker import inventory_records
from elspeth.web.composer.tool_dictionary.records import (
    ClaimRef,
    ComputedInventoryVerdict,
    InventoryRecord,
    InventoryVerdict,
    evaluate_inventory,
)
from elspeth.web.composer.tool_dictionary.yaml_contracts import FindingBasis
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars
from tests.unit.web.composer.tool_dictionary.test_step1a import ROOT, _assessments, _entries

type _Inventory = tuple[tuple[InventoryRecord, ...], tuple[ComputedInventoryVerdict, ...]]


@pytest.fixture(scope="module")
def inventory() -> _Inventory:
    records = inventory_records(snapshot_live_registrars(), _entries())
    proofs = {assessment.tool: assessment for assessment in _assessments()}
    return records, tuple(evaluate_inventory(record, proofs.get(record.tool)) for record in records)


def _row(block: str, name: str) -> str:
    (row,) = [line for line in block.splitlines() if line.startswith(f"| `{name}` |") and line.count(" | ") == 4]
    return row


def test_public_page_lists_every_live_tool_and_all_its_arguments(inventory: _Inventory) -> None:
    text = (ROOT / page.PAGE_PATH).read_text(encoding="utf-8")
    block = text[text.index(page.BEGIN) : text.index(page.END) + len(page.END)]
    assert page.render_block(*inventory, page.open_questions(_entries())) == block
    definitions = page.live_tool_definitions()
    assert definitions.keys() == snapshot_live_registrars().universe and len(definitions) == 55
    for name, definition in definitions.items():
        assert _row(block, name)
        section = block.split(f"**`{name}`**", 1)[1].split("\n**`", 1)[0]
        properties = definition["parameters"].get("properties", {})
        assert isinstance(properties, dict)
        assert re.findall(r"^\| `([^`]+)` \|", section, re.M) == list(properties)
    assert not _find(block, "no_such_tool")


def _find(block: str, name: str) -> list[str]:
    return [line for line in block.splitlines() if f"`{name}`" in line]


def test_the_page_takes_the_effect_of_a_session_tool_from_its_declaration(inventory: _Inventory) -> None:
    block = page.render_block(*inventory, {})
    effects = {name: _row(block, name).split(" | ")[2] for name in SESSION_TOOL_NAMES}
    assert effects == {
        "new_session": "Changes saved sessions and the draft",
        "save_session": "Changes saved sessions",
        "load_session": "Changes the draft",
        "list_sessions": "Reads",
        "delete_session": "Changes saved sessions",
        "generate_yaml": "Reads",
    }
    assert "| Tool | First sentence of what a model is told | Effect |" in block


def test_a_tool_cannot_be_missing_from_the_page(inventory: _Inventory) -> None:
    records, verdicts = inventory
    with pytest.raises(ValueError, match=rf"tools and definitions differ.*{records[0].tool.value}"):
        page.render_block(records[1:], verdicts[1:], {})
    with pytest.raises(ValueError, match="verdicts and tools differ"):
        page.render_block(records, verdicts[::-1], {})


def test_the_page_names_an_open_question_and_why_a_rule_was_taken_back(inventory: _Inventory) -> None:
    records, verdicts = inventory
    name = "get_expression_grammar"
    index = next(i for i, record in enumerate(records) if record.tool.value == name)
    first, second = (ClaimRef(records[index].tool, claim_id) for claim_id in ("effects.open", "result.open"))
    verdict = replace(evaluate_inventory(records[index], None), outstanding=(first, second))
    changed = (*verdicts[:index], verdict, *verdicts[index + 1 :])
    questions = {first: FindingBasis("What does it change?", "A run changed a file."), second: FindingBasis("What does it return?")}
    block = page.render_block(records, changed, questions)
    assert "Not yet verified: 2 open questions, below" in _row(block, name)
    assert f"- `{name}`, `effects.open`: What does it change? An earlier rule was taken back: A run changed a file.\n" in block
    assert f"- `{name}`, `result.open`: What does it return?\n" in block
    assert "open question" not in page.render_block(records, verdicts, {})
    with pytest.raises(ValueError, match="belongs to no tool that owes it"):
        page.render_block(records, verdicts, questions)


def test_the_page_says_what_the_proof_says(inventory: _Inventory) -> None:
    records, verdicts = inventory
    name = "get_expression_grammar"
    index = next(i for i, record in enumerate(records) if record.tool.value == name)

    def row(verdict: ComputedInventoryVerdict) -> str:
        return _row(page.render_block(records, (*verdicts[:index], verdict, *verdicts[index + 1 :]), {}), name)

    base = evaluate_inventory(records[index], None)
    assert "Verified: one argument contract on 7 paths, with the shared difference below" in _row(
        page.render_block(records, verdicts, {}), name
    )
    assert "1 of them has a verified contract" in page.render_block(records, verdicts, {})
    none = tuple(evaluate_inventory(record, None) for record in records)
    assert "0 of them have a verified contract" in page.render_block(records, none, {})
    assert "Not yet verified: its rules are not reviewed" in _row(page.render_block(records, none, {}), "set_metadata")
    rules = tuple(ClaimRef(base.tool, f"rule.{number}") for number in range(3))
    assert "Not yet verified: 3 rules not fully shown" in row(replace(base, outstanding=rules))
    verified = replace(base, verdict=InventoryVerdict.VERIFIED, outstanding=())
    assert row(verified).endswith("| Verified: one argument contract on 7 paths |")
    assert "with the shared difference below" in row(replace(verified, shared_exception=True))
    divergent = row(replace(base, verdict=InventoryVerdict.DIVERGENT))
    assert "Known difference from its rule" in divergent and "erified" not in divergent


def test_the_block_replaces_only_what_is_between_its_markers() -> None:
    text = f"before\n{page.BEGIN}\nold\n{page.END}\nafter\n"
    block = f"{page.BEGIN}\nnew\n{page.END}"
    assert page.with_block(text, block) == f"before\n{block}\nafter\n"
    for broken in ("before\nafter\n", text + text, f"{page.END}\n{page.BEGIN}\n"):
        with pytest.raises(ValueError, match="between its two markers"):
            page.with_block(broken, block)
