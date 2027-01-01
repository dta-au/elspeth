"""Every Landscape PostgreSQL trigger function is admitted by the MCP audit profile.

The profile refuses any public plpgsql function it does not know, so an
unregistered trigger function makes the audit-analysis server refuse every
Landscape that carries it. PostgreSQL proofs run only under ``testcontainer``;
this guard reads the DDL the Landscape metadata actually emits for the
PostgreSQL dialect, without a database, so the default selection catches a new function.
"""

from __future__ import annotations

import json

import pg_query
from sqlalchemy import CheckConstraint, create_mock_engine
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from elspeth.core.landscape.schema import metadata
from elspeth.mcp.postgres_profile import _TRIGGER_ATTACHMENTS, _trigger_body
from elspeth.mcp.sql_policy import admit_stored_expression


def _emitted_triggers() -> tuple[set[str], dict[str, tuple[str, ...]]]:
    """The DDL the Landscape tables attach to ``after_create``.

    Read from the listeners rather than by running ``create_all`` against a
    mock engine: that run marks cyclic foreign keys for ALTER on the shared
    metadata and strips them from every later CREATE TABLE in the process.
    Dispatching just the listeners still applies their dialect conditions.
    """
    statements: list[str] = []
    engine = create_mock_engine("postgresql://", lambda ddl, *_args, **_kwargs: statements.append(ddl.statement))
    for table in metadata.tables.values():
        table.dispatch.after_create(table, engine)

    functions: set[str] = set()
    attachments: dict[str, list[str]] = {}
    for raw in json.loads(pg_query.query_parse_json(";\n".join(statements)))["stmts"]:
        stmt = raw["stmt"]
        if "CreateFunctionStmt" in stmt:
            (name,) = stmt["CreateFunctionStmt"]["funcname"]
            functions.add(name["String"]["sval"])
        elif "CreateTrigStmt" in stmt:
            trigger = stmt["CreateTrigStmt"]
            (name,) = trigger["funcname"]
            # PostgreSQL's parser supplies the catalog timing and event bits.
            bits = int(trigger.get("row", False)) | trigger.get("timing", 0) | trigger["events"]
            attachments.setdefault(name["String"]["sval"], []).append(f"{trigger['trigname']}:{trigger['relation']['relname']}:{bits}")
    return functions, {name: tuple(sorted(items, key=lambda item: item.split(":")[0])) for name, items in attachments.items()}


def test_the_instrument_sees_the_emitted_postgres_trigger_ddl() -> None:
    # Control: the audit-export functions are known to be emitted; a scan that
    # matched nothing would pass the coverage test below vacuously.
    functions, attachments = _emitted_triggers()
    assert "fn_audit_export_chunk_immutable" in functions
    assert len(functions) >= 5
    tables = {table.name for table in metadata.tables.values() if table.name.startswith("payload_")}
    assert tables == {
        "payload_store_identity",
        "payload_namespaces",
        "payload_grants",
        "payload_imports",
        "payload_uses",
        "payload_refusals",
    }
    assert {name for name in functions if name.startswith("fn_payload_")} == {f"fn_{table}_guard" for table in tables}
    assert "trg_payload_uses_insert:payload_uses:7" in attachments["fn_payload_uses_guard"]


def test_every_emitted_trigger_function_is_admitted_and_every_admission_is_emitted() -> None:
    functions, _ = _emitted_triggers()
    assert functions == set(_TRIGGER_ATTACHMENTS)


def test_admitted_attachments_match_the_emitted_triggers() -> None:
    _, emitted = _emitted_triggers()
    assert emitted == _TRIGGER_ATTACHMENTS


def test_every_admitted_function_has_one_canonical_body() -> None:
    for function in _TRIGGER_ATTACHMENTS:
        assert _trigger_body(function).strip().startswith("BEGIN"), function


def test_postgres_schema_expressions_fit_the_stored_expression_policy() -> None:
    dialect = postgresql.dialect()
    for table in metadata.tables.values():
        compiler = CreateTable(table).compile(dialect=dialect)
        columns = frozenset(table.c.keys())
        expressions = [c.sqltext for c in table.constraints if isinstance(c, CheckConstraint) and c._should_create_for_compiler(compiler)]
        expressions.extend(index.dialect_options["postgresql"]["where"] for index in table.indexes)
        for expression in expressions:
            if expression is not None:
                sql = compiler.sql_compiler.process(expression, literal_binds=True, include_table=False)
                admit_stored_expression(sql, columns)
        for column in table.c:
            if column.server_default is not None:
                admit_stored_expression(compiler.get_column_default_string(column), columns)
