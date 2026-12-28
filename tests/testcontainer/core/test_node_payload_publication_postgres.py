"""Routing and fetch publication under PostgreSQL fences."""

from uuid import uuid4

import pytest
from sqlalchemy import create_engine, make_url
from tests.fixtures import payload_postgres
from tests.unit.core.landscape.test_node_payload_publication import NodePublicationCases

postgres_url = payload_postgres.postgres_url
pytestmark = pytest.mark.testcontainer


@pytest.fixture
def node_url(postgres_url: str) -> str:
    schema = f"node_{uuid4().hex}"
    admin = create_engine(postgres_url)
    try:
        with admin.begin() as conn:
            conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
    finally:
        admin.dispose()
    return make_url(postgres_url).update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(hide_password=False)


class TestNodePublicationPostgres(NodePublicationCases):
    """Exercise the same publication, rollback and retry cases under row locks."""
