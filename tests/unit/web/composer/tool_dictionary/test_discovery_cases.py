"""Standalone discovery controls over real frozen-context calls."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.eligibility import AdmissionMode, Carrier, EntryPath
from elspeth.web.composer.tool_dictionary.owners import ToolId
from tests.unit.web.composer.tool_dictionary.discovery_cases import assert_discovery_meaning, discovery_observation, run_discovery_case
from tests.unit.web.composer.tool_dictionary.observations import REVISION, assert_observed, case_bytes
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars


@pytest.fixture(scope="module")
def live() -> RegistrarSnapshot:
    return snapshot_live_registrars()


@pytest.mark.parametrize(
    ("name", "case", "repair"),
    (
        ("set_metadata", "rename", None),
        ("set_metadata", "extra", None),
        ("inspect_prompt_targets", "multipart", None),
        ("inspect_prompt_targets", "missing", "multipart"),
        ("inspect_prompt_targets", "empty", "multipart"),
        ("inspect_prompt_targets", "malformed", "multipart"),
        ("inspect_prompt_targets", "extra", "multipart"),
        ("get_expression_grammar", "read", None),
        ("get_expression_grammar", "extra", "read"),
        ("get_expression_grammar", "array", "read"),
    ),
)
def test_standalone_discovery(live: RegistrarSnapshot, tmp_path: Path, name: str, case: str, repair: str | None) -> None:
    tool = ToolId(name)
    marker = tmp_path / "existing"
    marker.write_bytes(b"preserve")
    runs = run_discovery_case(live, tool, case, tmp_path)
    assert tuple(run.ref.case_id for run in runs) == ((case,) if repair is None else (case, repair))
    assert_discovery_meaning(runs)
    variant = discovery_observation(runs)
    assert variant.surface.member.path is EntryPath.DISCOVERY
    assert variant.surface.admission is AdmissionMode.ADAPTER and variant.surface.carrier is Carrier.DIRECT
    baseline = case_bytes(tool, case, REVISION, (variant,))
    repeat = discovery_observation(run_discovery_case(live, tool, case, tmp_path))
    assert_observed(baseline, tool, case, REVISION, (repeat,))
    assert list(tmp_path.iterdir()) == [marker] and marker.read_bytes() == b"preserve"
    if repair is not None:
        reversed_calls = replace(variant, steps=variant.steps[::-1])
        with pytest.raises(AssertionError, match="observation differs"):
            assert_observed(baseline, tool, case, REVISION, (reversed_calls,))


def test_repeated_discovery_call_reaches_the_tool_again(live: RegistrarSnapshot, tmp_path: Path) -> None:
    first, second = run_discovery_case(live, ToolId("get_expression_grammar"), "repeat", tmp_path)
    assert_discovery_meaning((first, second))
    with pytest.raises(AssertionError):
        assert_discovery_meaning((first, replace(second, binding_reached=False)))


def test_rebaselining_cannot_admit_excluded_mutation(live: RegistrarSnapshot, tmp_path: Path) -> None:
    tool = ToolId("set_metadata")
    (run,) = run_discovery_case(live, tool, "rename", tmp_path)
    assert_discovery_meaning((run,))
    changed = replace(run, binding_reached=True, admitted=run.received, meaningful_fields=("name",))
    variant = discovery_observation((changed,))
    rewritten = case_bytes(tool, "rename", REVISION, (variant,))
    assert rewritten != case_bytes(tool, "rename", REVISION, (discovery_observation((run,)),))
    assert_observed(rewritten, tool, "rename", REVISION, (variant,))
    with pytest.raises(AssertionError):
        assert_discovery_meaning((changed,))
