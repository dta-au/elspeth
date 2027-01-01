"""Command secret metadata follows the ordinary Landscape lifecycle."""

from __future__ import annotations

import ast
import inspect
import textwrap
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, create_autospec

import pytest
from sqlalchemy import select
from structlog.testing import capture_logs
from typer.testing import CliRunner

from elspeth import cli as cli_module
from elspeth.cli import (
    _flush_command_accesses_to_existing_store,
    _load_settings_with_secrets,
    _open_command_access_store,
    _open_writable_landscape,
    _preflight_raw_settings_sink_effects,
    _resolve_command_audit_passphrase,
    app,
)
from elspeth.contracts.audit import SecretResolutionOccurrenceKind
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import secret_resolutions_table
from elspeth.core.landscape.secret_use_repository import SecretUseRepository
from elspeth.core.security.command_accesses import CommandSecretAccesses, command_accesses
from elspeth.engine.orchestrator.preflight import SinkEffectExecutionPurpose
from elspeth.plugins.infrastructure import runtime_factory


@pytest.mark.parametrize(
    ("entrypoint", "kind", "settings_expression"),
    (
        (cli_module.run, "run", "settings"),
        (cli_module.explain, "explain", "settings"),
        (cli_module.validate, "validate", "settings"),
        (cli_module.resume, "resume", "settings_file or 'settings.yaml'"),
        (cli_module.export_resume, "export_resume", "settings_file or 'settings.yaml'"),
        (cli_module.abandon, "abandon", "settings_file or 'settings.yaml'"),
        (cli_module.join, "join", "settings_file or 'settings.yaml'"),
    ),
)
def test_every_command_entrypoint_installs_its_access_collection(
    entrypoint: object,
    kind: SecretResolutionOccurrenceKind,
    settings_expression: str,
) -> None:
    function = ast.parse(textwrap.dedent(inspect.getsource(entrypoint))).body[0]
    assert isinstance(function, ast.FunctionDef)
    body = function.body[1:] if ast.get_docstring(function, clean=False) is not None else function.body
    if kind in {"run", "resume", "join"}:
        assert ast.unparse(body[0]) == "refuse_deferred_secret_validation_in_run()"
        body = body[1:]
    statement = body[0]
    assert isinstance(statement, ast.Expr)
    call = statement.value
    assert isinstance(call, ast.Call)
    assert ast.unparse(call.func) == "_record_secret_accesses"
    assert ast.literal_eval(call.args[0]) == kind
    assert ast.unparse(call.args[1]) == settings_expression
    assert len(call.args) == 2
    if kind in {"run", "validate"}:
        assert not call.keywords
    else:
        assert [(kw.arg, ast.unparse(kw.value)) for kw in call.keywords] == [
            ("database", "database"),
            ("run_id", "None if run_id == 'latest' else run_id" if kind == "explain" else "run_id"),
        ]


def _settings(path: Path, *, sqlcipher: bool = False) -> Path:
    settings = path / "settings.yaml"
    backend = "\n  backend: sqlcipher" if sqlcipher else ""
    settings.write_text(
        f"""
landscape:
  url: ${{LANDSCAPE_ADDRESS}}{backend}
payload_store:
  backend: filesystem
  base_path: {path / "payloads"}
sources:
  input:
    plugin: csv
    on_success: output
    options:
      path: input.csv
      on_validation_failure: discard
      schema: {{mode: observed}}
sinks:
  output:
    plugin: json
    on_write_failure: discard
    options:
      path: output.jsonl
      schema: {{mode: observed}}
""",
        encoding="utf-8",
    )
    return settings


def test_final_audit_open_uses_the_immediate_sqlite_lock_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    selected = tmp_path / "audit.db"
    url = f"sqlite:///{selected}"
    with LandscapeDB.from_url(url):
        pass
    opened = Mock(spec=LandscapeDB)
    from_url = create_autospec(LandscapeDB.from_url, return_value=opened)
    monkeypatch.setattr(LandscapeDB, "from_url", from_url)

    assert _open_command_access_store(url, None, no_wait=True) is opened
    from_url.assert_called_once_with(url, passphrase=None, create_tables=False, connect_args={"timeout": 0.001})


@pytest.mark.parametrize(
    ("query", "options"),
    [
        ("", "-c lock_timeout=2000"),
        ("?options=-csearch_path%3Daudit", "-csearch_path=audit -c lock_timeout=2000"),
    ],
    ids=["plain", "own-options"],
)
def test_final_postgres_audit_open_bounds_both_connections_and_lock_wait(
    monkeypatch: pytest.MonkeyPatch,
    query: str,
    options: str,
) -> None:
    opened = Mock(spec=LandscapeDB)
    from_url = create_autospec(LandscapeDB.from_url, return_value=opened)
    monkeypatch.setattr(LandscapeDB, "from_url", from_url)
    url = f"postgresql+psycopg://operator@database.invalid/audit{query}"

    assert _open_command_access_store(url, None, no_wait=True) is opened

    writable_kwargs = from_url.call_args.kwargs["connect_args"]
    assert writable_kwargs["connect_timeout"] == 2
    assert writable_kwargs["options"] == options


def test_flush_with_no_accesses_does_not_open_the_store(monkeypatch: pytest.MonkeyPatch) -> None:
    config = SimpleNamespace(landscape=SimpleNamespace(url="sqlite:///unused.db"))
    open_store = create_autospec(_open_command_access_store, side_effect=AssertionError("empty collector opened the store"))
    monkeypatch.setattr("elspeth.cli._open_command_access_store", open_store)

    with command_accesses("run"):
        _flush_command_accesses_to_existing_store(config, None)

    open_store.assert_not_called()


def test_flush_with_one_access_opens_the_store_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    url = f"sqlite:///{tmp_path / 'existing.db'}"
    config = SimpleNamespace(landscape=SimpleNamespace(url=url))
    db = LandscapeDB.from_url(url)
    open_store = create_autospec(_open_command_access_store, return_value=db)
    monkeypatch.setattr("elspeth.cli._open_command_access_store", open_store)

    with command_accesses("run") as accesses:
        accesses.environment("DECLARED_VALUE")
        _flush_command_accesses_to_existing_store(config, None)

    open_store.assert_called_once_with(url, None, no_wait=True)


def test_normal_writer_open_uses_the_immediate_audit_write_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Mock(spec=LandscapeDB)
    accesses = create_autospec(CommandSecretAccesses, instance=True)
    monkeypatch.setattr(LandscapeDB, "from_url", create_autospec(LandscapeDB.from_url, return_value=db))
    monkeypatch.setattr(cli_module, "active_accesses", create_autospec(cli_module.active_accesses, return_value=accesses))
    config = SimpleNamespace(
        landscape=SimpleNamespace(
            dump_to_jsonl=False,
            dump_to_jsonl_path=None,
            dump_to_jsonl_fail_on_error=False,
            dump_to_jsonl_include_payloads=False,
            dump_to_jsonl_payload_base_path=None,
        ),
        payload_store=SimpleNamespace(base_path=tmp_path),
    )

    assert _open_writable_landscape(config, db_url="sqlite:///:memory:", passphrase=None, create_tables=False) is db
    accesses.store_accesses.assert_called_once_with(db, no_wait=True)


@pytest.mark.parametrize("occurrence_kind", ("run", "explain", "validate", "resume", "export_resume", "abandon", "join"))
def test_loading_never_creates_or_opens_the_selected_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    occurrence_kind: SecretResolutionOccurrenceKind,
) -> None:
    selected = tmp_path / "runs" / "audit.db"
    settings = _settings(tmp_path)
    monkeypatch.setenv("LANDSCAPE_ADDRESS", f"sqlite:///{selected}")
    open_store = create_autospec(_open_command_access_store, side_effect=AssertionError("settings load opened the Landscape"))
    monkeypatch.setattr("elspeth.cli._open_command_access_store", open_store)

    with command_accesses(occurrence_kind) as accesses:
        loaded = _load_settings_with_secrets(settings)
        accesses.set_store_opener(lambda: None)

    assert loaded.settings.landscape.url == f"sqlite:///{selected}"
    open_store.assert_not_called()
    assert not selected.exists()
    assert not selected.parent.exists()


@pytest.mark.parametrize("occurrence_kind", ("explain", "resume", "abandon", "export_resume", "join"))
def test_sqlcipher_override_reads_declared_passphrase_without_store_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    occurrence_kind: SecretResolutionOccurrenceKind,
) -> None:
    settings = _settings(tmp_path, sqlcipher=True)
    settings.write_text(
        f"""
landscape:
  url: sqlite:///{tmp_path / "configured.db"}
  backend: sqlcipher
payload_store:
  backend: filesystem
  base_path: {tmp_path / "payloads"}
sources:
  input:
    plugin: csv
    on_success: output
    options:
      path: input.csv
      on_validation_failure: discard
      schema: {{mode: observed}}
sinks:
  output:
    plugin: json
    on_write_failure: discard
    options:
      path: output.jsonl
      schema: {{mode: observed}}
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("ELSPETH_AUDIT_KEY", "ordinary invented material 9371")
    with command_accesses(occurrence_kind, store_url_override=f"sqlite:///{tmp_path / 'selected.db'}") as accesses:
        loaded = _load_settings_with_secrets(settings)
        _resolve_command_audit_passphrase(loaded.settings)
        accesses.set_store_opener(lambda: None)
        assert [item.declaration.env_var_name for item in accesses.waiting_accesses] == ["ELSPETH_AUDIT_KEY"]


def test_declared_sink_override_is_deferred_until_recorded_loading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = tmp_path / "settings.yaml"
    settings.write_text(
        """
sinks:
  output:
    plugin: database
    options:
      url: sqlite:///literal.db
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("ELSPETH_SINKS__OUTPUT__OPTIONS__URL", "${DATABASE_SINK_URL}")
    validate = create_autospec(runtime_factory.validate_sink_effect_eligibility_from_raw_config, return_value={})
    monkeypatch.setattr(runtime_factory, "validate_sink_effect_eligibility_from_raw_config", validate)

    _preflight_raw_settings_sink_effects(settings, purpose=SinkEffectExecutionPurpose.FRESH)

    assert "ELSPETH_SINKS__OUTPUT__OPTIONS__URL" in validate.call_args.kwargs["deferrable_env_vars"]


def test_declared_sink_override_and_nested_reference_are_recorded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected = tmp_path / "audit.db"
    with LandscapeDB.from_url(f"sqlite:///{selected}"):
        pass
    settings = tmp_path / "settings.yaml"
    settings.write_text(
        f"""
landscape:
  url: sqlite:///{selected}
payload_store:
  backend: filesystem
  base_path: {tmp_path / "payloads"}
sources:
  primary:
    plugin: csv
    on_success: output
    options:
      path: input.csv
      schema: {{mode: fixed, fields: ['value: str']}}
      on_validation_failure: discard
sinks:
  output:
    plugin: database
    on_write_failure: discard
    options:
      url: sqlite:///literal.db
      table: output
      schema: {{mode: fixed, fields: ['value: str']}}
      if_exists: append
""",
        encoding="utf-8",
    )
    (tmp_path / "input.csv").write_text("value\nexample\n", encoding="utf-8")
    monkeypatch.setenv("ELSPETH_SINKS__OUTPUT__OPTIONS__URL", "${DATABASE_SINK_URL}")
    monkeypatch.setenv("DATABASE_SINK_URL", f"sqlite:///{tmp_path / 'sink.db'}")

    with command_accesses("validate") as accesses:
        _load_settings_with_secrets(settings)
    assert accesses.occurrence_id is not None
    with LandscapeDB.from_url(f"sqlite:///{selected}", create_tables=False) as db:
        rows = SecretUseRepository(db).get_for_occurrence(accesses.occurrence_id)
    assert [(row.env_var_name, row.outcome) for row in rows] == [
        ("ELSPETH_SINKS__OUTPUT__OPTIONS__URL", "success"),
        ("DATABASE_SINK_URL", "success"),
    ]


def test_declared_material_is_absent_from_validate_output_logs_and_landscape(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    material = "ordinary invented material 7426"
    selected = tmp_path / "audit.db"
    with LandscapeDB.from_url(f"sqlite:///{selected}"):
        pass
    settings = tmp_path / "settings.yaml"
    settings.write_text(
        f"""
landscape:
  url: sqlite:///{selected}
payload_store:
  backend: filesystem
  base_path: {tmp_path / "payloads"}
sources:
  primary:
    plugin: csv
    on_success: output
    options:
      path: {tmp_path / "input.csv"}
      schema: {{mode: fixed, fields: ['value: str']}}
      on_validation_failure: discard
sinks:
  output:
    plugin: database
    on_write_failure: discard
    options:
      url: ${{DATABASE_SINK_URL}}
      table: output
      schema: {{mode: fixed, fields: ['value: str']}}
      if_exists: append
""",
        encoding="utf-8",
    )
    (tmp_path / "input.csv").write_text("value\nexample\n", encoding="utf-8")
    monkeypatch.setenv("DATABASE_SINK_URL", material)

    with capture_logs() as logs:
        result = CliRunner().invoke(app, ["validate", "--settings", str(settings)])

    assert material not in result.output
    assert material not in repr(result.exception)
    assert material not in repr(logs)
    assert material.encode() not in selected.read_bytes()
    with LandscapeDB.from_url(f"sqlite:///{selected}", create_tables=False) as db, db.connection() as connection:
        names = connection.execute(select(secret_resolutions_table.c.env_var_name)).scalars().all()
    assert "DATABASE_SINK_URL" in names
