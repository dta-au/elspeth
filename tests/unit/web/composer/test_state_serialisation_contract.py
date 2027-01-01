"""Serialisation contracts the owned-state authority guard depends on.

Two pins live here, both guarding the same seam from opposite directions.

``test_spec_from_dict_reads_exactly_its_dataclass_fields`` is what makes
``dataclasses.fields`` a sound proxy for "the keys a restore observes" in
``_reject_undeclared_owned_composition_state_fields``. If a ``from_dict`` ever
reads a key its dataclass does not declare, or stops reading one it does, that
helper starts accepting a silently-dropped field or rejecting an authored one.

``test_persisted_shape_content_hashes_are_pinned`` guards the far larger
blast radius the authority guard only samples. ``composition_content_hash``
hashes ``state.to_dict()`` AFTER ``from_dict`` has normalised, and those hashes
are stored — ``PresentBase.composition_content_hash`` binds a proposal to its
base state, and ``sessions/service.py`` re-derives and compares it on the fork
path. A new construction-time normalisation therefore silently invalidates
every stored binding for states whose authored shape it touches, with no
migration possible because the bytes are hash-bound. These pins make that
consequence visible in the same commit that introduces the normalisation
(elspeth-da00e1c1cb).
"""

from __future__ import annotations

import ast
import inspect
import json
from dataclasses import fields as dataclass_fields
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.core.canonical import stable_hash
from elspeth.web.composer.pipeline_proposal import (
    AbsentBase,
    PipelineProposal,
    composition_content_hash,
    owned_composition_state_authority,
    owned_composition_state_execution_arguments_from_restored,
    owned_composition_state_review_arguments,
    restore_owned_composition_state_authority,
)
from elspeth.web.composer.state import (
    CompositionState,
    EdgeSpec,
    NodeSpec,
    OutputSpec,
    PipelineMetadata,
    SourceSpec,
)
from elspeth.web.composer.tools._common import _serialize_full_pipeline_state, _serialize_node

_OWNED_STATE_SPECS = (PipelineMetadata, SourceSpec, NodeSpec, EdgeSpec, OutputSpec)
_STRICT_RAW_READ_SPECS = _OWNED_STATE_SPECS
_ADMITTED_READ_SPEC_NAMES = {spec.__name__ for spec in _OWNED_STATE_SPECS}


_PAYLOAD_PARAMETER = "d"


def _reads_the_payload(node: ast.expr) -> bool:
    """Return whether ``node`` is the ``from_dict`` payload parameter itself."""
    return type(node) is ast.Name and node.id == _PAYLOAD_PARAMETER


def _from_dict_payload_reads(from_dict: ast.FunctionDef) -> dict[ast.expr, str]:
    """Bind every literal raw read to the node referring to the parameter.

    Both idioms the specs use are collected: ``d["key"]`` subscripts and the
    ``"key" in d`` membership tests that guard optional fields.

    Each is anchored to the payload parameter. Collecting bare string
    subscripts would count a nested lookup such as ``d["options"]["path"]``, or
    any local-dict read, as a payload key — which would then have to be a
    declared field for this test to pass, silently loosening the guarantee it
    exists to carry.
    """
    reads: dict[ast.expr, str] = {}
    for node in ast.walk(from_dict):
        if (
            type(node) is ast.Subscript
            and type(node.ctx) is ast.Load
            and _reads_the_payload(node.value)
            and type(node.slice) is ast.Constant
            and type(node.slice.value) is str
        ):
            reads[node.value] = node.slice.value
        elif (
            type(node) is ast.Compare
            and len(node.ops) == 1
            and type(node.ops[0]) in (ast.In, ast.NotIn)
            and _reads_the_payload(node.comparators[0])
            and type(node.left) is ast.Constant
            and type(node.left.value) is str
        ):
            reads[node.comparators[0]] = node.left.value
    return reads


def _assert_from_dict_reads(class_def: ast.ClassDef, declared: set[str], *, pin_raw_references: bool) -> None:
    from_dict = next(node for node in class_def.body if type(node) is ast.FunctionDef and node.name == "from_dict")
    reads = _from_dict_payload_reads(from_dict)
    if class_def.name in _ADMITTED_READ_SPEC_NAMES:
        args = [*from_dict.args.posonlyargs, *from_dict.args.args]
        assert len(args) == 2, "The spec reader has one raw input parameter"
        raw_name = args[1].arg
        admitted_names = [
            node for node in ast.walk(from_dict) if type(node) is ast.Name and node.id == _PAYLOAD_PARAMETER and type(node.ctx) is ast.Store
        ]
        assert len(admitted_names) == 1, "The spec record has one admitted binding"
        admission = next(node for node in from_dict.body if type(node) is ast.Assign and node.targets == admitted_names)
        assert type(admission.value) is ast.Call
        assert type(admission.value.func) is ast.Name and admission.value.func.id == "_restore_object"
        raw_refs = {node for node in ast.walk(from_dict) if type(node) is ast.Name and node.id == raw_name}
        raw_arg = admission.value.args[0]
        assert type(raw_arg) is ast.Name and raw_arg.id == raw_name, "Actual raw input must be the admission argument"
        assert raw_refs == {raw_arg}, "Unadmitted data must stay at the exact admission call"
        assert len(admission.value.keywords) == 1 and admission.value.keywords[0].arg == "allowed_fields"
        allowed = admission.value.keywords[0].value
        assert type(allowed) is ast.Set and ast.literal_eval(allowed) == declared, "Admission keys must match the declared spec fields"
    if pin_raw_references:
        payload_refs = {
            node for node in ast.walk(from_dict) if type(node) is ast.Name and type(node.ctx) is ast.Load and _reads_the_payload(node)
        }
        assert payload_refs == set(reads), "Raw payload must stay in the literal lookup expressions"

    assert set(reads.values()) == declared, (
        f"{class_def.name}.from_dict no longer reads exactly its declared fields. "
        "_reject_undeclared_owned_composition_state_fields uses dataclasses.fields() as the set of "
        "keys a restore observes; a divergence makes it drop an authored field silently or reject a "
        "legitimate one."
    )


@pytest.mark.parametrize("spec", _OWNED_STATE_SPECS, ids=lambda spec: spec.__name__)
def test_spec_from_dict_reads_exactly_its_dataclass_fields(spec: type) -> None:
    state_source = inspect.getsourcefile(NodeSpec)
    assert state_source is not None
    module = ast.parse(Path(state_source).read_text(encoding="utf-8"))
    class_def = next(node for node in module.body if type(node) is ast.ClassDef and node.name == spec.__name__)

    _assert_from_dict_reads(class_def, {field.name for field in dataclass_fields(spec)}, pin_raw_references=spec in _STRICT_RAW_READ_SPECS)


@pytest.mark.parametrize(
    ("mutation", "diagnosis"),
    [
        pytest.param("consume(d)", "Raw payload must stay", id="raw-escape-with-unchanged-key-set"),
        pytest.param('d["undeclared"]', "no longer reads exactly", id="additional-literal-key"),
        pytest.param('d["plugin"] = None', "Raw payload must stay", id="literal-key-write"),
        pytest.param('del d["plugin"]', "Raw payload must stay", id="literal-key-delete"),
    ],
)
@pytest.mark.parametrize("spec", _STRICT_RAW_READ_SPECS, ids=lambda spec: spec.__name__)
def test_strict_read_key_gate_discriminates_mutations(spec: type, mutation: str, diagnosis: str) -> None:
    class_def = ast.parse(inspect.getsource(spec)).body[0]
    assert type(class_def) is ast.ClassDef
    declared = {field.name for field in dataclass_fields(spec)}
    _assert_from_dict_reads(class_def, declared, pin_raw_references=True)

    reader = next(node for node in class_def.body if type(node) is ast.FunctionDef and node.name == "from_dict")
    reader.body.insert(1, ast.parse(mutation).body[0])
    with pytest.raises(AssertionError, match=diagnosis):
        _assert_from_dict_reads(class_def, declared, pin_raw_references=True)


@pytest.mark.parametrize("mutation", ["raw-escape", "guard-widening", "admitted-rebinding", "renamed-input", "raw-rebinding"])
@pytest.mark.parametrize("spec", _OWNED_STATE_SPECS, ids=lambda spec: spec.__name__)
def test_spec_admission_gate_rejects_bypasses(spec: type, mutation: str) -> None:
    class_def = ast.parse(inspect.getsource(spec)).body[0]
    assert type(class_def) is ast.ClassDef
    declared = {field.name for field in dataclass_fields(spec)}
    _assert_from_dict_reads(class_def, declared, pin_raw_references=True)
    reader = next(node for node in class_def.body if type(node) is ast.FunctionDef and node.name == "from_dict")
    if mutation == "guard-widening":
        admission = next(node.value for node in reader.body if type(node) is ast.Assign)
        assert type(admission) is ast.Call and type(admission.keywords[0].value) is ast.Set
        admission.keywords[0].value.elts.append(ast.Constant(value="extra"))
        diagnosis = "Admission keys must match"
    elif mutation == "renamed-input":
        reader.args.args[1].arg = "raw"
        reader.body.insert(1, ast.parse("data = normalize(raw)").body[0])
        diagnosis = "Actual raw input must be the admission argument"
    elif mutation == "raw-rebinding":
        reader.body.insert(1, ast.parse("data = normalize(data)").body[0])
        diagnosis = "Unadmitted data"
    else:
        injected = "consume(data)" if mutation == "raw-escape" else "d = unadmitted"
        reader.body.insert(1, ast.parse(injected).body[0])
        diagnosis = "Unadmitted data" if mutation == "raw-escape" else "one admitted binding"
    with pytest.raises(AssertionError, match=diagnosis):
        _assert_from_dict_reads(class_def, declared, pin_raw_references=True)


def _state_payload(nodes: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "version": 1,
        "sources": {
            "source": {
                "plugin": "csv",
                "on_success": "rows",
                "options": {"path": "cases.csv"},
                "on_validation_failure": "discard",
            }
        },
        "nodes": nodes,
        "edges": [],
        "outputs": [{"name": "out", "plugin": "json", "options": {}, "on_write_failure": "discard"}],
        "metadata": {"name": "Pinned", "description": "Serialisation contract"},
    }


def _structural_node(**overrides: Any) -> dict[str, Any]:
    node: dict[str, Any] = {
        "id": "join_rows",
        "node_type": "coalesce",
        "plugin": None,
        "input": "rows",
        "on_success": "out",
        "on_error": None,
        "options": {},
        "branches": ["left", "right"],
    }
    node.update(overrides)
    return node


def _collector_node(**overrides: Any) -> dict[str, Any]:
    node: dict[str, Any] = {
        "id": "page_stitcher",
        "node_type": "collector",
        "plugin": "batch_stats",
        "input": "pages",
        "on_success": "out",
        "on_error": None,
        "options": {},
        "scope_name": "document_pages",
        "scope_opener": "explode",
        "scope_policy": "require_all",
    }
    node.update(overrides)
    return node


def _ordered_writer_state() -> CompositionState:
    payload = _state_payload(
        [
            _collector_node(description="Collect pages"),
            _structural_node(id="union_rows", node_type="row_union", branches={"right": "right", "left": "left"}),
        ]
    )
    source = payload["sources"]["source"]
    payload["sources"] = {
        "zeta": {**source, "options": {"path": "zeta.csv", "schema": {"fields": ["a"]}}, "description": "First source"},
        "alpha": {**source, "options": {"path": "alpha.csv"}},
    }
    payload["edges"] = [{"id": "e1", "from_node": "zeta", "to_node": "page_stitcher", "edge_type": "on_success", "label": None}]
    payload["outputs"][0]["description"] = "Write rows"
    return CompositionState.from_dict(payload)


def _writer_bytes(state: CompositionState) -> str:
    return json.dumps(state.to_dict(), ensure_ascii=False, separators=(",", ":"))


def test_empty_writer_retains_release_bytes_and_content_hash() -> None:
    state = CompositionState(sources={}, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)
    assert _writer_bytes(state) == (
        '{"version":1,"metadata":{"name":"Untitled Pipeline","description":""},"sources":{},"nodes":[],"edges":[],"outputs":[]}'
    )
    assert composition_content_hash(state) == "c282c7c31fe2f874488ac9d3d17ef660133a627246a2ea5982cd93a09ede451f"


def test_ordered_writer_retains_release_bytes_and_detaches_options() -> None:
    state = _ordered_writer_state()
    before = _writer_bytes(state)
    assert before == (
        '{"version":1,"metadata":{"name":"Pinned","description":"Serialisation contract"},"sources":'
        '{"zeta":{"plugin":"csv","on_success":"rows","options":{"path":"zeta.csv","schema":{"fields":["a"]}},'
        '"on_validation_failure":"discard","description":"First source"},"alpha":{"plugin":"csv","on_success":"rows",'
        '"options":{"path":"alpha.csv"},"on_validation_failure":"discard"}},"nodes":[{"id":"page_stitcher","node_type":"collector",'
        '"plugin":"batch_stats","input":"pages","on_success":"out","on_error":null,"options":{},"description":"Collect pages",'
        '"scope_name":"document_pages","scope_opener":"explode","scope_policy":"require_all"},{"id":"union_rows","node_type":"row_union",'
        '"plugin":null,"input":"rows","on_success":"out","on_error":null,"options":{},"branches":{"right":"right","left":"left"}}],'
        '"edges":[{"id":"e1","from_node":"zeta","to_node":"page_stitcher","edge_type":"on_success","label":null}],'
        '"outputs":[{"name":"out","plugin":"json","options":{},"on_write_failure":"discard","description":"Write rows"}]}'
    )
    assert composition_content_hash(state) == "943738920650f986d2df262bef7afec15a0fc855cc6063f53854a758b1b9d55f"

    written = state.to_dict()
    schema = written["sources"]["zeta"]["options"]["schema"]
    assert type(schema) is dict and type(schema["fields"]) is list
    schema["fields"].append("changed")
    branches = written["nodes"][1]["branches"]
    assert type(branches) is dict
    branches["right"] = "changed"
    written["outputs"][0]["options"]["path"] = "changed"

    assert _writer_bytes(state) == before
    assert CompositionState.from_dict(state.to_dict()) == state


def test_current_state_keeps_proposal_bytes_and_distinct_review_projection() -> None:
    state = _ordered_writer_state()
    authority = owned_composition_state_authority(state)
    proposal = PipelineProposal.create(pipeline=authority, base=AbsentBase(), repair_count=0, skill_hash=stable_hash("composer-skill"))
    assert proposal.draft_hash == "83b9c978c3dbbb473649b6274b0d929d3e88f075b30e1213e464761367b4a44b"
    stored = json.loads(json.dumps(deep_thaw(proposal.pipeline)))
    recovered = restore_owned_composition_state_authority(stored, version=state.version)
    assert _writer_bytes(recovered) == _writer_bytes(state)

    execution = owned_composition_state_execution_arguments_from_restored(recovered)
    review = owned_composition_state_review_arguments(authority)
    assert list(execution["outputs"][0]) == ["sink_name", "plugin", "options", "on_write_failure", "description"]
    assert execution["metadata"] == review["metadata"] == state.to_dict()["metadata"]
    assert execution["sources"] == state.to_dict()["sources"]
    assert "path" not in review["sources"]["zeta"]["options"]
    assert review["sources"]["zeta"]["options"] == {"schema": {"fields": ["a"]}}
    assert review["outputs"] == execution["outputs"]


def test_full_state_tool_projection_keeps_current_wire_bytes() -> None:
    state = _ordered_writer_state()
    before = _writer_bytes(state)
    projected = _serialize_full_pipeline_state(state, requested_component=" ALL ")
    assert list(projected["sources"]) == ["zeta", "alpha"]
    assert projected["nodes"] == [_serialize_node(node) for node in state.nodes]
    assert json.dumps(projected, separators=(",", ":")) == (
        '{"sources":{"zeta":{"plugin":"csv","on_success":"rows","options":{"path":"zeta.csv","schema":{"fields":["a"]}},"on_val'
        'idation_failure":"discard","description":"First source"},"alpha":{"plugin":"csv","on_success":"rows","options":{"path"'
        ':"alpha.csv"},"on_validation_failure":"discard","description":null}},"nodes":[{"id":"page_stitcher","node_type":"colle'
        'ctor","plugin":"batch_stats","input":"pages","on_success":"out","on_error":null,"options":{},"condition":null,"routes"'
        ':null,"fork_to":null,"branches":null,"policy":null,"merge":null,"trigger":null,"output_mode":null,"expected_output_cou'
        'nt":null,"timeout_seconds":null,"description":"Collect pages","scope_name":"document_pages","scope_opener":"explode","'
        'scope_policy":"require_all"},{"id":"union_rows","node_type":"row_union","plugin":null,"input":"rows","on_success":"out'
        '","on_error":null,"options":{},"condition":null,"routes":null,"fork_to":null,"branches":{"right":"right","left":"left"'
        '},"policy":null,"merge":null,"trigger":null,"output_mode":null,"expected_output_count":null,"timeout_seconds":null,"de'
        'scription":null,"scope_name":null,"scope_opener":null,"scope_policy":null}],"outputs":[{"sink_name":"out","plugin":"js'
        'on","options":{},"on_write_failure":"discard","description":"Write rows"}],"edges":[{"id":"e1","from_node":"zeta","to_'
        'node":"page_stitcher","edge_type":"on_success","label":null}],"metadata":{"name":"Pinned","description":"Serialisation'
        ' contract"},"inspection":{"requested_component":" ALL ","resolved_component":"full","accepted_full_state_aliases":["",'
        '"full","all","pipeline"]}}'
    )
    written = state.to_dict()
    executed = owned_composition_state_execution_arguments_from_restored(state)
    assert "description" not in written["sources"]["alpha"] and "description" not in executed["sources"]["alpha"]
    assert "name" in written["outputs"][0] and "sink_name" in executed["outputs"][0]
    options = projected["sources"]["zeta"]["options"]
    assert type(options) is dict and type(options["schema"]["fields"]) is list
    options["schema"]["fields"].append("changed")
    assert _writer_bytes(state) == before


@pytest.mark.parametrize("version", [True, 1.5])
def test_owned_authority_refuses_invalid_version(version: bool | float) -> None:
    authority = owned_composition_state_authority(_ordered_writer_state())
    with pytest.raises(AuditIntegrityError, match="version must be a positive exact integer"):
        restore_owned_composition_state_authority(authority, version=version)


def test_owned_authority_refuses_non_text_source_keys() -> None:
    authority = owned_composition_state_authority(_ordered_writer_state())
    with pytest.raises(AuditIntegrityError, match="authority sections are malformed"):
        restore_owned_composition_state_authority({**authority, "sources": {42: authority["sources"]["alpha"]}}, version=1)


@pytest.mark.parametrize(
    ("shape", "expected_hash"),
    [
        pytest.param(
            [],
            "828a88393b1030e7f3da9b6dddb47741d5b1281219730b1baf436c67dbc46a0a",
            id="no_structural_nodes",
        ),
        pytest.param(
            [_structural_node(merge="union", policy="require_all")],
            "df869bb9e5cf1d45e55d64da5172b1289edfc8f6b94e2422321f600cb5085b9c",
            id="coalesce_with_current_defaults",
        ),
        pytest.param(
            [_structural_node(id="union_rows", node_type="row_union", branches={"left": "left", "right": "right"})],
            "2d105f15533919a2b66fa1f0d3ac76d9445aa3b80890ffec0dee203c5b15e5f8",
            id="row_union_canonical_branch_map",
        ),
        pytest.param(
            [_collector_node()],
            "f46a31aa72cf7d1e1787938f4f38e5b45fa2e4dd1a6705be43eb5dc902b535cb",
            id="collector_with_scope_binding",
        ),
    ],
)
def test_persisted_shape_content_hashes_are_pinned(shape: list[dict[str, Any]], expected_hash: str) -> None:
    state = CompositionState.from_dict(_state_payload(shape))

    assert composition_content_hash(state) == expected_hash, (
        "A construction-time normalisation changed how an authored shape hashes. Stored "
        "PresentBase.composition_content_hash bindings are derived from this value and cannot be "
        "migrated (the proposal bytes are hash-bound), so every base binding for this shape becomes "
        "permanently unverifiable. Re-pin only after deciding what happens to already-persisted states."
    )


def test_collector_scope_fields_round_trip_and_omit_when_none() -> None:
    """Collector ``scope_*`` fields serialise omitted-when-None (2026-08-20 discipline).

    A pre-collector persisted node dict must stay byte-identical (no ``scope_*``
    keys appear on nodes that never carried them), and a collector's authored
    scope binding must survive ``from_dict(to_dict(state)) == state``.
    """
    payload = _state_payload(
        [_collector_node(), _structural_node(id="join_rows", branches=["left", "right"], merge="union", policy="require_all")]
    )
    state = CompositionState.from_dict(payload)

    serialized = state.to_dict()
    collector_dict = next(n for n in serialized["nodes"] if n["id"] == "page_stitcher")
    coalesce_dict = next(n for n in serialized["nodes"] if n["id"] == "join_rows")

    assert collector_dict["scope_name"] == "document_pages"
    assert collector_dict["scope_opener"] == "explode"
    assert collector_dict["scope_policy"] == "require_all"
    # The former scope_on_group_failure field is deleted (ADR-042): a
    # serialised collector must not resurrect it.
    assert "scope_on_group_failure" not in collector_dict
    # scope_policy is REQUIRED with no default: absent stays absent (None), so
    # a collector authored without it must serialise WITHOUT the key.
    collector = next(node for node in state.nodes if node.id == "page_stitcher")
    sparse = state.with_node(replace(collector, scope_policy=None))
    sparse_dict = next(n for n in sparse.to_dict()["nodes"] if n["id"] == "page_stitcher")
    assert "scope_policy" not in sparse_dict

    for key in ("scope_name", "scope_opener", "scope_policy"):
        assert key not in coalesce_dict

    assert CompositionState.from_dict(serialized) == state
