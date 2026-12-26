"""G4 controls over imported registrars and reviewed inventory inputs."""

from __future__ import annotations

import ast
from dataclasses import replace
from datetime import date
from functools import cache
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
import yaml
from scripts.cicd.composer_tool_page import paths_out_of_reach

from elspeth.web.composer.tool_dictionary.checker import BacklogMismatch, check_backlog_members, check_inventory
from elspeth.web.composer.tool_dictionary.eligibility import Carrier, EntryPath
from elspeth.web.composer.tool_dictionary.owners import (
    FactKind,
    FactOwner,
    NestedAstOwner,
    PythonOwnerRef,
    SymbolRef,
    ToolId,
    YamlOwnerRef,
    mcp_session_parser_ref,
    resolve_owner,
)
from elspeth.web.composer.tool_dictionary.records import (
    FloorAssessment,
    InventoryVerdict,
    SchemaDocument,
    evaluate_inventory,
    mcp_session_arguments_record,
)
from elspeth.web.composer.tool_dictionary.yaml_contracts import (
    PATH_CLAIMS,
    Backlog,
    BacklogMember,
    Basis,
    EntryDocument,
    FindingBasis,
    ImplementationBasis,
    InventoryClaim,
    OutOfReach,
    ReviewedClaim,
    RulingBasis,
    parse_backlog,
    parse_entry,
    parse_entry_text,
    parse_shared,
)
from elspeth.web.composer.tools._registry import _REGISTERED_TOOLS
from tests.unit.web.composer.tool_dictionary.binder import assess_entries
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars

ROOT = Path(__file__).resolve().parents[5]
ENTRIES = ROOT / "config/cicd/composer-tool-contracts"
BACKLOG = ROOT / "config/cicd/composer-tool-contract-backlog.yaml"


def _entries() -> tuple[EntryDocument, ...]:
    return tuple(parse_entry(path) for path in sorted(ENTRIES.glob("*.yaml")) if path.name != "shared.yaml")


@cache
def _assessments() -> tuple[FloorAssessment, ...]:
    """The proofs that the approved files give today. Without them every reviewed claim is owed."""
    return assess_entries(ROOT, snapshot_live_registrars(), _entries(), parse_shared(ENTRIES / "shared.yaml"))


def test_live_universe_and_inventory() -> None:
    snapshot = snapshot_live_registrars()
    assert "set_metadata" in snapshot.universe
    assert "no_such_tool" not in snapshot.universe
    assert len(snapshot.web_none) == len(snapshot.web_strict) == 48
    assert len(snapshot.planner_none) == len(snapshot.planner_strict) == 23
    entries = _entries()
    backlog = parse_backlog(BACKLOG)
    records = check_inventory(snapshot, entries, backlog, _assessments())
    assert len(records) == 55
    assert {record.tool.value for record in records} == snapshot.universe
    proofs = {assessment.tool: assessment for assessment in _assessments()}
    verdicts = {record.tool: evaluate_inventory(record, proofs.get(record.tool)).verdict for record in records}
    # The proof decides which tools are verified. This list only makes a lost or a new one visible here.
    assert {tool.value for tool, verdict in verdicts.items() if verdict is InventoryVerdict.VERIFIED} == {"get_expression_grammar"}
    assert InventoryVerdict.DIVERGENT not in verdicts.values()
    audit = next(record for record in records if record.tool.value == "get_audit_info")
    assert len(audit.members) == 7
    shared = parse_shared(ENTRIES / "shared.yaml").claims
    assert [claim.id for claim in shared if claim.applies not in PATH_CLAIMS] == ["framing.q1b_i"]


@pytest.mark.parametrize("family", ("declared", "async_names", "mcp", "planner"))
def test_g4_register_without_entry(family: str) -> None:
    snapshot = snapshot_live_registrars()
    members = {
        "declared": snapshot.declared,
        "async_names": snapshot.async_names,
        "mcp": snapshot.mcp,
        "planner": snapshot.planner,
    }[family]
    if family == "declared":
        # A declared registration always carries its kind; the pair is registered together.
        changed = replace(
            snapshot,
            declared=(*members, "synthetic_tool"),
            declared_kinds=(*snapshot.declared_kinds, ("synthetic_tool", snapshot.declared_kinds[0][1])),
        )
    elif family == "async_names":
        changed = replace(snapshot, async_names=(*members, "synthetic_tool"))
    elif family == "mcp":
        changed = replace(snapshot, mcp=(*members, "synthetic_tool"))
    else:
        changed = replace(snapshot, planner=(*members, "synthetic_tool"))
    with pytest.raises(ValueError, match=r"missing entries.*synthetic_tool"):
        check_inventory(changed, _entries(), parse_backlog(BACKLOG))


def test_g4_remove_entry() -> None:
    entries = tuple(entry for entry in _entries() if entry.namespace.value != "set_metadata")
    with pytest.raises(ValueError, match=r"missing entries.*set_metadata"):
        check_inventory(snapshot_live_registrars(), entries, parse_backlog(BACKLOG))


def test_g4_orphan_entry() -> None:
    entries = (*_entries(), EntryDocument(ToolId("synthetic_tool"), (InventoryClaim("qualification.complete", "reviewed"),)))
    with pytest.raises(ValueError, match=r"orphan entries.*synthetic_tool"):
        check_inventory(snapshot_live_registrars(), entries, parse_backlog(BACKLOG))


# Written out by hand. The strict form cannot describe an object with open keys, so that these tools go without it.
_NOT_STRICT = {
    "change_substring",
    "emit_pipeline_proposal",
    "patch_node_options",
    "patch_output_options",
    "patch_source_options",
    "set_output",
    "set_pipeline",
    "set_source",
    "set_source_from_blob",
    "set_source_from_blobs",
    "splice_transform",
    "upsert_node",
}


def test_the_claim_files_say_which_tools_have_no_strict_form_and_why() -> None:
    stated = {entry.namespace.value: entry.not_strict_because_open for entry in _entries() if entry.not_strict_because_open}
    assert stated.keys() == _NOT_STRICT
    assert stated["set_source"] == ("/properties/options",)
    assert stated["upsert_node"] == ("/properties/branches", "/properties/options", "/properties/routes")
    assert stated == dict(snapshot_live_registrars().not_strict)


@pytest.mark.parametrize("change", ["file-silent", "file-wrong", "file-too-much", "tool-lost-it", "tool-got-it", "tool-other-reason"])
def test_a_tool_cannot_change_its_strict_form_in_silence(change: str) -> None:
    """File and tool have to say the same, whichever of the two moved."""
    snapshot, entries = snapshot_live_registrars(), _entries()
    live = dict(snapshot.not_strict)
    moved: dict[str, tuple[str, ...]] = {}
    match change:
        case "file-silent":
            name, moved = "set_source", {"set_source": ()}
        case "file-wrong":
            name, moved = "set_source", {"set_source": ("/properties/plugin",)}
        case "file-too-much":
            name, moved = "set_metadata", {"set_metadata": ("/properties/patch",)}
        case "tool-lost-it":
            name = "set_metadata"
            live[name] = ("/properties/patch",)
        case "tool-got-it":
            name = "set_source"
            del live[name]
        case _:
            name = "set_source"
            live[name] = ("/properties/options", "/properties/plugin")
    entries = tuple(
        replace(entry, not_strict_because_open=moved[entry.namespace.value]) if entry.namespace.value in moved else entry
        for entry in entries
    )
    with pytest.raises(ValueError, match=rf"disagree on the strict form: {name}: file "):
        check_inventory(replace(snapshot, not_strict=tuple(live.items())), entries, parse_backlog(BACKLOG))


def test_a_path_out_of_reach_is_listed_once_for_each_path_and_its_reason_names_real_tests() -> None:
    """Several paths in one line of the file still count one by one."""
    (entry,) = (entry for entry in _entries() if entry.namespace.value == "get_expression_grammar")
    (claim,) = (claim for claim in entry.claims if claim.id == "refusal.arguments")
    assert isinstance(claim, ReviewedClaim)
    named = "It holds: tests/unit/web/composer/test_tool_offer.py::test_nobody_wrote_it."
    items = (OutOfReach("web", named), OutOfReach("planner", named))
    changed = replace(entry, claims=(replace(claim, out_of_reach=items),))
    assert paths_out_of_reach((changed,)) == tuple((entry.namespace, item) for item in items)
    assert paths_out_of_reach(_entries()) == tuple(
        (one.namespace, item)
        for one in _entries()
        for claim in one.claims
        if isinstance(claim, ReviewedClaim)
        for item in claim.out_of_reach
    )
    with pytest.raises(ValueError, match="names a test that does not exist"):
        assess_entries(ROOT, snapshot_live_registrars(), (changed,), parse_shared(ENTRIES / "shared.yaml"))


def test_g4_swap_backlog_names() -> None:
    backlog = parse_backlog(BACKLOG)
    old = backlog.outstanding[0]
    replacement = BacklogMember(old.tool, replace(old.claim, claim_id="qualification.other"))
    changed = replace(backlog, outstanding=(replacement, *backlog.outstanding[1:]))
    with pytest.raises(BacklogMismatch) as mismatch:
        check_inventory(snapshot_live_registrars(), _entries(), changed, _assessments())
    assert mismatch.value.missing == frozenset({old.claim})
    assert mismatch.value.unexpected == frozenset({replacement.claim})


def test_g4_duplicate_backlog_identity() -> None:
    backlog = parse_backlog(BACKLOG)
    changed = Backlog((*backlog.outstanding, backlog.outstanding[0]), ())
    with pytest.raises(ValueError, match="duplicate backlog identity"):
        check_inventory(snapshot_live_registrars(), _entries(), changed)


def test_g4_backlog_claim_cannot_reappear_under_another_tool() -> None:
    backlog = parse_backlog(BACKLOG)
    original = backlog.outstanding[0]
    changed = Backlog((*backlog.outstanding, BacklogMember(ToolId("other_tool"), original.claim)), ())
    with pytest.raises(ValueError, match="backlog claim namespace differs from tool"):
        check_inventory(snapshot_live_registrars(), _entries(), changed)


def test_g4_duplicate_claim_identity_in_nominal_entry() -> None:
    entries = _entries()
    changed = replace(entries[0], claims=(*entries[0].claims, entries[0].claims[0]))
    with pytest.raises(ValueError, match="duplicate claim identity"):
        check_inventory(snapshot_live_registrars(), (changed, *entries[1:]), parse_backlog(BACKLOG))


def test_g4_duplicate_entry_namespace() -> None:
    entries = _entries()
    with pytest.raises(ValueError, match="duplicate entry namespace"):
        check_inventory(snapshot_live_registrars(), (*entries, entries[0]), parse_backlog(BACKLOG))


def test_g4_duplicate_registrar_name() -> None:
    snapshot = snapshot_live_registrars()
    changed = replace(snapshot, mcp=(*snapshot.mcp, snapshot.mcp[0]))
    with pytest.raises(ValueError, match="duplicate name within registrar family"):
        check_inventory(changed, _entries(), parse_backlog(BACKLOG))


def test_g4_rejects_surface_drift_even_when_all_entries_still_exist() -> None:
    snapshot = snapshot_live_registrars()
    entries = _entries()
    backlog = parse_backlog(BACKLOG)
    check_inventory(snapshot, entries, backlog, _assessments())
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
                check_inventory(replace(snapshot, **changed), entries, backlog)


def test_g4_rejects_conflicting_origins_and_swapped_owner_refs() -> None:
    snapshot = snapshot_live_registrars()
    a, b, c, d = snapshot.owner_refs
    for changed in (
        replace(snapshot, owner_refs=(b, a, c, d)),
        replace(snapshot, owner_refs=(a, b, c, replace(d, selector=("other",)))),
        replace(snapshot, async_names=(*snapshot.async_names, "set_metadata")),
        replace(snapshot, planner=(*snapshot.planner, "request_advisor_hint")),
    ):
        with pytest.raises(ValueError, match=r"owner|origin"):
            check_inventory(changed, _entries(), parse_backlog(BACKLOG))


def test_g4_omitted_registrar() -> None:
    snapshot = snapshot_live_registrars()
    changed = replace(snapshot, planner=())
    with pytest.raises(ValueError, match=r"orphan entries.*emit_pipeline_proposal"):
        check_inventory(changed, _entries(), parse_backlog(BACKLOG))


def test_declared_kinds_follow_tool_identity_when_the_offer_is_reordered() -> None:
    snapshot = snapshot_live_registrars()
    reordered = replace(snapshot, declared=tuple(reversed(snapshot.declared)))
    records = check_inventory(reordered, _entries(), parse_backlog(BACKLOG), _assessments())
    actual = {record.tool.value: record.kind for record in records if record.kind is not None}
    assert actual == {tool.name: tool.kind for tool in _REGISTERED_TOOLS}


@pytest.mark.parametrize("change", ("drop-first-kind", "extra-kind", "duplicate", "orphan"))
def test_g4_declared_kinds_pair_one_to_one_with_declared_names(change: str) -> None:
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
        check_inventory(replace(snapshot, declared_kinds=kinds), _entries(), parse_backlog(BACKLOG))


def test_g4_missing_inventory_obligation() -> None:
    entries = _entries()
    changed = replace(entries[0], claims=())
    backlog = parse_backlog(BACKLOG)
    with pytest.raises(ValueError, match="backlog mismatch"):
        check_inventory(snapshot_live_registrars(), (changed, *entries[1:]), backlog)


def test_g4_unearned_retirement() -> None:
    backlog = parse_backlog(BACKLOG)
    changed = replace(backlog, outstanding=backlog.outstanding[1:])
    with pytest.raises(BacklogMismatch) as mismatch:
        check_inventory(snapshot_live_registrars(), _entries(), changed, _assessments())
    assert mismatch.value.missing == frozenset({backlog.outstanding[0].claim})
    assert mismatch.value.unexpected == frozenset()


def test_g4_a_proven_tool_without_its_proof_owes_every_claim_again() -> None:
    """The backlog no longer names the verified tool, so that only the computed proof keeps the inventory consistent."""
    proven = tuple(assessment for assessment in _assessments() if assessment.complete)
    assert proven
    with pytest.raises(BacklogMismatch) as mismatch:
        check_inventory(snapshot_live_registrars(), _entries(), parse_backlog(BACKLOG))
    assert mismatch.value.missing == frozenset(claim for assessment in proven for claim in assessment.claims)
    assert mismatch.value.unexpected == frozenset()


def test_g4_stale_backlog_member_after_synthetic_resolution() -> None:
    backlog = parse_backlog(BACKLOG)
    resolved = backlog.outstanding[0].claim
    computed_outstanding = frozenset(member.claim for member in backlog.outstanding if member.claim != resolved)
    with pytest.raises(BacklogMismatch) as mismatch:
        check_backlog_members(backlog, computed_outstanding)
    assert mismatch.value.missing == frozenset()
    assert mismatch.value.unexpected == frozenset({resolved})


@pytest.mark.parametrize(
    "body, message",
    (
        ("schema_version: 1\nnamespace: wrong\nclaims: []\n", "stem/namespace mismatch"),
        ("schema_version: 1\nnamespace: sample\nstatus: verified\nclaims: []\n", "unexpected or missing YAML fields"),
        ("schema_version: 1\nnamespace: sample\nverified: true\nclaims: []\n", "unexpected or missing YAML fields"),
        (
            "schema_version: 1\nnamespace: sample\nclaims:\n  - id: qualification.complete\n    kind: inventory\n    ruling: open\n    assertion: fake\n",
            "inventory claim has only",
        ),
        ("schema_version: 1\nnamespace: sample\nnamespace: sample\nclaims: []\n", "duplicate YAML mapping key"),
    ),
)
def test_g4_yaml_refusals(tmp_path: Path, body: str, message: str) -> None:
    path = tmp_path / "sample.yaml"
    path.write_text(body, encoding="utf-8")
    with pytest.raises((ValueError, yaml.YAMLError), match=message):
        parse_entry(path)


def test_f18_yaml_cannot_own_descriptor_fact() -> None:
    with pytest.raises(ValueError, match="requires a Python owner"):
        FactOwner(FactKind.WIRE_SCHEMA, ("parameters",), YamlOwnerRef(PurePosixPath("sample.yaml"), "qualification.complete"))


@pytest.mark.parametrize("verdict", tuple(InventoryVerdict))
def test_f1_no_verdict_is_ever_read_from_an_entry(tmp_path: Path, verdict: InventoryVerdict) -> None:
    path = tmp_path / "sample.yaml"
    claim = "  - id: qualification.complete\n    kind: inventory\n    ruling: open\n"
    path.write_text(f"schema_version: 1\nnamespace: sample\nclaims:\n{claim}", encoding="utf-8")
    assert parse_entry(path).claims == (InventoryClaim("qualification.complete", "open"),)
    for body in (
        f"schema_version: 1\nnamespace: sample\nverdict: {verdict.value}\nclaims:\n{claim}",
        f"schema_version: 1\nnamespace: sample\nclaims:\n{claim}    verdict: {verdict.value}\n",
    ):
        path.write_text(body, encoding="utf-8")
        with pytest.raises(ValueError, match="unexpected or missing YAML fields"):
            parse_entry(path)


def test_entry_path_vocabulary_is_closed() -> None:
    assert EntryPath.DIRECT.value == "direct"


def test_f16_parity_surface_uses_dictionary_path_and_carrier() -> None:
    from tests.unit.web.composer.tool_parity import ParitySurface

    assert ParitySurface.DIRECT.path is EntryPath.DIRECT
    assert ParitySurface.AUDITED.path is EntryPath.DIRECT
    assert ParitySurface.AUDITED.carrier is Carrier.AUDITED


def test_f19_closed_module_owner_and_nested_ast_owner() -> None:
    module_ref = PythonOwnerRef(SymbolRef("elspeth.web.composer.tools._dispatch", "get_tool_definitions"))
    assert callable(resolve_owner(module_ref, ROOT / "src"))
    nested_ref = PythonOwnerRef(SymbolRef("elspeth.web.composer.tools.sessions", "_build_set_pipeline_candidate.<locals>._failure_result"))
    resolved = resolve_owner(nested_ref, ROOT / "src")
    assert isinstance(resolved, NestedAstOwner)
    assert resolved.qualname == nested_ref.symbol.qualname
    with pytest.raises(ValueError, match="unknown owner"):
        resolve_owner(PythonOwnerRef(SymbolRef("elspeth.web.composer.tools.sessions", "missing")), ROOT / "src")


def test_f19_nested_ast_owner_refuses_a_selector() -> None:
    # An owner reference is the whole (symbol, selector) pair; a nested owner has no member-path resolver.
    nested_ref = PythonOwnerRef(
        SymbolRef("elspeth.web.composer.tools.sessions", "_build_set_pipeline_candidate.<locals>._failure_result"), ("member",)
    )
    with pytest.raises(ValueError, match=r"unknown owner selector: \('member',\)"):
        resolve_owner(nested_ref, ROOT / "src")


_NESTED_SOURCE = (
    "def outer():\n"
    "    def mid():\n"
    "        def leaf():\n"
    "            pass\n"
    "    class Box:\n"
    "        def meth(self):\n"
    "            pass\n"
    "    if True:\n"
    "        def guarded():\n"
    "            pass\n"
)


@pytest.mark.parametrize(
    ("qualname", "line"),
    [
        ("outer.<locals>.mid.<locals>.leaf", 3),
        ("outer.<locals>.Box.meth", 6),
        ("outer.<locals>.guarded", 9),
        ("outer.<locals>.leaf", None),
        ("outer.<locals>.meth", None),
        ("outer.<locals>.mid.leaf", None),
        ("outer.<locals>.Box.<locals>.meth", None),
        ("outer.<locals>", None),
    ],
    ids=[
        "nested-function",
        "class-member",
        "def-in-block",
        "skips-a-function-level",
        "skips-a-class-level",
        "function-without-locals",
        "class-with-locals",
        "trailing-locals",
    ],
)
def test_f19_nested_ast_owner_matches_the_whole_qualname(tmp_path: Path, qualname: str, line: int | None) -> None:
    # A nested owner's identity is its whole qualname: a reference that skips a level, or misplaces "<locals>", names a
    # different symbol and must not resolve to whichever definition happens to share the last segment.
    source = tmp_path / "elspeth/web/composer/tools/sessions.py"
    source.parent.mkdir(parents=True)
    source.write_text(_NESTED_SOURCE, encoding="utf-8")
    ref = PythonOwnerRef(SymbolRef("elspeth.web.composer.tools.sessions", qualname))
    if line is None:
        with pytest.raises(ValueError, match="unknown owner"):
            resolve_owner(ref, tmp_path)
        return
    resolved = resolve_owner(ref, tmp_path)
    assert isinstance(resolved, NestedAstOwner)
    assert (resolved.qualname, resolved.line) == (qualname, line)


def test_f14_mcp_session_parser_selector() -> None:
    from elspeth.composer_mcp.server import _SESSION_TOOL_VALIDATOR_BY_NAME

    schema = SchemaDocument(PythonOwnerRef(SymbolRef("elspeth.composer_mcp.server", "_build_tool_defs")), "{}")
    record = mcp_session_arguments_record("list_sessions", schema)
    ref = record.parser
    assert ref.selector == ("list_sessions",)
    assert record.registrar.value == "mcp-management"
    assert resolve_owner(ref, ROOT / "src") is _SESSION_TOOL_VALIDATOR_BY_NAME["list_sessions"]
    with pytest.raises(ValueError, match="unknown owner selector"):
        resolve_owner(mcp_session_parser_ref("no_such_session_tool"), ROOT / "src")


def test_yaml_boundary_reuses_json_value() -> None:
    path = ROOT / "src/elspeth/web/composer/tool_dictionary/yaml_contracts.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imports = [node for node in tree.body if isinstance(node, ast.ImportFrom) and node.module == "pydantic"]
    assert any(alias.name == "JsonValue" for node in imports for alias in node.names)
    assert not any(
        isinstance(node, ast.TypeAlias) and isinstance(node.name, ast.Name) and node.name.id == "YamlValue" for node in tree.body
    )


def test_f13_exception_without_captured_witness_refused(tmp_path: Path) -> None:
    path = tmp_path / "sample.yaml"
    path.write_text(
        "schema_version: 1\nnamespace: sample\nclaims:\n"
        "  - id: effects.empty_patch\n    kind: effects\n    basis: {kind: implementation}\n    rule: Preserve equal content.\n"
        "    implementation_owner:\n      module: elspeth.web.composer.tools._dispatch\n      qualname: get_tool_definitions\n"
        "    assertion: metadata_empty_patch\n    cases: []\n"
        "    exceptions:\n      - id: observed_mismatch\n        witness_case: empty_patch\n"
        "        witness_variants: [direct.default]\n        witness_assertion: mismatch\n"
        "        retirement_assertion: repaired\n        retirement_condition: Verify repaired call.\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="exception witness observation missing"):
        parse_entry(path)


@pytest.mark.parametrize(
    ("source", "basis"),
    [
        (
            "basis: {kind: ruling, date: '2026-12-06', says: One contract on every path.}",
            RulingBasis(date(2026, 12, 6), "One contract on every path."),
        ),
        ("basis: {kind: implementation}", ImplementationBasis(None)),
        ("basis: {kind: implementation, teaching: Returns the reference.}", ImplementationBasis("Returns the reference.")),
        ("basis: {kind: finding, question: 'Which path is right?'}", FindingBasis("Which path is right?")),
        (
            "basis: {kind: finding, question: 'Which path is right?', because: A run showed another one.}",
            FindingBasis("Which path is right?", "A run showed another one."),
        ),
        ("basis: {kind: finding, because: A run showed another one.}", None),
        ("basis: {kind: finding, question: 'Which path is right?', because: ' '}", None),
        ("ruling: reviewed", None),
        ("ruling: reviewed\n    basis: {kind: implementation}", None),
        ("basis: {kind: ruling, says: One contract on every path.}", None),
        ("basis: {kind: ruling, date: last week, says: One contract on every path.}", None),
        ("basis: {kind: ruling, date: '2026-12-06', says: One contract., teaching: Returns the reference.}", None),
        ("basis: {kind: implementation, date: '2026-12-06'}", None),
        ("basis: {kind: finding}", None),
        ("basis: {kind: custom}", None),
    ],
)
def test_a_tool_claim_names_exactly_one_source(source: str, basis: Basis | None) -> None:
    text = (
        f"schema_version: 1\nnamespace: sample\nclaims:\n  - id: effects.empty_patch\n    kind: effects\n    {source}\n"
        "    rule: Preserve equal content.\n    assertion: metadata_empty_patch\n    implementation_owner:\n"
        "      module: elspeth.web.composer.tools._dispatch\n      qualname: get_tool_definitions\n"
    )
    if basis is None:
        with pytest.raises(ValueError):
            parse_entry_text(text, "sample")
        return
    (claim,) = parse_entry_text(text, "sample").claims
    assert isinstance(claim, ReviewedClaim) and claim.basis == basis


_ONE = "{module: elspeth.web.composer.audit, qualname: finish_success}"
_FIRST = "{module: elspeth.web.composer.audit, qualname: finish_success, part: The record of a call that ran.}"
_SECOND = "{module: elspeth.web.composer.audit, qualname: finish_arg_error, part: The record of a refused call.}"


@pytest.mark.parametrize(
    ("named", "expected"),
    [
        (f"implementation_owner: {_ONE}", (None,)),
        (f"implementation_owners: [{_FIRST}, {_SECOND}]", ("The record of a call that ran.", "The record of a refused call.")),
        # A part that nobody is named for, one owner in a list, the same owner twice, both forms at once, and none.
        (f"implementation_owners: [{_FIRST}, {_ONE}]", "unexpected or missing YAML fields"),
        (f"implementation_owners: [{_FIRST}, {_SECOND.replace('The record of a refused call.', '')}]", "expected nonempty YAML string"),
        (f"implementation_owners: [{_FIRST}]", "two or more different ones"),
        (f"implementation_owners: [{_FIRST}, {_FIRST}]", "two or more different ones"),
        ("implementation_owners: []", "two or more different ones"),
        (f"implementation_owner: {_FIRST}", "unexpected or missing YAML fields"),
        (f"implementation_owner: {_ONE}\n    implementation_owners: [{_FIRST}, {_SECOND}]", "either one owner or a list of them"),
        ("exceptions: []", "either one owner or a list of them"),
    ],
)
def test_a_claim_names_one_owner_or_the_part_of_each(named: str, expected: tuple[str | None, ...] | str) -> None:
    text = (
        "schema_version: 1\nnamespace: sample\nclaims:\n  - id: evidence.call\n    kind: evidence\n    basis: {kind: implementation}\n"
        f"    rule: Every audited call leaves one record.\n    assertion: recorded\n    {named}\n"
    )
    if isinstance(expected, str):
        with pytest.raises(ValueError, match=expected):
            parse_entry_text(text, "sample")
        return
    (claim,) = parse_entry_text(text, "sample").claims
    assert isinstance(claim, ReviewedClaim) and tuple(owner.part for owner in claim.owners) == expected
