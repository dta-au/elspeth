"""The way from a saved Web pipeline to the engine and to a shared review writes no pipeline text with sorted keys.

The order of a mapping is part of a pipeline: the last branch of a union merge
wins, and sources are read in the order they stand. A writer that sorts gives
the engine another pipeline, without an error. Three rules, none of which names
a field:

* the product writes YAML at one place, ``render_pipeline_yaml``, and that place
  passes ``sort_keys=False``;
* a stored text that is read back as a pipeline, which is the run document and
  the snapshot of a shared review, is written by ``declared_json`` alone;
* on the way from a saved pipeline to the engine or to the recipient of a share,
  sorted JSON is written only where nothing reads it back as a pipeline.

These rules see how text is written, not what it holds. The second one follows a
text through the local names of one function that ``=``, an annotated assignment
or ``:=`` binds. It does not follow a tuple target, ``with``, ``for``, ``+=``, an
attribute, a parameter or an enclosing function, and it does not see a stored
text passed in a ``**`` mapping. A mapping that is built again in sorted order is
no text, and the ways into a saved pipeline are not looked at.
``test_the_engine_gets_the_declared_document.py`` compares the documents.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.helpers.tree_gate import iter_gate_sources

_ROOT = Path(__file__).resolve().parents[3] / "src" / "elspeth"
_YAML_WRITERS = frozenset({"dump", "dump_all", "safe_dump", "safe_dump_all", "serialize", "serialize_all", "emit"})
_WAY_OF_A_PIPELINE = (
    "composer_mcp/session.py",
    "config_loading.py",
    "core/config.py",
    "web/composer/tools/state_inspection.py",
    "web/composer/yaml_generator.py",
    "web/coordination/repository.py",
    "web/execution/",
    "web/sessions/service.py",
    "web/sessions/shared_imports.py",
    "web/shareable_reviews/",
)
#: The names under which a stored pipeline text is written: the run document and the snapshot of a share.
_STORED_TEXTS = frozenset({"envelope_json", "snapshot_bytes"})

#: Sorted JSON on that way, and why its order cannot reach a pipeline.
_SORTED_JSON = {
    ("composer_mcp/session.py", "_read_session_snapshot"): "a check, whose text is thrown away",
    ("web/execution/envelope.py", "_digest_json"): "hashed",
    ("web/execution/preflight.py", "runtime_preflight_settings_hash"): "hashed",
    ("web/execution/diagnostics.py", "_summarize_error_payload_for_llm"): "measured",
    ("web/execution/fanout_guard.py", "annotate_pipeline_yaml_with_fanout_guard"): "a YAML comment",
    ("web/execution/secret_guard.py", "annotate_pipeline_yaml_with_secret_guard"): "a YAML comment",
    ("web/execution/service.py", "_run_token_usage_entries"): "compared",
    ("web/sessions/service.py", "_deduplicate_private_audit_drafts"): "compared",
    ("web/sessions/service.py", "_read_pipeline_settlement_replay"): "evidence of an accepted proposal, which holds no pipeline",
    ("web/sessions/service.py", "_validate_terminal_graph_review"): "compared",
    ("web/sessions/service.py", "_write_graph_recovery_receipt"): "an audit message, which holds ids only",
    ("web/shareable_reviews/service.py", "_file_manifest_fingerprint"): "hashed",
    ("web/shareable_reviews/signer.py", "to_canonical_json"): "the signed token, which holds no pipeline",
}

_Site = tuple[str, str]


def _nodes(tree: ast.AST, function: str = "") -> Iterator[tuple[str, ast.AST]]:
    """Every node with the innermost function it stands in."""
    for child in ast.iter_child_nodes(tree):
        inside = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else function
        yield inside, child
        yield from _nodes(child, inside)


def _calls(tree: ast.AST) -> Iterator[tuple[str, ast.Call]]:
    return ((inside, node) for inside, node in _nodes(tree) if isinstance(node, ast.Call))


def _yaml_writes(tree: ast.Module) -> Iterator[tuple[str, ast.Call]]:
    modules, functions = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {alias.asname or alias.name for alias in node.names if alias.name == "yaml"}
        elif isinstance(node, ast.ImportFrom) and node.module == "yaml":
            functions |= {alias.asname or alias.name for alias in node.names if alias.name in _YAML_WRITERS}
    return (
        (inside, call)
        for inside, call in _calls(tree)
        if (isinstance(call.func, ast.Name) and call.func.id in functions)
        or (
            isinstance(call.func, ast.Attribute)
            and call.func.attr in _YAML_WRITERS
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id in modules
        )
    )


def _yaml_writers(path: str, tree: ast.Module) -> set[_Site]:
    return {(path, inside) for inside, _ in _yaml_writes(tree)}


def _keeps_order(keyword: ast.keyword) -> bool:
    return isinstance(keyword.value, ast.Constant) and keyword.value.value is False


def _sorting_yaml_writers(path: str, tree: ast.Module) -> set[_Site]:
    """YAML writers without a literal ``sort_keys=False``; PyYAML sorts unless it is told not to."""
    return {
        (path, inside)
        for inside, call in _yaml_writes(tree)
        if not any(keyword.arg == "sort_keys" and _keeps_order(keyword) for keyword in call.keywords)
    }


def _called(call: ast.Call) -> str:
    return call.func.attr if isinstance(call.func, ast.Attribute) else call.func.id if isinstance(call.func, ast.Name) else ""


def _writes_declared_json(text: ast.expr, local: dict[str, list[ast.expr]]) -> bool:
    """Whether ``text`` comes from ``declared_json``, or calls nothing and so passes on a text written elsewhere."""
    if isinstance(text, ast.Name) and text.id in local:
        others = {name: values for name, values in local.items() if name != text.id}
        return all(_writes_declared_json(value, others) for value in local[text.id])
    if isinstance(text, ast.Call) and isinstance(text.func, ast.Attribute) and text.func.attr == "encode":
        return _writes_declared_json(text.func.value, local)
    if isinstance(text, ast.Call):
        return _called(text) in ("declared_json", "to_json")
    return not any(isinstance(node, ast.Call) for node in ast.walk(text))


def _assigned(node: ast.AST) -> list[tuple[str, ast.expr]]:
    """The names that a plain or annotated assignment or ``:=`` gives a value, with that value."""
    if isinstance(node, ast.Assign):
        return [(target.id, node.value) for target in node.targets if isinstance(target, ast.Name)]
    if isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and isinstance(node.target, ast.Name) and node.value is not None:
        return [(node.target.id, node.value)]
    return []


def _stored_texts_not_from_the_writer(path: str, tree: ast.Module) -> set[_Site]:
    """Stored pipeline texts that are computed on the spot by anything but ``declared_json``."""
    local: dict[str, dict[str, list[ast.expr]]] = {}
    for inside, node in _nodes(tree):
        for name, value in _assigned(node):
            local.setdefault(inside, {}).setdefault(name, []).append(value)
    found = set()
    for inside, node in _nodes(tree):
        texts = [value for name, value in _assigned(node) if name in _STORED_TEXTS]
        if isinstance(node, ast.Call):
            texts = [keyword.value for keyword in node.keywords if keyword.arg in _STORED_TEXTS]
            if _called(node) == "ExecutionEnvelope":
                texts = [*node.args, *(keyword.value for keyword in node.keywords)]
        if not all(_writes_declared_json(text, local.get(inside, {})) for text in texts):
            found.add((path, inside))
    return found


def _sorted_json(path: str, tree: ast.Module) -> set[_Site]:
    if not path.startswith(_WAY_OF_A_PIPELINE):
        return set()
    return {
        (path, inside)
        for inside, call in _calls(tree)
        if _called(call) == "canonical_json" or any(keyword.arg == "sort_keys" and not _keeps_order(keyword) for keyword in call.keywords)
    }


def _over_the_product(rule: object) -> set[_Site]:
    assert callable(rule)
    found: set[_Site] = set()
    for parsed in iter_gate_sources(_ROOT):
        found |= rule(parsed.path.relative_to(_ROOT).as_posix(), parsed.tree)
    return found


def test_pipeline_yaml_has_one_writer() -> None:
    assert _over_the_product(_yaml_writers) == {("core/config.py", "render_pipeline_yaml")}
    assert _over_the_product(_sorting_yaml_writers) == set()


def test_a_stored_pipeline_text_has_one_writer() -> None:
    assert _over_the_product(_stored_texts_not_from_the_writer) == set()


def test_sorted_json_on_the_way_to_the_engine_is_never_read_back_as_a_pipeline() -> None:
    assert _over_the_product(_sorted_json) == set(_SORTED_JSON)


@pytest.mark.parametrize(
    ("rule", "source"),
    [
        (_yaml_writers, "import yaml\ndef f(d): return yaml.dump(d)"),
        (_yaml_writers, "import yaml as y\ndef f(d): return y.safe_dump(d, sort_keys=False)"),
        (_yaml_writers, "from yaml import safe_dump as w\ndef f(d): return w(d)"),
        (_sorting_yaml_writers, "import yaml\ndef f(d): return yaml.dump(d, default_flow_style=False)"),
        (_sorting_yaml_writers, "import yaml\ndef f(d, s): return yaml.dump(d, sort_keys=s)"),
        (_stored_texts_not_from_the_writer, "def f(d): return ExecutionEnvelope(json.dumps(d, sort_keys=True))"),
        (_stored_texts_not_from_the_writer, "def f(r): return RunExecutionInput(envelope_json=json.dumps(r.envelope))"),
        (_stored_texts_not_from_the_writer, "def f(r): return replace(r, envelope_json=canonical_json(r.envelope))"),
        (_stored_texts_not_from_the_writer, "def f(d): snapshot_bytes = canonical_json(d).encode('utf-8')"),
        (
            _stored_texts_not_from_the_writer,
            "def f(r):\n    text = json.dumps(r.envelope)\n    return RunExecutionInput(envelope_json=text)",
        ),
        (_stored_texts_not_from_the_writer, "def f(r):\n    text: str = json.dumps(r.envelope)\n    return ExecutionEnvelope(text)"),
        (_stored_texts_not_from_the_writer, "def f(r):\n    if text := json.dumps(r.envelope):\n        return ExecutionEnvelope(text)"),
        (_stored_texts_not_from_the_writer, "def f(d):\n    a = canonical_json(d)\n    b = a.encode()\n    snapshot_bytes = b"),
        (_sorted_json, "def f(d): return json.dumps(d, sort_keys=True)"),
        (_sorted_json, "async def f(d, s): return json.dumps(d, sort_keys=s)"),
        (_sorted_json, "class C:\n    def f(self, d): return canonical_json(d)"),
    ],
)
def test_a_new_place_is_found(rule: object, source: str) -> None:
    assert callable(rule)
    assert rule("web/execution/new.py", ast.parse(source)) == {("web/execution/new.py", "f")}


@pytest.mark.parametrize(
    ("rule", "source"),
    [
        (_yaml_writers, "import yaml, json\ndef f(d): json.dump(d, o); return yaml.safe_load(d)"),
        (
            _stored_texts_not_from_the_writer,
            "def f(d, t): snapshot_bytes = declared_json(d).encode(); ExecutionEnvelope(declared_json(d)); ExecutionEnvelope(t.envelope_json)",
        ),
        (_sorting_yaml_writers, "import yaml\ndef f(d): return yaml.dump(d, sort_keys=False)"),
        (_stored_texts_not_from_the_writer, "def f(d):\n    a = declared_json(d)\n    a = a.encode()\n    snapshot_bytes = a"),
        (_sorted_json, "def f(d): return json.dumps(d), json.dumps(d, sort_keys=False)"),
    ],
)
def test_an_honest_place_is_left_alone(rule: object, source: str) -> None:
    assert callable(rule)
    assert rule("web/execution/new.py", ast.parse(source)) == set()
