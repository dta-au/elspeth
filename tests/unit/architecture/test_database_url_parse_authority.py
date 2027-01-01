"""SQLAlchemy URL parsing and engine construction in src/elspeth.

Tests use throwaway engines, elspeth-lints is development tooling, and
examples/database_sink/seed.py builds a local SQLite path. Those literal
or local targets do not carry configured production database URLs.
"""

import ast
from collections import Counter
from pathlib import Path

import pytest

from tests.helpers.tree_gate import iter_gate_sources

_SRC = Path(__file__).resolve().parents[3] / "src" / "elspeth"
_OWNER = Path("contracts/database_url.py")
_ENGINES = {"create_engine", "create_async_engine", "create_pool_from_url", "create_async_pool_from_url", "create_mock_engine"}
_CONFIG_FACTORIES = {"engine_from_config", "async_engine_from_config"}
_STDLIB = {"urlparse", "urlsplit"}

# Each entry accounts for one call. SQLite file URIs and the ACA spelling
# check follow DSN parsing. All other calls operate on non-DSN inputs.
_REVIEWED_CALLS = {
    "cli.py": ("_validate_existing_sqlite_db_url",),
    "contracts/audited_url.py": ("_judge_url", "for_address", "read_recorded_url"),
    "contracts/credential_material.py": ("_parse_url",),
    "contracts/plugin_policy_audit.py": ("__post_init__",),
    "contracts/results.py": ("_require_no_artifact_uri_credentials",),
    "contracts/sink_effects.py": ("_reject_credential_bearing_reference", "UncertainWrite.describe"),
    "contracts/url.py": ("SanitizedWebhookUrl.__post_init__", "SanitizedWebhookUrl.from_raw_url"),
    "core/browser/boundary.py": ("_request_record",),
    "core/config.py": ("validate_vault_url_format",),
    "core/llm_provider_validation.py": ("validate_gateway_endpoint", "validate_openrouter_profile_base_url"),
    "core/security/web.py": ("_parse_url_for_validation",),
    "core/url_validation.py": ("parse_credential_url_components",),
    "engine/orchestrator/call_mode_session.py": ("verify_call",),
    "plugins/infrastructure/azure_auth.py": ("validate_account_url_https",),
    "plugins/infrastructure/clients/dataverse.py": ("for_source_read", "_https_origin", "__init__", "_validate_url_ssrf"),
    "plugins/infrastructure/clients/http.py": ("_extract_provider",),
    "plugins/infrastructure/clients/power_automate.py": ("_verify_preflight", "post_json"),
    "plugins/infrastructure/clients/retrieval/azure_search.py": ("_verify_preflight_request", "validate_auth"),
    "plugins/infrastructure/power_automate.py": ("_split_https_url",),
    "plugins/llm/config_validation.py": ("normalize_openrouter_base_url",),
    "plugins/sinks/_local_file_effects.py": ("predecessor_local_path",),
    "plugins/sinks/aws_s3_sink.py": ("_validate_endpoint",),
    "plugins/sinks/dataverse.py": ("_effect_target",),
    "plugins/sinks/power_automate.py": ("_initialize",),
    "plugins/sources/aws_s3_source.py": ("_validate_endpoint",),
    "plugins/transforms/azure/ai_search.py": ("__init__",),
    "plugins/transforms/azure/analyze_lro.py": ("validate_azure_ai_endpoint", "_request_for_row"),
    "plugins/transforms/azure/analyze_result.py": (
        "operation_location_host_matches",
        "operation_location_host_matches",
        "operation_id_from_url",
    ),
    "plugins/transforms/azure/base.py": ("_validate_azure_content_safety_endpoint",),
    "plugins/transforms/web_scrape_json_extraction.py": ("check_json_source_url",),
    "telemetry/exporters/otlp.py": ("_validate_endpoint",),
    "web/_acceptance_common/http_client.py": ("normalize_acceptance_origin", "_request_bounded"),
    "web/_aws_ecs_acceptance/ecs_metadata.py": ("fetch_task_identity",),
    "web/_aws_ecs_acceptance/receipt_contracts.py": ("resolve_exec_receipt_env",),
    "web/_aws_ecs_acceptance/scenario_inventory.py": ("_validate_resolved_scenario_values", "_validate_resolved_scenario_values"),
    "web/auth/routes.py": ("_trusted_request_origin",),
    "web/auth/urls.py": ("_parse_https_url",),
    "web/composer/advisor_request.py": ("build_advisor_request_options",),
    "web/composer/source_inspection.py": ("_redact_url_candidate",),
    "web/composer/strict_transport.py": ("_selected_host", "_selected_host", "_selected_host"),
    "web/config.py": (
        "_is_loopback_or_private_origin",
        "_is_loopback_origin",
        "_validate_composer_endpoint_base_url",
        "_validate_public_base_url",
    ),
    "web/deployment_contract.py": ("_has_approved_aca_tls_query",),
    "web/execution/discard_summary.py": ("_sqlite_database_file_missing",),
    "web/prompt_guard_config.py": ("validate_endpoint",),
}


def _name(expr: ast.expr) -> str:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    return ""


def _aliases(tree: ast.Module) -> dict[str, str]:
    """Track import aliases and simple assignments."""
    names = {name: name for name in _ENGINES | _CONFIG_FACTORIES | _STDLIB | {"make_url", "_parse_url", "URL"}}
    bindings: list[tuple[str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for entry in node.names:
                name = entry.name.split(".")[-1]
                if name in names:
                    names[entry.asname or name] = name
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            values = node.value.values if isinstance(node.value, ast.BoolOp) else [node.value]
            bindings.extend((target.id, _name(value)) for target in targets if isinstance(target, ast.Name) for value in values)
    changed = True
    while changed:
        changed = False
        for target, source in bindings:
            if source in names and target not in names:
                names[target] = names[source]
                changed = True
    return names


def _imports_parser(tree: ast.Module) -> bool:
    """Require the canonical import and a single meaning for the parser name."""
    found = False
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for entry in node.names:
                if (entry.asname or entry.name) != "parse_database_url":
                    continue
                if not (
                    isinstance(node, ast.ImportFrom)
                    and node.module == "elspeth.contracts.database_url"
                    and node.level == 0
                    and entry.name == "parse_database_url"
                ):
                    return False
                found = True
        elif (
            (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == "parse_database_url")
            or (isinstance(node, ast.arg) and node.arg == "parse_database_url")
            or (isinstance(node, ast.Name) and node.id == "parse_database_url" and not isinstance(node.ctx, ast.Load))
        ):
            return False
    return found


def _is_parse(expr: ast.expr) -> bool:
    return isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "parse_database_url"


def _owned_argument(call: ast.Call, arg: ast.expr | None, parents: dict[ast.AST, ast.AST]) -> bool:
    """Accept a direct parse or a local initialized on the path to this call.

    The initializer must precede the call in an enclosing statement list,
    optionally inside a single-statement try whose handlers all exit.
    Further writes may only apply URL.set to that same local.
    """
    if arg is None:
        return False
    if _is_parse(arg):
        return True
    if not isinstance(arg, ast.Name):
        return False

    scope: ast.AST = call
    earlier: set[ast.stmt] = set()
    while not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module, ast.Lambda, ast.ClassDef)):
        parent = parents[scope]
        if isinstance(scope, ast.stmt):
            for _, body in ast.iter_fields(parent):
                if isinstance(body, list) and scope in body:
                    for statement in body[: body.index(scope)]:
                        earlier.add(statement)
                        if (
                            isinstance(statement, ast.Try)
                            and len(statement.body) == 1
                            and not statement.finalbody
                            and not statement.orelse
                            and all(isinstance(handler.body[-1], (ast.Return, ast.Raise)) for handler in statement.handlers)
                        ):
                            earlier.add(statement.body[0])
        scope = parent

    initialized = False
    for node in ast.walk(scope):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler)) and node.name == arg.id:
            return False
        if isinstance(node, ast.alias) and (node.asname or node.name.split(".")[0]) == arg.id:
            return False
        if not isinstance(node, ast.Name) or node.id != arg.id or isinstance(node.ctx, ast.Load):
            continue
        binding = parents[node]
        if not isinstance(binding, ast.Assign) or len(binding.targets) != 1:
            return False
        value = binding.value
        if binding in earlier and _is_parse(value):
            initialized = True
        elif not (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Attribute)
            and value.func.attr == "set"
            and isinstance(value.func.value, ast.Name)
            and value.func.value.id == arg.id
        ):
            return False
    return initialized


_PARTS = ("username", "password", "host", "port", "database")
_READ_ONLY_DATABASE = ast.parse("""f'file:{quote(str(Path(parsed.database).absolute()), safe="/")}'""", mode="eval").body


def _part_errors(call: ast.Call, aliases: dict[str, str], parents: dict[ast.AST, ast.AST], imports_parser: bool) -> list[str]:
    """Accept parsed components, explicit removal, integer ports and the read-only SQLite URI."""
    if not isinstance(call.func, ast.Attribute):
        return []
    receiver = call.func.value
    if call.func.attr == "set":
        # Distinguish positional URL.set from unrelated setters (XML, context variables).
        if not any(kw.arg in _PARTS for kw in call.keywords) and not (
            _name(receiver).lower().endswith("url") or _owned_argument(call, receiver, parents)
        ):
            return []
    elif call.func.attr != "create" or aliases.get(_name(receiver)) != "URL":
        return []
    if any(isinstance(arg, ast.Starred) for arg in call.args) or any(kw.arg is None for kw in call.keywords):
        return [f"{call.lineno}: URL parts must be explicit"]
    parts = dict(zip(_PARTS, call.args[1:], strict=False))
    parts.update({kw.arg: kw.value for kw in call.keywords if kw.arg is not None and kw.arg in _PARTS})
    errors = []
    for key, value in parts.items():
        if isinstance(value, ast.Constant) and (value.value is None or (key == "port" and type(value.value) is int)):
            continue
        if imports_parser and isinstance(value, ast.Attribute) and value.attr == key and _owned_argument(call, value.value, parents):
            continue
        if (
            key == "database"
            and imports_parser
            and isinstance(receiver, ast.Name)
            and _owned_argument(call, receiver, parents)
            and receiver.id == "parsed"
            and ast.dump(value) == ast.dump(_READ_ONLY_DATABASE)
        ):
            continue
        errors.append(f"{call.lineno}: raw URL part {key}")
    return errors


def _violations(tree: ast.Module, *, owner: bool = False, path: Path | None = None) -> list[str]:
    aliases = _aliases(tree)
    local_parser = any(isinstance(stmt, ast.FunctionDef) and stmt.name == "_parse_url" for stmt in tree.body)
    banned = {"_parse_url"} if owner else {"make_url", "_parse_url"}
    errors: list[str] = []
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    imports_parser = _imports_parser(tree)
    reviewed = Counter(_REVIEWED_CALLS.get(str(path), ()))
    for node in ast.walk(tree):
        if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load) and aliases.get(_name(node)) in _ENGINES:
            parent = parents[node]
            if not isinstance(parent, ast.Call) or parent.func is not node:
                errors.append(f"{node.lineno}: engine factory used as a value")
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for entry in node.names:
                parser = entry.name.split(".")[-1]
                if parser in banned:
                    errors.append(f"{node.lineno}: {parser} import")
        if not isinstance(node, ast.Call):
            continue
        errors.extend(_part_errors(node, aliases, parents, imports_parser))
        name = aliases.get(_name(node.func))
        if name in _STDLIB:
            scope: ast.AST = node
            while scope in parents and not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
                scope = parents[scope]
            site = scope.name if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)) else "<module>"
            container = parents.get(scope)
            if path in (Path("contracts/url.py"), Path("contracts/sink_effects.py")) and isinstance(container, ast.ClassDef):
                site = f"{container.name}.{site}"
            file_uri = {
                ("cli.py", "_validate_existing_sqlite_db_url"): "urlsplit(db_path)",
                ("contracts/sink_effects.py", "UncertainWrite.describe"): "urlsplit(target)",
                ("web/execution/discard_summary.py", "_sqlite_database_file_missing"): "urlparse(database)",
            }.get((str(path), site))
            if file_uri is not None and ast.dump(node) != ast.dump(ast.parse(file_uri, mode="eval").body):
                errors.append(f"{node.lineno}: expected {file_uri} in {site}")
            if reviewed[site]:
                reviewed[site] -= 1
            else:
                errors.append(f"{node.lineno}: {name} call in {site}")
        elif name in banned:
            if local_parser and isinstance(node.func, ast.Name) and node.func.id == "_parse_url":
                continue
            errors.append(f"{node.lineno}: {name} call")
        elif name in _CONFIG_FACTORIES:
            errors.append(f"{node.lineno}: {name} takes configuration")
        elif name in _ENGINES:
            arg = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "url"), None)
            if not imports_parser or not _owned_argument(node, arg, parents):
                errors.append(f"{node.lineno}: {name} requires a parsed URL")
    errors.extend(f"missing reviewed call in {site}" for site in reviewed.elements())
    return errors


def test_database_url_parse_authority() -> None:
    scanned: set[Path] = set()
    failures: list[str] = []
    for source in iter_gate_sources(_SRC):
        path = source.path.relative_to(_SRC)
        scanned.add(path)
        if path == _OWNER:
            assert any("make_url call" in issue for issue in _violations(source.tree))
        failures.extend(f"{path}:{issue}" for issue in _violations(source.tree, owner=path == _OWNER, path=path))
    assert scanned
    assert _OWNER in scanned
    assert {Path(name) for name in _REVIEWED_CALLS} <= scanned
    assert not failures, "\n".join(failures)


@pytest.mark.parametrize(
    ("binding", "call"),
    [
        ("from urllib.parse import urlparse", "urlparse"),
        ("from urllib.parse import urlsplit as read", "read"),
        ("import urllib.parse as p", "p.urlparse"),
        ("import urllib.parse\nread = urllib.parse.urlsplit", "read"),
    ],
)
def test_standard_parser_recorder_mutant(binding: str, call: str) -> None:
    tree = ast.parse(f"{binding}\nclass Recorder:\n    def record(self, value): return {call}(value)")
    assert any("call in record" in issue for issue in _violations(tree))


def test_reviewed_parser_call_multiplicity() -> None:
    path = Path("contracts/results.py")
    site = "_require_no_artifact_uri_credentials"
    prefix = f"def {site}(value):\n"
    call = "    urlparse(value)\n"
    assert _violations(ast.parse(prefix + call), path=path) == []
    assert _violations(ast.parse(prefix + call * 2), path=path) == [f"3: urlparse call in {site}"]
    assert _violations(ast.parse(prefix + "    pass"), path=path) == [f"missing reviewed call in {site}"]


def test_reviewed_sqlite_argument_mutant() -> None:
    site = "_validate_existing_sqlite_db_url"
    tree = ast.parse(f"def {site}(raw): return urlsplit(raw)")
    assert _violations(tree, path=Path("cli.py")) == [f"1: expected urlsplit(db_path) in {site}"]


def test_reviewed_sink_target_argument_mutant() -> None:
    path = Path("contracts/sink_effects.py")
    source = (_SRC / path).read_text(encoding="utf-8")
    mutated = source.replace("urlsplit(target)", "urlsplit(raw)")
    [error] = _violations(ast.parse(mutated), path=path)
    assert error.endswith("expected urlsplit(target) in UncertainWrite.describe")


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("make_url(raw)", "make_url call"),
        ("from sqlalchemy.engine.url import _parse_url as parse", "_parse_url import"),
        ("from sqlalchemy.engine.url import _parse_url as parse\nparse(raw)", "_parse_url call"),
        ("sqlalchemy.engine.url._parse_url(raw)", "_parse_url call"),
        ("def _parse_url(value): return value\nsa._parse_url(raw)", "_parse_url call"),
        ("from other.module import make_url as parse", "make_url import"),
        ("from sqlalchemy import make_url as parse\nparse(raw)", "make_url call"),
        ("sqlalchemy.engine.url.make_url(raw)", "make_url call"),
        ("parse = sa.make_url\nparse(raw)", "make_url call"),
        ("parse: Callable = sa.make_url\nparse(raw)", "make_url call"),
        ("url = 'sqlite://'\ncreate_engine(url)", "create_engine requires"),
        ("create_engine('sqlite://')", "create_engine requires"),
        ("url = 'sqlite://'\ncreate_async_engine(url)", "create_async_engine requires"),
        ("from sqlalchemy import create_engine as build\nbuild(url=raw)", "create_engine requires"),
        ("factory = injected or create_engine\nfactory(raw)", "create_engine requires"),
        ("submit(create_engine, raw)", "factory used as a value"),
        ("def run(factory=sa.create_async_engine): pass", "factory used as a value"),
        ("from sqlalchemy import create_engine as build\npartial(build, raw)", "factory used as a value"),
        ("URL.create('postgresql', None, None, None, raw)", "raw URL part port"),
        ("try:\n    url = parse_database_url(raw)\nexcept ValueError:\n    pass\nURL.create(host=url.host)", "raw URL part host"),
        ("url = parse_database_url(raw)\nurl.set(**parts)", "URL parts must be explicit"),
        ("from other import parse_database_url\ncreate_engine(parse_database_url(raw))", "create_engine requires"),
        ("parse_database_url = str\ncreate_engine(parse_database_url(raw))", "create_engine requires"),
        ("url = parse_database_url(raw)\nurl = raw\ncreate_engine(url)", "create_engine requires"),
        ("def other():\n    url = parse_database_url(raw)\ndef build(url):\n    create_engine(url)", "create_engine requires"),
        ("sa.create_pool_from_url(raw)", "create_pool_from_url requires"),
        ("sa.create_async_pool_from_url(raw)", "create_async_pool_from_url requires"),
        ("sa.create_mock_engine(raw, executor)", "create_mock_engine requires"),
        ("sa.engine_from_config(config)", "engine_from_config takes"),
        ("sa.async_engine_from_config(config)", "async_engine_from_config takes"),
    ],
)
def test_rejects_unowned_parse(source: str, expected: str) -> None:
    tree = ast.parse("from elspeth.contracts.database_url import parse_database_url\n" + source)
    assert any(expected in issue for issue in _violations(tree))


@pytest.mark.parametrize("method", ["url.set(", "URL.create('postgresql', ", "sa.engine.URL.create('postgresql', "])
@pytest.mark.parametrize("part", _PARTS)
def test_url_parts_require_parsed_values(method: str, part: str) -> None:
    prefix = "from elspeth.contracts.database_url import parse_database_url\nurl = parse_database_url(raw)\n"
    assert _violations(ast.parse(prefix + f"{method}{part}=url.{part})")) == []
    for value in ("raw", "'text'", f"other.{part}"):
        assert any(f"raw URL part {part}" in issue for issue in _violations(ast.parse(prefix + f"{method}{part}={value})")))


@pytest.mark.parametrize(
    "source",
    [
        "create_engine(parse_database_url(raw))",
        "url = parse_database_url(raw)\ncreate_engine(url)",
        "url = parse_database_url(raw)\nif ro:\n    url = url.set(database=url.database)\ncreate_engine(url)",
        "sa.create_async_engine(parse_database_url(raw))",
        "submit(create_engine(parse_database_url(raw)))",
        "URL.create('postgresql', password=None, port=5432)",
        "try:\n    url = parse_database_url(raw)\nexcept ValueError:\n    raise\nURL.create('postgresql', host=url.host)",
        "url = parse_database_url(raw)\nurl.set(query=options)",
        "# make_url(raw)\ntext = 'make_url('",
        "def _parse_url(value): return value\n_parse_url(raw)",
    ],
)
def test_accepts_owned_parse_or_plain_text(source: str) -> None:
    tree = ast.parse("from elspeth.contracts.database_url import parse_database_url\n" + source)
    assert _violations(tree) == []
