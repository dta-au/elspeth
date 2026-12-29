"""Only planner-application and user-import paths may author node structure."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.helpers.tree_gate import iter_gate_sources

_ROOT = Path(__file__).resolve().parents[3] / "src"
_COMPOSER = "elspeth.web.composer."
_NODE_CONSTRUCTOR_AUTHORITIES: dict[tuple[str, str], str] = {
    ("elspeth.web.interpretation_state", "prompt_shield_advice_state"): "Project existing YAML routes for CLI warnings only.",
    (_COMPOSER + "tools.sessions", "_build_set_pipeline_candidate"): "Admit the planner's complete set_pipeline payload.",
    (_COMPOSER + "tools.transforms", "_execute_upsert_node"): "Apply the planner's upsert_node call.",
    (_COMPOSER + "tools.transforms", "_execute_upsert_queue_node"): "Apply the planner's queue call.",
    (_COMPOSER + "tools.transforms", "_prepare_transform_candidate"): "Admit the transform the planner supplied.",
    (_COMPOSER + "tools._common", "_prevalidate_transform_for_context"): "Validate the planner's supplied options on a transient node.",
    (_COMPOSER + "yaml_importer", "_nodes_from_runtime_list"): "Import nodes from the user's YAML.",
    (_COMPOSER + "yaml_importer", "_collector_nodes_from_runtime_lists"): "Import collectors from the user's YAML.",
    (_COMPOSER + "yaml_importer", "_queues_from_runtime_mapping"): "Import queues from the user's YAML.",
    (_COMPOSER + "tools.state_responses", "_node"): "Decode an already-owned node from an existing result.",
    (_COMPOSER + "state", "CompositionState._restore"): "Restore verbatim stored nodes without authoring any.",
}
_NODE_MAPPING_PROJECTIONS: dict[tuple[str, str], str] = {
    (_COMPOSER + "state", "_serialize_composition_node"): "Serialize an existing owned node.",
    (_COMPOSER + "tools._common", "_serialize_node"): "Serialize an existing owned node for authoring readback.",
    (_COMPOSER + "tools.state_responses", "_node"): "Check that a decoded node has the exact registered fields.",
    (_COMPOSER + "tools.generation", "_execute_preview_pipeline"): "Project existing node identity into read-only preview.",
    (_COMPOSER + "planner_authoring_aids", "fork_coalesce_exemplar_args"): "Show a worked example in the prompt, never as a candidate.",
    (_COMPOSER + "planner_authoring_aids", "fork_coalesce_exemplar_args._branch_llm"): "Render a node in a worked example.",
    (_COMPOSER + "planner_authoring_aids", "fork_row_union_exemplar_args"): "Show a worked example in the prompt, never as a candidate.",
    (_COMPOSER + "planner_authoring_aids", "gate_routing_exemplar_args"): "Show a worked example in the prompt, never as a candidate.",
    (
        "elspeth.web._aws_ecs_acceptance.capture",
        "_canonical_tutorial_policy_state",
    ): "Build an acceptance evidence fixture, not a candidate.",
}


def _is_schema_declaration(node: ast.Dict) -> bool:
    """A JSON-Schema ``properties`` map declares each field with a schema object.

    A node's ``id`` is a value; a schema's ``id`` entry is a mapping that describes one.
    """
    return any(
        isinstance(key, ast.Constant) and key.value == "id" and isinstance(value, ast.Dict)
        for key, value in zip(node.keys, node.values, strict=True)
    )


def _mapping_keys(node: ast.AST) -> set[str]:
    if isinstance(node, ast.Dict):
        if _is_schema_declaration(node):
            return set()
        return {key.value for key in node.keys if isinstance(key, ast.Constant) and isinstance(key.value, str)}
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict":
        return {kw.arg for kw in node.keywords if kw.arg is not None}
    return set()


def _writes_into_a_graph(node: ast.AST) -> bool:
    """Only a write through an existing state or candidate can reach a graph; a local name binds nothing."""
    return _is_node_collection(node) and not isinstance(node, ast.Name)


def _is_node_collection(node: ast.AST) -> bool:
    match node:
        case ast.Name(id=name):
            return name == "nodes" or name.endswith("_nodes")
        case ast.Attribute(attr="nodes"):
            return True
        case ast.Subscript(slice=ast.Constant(value="nodes")):
            return True
        case _:
            return False


def _contains_new_mapping(node: ast.AST) -> bool:
    keys = _mapping_keys(node)
    if "id" in keys and not keys.isdisjoint({"node_type", "plugin", "input", "options"}):
        return True
    if isinstance(node, (ast.List, ast.Tuple)):
        return any(_contains_new_mapping(child) for child in node.elts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _contains_new_mapping(node.left) or _contains_new_mapping(node.right)
    return False


class _NodeAuthorityVisitor(ast.NodeVisitor):
    def __init__(self, module: str, tree: ast.Module) -> None:
        self.module = module
        self.scope: list[str] = []
        self.findings: list[str] = []
        self.constructors = {"NodeSpec"} | {
            alias.asname
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
            if alias.name == "NodeSpec" and alias.asname is not None
        }

    def _record(self, node: ast.AST, line: int, *, mapping: bool, graph_write: bool = False) -> None:
        authority = (self.module, ".".join(self.scope) or "<module>")
        projection_only = mapping and not graph_write and authority in _NODE_MAPPING_PROJECTIONS
        if authority not in _NODE_CONSTRUCTOR_AUTHORITIES and not projection_only:
            shape = "node mapping" if mapping else ast.unparse(node)
            self.findings.append(f"{self.module}:{line} {authority[1]}: {shape} outside a node authoring authority")

    def _visit_scope(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_FunctionDef = _visit_scope
    visit_AsyncFunctionDef = _visit_scope
    visit_ClassDef = _visit_scope

    def visit_Dict(self, node: ast.Dict) -> None:
        if {"id", "node_type"} <= _mapping_keys(node):
            self._record(node, node.lineno, mapping=True)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        fn = node.func
        if (isinstance(fn, ast.Name) and fn.id in self.constructors) or (isinstance(fn, ast.Attribute) and fn.attr == "NodeSpec"):
            self._record(fn, node.lineno, mapping=False)
        if isinstance(fn, ast.Attribute) and fn.attr == "from_dict" and isinstance(fn.value, ast.Name) and fn.value.id in self.constructors:
            self._record(fn, node.lineno, mapping=False)
        if {"id", "node_type"} <= _mapping_keys(node):
            self._record(node, node.lineno, mapping=True)
        if (
            isinstance(fn, ast.Attribute)
            and fn.attr in {"append", "extend", "insert"}
            and _is_node_collection(fn.value)
            and any(_contains_new_mapping(arg) for arg in node.args)
        ):
            self._record(node, node.lineno, mapping=True, graph_write=_writes_into_a_graph(fn.value))
        if (
            isinstance(fn, ast.Name)
            and fn.id == "replace"
            and any(kw.arg == "nodes" and _contains_new_mapping(kw.value) for kw in node.keywords)
        ):
            self._record(node, node.lineno, mapping=True, graph_write=True)
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        if any(_is_node_collection(target) for target in node.targets) and _contains_new_mapping(node.value):
            self._record(node, node.lineno, mapping=True, graph_write=any(_writes_into_a_graph(target) for target in node.targets))
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if _is_node_collection(node.target) and node.value is not None and _contains_new_mapping(node.value):
            self._record(node, node.lineno, mapping=True, graph_write=_writes_into_a_graph(node.target))
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        if _is_node_collection(node.target) and _contains_new_mapping(node.value):
            self._record(node, node.lineno, mapping=True, graph_write=_writes_into_a_graph(node.target))
        self.generic_visit(node)


def _unauthorized_node_construction(module: str, source: str) -> list[str]:
    tree = ast.parse(source)
    visitor = _NodeAuthorityVisitor(module, tree)
    visitor.visit(tree)
    return visitor.findings


def test_no_production_path_authors_nodes_outside_reviewed_authorities() -> None:
    findings: list[str] = []
    projection = "prompt_shield_advice_state"
    uses = []
    for parsed in iter_gate_sources(_ROOT):
        module = ".".join(parsed.path.relative_to(_ROOT).with_suffix("").parts)
        findings.extend(_unauthorized_node_construction(module, parsed.source))
        if projection in parsed.source:
            for node in ast.walk(parsed.tree):
                if (isinstance(node, ast.Name) and node.id == projection) or (isinstance(node, ast.Attribute) and node.attr == projection):
                    uses.append(module)
                if isinstance(node, ast.alias) and node.name == projection:
                    assert module == "elspeth.cli" and node.asname is None
            if module == "elspeth.cli":
                [advice] = [f for f in parsed.tree.body if isinstance(f, ast.FunctionDef) and f.name == "_prompt_shield_advice"]
                assert list(map(ast.unparse, advice.body[1:])) == [
                    "from elspeth.web.interpretation_state import prompt_shield_advice_state, prompt_shield_recommendation_warning_groups",
                    "state = prompt_shield_advice_state(config)",
                    "return tuple((message for _, message in prompt_shield_recommendation_warning_groups(state, has_card=None)))",
                ]
    assert uses == ["elspeth.cli"]
    assert not findings, "\n".join(findings)


@pytest.mark.parametrize(
    "body",
    [
        'return NodeSpec(id="new", node_type="transform")',
        'return {"id": "new", "node_type": "transform", "plugin": "example"}',
        'candidate["nodes"].append({"id": "new", "plugin": "example"})',
        'candidate["nodes"] = [*candidate["nodes"], dict(id="new", plugin="example")]',
    ],
)
def test_no_insert_gate_detects_unauthorized_construction(body: str) -> None:
    module = _COMPOSER + "required_controls"
    assert _unauthorized_node_construction(module, "def check(candidate):\n    " + body)
    assert not _unauthorized_node_construction(module, "def check(candidate):\n    return tuple(candidate.nodes)")


def test_node_mapping_projection_permission_does_not_allow_candidate_insertion() -> None:
    source = 'def _serialize_node(candidate):\n    candidate["nodes"].append({"id": "new", "plugin": "example"})'
    assert _unauthorized_node_construction(_COMPOSER + "tools._common", source)


def test_schema_property_declarations_are_not_node_mappings() -> None:
    module = _COMPOSER + "required_controls"
    schema = 'SCHEMA = {"properties": {"id": {"type": "string"}, "node_type": {"type": "string"}}}'
    assert not _unauthorized_node_construction(module, schema)
    # The same keys holding values are a node, wherever they appear.
    assert _unauthorized_node_construction(module, 'NODE = {"properties": {"id": "new", "node_type": "transform"}}')


@pytest.mark.parametrize(
    ("body", "flagged"),
    [
        ('branch_nodes = [{"id": "new", "plugin": "example"}]', False),
        ('candidate.nodes = [{"id": "new", "plugin": "example"}]', True),
        ('candidate["nodes"] = [{"id": "new", "plugin": "example"}]', True),
        ('candidate["nodes"] += [{"id": "new", "plugin": "example"}]', True),
    ],
)
def test_projection_permission_covers_local_bindings_but_no_graph_write(body: str, flagged: bool) -> None:
    source = f"def fork_coalesce_exemplar_args(candidate):\n    {body}"
    assert bool(_unauthorized_node_construction(_COMPOSER + "planner_authoring_aids", source)) is flagged
    # Outside every reviewed scope the local binding is still a finding.
    assert _unauthorized_node_construction(_COMPOSER + "required_controls", f"def check(candidate):\n    {body}")
