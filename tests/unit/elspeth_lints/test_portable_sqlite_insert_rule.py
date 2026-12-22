"""Tests for the portable SQLite insert-builder contract rule.

Scope. Builders are paired by reference within a function, not by whether each
one is called. In a module without a PostgreSQL builder the rule reports builder
imports and direct calls.
"""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

import pytest

from elspeth_lints.core.ast_walker import ParsedPythonFile, walk_python_files
from elspeth_lints.core.protocols import Finding
from elspeth_lints.rules.contract_invariants.portable_sqlite_insert.rule import find_portable_sqlite_insert_findings

REPO_ROOT = Path(__file__).resolve().parents[3]
PRODUCT_ROOT = REPO_ROOT / "src" / "elspeth"


def test_sqlite_only_insert_import_is_rejected() -> None:
    findings = _analyze(
        """
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        def write(conn, table, values):
            return conn.execute(sqlite_insert(table).values(**values))
        """
    )

    assert len(findings) == 1
    assert findings[0].rule_id == "contract_invariants.portable_sqlite_insert"
    assert findings[0].line == 2


def test_paired_imports_and_both_dialect_branches_are_accepted() -> None:
    findings = _analyze(
        """
        from sqlalchemy.dialects.postgresql import insert as postgresql_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        def write(conn, table, values):
            dialect = conn.dialect.name
            if dialect == "sqlite":
                stmt = sqlite_insert(table).values(**values)
            elif dialect == "postgresql":
                stmt = postgresql_insert(table).values(**values)
            else:
                raise NotImplementedError(dialect)
            return conn.execute(stmt)
        """
    )

    assert findings == []


def test_postgresql_import_without_both_dialect_branches_is_rejected() -> None:
    findings = _analyze(
        """
        from sqlalchemy.dialects.postgresql import insert as postgresql_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        def write(conn, table, values):
            if conn.dialect.name == "sqlite":
                return sqlite_insert(table).values(**values)
            return postgresql_insert(table).values(**values)
        """
    )

    assert len(findings) == 1


def test_both_dialect_branches_without_postgresql_insert_import_are_rejected() -> None:
    findings = _analyze(
        """
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        def write(conn, table, values):
            dialect = conn.dialect.name
            if dialect == "sqlite":
                return sqlite_insert(table).values(**values)
            if dialect == "postgresql":
                raise NotImplementedError("missing PostgreSQL insert builder")
            raise NotImplementedError(dialect)
        """
    )

    assert len(findings) == 1


def test_postgresql_branch_invoking_sqlite_builder_is_rejected() -> None:
    findings = _analyze(
        """
        from sqlalchemy.dialects.postgresql import insert as postgresql_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        def write(conn, table, values):
            dialect = conn.dialect.name
            if dialect == "sqlite":
                stmt = sqlite_insert(table).values(**values)
            elif dialect == "postgresql":
                stmt = sqlite_insert(table).values(**values)
            else:
                raise NotImplementedError(dialect)
            return conn.execute(stmt)
        """
    )

    assert len(findings) == 1
    assert findings[0].rule_id == "contract_invariants.portable_sqlite_insert"
    assert findings[0].line == 10
    assert "postgresql" in findings[0].message
    assert "sqlite_insert" in findings[0].message


def test_sqlite_branch_invoking_postgresql_builder_is_rejected() -> None:
    findings = _analyze(
        """
        from sqlalchemy.dialects.postgresql import insert as postgresql_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        def write(conn, table, values):
            dialect = conn.dialect.name
            if dialect == "sqlite":
                stmt = postgresql_insert(table).values(**values)
            elif dialect == "postgresql":
                stmt = postgresql_insert(table).values(**values)
            else:
                raise NotImplementedError(dialect)
            return conn.execute(stmt)
        """
    )

    assert len(findings) == 1
    assert findings[0].line == 8
    assert "sqlite" in findings[0].message
    assert "postgresql_insert" in findings[0].message


def test_misbound_branches_report_each_wrong_call() -> None:
    findings = _analyze(
        """
        from sqlalchemy.dialects.postgresql import insert as postgresql_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        def write(conn, table, values):
            dialect = conn.dialect.name
            if dialect == "sqlite":
                stmt = postgresql_insert(table).values(**values)
            elif dialect == "postgresql":
                stmt = sqlite_insert(table).values(**values)
            else:
                raise NotImplementedError(dialect)
            return conn.execute(stmt)
        """
    )

    assert len(findings) == 2
    assert [finding.line for finding in findings] == [8, 10]


def test_branch_local_builder_imports_bound_to_their_branches_are_accepted() -> None:
    findings = _analyze(
        """
        def resolve(engine, table, values):
            dialect = engine.dialect.name
            if dialect == "sqlite":
                from sqlalchemy.dialects.sqlite import insert as sqlite_insert

                def build(table, values):
                    return sqlite_insert(table).values(**values)

                return build
            if dialect == "postgresql":
                from sqlalchemy.dialects.postgresql import insert as postgresql_insert

                def build(table, values):
                    return postgresql_insert(table).values(**values)

                return build
            raise NotImplementedError(dialect)
        """
    )

    assert findings == []


def test_unrelated_sqlite_import_is_accepted() -> None:
    findings = _analyze(
        """
        from sqlalchemy.dialects.sqlite import JSON

        payload_type = JSON
        """
    )

    assert findings == []


def test_dialects_module_import_insert_call_is_rejected() -> None:
    findings = _analyze(
        """
        from sqlalchemy.dialects import sqlite

        def write(conn, table, values):
            return conn.execute(sqlite.insert(table).values(**values))
        """
    )

    assert len(findings) == 1
    assert findings[0].rule_id == "contract_invariants.portable_sqlite_insert"
    assert findings[0].line == 5


def test_aliased_dialects_module_import_insert_call_is_rejected() -> None:
    findings = _analyze(
        """
        from sqlalchemy.dialects import sqlite as sq

        def write(conn, table, values):
            return conn.execute(sq.insert(table).values(**values))
        """
    )

    assert len(findings) == 1
    assert findings[0].line == 5


def test_same_module_alias_in_sibling_functions_resolves_per_lexical_scope() -> None:
    findings = _analyze(
        """
        def write_sqlite(table):
            from sqlalchemy.dialects import sqlite as dialect
            return dialect.insert(table)

        def write_postgresql(table):
            from sqlalchemy.dialects import postgresql as dialect
            return dialect.insert(table)
        """
    )

    assert len(findings) == 1
    assert findings[0].line == 4


def test_dotted_module_import_insert_call_is_rejected() -> None:
    findings = _analyze(
        """
        import sqlalchemy.dialects.sqlite

        def write(conn, table, values):
            return conn.execute(sqlalchemy.dialects.sqlite.insert(table).values(**values))
        """
    )

    assert len(findings) == 1
    assert findings[0].line == 5


def test_aliased_dotted_module_import_insert_call_is_rejected() -> None:
    findings = _analyze(
        """
        import sqlalchemy.dialects.sqlite as sq

        def write(conn, table, values):
            return conn.execute(sq.insert(table).values(**values))
        """
    )

    assert len(findings) == 1
    assert findings[0].line == 5


def test_module_attribute_dispatch_pairing_is_accepted() -> None:
    findings = _analyze(
        """
        from sqlalchemy.dialects import postgresql, sqlite

        def write(conn, table, values):
            dialect = conn.dialect.name
            if dialect == "sqlite":
                stmt = sqlite.insert(table).values(**values)
            elif dialect == "postgresql":
                stmt = postgresql.insert(table).values(**values)
            else:
                raise NotImplementedError(dialect)
            return conn.execute(stmt)
        """
    )

    assert findings == []


def test_symbol_and_module_attribute_pairing_is_accepted() -> None:
    findings = _analyze(
        """
        from sqlalchemy.dialects import sqlite
        from sqlalchemy.dialects.postgresql import insert as postgresql_insert

        def write(conn, table, values):
            dialect = conn.dialect.name
            if dialect == "sqlite":
                stmt = sqlite.insert(table).values(**values)
            elif dialect == "postgresql":
                stmt = postgresql_insert(table).values(**values)
            else:
                raise NotImplementedError(dialect)
            return conn.execute(stmt)
        """
    )

    assert findings == []


def test_module_attribute_builder_without_postgresql_call_is_rejected() -> None:
    findings = _analyze(
        """
        from sqlalchemy.dialects import postgresql, sqlite

        def write(conn, table, values):
            dialect = conn.dialect.name
            if dialect == "sqlite":
                stmt = sqlite.insert(table).values(**values)
            elif dialect == "postgresql":
                stmt = sqlite.insert(table).values(**values)
            else:
                raise NotImplementedError(dialect)
            return conn.execute(stmt)
        """
    )

    assert len(findings) == 2
    assert [finding.line for finding in findings] == [7, 9]
    assert all("no complete PostgreSQL counterpart" in finding.message for finding in findings)


def test_swapped_module_attribute_builders_are_rejected() -> None:
    findings = _analyze(
        """
        from sqlalchemy.dialects import postgresql, sqlite

        def write(conn, table, values):
            dialect = conn.dialect.name
            if dialect == "sqlite":
                stmt = postgresql.insert(table).values(**values)
            elif dialect == "postgresql":
                stmt = sqlite.insert(table).values(**values)
            else:
                raise NotImplementedError(dialect)
            return conn.execute(stmt)
        """
    )

    assert len(findings) == 2
    assert [finding.line for finding in findings] == [7, 9]
    assert "postgresql.insert" in findings[0].message
    assert "sqlite.insert" in findings[1].message


def test_module_import_without_insert_call_is_accepted() -> None:
    findings = _analyze(
        """
        from sqlalchemy.dialects import postgresql, sqlite

        sqlite_dialect = sqlite.dialect()
        postgresql_dialect = postgresql.dialect()
        """
    )

    assert findings == []


def test_unrelated_module_alias_insert_call_is_accepted() -> None:
    findings = _analyze(
        """
        from mypkg.dialects import sqlite

        def write(items, value):
            return sqlite.insert(items, value)
        """
    )

    assert findings == []


def test_unbound_attribute_insert_call_is_accepted() -> None:
    findings = _analyze(
        """
        def write(items, value):
            items.insert(0, value)
        """
    )

    assert findings == []


_COMPLETE_DISPATCH = """
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

def complete(conn, table):
    if conn.dialect.name == "sqlite":
        return sqlite_insert(table)
    elif conn.dialect.name == "postgresql":
        return postgresql_insert(table)
    raise NotImplementedError(conn.dialect.name)
"""


@pytest.mark.parametrize(
    ("body", "lines", "message"),
    [
        pytest.param(
            """
def other(conn, table):
    return sqlite_insert(table)
""",
            [13],
            "outside a branch",
            id="unguarded-call",
        ),
        pytest.param(
            """
def other(conn, table):
    builder = sqlite_insert
    return builder(table)
""",
            [13],
            "outside a branch",
            id="unguarded-uncalled-reference",
        ),
        pytest.param(
            """
def other(conn, table):
    if conn.dialect.name == "sqlite":
        return sqlite_insert(table)
    raise NotImplementedError(conn.dialect.name)
""",
            [14],
            "in the same function",
            id="no-postgresql-branch",
        ),
        pytest.param(
            """
def other(conn, first, second):
    if conn.dialect.name == "sqlite":
        conn.execute(sqlite_insert(first))
    elif conn.dialect.name == "postgresql":
        conn.execute(postgresql_insert(first))
    if conn.dialect.name == "sqlite":
        conn.execute(sqlite_insert(second))
""",
            [14, 18],
            "in the same function",
            id="second-dispatch-in-one-function-incomplete",
        ),
        pytest.param(
            """
def other(conn, table):
    return postgresql_insert(table) if conn.dialect.name == "sqlite" else sqlite_insert(table)
""",
            [13, 13],
            "Dialect branch for",
            id="swapped-conditional-expression",
        ),
        pytest.param(
            """
def other(conn, table):
    if conn.dialect.name == "sqlite":
        return sqlite_insert(table)
    else:
        return sqlite_insert(table)
""",
            [16],
            "Dialect branch for 'postgresql'",
            id="sqlite-builder-in-else-arm",
        ),
    ],
)
def test_complete_dispatch_elsewhere_in_the_module_does_not_cover_another_function(body: str, lines: list[int], message: str) -> None:
    assert _analyze(_COMPLETE_DISPATCH) == []

    findings = _analyze(_COMPLETE_DISPATCH + body)

    assert [finding.line for finding in findings] == lines
    assert all(message in finding.message for finding in findings)


def test_conditional_expression_and_stored_dialect_dispatches_are_accepted() -> None:
    findings = _analyze(
        """
        from sqlalchemy.dialects.postgresql import insert as postgresql_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        class Store:
            def __init__(self, engine):
                dialect = engine.dialect.name
                self._dialect = dialect

            def upsert(self, table):
                if self._dialect == "sqlite":
                    return sqlite_insert(table)
                elif self._dialect == "postgresql":
                    return postgresql_insert(table)

        def forward(conn, table):
            return sqlite_insert(table) if conn.dialect.name == "sqlite" else postgresql_insert(table)

        def reversed_arms(conn, table):
            return (postgresql_insert if conn.dialect.name == "postgresql" else sqlite_insert)(table)
        """
    )

    assert findings == []


def test_product_dispatches_are_accepted() -> None:
    dispatching: list[str] = []
    findings: list[Finding] = []
    for parsed in walk_python_files(PRODUCT_ROOT):
        assert isinstance(parsed, ParsedPythonFile)
        if any(isinstance(node, ast.ImportFrom) and node.module == "sqlalchemy.dialects.sqlite" for node in ast.walk(parsed.tree)):
            path = parsed.path.relative_to(REPO_ROOT).as_posix()
            dispatching.append(path)
            findings.extend(find_portable_sqlite_insert_findings(parsed.tree, path))

    assert {
        "src/elspeth/core/landscape/execution/sink_effect_reservation.py",
        "src/elspeth/web/coordination/rate_limit_authority.py",
        "src/elspeth/web/secrets/user_store.py",
        "src/elspeth/web/sessions/shared_imports.py",
    } <= set(dispatching)
    assert findings == []


def _analyze(source: str) -> list[Finding]:
    dedented = textwrap.dedent(source)
    return find_portable_sqlite_insert_findings(ast.parse(dedented), "src/elspeth/example.py")
