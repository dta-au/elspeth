"""Checked publication against independent PostgreSQL schemas."""

from collections.abc import Iterator
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, make_url, select
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.payload_ledger.test_publication import CHILD, METADATA, PublicationCases, _Writer

from elspeth.contracts.payload_identity import PayloadAssociation, PayloadPublicationError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_adjacency_table, payload_publications_table, payload_topology_table
from elspeth.core.payload_ledger.publication import SourceLoadDeclaration

pytestmark = pytest.mark.testcontainer


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as url:
        yield url


@pytest.fixture
def ledger_db(postgres_url: str) -> Iterator[LandscapeDB]:
    schema = f"publication_{uuid4().hex}"
    admin = create_engine(postgres_url)
    try:
        with admin.begin() as conn:
            conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
    finally:
        admin.dispose()
    url = make_url(postgres_url).update_query_dict({"options": f"-csearch_path={schema}"})
    with LandscapeDB.from_url(url.render_as_string(hide_password=False)) as db:
        yield db


@pytest.fixture
def skip_writes(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql("CREATE FUNCTION skip_publication() RETURNS trigger AS $$ BEGIN RETURN NULL; END; $$ LANGUAGE plpgsql")
        conn.exec_driver_sql(
            "CREATE TRIGGER skip_adj BEFORE INSERT ON payload_adjacency FOR EACH ROW "
            f"WHEN (NEW.left_sha256 = '{CHILD}') EXECUTE FUNCTION skip_publication()"
        )
        conn.exec_driver_sql(
            "CREATE TRIGGER skip_association BEFORE INSERT ON payload_associations FOR EACH ROW "
            "WHEN (NEW.field_name = 'omit') EXECUTE FUNCTION skip_publication()"
        )


class TestPostgresPublication(PublicationCases):
    """Run shared SQLite cases plus a same-cardinality RETURNING control."""

    def test_clock_sample_cannot_be_rewritten_on_insert(self, writer: _Writer) -> None:
        with writer.transaction() as conn:
            conn.exec_driver_sql(
                "CREATE FUNCTION change_stamp() RETURNS trigger AS $$ BEGIN "
                "NEW.published_at := NEW.published_at - INTERVAL '1 day'; RETURN NEW; END; $$ LANGUAGE plpgsql"
            )
            conn.exec_driver_sql(
                "CREATE TRIGGER rewrite_stamp BEFORE INSERT ON payload_publications FOR EACH ROW EXECUTE FUNCTION change_stamp()"
            )
            with pytest.raises(PayloadPublicationError, match="exact payload publication"):
                writer.publish(conn, (), ())
        with writer.db.connection() as conn:
            assert conn.execute(select(payload_publications_table)).first() is None

    def test_silently_rewritten_role_rolls_back_the_entire_publication(self, writer: _Writer) -> None:
        seal = writer.seal(METADATA, CHILD)
        fields = (PayloadAssociation("output_data_ref", METADATA, True), PayloadAssociation("source_snapshot_ref", CHILD, True))
        with writer.transaction() as conn:
            conn.exec_driver_sql(
                "CREATE FUNCTION change_role() RETURNS trigger AS $$ BEGIN "
                "NEW.role := 'CLASSIFICATION_INPUT'; RETURN NEW; END; $$ LANGUAGE plpgsql"
            )
            conn.exec_driver_sql("CREATE TRIGGER rewrite_role BEFORE INSERT ON payload_edges FOR EACH ROW EXECUTE FUNCTION change_role()")
            with pytest.raises(PayloadPublicationError, match="edge evidence"):
                writer.publish(conn, (seal,), fields, source=SourceLoadDeclaration(METADATA, CHILD))
        with writer.db.connection() as conn:
            for table in (payload_publications_table, payload_adjacency_table, payload_topology_table):
                assert conn.execute(select(table)).first() is None
