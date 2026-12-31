"""Recovery must expose damaged durable evidence after an acknowledgement failure."""

from collections.abc import Callable
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import Engine, select, update

from elspeth.contracts.blobs import BlobDeletionPlan, BlobReplacementPlan
from elspeth.contracts.composer_effect_receipts import EffectArgumentsDigest, UserRequest
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.session_operation import SessionOperationContext
from elspeth.web.blobs.replacement import BlobReplacementCoordinator
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.sessions.models import blob_deletion_cleanups_table, blob_replacement_cleanups_table, blobs_table
from elspeth.web.sessions.protocol import SessionOperationMutationTransaction
from tests.unit.web.blobs import test_service as service_fixtures
from tests.unit.web.blobs.test_composer_replacement_recovery import _proposed_record

blob_service = service_fixtures.blob_service
compose_context = service_fixtures.compose_context
db_engine = service_fixtures.db_engine
session_id = service_fixtures.session_id


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["delete", "replace"])
@pytest.mark.parametrize("grouped", [False, True], ids=["direct", "nested"])
async def test_corrupt_ledger_reread_outranks_lost_acknowledgement(
    operation: str,
    grouped: bool,
    blob_service: BlobServiceImpl,
    db_engine: Engine,
    session_id: UUID,
    compose_context: SessionOperationContext,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = await blob_service.create_blob(
        session_id, "orders.csv", b"old", "text/csv", session_operation_context=compose_context, origin=UserRequest()
    )
    authority = blob_service._session_operation_authority
    mutate = authority.mutate
    lost = ConnectionError("phase committed without acknowledgement")
    observed: list[Exception] = []

    def interrupt[T](context: SessionOperationContext, mutation: Callable[[SessionOperationMutationTransaction], T]) -> T:
        try:
            result = mutate(context, mutation)
        except AuditIntegrityError as error:
            # Exercise the native reader first, then vary only the carrier.
            assert error.__context__ is lost
            expected = (
                "uncommitted blob deletion requires exact live metadata before recovery"
                if operation == "delete"
                else "blob replacement proposed explicit evidence disagrees with snapshot"
            )
            assert str(error) == expected
            if grouped:
                group = ExceptionGroup("readback", [OSError("secondary"), ExceptionGroup("ledger", [error])])
                observed.append(group)
                raise group from error
            observed.append(error)
            raise
        if isinstance(result, BlobDeletionPlan) and result.phase == "staged":
            damage = update(blob_deletion_cleanups_table).values(blob_snapshot_hash="f" * 64)
        elif isinstance(result, BlobReplacementPlan) and result.phase == "intent":
            damage = update(blob_replacement_cleanups_table).values(replacement_content_hash="f" * 64)
        else:
            return result
        with db_engine.begin() as connection:
            assert connection.execute(damage).rowcount == 1
        raise lost

    monkeypatch.setattr(authority, "mutate", interrupt)
    with pytest.raises((AuditIntegrityError, ExceptionGroup, ConnectionError)) as raised:
        if operation == "delete":
            await blob_service.delete_blob(old.id, session_operation_context=compose_context, origin=UserRequest())
        else:
            driver = BlobReplacementCoordinator(engine=db_engine, data_dir=tmp_path, session_operation_authority=authority)
            driver.replace_blob(
                expected=old,
                replacement=_proposed_record(old, db_engine),
                content=b"new",
                context=compose_context,
                max_storage_per_session=1000,
                origin=UserRequest(),
                effect_arguments=EffectArgumentsDigest.empty(),
            )

    with db_engine.connect() as connection:
        assert connection.execute(select(blobs_table.c.content_hash)).scalar_one() == old.content_hash
        if operation == "delete":
            plan = connection.execute(select(blob_deletion_cleanups_table)).one()
            assert plan.phase == "staged" and plan.blob_snapshot_hash == "f" * 64
            assert Path(plan.tombstone_path).read_bytes() == b"old" and not Path(old.storage_path).exists()
        else:
            plan = connection.execute(select(blob_replacement_cleanups_table)).one()
            assert plan.phase == "intent" and plan.replacement_content_hash == "f" * 64
            assert Path(old.storage_path).read_bytes() == b"old" and not Path(plan.staging_path).exists()
    (reread,) = observed
    assert raised.value is reread
