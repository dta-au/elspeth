"""Envelope-assertion harness for the composer LLM tool-use loop.

This test file is the regression gate for the elspeth-4e79436719 cluster:
unbounded prompt growth across LLM provider turns. The existing
``test_inline_complete_pipeline_replay_uses_atomic_tool_shape`` test
characterizes a happy fake replay; this harness characterizes the
**failure class** the staging incident exposed:

- The compose loop sends a 76 KB skill prompt + 20 KB tools spec on every
  turn, so a 20-turn exchange burns 600 K+ prompt tokens for a trivial
  pipeline-creation request (2026-05-06 staging exchanges referenced in
  the epic).

The harness runs the real ``compose()`` method against a scripted fake
LLM and enforces, on each turn:

1. **Turn ceiling** — total turns ≤ a named constant. Catches a
   regression that lifts the budget without justification.
2. **Per-turn payload byte envelope** — the ``messages`` list and
   ``tools`` array passed into ``_call_llm`` are JSON-serialized and
   their cumulative byte size is asserted against a named constant.
   This is what bites: the bytes are the bytes the production
   ``_build_messages`` / ``composer_loop_tool_definitions`` code actually emitted,
   not whatever the test author scripted into the fake response. A
   regression that re-introduces unbounded transcript accumulation
   (or grows the system-prompt skill without compensating compaction)
   fails this assertion.
3. **Reported prompt-token envelope** — sum of audit-row
   ``prompt_tokens`` ≤ a named constant. Useful as a cheap secondary
   gate; reflects the values the script reports, not the production
   token count, so it must always be paired with the byte-envelope
   assertion above.
4. **Audit completeness** — every fake LLM call appears verbatim in
   ``result.llm_calls``; no synthetic finalize-only records leak in.
5. **Cache-warm assertion (xfail until Phase 3)** — turns ≥ 2 have
   non-zero ``cache_read_input_tokens`` once provider-side prompt
   caching is wired. Marked ``xfail`` today because the
   ``cache_control`` markers have not landed (Phase 3 of the plan).

The fake LLM is patched at ``litellm.acompletion`` so the dispatch path,
provider admission, audit recorder, and budget counters run through real code. Only
the provider call itself is replaced — this keeps the harness faithful
to production behaviour while staying deterministic and offline.
"""

from __future__ import annotations

from collections.abc import Sequence
from copy import deepcopy
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from elspeth.web.composer.service import ComposerAvailability
from tests.unit.web.composer._helpers import (
    FakeChoice,
    _composer_service_with_session,
    _empty_state,
    _make_llm_response,
    _make_settings,
    _mock_catalog,
    _stub_advisor_end_gate_clean,  # noqa: F401  (autouse end-gate CLEAN stub)
)


@pytest.fixture(autouse=True)
def _composer_available_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bypass the OPENAI_API_KEY availability check.

    Mirrors the autouse fixture in ``test_service.py``: these envelope
    tests verify compose-loop budget mechanics, not local API-key
    presence. Skipping the check keeps the harness deterministic
    offline.
    """

    def _available(*, model: str, **_kwargs: object) -> ComposerAvailability:
        return ComposerAvailability(available=True, model=model, provider="test")

    monkeypatch.setattr("elspeth.web.composer.service.compute_availability", _available)


# ---------------------------------------------------------------------------
# Named envelope constants — bumping these requires a paired plan-update PR.
# ---------------------------------------------------------------------------

# Total provider calls across one compose() invocation. Matches current
# settings (composer_max_composition_turns=15 + composer_max_discovery_turns=10),
# capped at a sane upper bound for first-turn creation prompts. A regression
# that lifts this without justification fails the suite loudly.
ENVELOPE_MAX_TURNS_TRIVIAL_PROMPT = 5

# Sum of per-turn prompt_tokens across one trivial-creation compose() call.
# This figure reflects what the harness scripts into fake responses; it is
# NOT a claim about real production prompt sizes. It serves as a cheap
# secondary gate paired with the byte-envelope assertion below, which is
# the one that actually measures production output.
ENVELOPE_MAX_PROMPT_TOKENS_TRIVIAL_PROMPT = 50_000

# Cumulative byte-size envelope on the production-emitted ``messages`` +
# ``tools`` JSON blobs across one compose() call. This IS a real production
# gate: the bytes asserted are what ``_build_messages`` and
# ``composer_loop_tool_definitions`` actually serialize and what would land on the
# provider wire.
#
# Recalibrated baseline (2026-05-18, 1-turn happy script): ~210 KB
# (~177 KB skill prompt + ~31 KB tools spec for 39 tools + small overhead).
# The original baseline (2026-05-06: ~100 KB / 200 KB envelope) was overtaken
# by ~20 incremental skill-prompt commits — recipe-first fork-coalesce
# guidance, mandatory advisor escalation for Recipe #10, fabrication and
# silent-downgrade loophole closures, abuse_contact/scraping_reason
# requirements, audit-backend skill+tool additions — and by five new tool
# definitions added to the LLM-visible toolset. Each commit was a deliberate
# bug-fix; the growth is structural, not regressional. Setting the envelope
# at 300 KB gives ~45 % headroom over the recalibrated baseline so a
# subsequent uncontrolled doubling still bites loudly, without rejecting
# the committed prompt improvements that landed since the original gate
# was set.
#
# Note: Phase 3 (provider prompt caching) will NOT change this number —
# caching reduces the provider's billable token accounting, not the bytes
# we send. This envelope is a pure regression gate, independent of
# whether prompt caching is wired.
#
# Rebaselined 2026-11-24 by the measured growth of the largest turn (+374 B,
# 299,998 → 300,372): the explicit-approval teaching (its narrow-change rule
# and the set_pipeline and splice_transform conditions) and the
# splice_transform description's whole-pipeline condition.
# Rebaselined 2026-11-24 by the measured growth of the largest turn (+88 B,
# 300,372 → 300,460): the approval passage says the condition is not a
# closed list (other changes refuse an invalid node configuration).
# Rebaselined 2026-11-25 by the measured growth of the largest turn (+69 B,
# 300,460 → 300,529): the approval passage and the splice_transform
# description say a splice may repair errors that were there before it.
# Rebaselined 2026-12-07 by the measured growth of the largest turn (+342 B,
# 300,229 → 300,571), keeping the 302 B headroom the previous cap had over it:
# the composer skill's paragraph that a secret goes only into a plugin's
# credential field through wire_secret_ref (+332 B) and the wire_secret_ref
# option_key description naming a top-level key (+10 B). Each turn carries
# each addition once; the turn count is unchanged.
# Rebaselined 2026-12-07 by the measured growth of the largest turn (+1,239 B,
# 300,571 → 301,810), on top of the rebaseline above and keeping its 302 B
# headroom: the composer skill's two refusal rows for
# runtime_plugin_instantiation_failed and runtime_plugin_placement_invalid
# (+1,237 B of text, +1,239 B once JSON-escaped). The turn count is unchanged.
# Rebaselined 2026-12-07, on a separate line from the two above, by the
# measured growth of the largest turn (+364 B, 300,229 → 300,593; both turns
# grow by the same amount): the required-control teaching (a
# required_control_coverage refusal lists missing_controls, and
# deployment-required controls are added in the first candidate), less the
# removed auto-wired-control wording in the skill, the authoring aids and one
# tool description.
# Rebaselined 2026-12-07 where the two lines merge, by the measured largest
# turn of the merged tree (302,174; both turns carry every addition above
# once, so the growths add), keeping the 302 B headroom.
# Rebaselined 2026-12-22 by the measured growth of the largest turn (+335 B,
# 302,174 → 302,509), keeping the 302 B headroom: the authoring aids (+207 B),
# the tool descriptions (+140 B: file-list paging, clearing a source, the two
# get_plugin_schema shapes, less shorter set_pipeline and list wording) and the
# skill (+84 B: null source bindings, plain-string hints, file-list paging),
# less a smaller list_sources result (-96 B). The turn count is unchanged.
# Rebaselined 2026-12-22 by the measured largest turn (302,509 -> 304,538),
# keeping the 302 B headroom: corrected planner instructions (+1,339 B) and tool
# descriptions (+690 B, mostly the options rule for rebinding a source). The
# turn count is unchanged.
# Rebaselined 2026-12-22 by the measured largest turn (304,538 -> 305,022),
# keeping the 302 B headroom: a source rebind checks the options it keeps
# against the new file (the skill's rebind paragraph, and one sentence in the
# set_source_from_blob description). The turn count is unchanged.
# Rebaselined 2026-12-23 by the measured growth of the largest turn (+122 B,
# 305,256 -> 305,378), keeping the 68 B headroom: the sentence about the names
# that a trigger condition may use. The turn count is unchanged.
# Rebaselined 2026-12-24 by the measured growth of the largest turn (+229 B,
# 305,378 -> 305,607), keeping the 68 B headroom: the guidance on bug reports
# names the text that ends a turn (+115 B in the skill, +114 B in the
# description of report_composer_bug). The turn count is unchanged.
# Rebaselined 2026-12-26 by the measured growth of the largest turn (+988 B,
# 305,607 -> 306,595), keeping the 68 B headroom: the two prompt texts (+667 B:
# on_error of a gate, decisions that stay open, guaranteed fields that cost a
# row and not the run) and the authoring aids (+429 B, mostly the output for
# unroutable rows in the gate example), less shorter tool descriptions (-81 B)
# and a small rest. The turn count is unchanged.
# Rebaselined 2026-12-27 by the measured growth of the largest turn (+106 B,
# 306,595 -> 306,701), keeping the 68 B headroom: the expression reference is
# also named for LLM result_checks, in its tool description (+66 B) and in the
# planner's prompt (+19 B), and the set_metadata description (+21 B). The turn
# count is unchanged.
# Rebaselined 2026-12-27 by the measured growth of the largest turn (+343 B,
# 306,374 -> 306,717), keeping the 68 B headroom: the skill says that the next
# step of a removed kind has a card, and it and one tool description say which
# reviews still wait after an opt-out. The turn count is unchanged.
# Rebaselined 2026-12-27 by the measured growth of the largest turn (+461 B,
# 306,717 -> 307,178), keeping the 68 B headroom: the skill and the tool
# descriptions say when a review opens again and what a card covers. The turn
# count is unchanged.
# Rebaselined 2026-12-28 by the measured growth of the largest turn (+629 B,
# 307,178 -> 307,807), keeping the 68 B headroom: the skill explains changed
# order, conditions that match no route, what a blocking finding means and the
# work limit of the CSV check, and two tool descriptions name the order fields.
# The turn count is unchanged.
# The joined tree measures 303,062 and 305,380 bytes for the same two turns.
# The corrected proposal guidance saves four bytes on each turn, leaving
# 2,600 bytes of headroom under the existing per-turn limit.
# Rebaselined 2027-01-02 by the measured growth of the largest turn (+758 B,
# 307,657 -> 308,415), keeping the 323 B headroom: the tool descriptions say
# what a file inspection and a file read return, and which names are refused.
# The turn count is unchanged.
# Rebaselined 2027-01-02 by the measured growth of the largest turn (+334 B,
# 308,415 -> 308,749), keeping the 323 B headroom: every named input has its
# file ID, and files with the same name are told apart. The turn count is
# unchanged.
# Rebaselined 2027-01-02 by the measured growth of the largest turn (+310 B,
# 308,749 -> 309,059), keeping the 323 B headroom: the server shows the card
# for every source file that the model saved. The turn count is unchanged.
ENVELOPE_MAX_PRODUCTION_BYTES_TRIVIAL_PROMPT = 309_382

# Keep the existing two-payload allowance for catalog discovery followed by a
# concrete clarification. The scenario has two legitimate provider transitions;
# no lexical retry or increase to the turn, token, or per-call bound is needed.
ENVELOPE_MAX_PRODUCTION_BYTES_ROOTLESS_RECOVERY = 2 * ENVELOPE_MAX_PRODUCTION_BYTES_TRIVIAL_PROMPT


def _serialize_call(messages: Any, tools: Any) -> int:
    """Return the JSON byte size of the messages+tools sent to a fake _call_llm."""
    import json

    payload = {"messages": messages, "tools": tools}
    return len(json.dumps(payload, default=str).encode("utf-8"))


def _within_production_byte_envelope(per_turn_byte_sizes: Sequence[int]) -> bool:
    """The production byte gate: every turn under the per-turn cap and the run under the total cap."""
    return (
        all(size <= ENVELOPE_MAX_PRODUCTION_BYTES_TRIVIAL_PROMPT for size in per_turn_byte_sizes)
        and sum(per_turn_byte_sizes) <= ENVELOPE_MAX_PRODUCTION_BYTES_ROOTLESS_RECOVERY
    )


@dataclass(frozen=True)
class ScriptedTurn:
    """One scripted assistant turn, with optional tool calls and usage payload."""

    content: str | None = None
    tool_calls: tuple[dict[str, Any], ...] = ()
    prompt_tokens: int = 1_000
    completion_tokens: int = 50
    cache_read_input_tokens: int | None = None
    cache_creation_input_tokens: int | None = None
    cached_prompt_tokens: int | None = None


@dataclass
class _ScriptedResponse:
    """Fake LiteLLM response carrying ``choices`` and a ``usage`` object."""

    choices: list[FakeChoice]
    usage: dict[str, Any]
    model: str = "openrouter/test/scripted-model"
    id: str = "chatcmpl-scripted"


def _build_scripted_response(turn: ScriptedTurn) -> _ScriptedResponse:
    base = _make_llm_response(
        content=turn.content,
        tool_calls=list(turn.tool_calls) if turn.tool_calls else None,
    )
    usage: dict[str, Any] = {
        "prompt_tokens": turn.prompt_tokens,
        "completion_tokens": turn.completion_tokens,
        "total_tokens": turn.prompt_tokens + turn.completion_tokens,
    }
    if turn.cached_prompt_tokens is not None:
        usage["prompt_tokens_details"] = {"cached_tokens": turn.cached_prompt_tokens}
    if turn.cache_creation_input_tokens is not None:
        usage["cache_creation_input_tokens"] = turn.cache_creation_input_tokens
    if turn.cache_read_input_tokens is not None:
        usage["cache_read_input_tokens"] = turn.cache_read_input_tokens
    return _ScriptedResponse(choices=base.choices, usage=usage)


@dataclass
class _EnvelopeRun:
    """Captured per-turn payload sizes plus the compose() result."""

    result: Any
    per_turn_byte_sizes: tuple[int, ...]
    per_turn_messages: tuple[list[dict[str, Any]], ...]


async def _run_envelope(script: Sequence[ScriptedTurn], *, user_message: str = "Build a CSV pipeline.") -> _EnvelopeRun:
    """Run ``compose()`` against the scripted turn sequence.

    Returns both the ``ComposerResult`` and a tuple of per-turn JSON byte
    sizes captured from the production-emitted messages/tools payloads.
    """
    catalog = _mock_catalog()
    settings = _make_settings()
    service, session_id = _composer_service_with_session(catalog=catalog, settings=settings)
    state = _empty_state()

    responses = iter(_build_scripted_response(turn) for turn in script)
    sizes: list[int] = []
    dispatched_messages: list[list[dict[str, Any]]] = []

    async def complete(**kwargs: Any) -> _ScriptedResponse:
        # Capture at dispatch: the append-only loop mutates the message list
        # after each call, so inspecting call_args_list later overcounts bytes.
        sizes.append(_serialize_call(kwargs["messages"], kwargs["tools"]))
        dispatched_messages.append(deepcopy(kwargs["messages"]))
        return next(responses)

    with patch("litellm.acompletion", new_callable=AsyncMock) as mock_llm:
        mock_llm.side_effect = complete
        result = await service.compose(user_message, [], state, session_id=session_id)

    return _EnvelopeRun(result=result, per_turn_byte_sizes=tuple(sizes), per_turn_messages=tuple(dispatched_messages))


# ---------------------------------------------------------------------------
# Scenarios — keep small. Add scenarios here when new failure classes emerge.
# ---------------------------------------------------------------------------


_ROOTLESS_TRIVIAL_SCRIPT: tuple[ScriptedTurn, ...] = (
    # Actual catalog discovery earns a second provider turn. This envelope
    # fixture makes no semantic-publication claim about a fabricated build.
    ScriptedTurn(
        content=None,
        tool_calls=({"id": "trivial_sources", "name": "list_sources", "arguments": {}},),
        prompt_tokens=8_000,
        completion_tokens=40,
    ),
    ScriptedTurn(
        content="I still need your input file before I can build the pipeline.",
        prompt_tokens=8_000,
        completion_tokens=40,
    ),
)

# Module-load coupling guard: if a future edit grows ``_ROOTLESS_TRIVIAL_SCRIPT``
# beyond the asserted turn ceiling, the test would fail because the SCRIPT
# is too long, not because a regression was detected — a false positive that
# erodes trust in the gate. Fail fast at import time so the misalignment is
# obvious. Bumping the ceiling and the script in lockstep is intentional and
# requires touching this guard explicitly.
assert len(_ROOTLESS_TRIVIAL_SCRIPT) <= ENVELOPE_MAX_TURNS_TRIVIAL_PROMPT, (
    f"_ROOTLESS_TRIVIAL_SCRIPT has {len(_ROOTLESS_TRIVIAL_SCRIPT)} turns but the "
    f"asserted ceiling is {ENVELOPE_MAX_TURNS_TRIVIAL_PROMPT}. The script "
    "cannot exceed the ceiling — otherwise the harness fails for the wrong "
    "reason. Either shrink the script or bump ENVELOPE_MAX_TURNS_TRIVIAL_PROMPT "
    "(and justify the bump in the commit message)."
)


# Pathological scenario: a 5-turn run where each turn burns 20K prompt tokens
# (simulating the elspeth-4e79436719 staging case where the full skill +
# tools spec is re-sent on every turn). The harness must reject this:
# 5 x 20K = 100K, well above ENVELOPE_MAX_PROMPT_TOKENS_TRIVIAL_PROMPT.
# The fourth turn's prose leaves an empty pipeline after discovery. The
# fifth turn answers the neutral rootless recovery, so the loop terminates
# cleanly instead of exhausting the finite provider script.
_PATHOLOGICAL_PROMPT_GROWTH_SCRIPT: tuple[ScriptedTurn, ...] = (
    ScriptedTurn(
        content=None,
        tool_calls=({"id": "call_1", "name": "list_sources", "arguments": {}},),
        prompt_tokens=20_000,
    ),
    ScriptedTurn(
        content=None,
        tool_calls=({"id": "call_2", "name": "list_transforms", "arguments": {}},),
        prompt_tokens=20_000,
    ),
    ScriptedTurn(
        content=None,
        tool_calls=({"id": "call_3", "name": "list_sinks", "arguments": {}},),
        prompt_tokens=20_000,
    ),
    ScriptedTurn(
        content="I have surveyed the catalog.",
        prompt_tokens=20_000,
    ),
    ScriptedTurn(
        content="I still need your input file before I can build the pipeline.",
        prompt_tokens=20_000,
    ),
)


class TestEnvelopeHarness:
    """Regression gate for unbounded compose-loop growth (elspeth-4e79436719)."""

    @pytest.mark.asyncio
    async def test_rootless_trivial_prompt_under_turn_ceiling(self) -> None:
        run = await _run_envelope(_ROOTLESS_TRIVIAL_SCRIPT)
        assert run.result.repair_turns_used == 0
        assert not run.result.state.sources
        assert "[ELSPETH-SYSTEM]" in run.result.message
        assert "I still need your input file before I can build the pipeline." in run.result.message
        assert len(run.result.llm_calls) <= ENVELOPE_MAX_TURNS_TRIVIAL_PROMPT, (
            f"Trivial first-turn creation exceeded the named turn ceiling "
            f"({ENVELOPE_MAX_TURNS_TRIVIAL_PROMPT}); a regression has lifted the "
            "compose-loop budget without justification."
        )

    @pytest.mark.asyncio
    async def test_rootless_trivial_prompt_under_production_byte_envelope(self) -> None:
        """Real production prompt-size assertion.

        Captures the JSON byte size of the messages + tools that
        ``_call_llm`` was actually invoked with — i.e., what
        ``_build_messages`` and ``composer_loop_tool_definitions`` emitted. Asserts
        the cumulative byte total stays under the envelope. This is the
        gate that bites a regression which re-introduces unbounded
        transcript growth or ships a system prompt that has become
        dramatically larger.
        """
        run = await _run_envelope(_ROOTLESS_TRIVIAL_SCRIPT)
        total_bytes = sum(run.per_turn_byte_sizes)
        assert _within_production_byte_envelope(run.per_turn_byte_sizes), (
            f"Trivial first-turn creation emitted messages+tools of "
            f"{run.per_turn_byte_sizes} bytes per turn. Largest turn: "
            f"{max(run.per_turn_byte_sizes)}, per-turn limit "
            f"{ENVELOPE_MAX_PRODUCTION_BYTES_TRIVIAL_PROMPT}. All turns: {total_bytes}, "
            f"total limit {ENVELOPE_MAX_PRODUCTION_BYTES_ROOTLESS_RECOVERY}. The compose loop "
            "is re-emitting bytes it should not, or the static prefix grew "
            "without compensating compaction."
        )

    @pytest.mark.asyncio
    async def test_rootless_trivial_prompt_under_reported_token_envelope(self) -> None:
        """Secondary gate: audit-row prompt_tokens stay under the named envelope.

        These are the values the script reported, not production token
        counts. Pair with ``test_rootless_trivial_prompt_under_production_byte_envelope``
        for actual production-shape coverage.
        """
        run = await _run_envelope(_ROOTLESS_TRIVIAL_SCRIPT)
        total = sum((c.prompt_tokens or 0) for c in run.result.llm_calls)
        assert total <= ENVELOPE_MAX_PROMPT_TOKENS_TRIVIAL_PROMPT, (
            f"Trivial first-turn creation script reported {total} prompt tokens, "
            f"exceeding the named envelope ({ENVELOPE_MAX_PROMPT_TOKENS_TRIVIAL_PROMPT}); "
            "a regression has re-introduced unbounded transcript accumulation."
        )

    @pytest.mark.asyncio
    async def test_audit_completeness_every_fake_call_recorded(self) -> None:
        """Every fake LLM call must produce exactly one ComposerLLMCall record.

        Synthetic finalize-only or duplicate records fail this assertion.
        """
        run = await _run_envelope(_ROOTLESS_TRIVIAL_SCRIPT)
        assert len(run.result.llm_calls) == len(_ROOTLESS_TRIVIAL_SCRIPT)
        for fake_turn, recorded in zip(_ROOTLESS_TRIVIAL_SCRIPT, run.result.llm_calls, strict=True):
            assert recorded.prompt_tokens == fake_turn.prompt_tokens
            assert recorded.completion_tokens == fake_turn.completion_tokens

    @pytest.mark.asyncio
    async def test_post_warm_turns_record_cache_read_input_tokens(self) -> None:
        """Phase 3 audit-truth assertion: cache hits land on the audit row.

        The harness scripts ``cache_read_input_tokens`` from turn 2 onward
        (turn 1 is a cache miss, no caching benefit yet). The assertion
        verifies that whatever the provider reports about cache hits
        flows through the audit pipeline and lands on the
        ``ComposerLLMCall`` record. Phase 1B wired the extraction;
        Phase 3 wired the cache_control markers; this test gates the
        end-to-end truthfulness contract: the audit row reflects what
        the provider actually said.
        """
        warm_script: tuple[ScriptedTurn, ...] = (
            ScriptedTurn(
                content=None,
                tool_calls=({"id": "c1", "name": "list_sources", "arguments": {}},),
                prompt_tokens=8_000,
                # Turn 1: cold cache. No cache_read_input_tokens.
            ),
            ScriptedTurn(
                content=None,
                tool_calls=({"id": "c2", "name": "list_transforms", "arguments": {}},),
                prompt_tokens=8_000,
                # Turn 2: warm cache. Provider reports it served 7K tokens
                # from cache and 1K of fresh prompt.
                cache_read_input_tokens=7_000,
            ),
            ScriptedTurn(
                content="I still need your input file before I can build the pipeline.",
                prompt_tokens=8_000,
                cache_read_input_tokens=7_000,
            ),
        )
        run = await _run_envelope(warm_script)
        assert len(run.result.llm_calls) == 3
        assert run.result.repair_turns_used == 0
        assert run.result.llm_calls[0].cache_read_input_tokens is None
        assert run.result.llm_calls[1].cache_read_input_tokens == 7_000
        assert run.result.llm_calls[2].cache_read_input_tokens == 7_000
        assert [invocation.tool_name for invocation in run.result.tool_invocations] == ["list_sources", "list_transforms"]
        assert "I still need your input file before I can build the pipeline." in run.result.message


class TestEnvelopeHarnessSelfTests:
    """Self-tests on the harness — confirms it actually catches regressions.

    A test harness that cannot fail when something is wrong is a placebo.
    These tests verify the harness fires when given a deliberately
    over-budget scenario.
    """

    @pytest.mark.asyncio
    async def test_pathological_script_triggers_envelope_failure(self) -> None:
        """The pathological prompt-growth script either exhausts the loop
        budget (raising ComposerConvergenceError) OR exceeds the envelope.
        Either outcome is a *positive* signal that the harness is doing
        its job — a regression that re-introduces unbounded transcript
        accumulation cannot pass both the production budget AND the
        envelope assertion silently.
        """
        from elspeth.web.composer.protocol import ComposerConvergenceError

        try:
            run = await _run_envelope(_PATHOLOGICAL_PROMPT_GROWTH_SCRIPT)
        except ComposerConvergenceError:
            # Loop budget tripped before envelope — the production guard fired.
            return

        # If we got here, the loop returned a result — the envelope must reject it.
        total = sum((c.prompt_tokens or 0) for c in run.result.llm_calls)
        envelope_breached = total > ENVELOPE_MAX_PROMPT_TOKENS_TRIVIAL_PROMPT
        turn_ceiling_breached = len(run.result.llm_calls) > ENVELOPE_MAX_TURNS_TRIVIAL_PROMPT
        assert envelope_breached or turn_ceiling_breached, (
            f"Harness self-test failed: a 5-turn 20K-token-each script produced "
            f"{len(run.result.llm_calls)} turns x {total} total prompt tokens, "
            "but neither the envelope assertion nor the turn ceiling fired. "
            "The harness would not catch the original elspeth-4e79436719 regression."
        )

    def test_byte_sensor_measures_the_payload_and_the_gate_fires_over_each_cap(self) -> None:
        # The sensor counts the bytes it is given: a larger message measures larger by exactly the added bytes.
        small = _serialize_call([{"role": "user", "content": "x"}], [])
        assert small > 0
        assert _serialize_call([{"role": "user", "content": "x" * 1_001}], []) == small + 1_000
        # It counts the tool block too: a tool definition adds at least its own bytes.
        assert _serialize_call([{"role": "user", "content": "x"}], [{"description": "y" * 1_000}]) > small + 1_000
        # The gate passes at each cap and fails one byte over it.
        per_turn_cap = ENVELOPE_MAX_PRODUCTION_BYTES_TRIVIAL_PROMPT
        assert _within_production_byte_envelope((per_turn_cap,))
        assert not _within_production_byte_envelope((per_turn_cap + 1,))
        turns = ENVELOPE_MAX_PRODUCTION_BYTES_ROOTLESS_RECOVERY // per_turn_cap + 1
        at_total = (per_turn_cap,) * (turns - 1) + (ENVELOPE_MAX_PRODUCTION_BYTES_ROOTLESS_RECOVERY - per_turn_cap * (turns - 1),)
        assert sum(at_total) == ENVELOPE_MAX_PRODUCTION_BYTES_ROOTLESS_RECOVERY and max(at_total) <= per_turn_cap
        assert _within_production_byte_envelope(at_total)
        assert not _within_production_byte_envelope((*at_total, 1))

    @pytest.mark.asyncio
    async def test_the_measured_turns_are_the_real_payload(self) -> None:
        # A sensor that stopped measuring would report tiny turns; the real
        # trivial-prompt payload is the skill plus tool definitions, far above this floor.
        run = await _run_envelope(_ROOTLESS_TRIVIAL_SCRIPT)
        assert min(run.per_turn_byte_sizes) > ENVELOPE_MAX_PRODUCTION_BYTES_TRIVIAL_PROMPT // 2
