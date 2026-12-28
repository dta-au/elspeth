"""Daily token limits apply to reported usage even when other calls lack figures."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select, update
from tests.helpers.fenced_session import FencedSessionWithPolicy

from elspeth.contracts.chargeable_admission import AdmissionRefusalReason, ChargeableAdmissionPolicy, QuotaDisposition
from elspeth.web.coordination import chargeable_admission_authority
from elspeth.web.coordination.chargeable_admission_authority import RepositoryChargeableAdmissionAuthority
from elspeth.web.coordination.mutation_connection_registry import _resolve_mutation_connection
from elspeth.web.coordination.quota_authority import RepositoryQuotaAuthority, TokenUsageEntry
from elspeth.web.secrets.wiring_policy import EMPTY_SECRET_WIRING_POLICY
from elspeth.web.sessions.models import quota_policies_table, token_usage_ledger_table


@pytest.mark.parametrize("scope", ["identity", "container"])
def test_reported_figures_reach_the_limit_alongside_unknown_usage(
    fenced_session_with_policy: FencedSessionWithPolicy, monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    fenced = fenced_session_with_policy
    conn = _resolve_mutation_connection(fenced.connection_token)
    now = datetime(2026, 9, 13, 12, tzinfo=UTC)
    monkeypatch.setattr(chargeable_admission_authority, "database_now", lambda _: now)
    policy = ChargeableAdmissionPolicy(secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash)
    policy_id = fenced.identity_policy_id if scope == "identity" else fenced.container_policy_id
    conn.execute(update(quota_policies_table).where(quota_policies_table.c.policy_id == policy_id).values(tokens_per_day=100))

    for prompt, completion in [(None, None), (60, None), (None, 39)]:
        RepositoryQuotaAuthority.record_token_usage(
            fenced.connection_token,
            session_id=fenced.session_id,
            source="composer",
            run_id=None,
            entries=(TokenUsageEntry("test/model", prompt, completion, None, None),),
            recorded_at=now,
        )
    decision = RepositoryChargeableAdmissionAuthority.assess(fenced.connection_token, session_id=fenced.session_id, policy=policy)
    assert decision.allowed and decision.evidence.usage == 99
    RepositoryQuotaAuthority.record_token_usage(
        fenced.connection_token,
        session_id=fenced.session_id,
        source="composer",
        run_id=None,
        entries=(TokenUsageEntry("test/model", 1, 0, None, None),),
        recorded_at=now,
    )
    decision = RepositoryChargeableAdmissionAuthority.assess(fenced.connection_token, session_id=fenced.session_id, policy=policy)
    assert decision.refusal_reason is AdmissionRefusalReason.QUOTA_EXCEEDED
    assert decision.evidence.quota_disposition is QuotaDisposition.EXCEEDED
    assert decision.evidence.usage == 100
    ledger = token_usage_ledger_table.c
    assert set(conn.execute(select(ledger.prompt_tokens, ledger.completion_tokens))) == {(None, None), (60, None), (None, 39), (1, 0)}
