"""Database settings and their Pydantic containers render validation errors without input."""

import ast
from collections.abc import Callable, Iterable
from importlib import import_module
from importlib.util import resolve_name
from pathlib import Path

import pytest
from pydantic import BaseModel

from tests.helpers.tree_gate import iter_gate_sources

_SRC = Path(__file__).resolve().parents[3] / "src" / "elspeth"
_PARSERS = {"validate_database_url_format", "parse_database_url"}


def _declares_url(node: ast.ClassDef) -> bool:
    """Recognize URL fields by name, type, description or default."""
    for field in node.body:
        if not isinstance(field, ast.AnnAssign) or not isinstance(field.target, ast.Name):
            continue
        name = field.target.id.lower()
        if "url" in name:
            context = f"{node.name} {name} {ast.unparse(field)}".lower()
            if name == "url" and "http" not in context:
                return True
            if any(word in context for word in ("database", "sqlalchemy", "landscape", "db_url", "postgres", "sqlite")):
                return True
    return False


def _references(node: ast.AST, module: str, imports: dict[str, str]) -> set[str]:
    """Collect callable and annotation references, including validator arguments."""
    names: set[str] = set()
    for part in ast.walk(node):
        if isinstance(part, ast.Name) and isinstance(part.ctx, ast.Load):
            names.add(part.id if part.id in _PARSERS else f"{module}.{part.id}")
        elif isinstance(part, ast.Attribute):
            if part.attr in _PARSERS:
                names.add(part.attr)
            elif isinstance(part.value, ast.Name) and part.value.id in imports:
                names.add(f"{imports[part.value.id]}.{part.attr}")
        elif isinstance(part, ast.ImportFrom):
            names.update(entry.name for entry in part.names if entry.name in _PARSERS)
    return names


def _bindings(tree: ast.Module, module: str, imports: dict[str, str]) -> dict[str, set[str]]:
    """Index module-level type aliases, validator bindings and helper functions."""
    bindings = {f"{module}.{name}": {source} for name, source in imports.items()}
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            bindings[f"{module}.{stmt.name}"] = _references(stmt, module, imports)
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.TypeAlias)) and stmt.value is not None:
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.name if isinstance(stmt, ast.TypeAlias) else stmt.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    bindings[f"{module}.{target.id}"] = _references(stmt.value, module, imports)
    return bindings


def _annotation_names(expr: ast.expr, module: str, imports: dict[str, str]) -> set[str]:
    names = _references(expr, module, imports)
    pending: list[ast.AST] = [expr]
    while pending:
        part = pending.pop()
        if isinstance(part, ast.Subscript):
            origin = ast.unparse(part.value)
            if imports.get(origin, origin).split(".")[-1] == "Literal":
                continue
        pending.extend(ast.iter_child_nodes(part))
        if isinstance(part, ast.Constant) and isinstance(part.value, str):
            try:
                annotation = ast.parse(part.value, mode="eval").body
            except (SyntaxError, ValueError):
                continue
            names.update(_annotation_names(annotation, module, imports))
    return names


def _dependencies(node: ast.ClassDef, module: str, imports: dict[str, str]) -> set[str]:
    annotations = [field.annotation for field in node.body if isinstance(field, ast.AnnAssign)]
    return {name for expr in [*node.bases, *annotations] for name in _annotation_names(expr, module, imports)}


def _missing_policy(model: type[BaseModel]) -> bool:
    # Use Pydantic's effective config, including inherited plugin policy.
    return model.model_config.get("hide_input_in_errors") is not True


def _load_class(module: str, name: str) -> object:
    return vars(import_module(module))[name]


def _discover(sources: Iterable[tuple[str, ast.Module]], load: Callable[[str, str], object] = _load_class) -> dict[str, type[BaseModel]]:
    classes = []
    bindings: dict[str, set[str]] = {}
    for source, tree in sources:
        module = source.removesuffix(".__init__")
        package = source.rpartition(".")[0]
        imports: dict[str, str] = {}
        for stmt in tree.body:
            if isinstance(stmt, ast.ImportFrom):
                origin = resolve_name("." * stmt.level + (stmt.module or ""), package)
                for entry in stmt.names:
                    imports[entry.asname or entry.name] = entry.name if entry.name in _PARSERS else f"{origin}.{entry.name}"
            elif isinstance(stmt, ast.Import):
                for entry in stmt.names:
                    root = entry.name.split(".")[0]
                    imports[entry.asname or root] = entry.name if entry.asname else root
        bindings.update(_bindings(tree, module, imports))
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.bases:
                dependencies = _dependencies(node, module, imports)
                classes.append((module, node.name, _declares_url(node), _references(node, module, imports), dependencies))
    assert classes
    validators = set(_PARSERS)
    while more := {name for name, refs in bindings.items() if not refs.isdisjoint(validators)} - validators:
        validators.update(more)
    carriers: set[str] = set()
    models: dict[str, type[BaseModel]] = {}
    while True:
        before = len(carriers)
        carriers.update({name for name, refs in bindings.items() if not refs.isdisjoint(carriers)})
        known = validators | carriers
        for module, name, direct, references, dependencies in classes:
            if not direct and references.isdisjoint(validators) and dependencies.isdisjoint(known):
                continue
            model = load(module, name)
            if isinstance(model, type) and issubclass(model, BaseModel):
                carriers.add(f"{module}.{name}")
                models[f"{module}.{name}"] = model
        if len(carriers) == before:
            break
    return models


def test_database_url_settings_hide_inputs() -> None:
    models = _discover(
        (".".join(("elspeth", *source.path.relative_to(_SRC).with_suffix("").parts)), source.tree) for source in iter_gate_sources(_SRC)
    )
    print("Database URL models", sorted(models))
    assert "elspeth.core.config.LandscapeSettings" in models
    assert "elspeth.core.config.ElspethSettings" in models
    assert "elspeth.plugins.sinks.database_sink.DatabaseSinkConfig" in models
    assert "elspeth.core.config.DatabaseSettings" in models
    assert "elspeth.web.config.WebSettings" in models
    assert not [name for name, model in models.items() if _missing_policy(model)]


@pytest.mark.parametrize(
    ("bindings", "field"),
    [
        ("", "replica_db_url: str"),
        ("", "target: Annotated[str, AfterValidator(validate_database_url_format)]"),
        ("DatabaseURL = Annotated[str, AfterValidator(validate_database_url_format)]", "dsn: DatabaseURL"),
        ("from elspeth.contracts.database_url import parse_database_url as parse", "target: Annotated[str, AfterValidator(parse)]"),
        (
            "def check(value): return parse_database_url(value)",
            "target: str\n    @field_validator('target')\n    def validate(cls, v): return check(v)",
        ),
        ("from helpers import checked as verify", "dsn: Annotated[str, AfterValidator(verify)]"),
        ("import helpers as validators", "target: Annotated[str, AfterValidator(validators.checked)]"),
    ],
)
def test_database_settings_mutant(bindings: str, field: str) -> None:
    class ReplicaSettings(BaseModel):
        target: str

    class Container(BaseModel):
        replica: ReplicaSettings

    tree = ast.parse(
        f"{bindings}\nclass Container(BaseModel):\n    replica: ReplicaSettings\nclass ReplicaSettings(BaseModel):\n    {field}"
    )
    helpers = ast.parse("check = validate_database_url_format\ndef checked(v): return check(v)")
    classes = {"ReplicaSettings": ReplicaSettings, "Container": Container}
    models = _discover([("helpers", helpers), ("settings", tree)], lambda module, name: classes[name])
    assert models == {"settings.ReplicaSettings": ReplicaSettings, "settings.Container": Container}
    assert {name for name, model in models.items() if _missing_policy(model)} == {"settings.ReplicaSettings", "settings.Container"}


def test_database_settings_distinguish_module_bindings() -> None:
    class OtherSettings(BaseModel):
        target: str

    helpers = ast.parse("check = validate_database_url_format")
    tree = ast.parse("def check(v): return v\nclass OtherSettings(BaseModel):\n    target: Annotated[str, AfterValidator(check)]")
    assert _discover([("helpers", helpers), ("settings", tree)], lambda module, name: OtherSettings) == {}


@pytest.mark.parametrize(
    ("binding", "field", "container"),
    [
        ("from .helpers import checked as verify", "target: Annotated[str, AfterValidator(verify)]", "Replica"),
        ("", "db_url: str", "'list[Replica]'"),
        ("", "db_url: str", "list['Replica']"),
    ],
)
def test_settings_container_mutant(binding: str, field: str, container: str) -> None:
    class Model(BaseModel):
        target: str

    helpers = ast.parse("def checked(v): return validate_database_url_format(v)")
    tree = ast.parse(
        f"{binding}\nclass Container(BaseModel):\n    members: {container}\n"
        f"class Replica(BaseModel):\n    {field}\nclass Other(BaseModel):\n    target: str"
    )
    models = _discover([("pkg.helpers", helpers), ("pkg.settings", tree)], lambda module, name: Model)
    assert {name for name, model in models.items() if _missing_policy(model)} == {"pkg.settings.Replica", "pkg.settings.Container"}


@pytest.mark.parametrize(
    "annotation",
    ['Literal["Replica"]', 'typing.Literal["Replica"]', 'list[Choice["Replica"]]', """'Literal["Replica"]'"""],
)
def test_literal_values_are_not_model_dependencies(annotation: str) -> None:
    class Model(BaseModel):
        target: str

    tree = ast.parse(
        "from typing import Literal as Choice\n"
        f"class Container(BaseModel):\n    mode: {annotation}\n"
        "class Replica(BaseModel):\n    db_url: str"
    )
    assert _discover([("pkg.settings", tree)], lambda module, name: Model) == {"pkg.settings.Replica": Model}
