"""Operator guidance follows the durable publication outcome."""

from pathlib import Path

from elspeth.contracts import CallType
from elspeth.contracts.sink_effects import SinkEffectAttemptAction, SinkEffectAttemptRequest
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.sink_effect_diagnostics import load_sink_effect_recovery_history
from tests.fixtures.landscape import leader_coordination_token, make_factory
from tests.unit.core.landscape.test_sink_effect_finalization import _prepared, _request


def test_finalized_guidance_with_a_lost_response(tmp_path: Path) -> None:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        factory = make_factory(db)
        effect, members, lease = _prepared(factory)
        effects = factory.execution.sink_effects
        token = leader_coordination_token(factory, effect.run_id)
        request = SinkEffectAttemptRequest(
            effect.effect_id, None, lease.generation, SinkEffectAttemptAction.COMMIT, CallType.FILESYSTEM, "a" * 64
        )
        attempt = effects.begin_attempt(request, coordination_token=token)
        effects.mark_response_lost(attempt.attempt_id, coordination_token=token)
        pending = load_sink_effect_recovery_history(db, effect.effect_id)
        assert pending is not None
        assert pending.operator_guidance == (
            "Do not retry publication speculatively. Acquire recovery authority and reconcile the durable plan against the target first."
        )
        effects.finalize(_request(factory, effect, members, lease), coordination_token=token)
        history = load_sink_effect_recovery_history(db, effect.effect_id)
        assert history is not None
        assert history.response_lost_attempts == 1
        assert history.operator_guidance == "The effect is finalized; use the exact artifact and publication evidence recorded here."
