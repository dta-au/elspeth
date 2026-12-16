"""PostgreSQL session archival preserves Composer receipts and quota history."""

import pytest
from sqlalchemy import inspect
from tests.unit.web.sessions.test_effect_receipt_session_delete import (
    assert_pending_attempt_soft_archive,
    assert_receipt_restricts_attempt_delete,
    assert_receipt_soft_archive,
)

from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.schema import initialize_session_schema

pytestmark = pytest.mark.testcontainer


def test_postgres_receipt_delete_rules(external_deployment_postgres_url: str) -> None:
    """Schema pin for both delete rules. The append-only trigger already blocks message deletion."""
    engine = create_session_engine(external_deployment_postgres_url)
    try:
        initialize_session_schema(engine)
        keys = inspect(engine).get_foreign_keys("composer_tool_effect_receipts")
        assert sorted(
            (key["referred_table"], key["constrained_columns"], key["referred_columns"], key["options"]["ondelete"]) for key in keys
        ) == [
            ("chat_messages", ["user_message_id", "session_id"], ["id", "session_id"], "RESTRICT"),
            ("quota_provider_attempts", ["provider_attempt_id", "session_id"], ["attempt_id", "session_id"], "RESTRICT"),
        ]
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_postgres_session_delete_soft_archives_pending_attempt(
    external_deployment_postgres_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = create_session_engine(external_deployment_postgres_url)
    try:
        initialize_session_schema(engine)
        await assert_pending_attempt_soft_archive(engine, monkeypatch)
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_postgres_session_delete_soft_archives_receipt(
    external_deployment_postgres_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = create_session_engine(external_deployment_postgres_url)
    try:
        initialize_session_schema(engine)
        await assert_receipt_soft_archive(engine, monkeypatch)
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_postgres_receipt_restricts_attempt_delete(external_deployment_postgres_url: str) -> None:
    engine = create_session_engine(external_deployment_postgres_url)
    try:
        initialize_session_schema(engine)
        await assert_receipt_restricts_attempt_delete(engine)
    finally:
        engine.dispose()
