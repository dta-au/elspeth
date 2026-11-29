"""Fenced provider custody shared by credential guard tests."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import cast
from uuid import UUID, uuid4

import pytest

from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.composer.provider_quota import ProviderCallCustody, ProviderInvocationFamily, ProviderInvocationOwner
from elspeth.web.composer.service import ComposerServiceImpl
from elspeth.web.required_work import (
    RequiredAuthorityKind,
    RequiredWorkAuthority,
    RequiredWorkBinding,
    RequiredWorkCoordinator,
    RequiredWorkRole,
)
from elspeth.web.sessions.service import SessionServiceImpl
from tests.helpers.session_fences import ensure_session_fence
from tests.unit.web.composer._helpers import _composer_service_with_session, _make_settings, _mock_catalog


@contextmanager
def _fenced_provider_owner() -> Iterator[tuple[ComposerServiceImpl, ProviderInvocationOwner, RequiredWorkCoordinator]]:
    """A composer and a provider owner on its own fenced session, with real required-work accounting."""
    composer, session_id = _composer_service_with_session(catalog=_mock_catalog(), settings=_make_settings())
    assert composer._sessions_service is not None
    sessions = cast(SessionServiceImpl, composer._sessions_service)
    assert ensure_session_fence(sessions._engine, session_id, owner_instance_id="credential-guard-test")
    authority = sessions.session_operation_authority
    context = authority.acquire(
        session_id=UUID(session_id),
        operation_kind=SessionOperationKind.COMPOSE,
        owner_instance_id="credential-guard-test",
        lease_seconds=60,
    )
    coordinator = RequiredWorkCoordinator(
        RequiredWorkAuthority(RequiredAuthorityKind.SYNCHRONOUS_COMPOSE, context, invocation_id=str(uuid4()))
    )
    binding = RequiredWorkBinding(coordinator, 0, 0, RequiredWorkRole.TURN)
    try:
        yield composer, ProviderInvocationOwner(service=sessions, required_work=binding), coordinator
        coordinator.assert_completed()
    finally:
        authority.release(context)
        sessions._engine.dispose()


@pytest.fixture
def provider_custody() -> Iterator[ProviderCallCustody]:
    """Reach credential admission with real fenced custody and no SDK dispatch."""
    with _fenced_provider_owner() as (_composer, owner, _coordinator):
        custody = owner.mint(ProviderInvocationFamily.PRIMARY)
        yield custody
        assert custody.attempt is None
        assert custody.call is None
