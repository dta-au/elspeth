"""No place writes a pipeline document with its keys sorted.

The order of a mapping is part of a pipeline: the last branch of a union merge
wins, and sources are read in the order they stand. A writer that sorts gives
the engine another pipeline, without an error. Three rules, none of which names
a field:

* the product writes YAML at one place, ``render_pipeline_yaml``;
* the stored run document gets its text from ``write_run_document`` alone;
* between a saved pipeline and the engine, sorted JSON is written only where
  the text is hashed or is a comment, never read back as a pipeline.

These rules see how text is written, not what it holds.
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
_WAY_TO_THE_ENGINE = ("config_loading.py", "core/config.py", "web/composer/yaml_generator.py", "web/execution/")

#: Sorted JSON on the way to the engine, and why its order cannot reach a run.
_SORTED_JSON = {
    ("web/execution/envelope.py", "_digest_json"): "hashed",
    ("web/execution/preflight.py", "runtime_preflight_settings_hash"): "hashed",
    ("web/execution/diagnostics.py", "_summarize_error_payload_for_llm"): "measured",
    ("web/execution/fanout_guard.py", "annotate_pipeline_yaml_with_fanout_guard"): "a YAML comment",
    ("web/execution/secret_guard.py", "annotate_pipeline_yaml_with_secret_guard"): "a YAML comment",
}

_Site = tuple[str, str]


def _calls(tree: ast.AST, function: str = "") -> Iterator[tuple[str, ast.Call]]:
    """Every call with the innermost function it stands in."""
    for child in ast.iter_child_nodes(tree):
        inside = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else function
        if isinstance(child, ast.Call):
            yield inside, child
        yield from _calls(child, inside)


def _yaml_writers(path: str, tree: ast.Module) -> set[_Site]:
    modules, functions = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {alias.asname or alias.name for alias in node.names if alias.name == "yaml"}
        elif isinstance(node, ast.ImportFrom) and node.module == "yaml":
            functions |= {alias.asname or alias.name for alias in node.names if alias.name in _YAML_WRITERS}
    return {
        (path, inside)
        for inside, call in _calls(tree)
        if (isinstance(call.func, ast.Name) and call.func.id in functions)
        or (
            isinstance(call.func, ast.Attribute)
            and call.func.attr in _YAML_WRITERS
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id in modules
        )
    }


def _called(call: ast.Call) -> str:
    return call.func.attr if isinstance(call.func, ast.Attribute) else call.func.id if isinstance(call.func, ast.Name) else ""


def _run_document_texts_not_from_the_writer(path: str, tree: ast.Module) -> set[_Site]:
    """Run document texts that are computed at the spot by anything but ``write_run_document``.

    A name or attribute passes on a text that was written elsewhere.
    """
    found = set()
    for inside, call in _calls(tree):
        texts = [keyword.value for keyword in call.keywords if keyword.arg in ("envelope_json", "serialized")]
        if _called(call) == "ExecutionEnvelope":
            texts += call.args
        for text in texts:
            passed_on = isinstance(text, (ast.Name, ast.Attribute))
            if not passed_on and not (isinstance(text, ast.Call) and _called(text) in ("write_run_document", "to_json")):
                found.add((path, inside))
    return found


def _sorted_json(path: str, tree: ast.Module) -> set[_Site]:
    if not path.startswith(_WAY_TO_THE_ENGINE):
        return set()
    return {
        (path, inside)
        for inside, call in _calls(tree)
        if _called(call) == "canonical_json"
        or any(
            keyword.arg == "sort_keys" and not (isinstance(keyword.value, ast.Constant) and keyword.value.value is False)
            for keyword in call.keywords
        )
    }


def _over_the_product(rule: object) -> set[_Site]:
    assert callable(rule)
    found: set[_Site] = set()
    for parsed in iter_gate_sources(_ROOT):
        found |= rule(parsed.path.relative_to(_ROOT).as_posix(), parsed.tree)
    return found


def test_pipeline_yaml_has_one_writer() -> None:
    assert _over_the_product(_yaml_writers) == {("core/config.py", "render_pipeline_yaml")}


def test_the_stored_run_document_has_one_writer() -> None:
    assert _over_the_product(_run_document_texts_not_from_the_writer) == set()


def test_sorted_json_on_the_way_to_the_engine_is_never_read_back_as_a_pipeline() -> None:
    assert _over_the_product(_sorted_json) == set(_SORTED_JSON)


@pytest.mark.parametrize(
    ("rule", "source"),
    [
        (_yaml_writers, "import yaml\ndef f(d): return yaml.dump(d)"),
        (_yaml_writers, "import yaml as y\ndef f(d): return y.safe_dump(d, sort_keys=False)"),
        (_yaml_writers, "from yaml import safe_dump as w\ndef f(d): return w(d)"),
        (_run_document_texts_not_from_the_writer, "def f(d): return ExecutionEnvelope(json.dumps(d, sort_keys=True))"),
        (_run_document_texts_not_from_the_writer, "def f(r): return RunExecutionInput(envelope_json=json.dumps(r.envelope))"),
        (_run_document_texts_not_from_the_writer, "def f(r): return replace(r, envelope_json=canonical_json(r.envelope))"),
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
            _run_document_texts_not_from_the_writer,
            "def f(d, t): ExecutionEnvelope(write_run_document(d)); ExecutionEnvelope(t.envelope_json)",
        ),
        (_sorted_json, "def f(d): return json.dumps(d), json.dumps(d, sort_keys=False)"),
    ],
)
def test_an_honest_place_is_left_alone(rule: object, source: str) -> None:
    assert callable(rule)
    assert rule("web/execution/new.py", ast.parse(source)) == set()
