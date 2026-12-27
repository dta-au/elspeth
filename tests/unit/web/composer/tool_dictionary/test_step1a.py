from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.web.composer.pipeline_planner import planner_terminal_tool_definition
from elspeth.web.composer.tools._dispatch import get_tool_definitions
from elspeth.web.composer.tools._registry import _REGISTERED_TOOLS
from tests.unit.web.composer.tool_dictionary.snapshot import (
    _not_strict,
    snapshot_live_registrars,
)
from tests.unit.web.composer.tool_dictionary.surfaces import (
    Carrier,
    EntryPath,
    eligibility_for,
)


def test_live_universe() -> None:
    snapshot = snapshot_live_registrars()
    assert "set_metadata" in snapshot.universe
    assert "no_such_tool" not in snapshot.universe
    assert len(snapshot.web_none) == len(snapshot.web_strict) == 48
    assert len(snapshot.planner_none) == len(snapshot.planner_strict) == 23
    assert len(snapshot.universe) == 55
    assert len(eligibility_for(snapshot, "get_audit_info").members) == 7


def test_strict_form_exclusions() -> None:
    terminal = planner_terminal_tool_definition(dialect=ToolContractDialect.OPENAI_STRICT)["function"]
    stated = dict(_not_strict([*get_tool_definitions(), terminal]))
    pipeline = (
        "/properties/nodes/items/properties/branches",
        "/properties/nodes/items/properties/options",
        "/properties/nodes/items/properties/routes",
        "/properties/outputs/items/properties/options",
        "/properties/source/properties/options",
        "/properties/sources",
        "/properties/sources/additionalProperties/properties/options",
    )
    assert stated == {
        "change_substring": ("/properties/target",),
        "emit_pipeline_proposal": tuple("/properties/pipeline" + path for path in pipeline),
        "patch_node_options": ("/properties/patch",),
        "patch_output_options": ("/properties/patch",),
        "patch_source_options": ("/properties/patch",),
        "set_output": ("/properties/options",),
        "set_pipeline": pipeline,
        "set_source": ("/properties/options",),
        "set_source_from_blob": ("/properties/options",),
        "set_source_from_blobs": ("/properties/options",),
        "splice_transform": ("/properties/node/properties/options",),
        "upsert_node": ("/properties/branches", "/properties/options", "/properties/routes"),
    }


def test_surface_drift() -> None:
    snapshot = snapshot_live_registrars()
    snapshot.origins()
    for field, names in {
        "web_none": snapshot.web_none,
        "web_strict": snapshot.web_strict,
        "planner_none": snapshot.planner_none,
        "planner_strict": snapshot.planner_strict,
        "mcp": snapshot.mcp,
        "discovery": snapshot.discovery,
        "proposal": snapshot.proposal,
    }.items():
        foreign = "request_advisor_hint" if field == "mcp" else "foreign_tool"
        for drift in (names[1:], (*names, foreign), (*names, names[0]), names[::-1], (foreign, *names[1:])):
            changed: dict[str, Any] = {field: drift}
            with pytest.raises(ValueError, match=field):
                replace(snapshot, **changed).origins()


def test_declared_kinds_follow_tool_identity_when_the_offer_is_reordered() -> None:
    snapshot = snapshot_live_registrars()
    reordered = replace(snapshot, declared=tuple(reversed(snapshot.declared)))
    reordered.origins()
    actual = dict(reordered.declared_kinds)
    assert actual == {tool.name: tool.kind for tool in _REGISTERED_TOOLS}


@pytest.mark.parametrize("change", ("drop-first-kind", "extra-kind", "duplicate", "orphan"))
def test_declared_kinds_pair_one_to_one_with_declared_names(change: str) -> None:
    snapshot = snapshot_live_registrars()
    original = snapshot.declared_kinds
    if change == "drop-first-kind":
        kinds = original[1:]
    elif change == "extra-kind":
        kinds = (*original, original[0])
    elif change == "duplicate":
        kinds = (original[1], *original[1:])
    else:
        kinds = (("orphan", original[0][1]), *original[1:])
    with pytest.raises(ValueError, match="declared kinds do not pair one-to-one with declared names"):
        replace(snapshot, declared_kinds=kinds).origins()


def test_entry_path_vocabulary_is_closed() -> None:
    assert EntryPath.DIRECT.value == "direct"


def test_parity_surface_uses_shared_path_and_carrier() -> None:
    from tests.unit.web.composer.tool_parity import ParitySurface

    assert ParitySurface.DIRECT.path is EntryPath.DIRECT
    assert ParitySurface.AUDITED.path is EntryPath.DIRECT
    assert ParitySurface.AUDITED.carrier is Carrier.AUDITED
