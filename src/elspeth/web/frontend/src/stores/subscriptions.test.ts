import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { act, waitFor } from "@testing-library/react";
import { initStoreSubscriptions, _resetSubscriptionsForTesting, requestValidate, requestValidateAfterImport } from "./subscriptions";
import { useSessionStore } from "./sessionStore";
import { useExecutionStore } from "./executionStore";
import { useAuditReadinessStore } from "./auditReadinessStore";
import { useAuthStore } from "./authStore";
import { usePreferencesStore } from "./preferencesStore";
import { useInterpretationEventsStore } from "./interpretationEventsStore";
import * as api from "@/api/client";
import * as observer from "@/api/composerOperationObserver";
import * as retries from "./sessionOperationRetry";
import { authenticateComposerCustody, purgeComposerCustody } from "./composerOperationCustody";
import { makeComposition, makeValidationResult } from "@/test/composerFixtures";
import type { Session } from "../types/api";
import type { InterpretationEvent, InterpretationKind } from "../types/interpretation";
import {
  ACKNOWLEDGEMENT_ACCEPT_LABEL,
  ACKNOWLEDGEMENT_AMEND_LABEL,
  ACKNOWLEDGEMENT_APPROVE_LABEL,
  ACKNOWLEDGEMENT_VIEW_PROMPT_LABEL,
} from "@/components/chat/acknowledgementLabels";

const SESSION_A = "00000000-0000-0000-0000-000000000001";
const SESSION_B = "00000000-0000-0000-0000-000000000002";

/**
 * A composition whose AUTHORED CONTENT changes with the version — an
 * ordinary edit, which is what a version bump normally is.
 *
 * The content must vary: since elspeth-986801d218 the version-keyed
 * subscribers skip a bump whose content is unchanged (see
 * `compositionAtNewVersion` below and the content-equal tests), so a fixture
 * that held `content: "hello"` across versions would silently exercise the
 * SKIP path in every test that means to exercise the validate path.
 */
function compositionWithSource(version: number) {
  return {
    version,
    sources: {
      source: { plugin: "text", options: { content: `hello ${version}` } },
    },
    nodes: [],
    edges: [],
    outputs: [],
  };
}

/** The expectedVersion of every validate() call, in call order. */
function validatedVersions(validate: ReturnType<typeof vi.fn>): number[] {
  return validate.mock.calls.map((call) => (call[1] as { expectedVersion: number }).expectedVersion);
}

function compositionAtNewVersion(version: number) {
  return {
    version,
    sources: { source: { plugin: "text", options: { content: "hello" } } },
    nodes: [],
    edges: [],
    outputs: [],
  };
}

/**
 * A pending interpretation event as the events store holds it.  The
 * review-cue tests vary only `kind` — that is what decides which controls
 * the AcknowledgementCard renders — but the row is built in full so the
 * fixture cannot drift from the wire shape.
 */
function makePendingEvent(
  id: string,
  kind: InterpretationKind | null,
): InterpretationEvent {
  return {
    id,
    session_id: "sess-1",
    composition_state_id: "state-1",
    affected_node_id: "node-1",
    tool_call_id: "tool-1",
    user_term: "cool",
    kind,
    llm_draft: "interesting and engaging",
    accepted_value: null,
    choice: "pending",
    created_at: "2026-08-13T00:00:00Z",
    resolved_at: null,
    actor: "user:owner:u-1",
    interpretation_source: "user_approved",
    model_identifier: "anthropic/claude-opus-4-7",
    model_version: "20260518",
    provider: "anthropic",
    composer_skill_hash: "deadbeef",
    arguments_hash: null,
    hash_domain_version: null,
    runtime_model_identifier_at_resolve: null,
    runtime_model_version_at_resolve: null,
    approved_prompt_artifact_hash: null,
  };
}

/** Seed the pending map the review-note phrasing reads its kinds from. */
function seedPendingKinds(
  sessionId: string,
  kinds: readonly (InterpretationKind | null)[],
): void {
  const pending: Record<string, InterpretationEvent> = {};
  kinds.forEach((kind, index) => {
    const id = `evt-${index}`;
    pending[id] = makePendingEvent(id, kind);
  });
  useInterpretationEventsStore.setState({
    pendingBySession: { [sessionId]: pending },
  });
}

describe("subscriptions — auditReadiness clearSession on session removal", () => {
  beforeEach(() => {
    _resetSubscriptionsForTesting();
    useSessionStore.setState({ sessions: [] });
    initStoreSubscriptions();
    vi.clearAllMocks();
  });

  it("calls clearSession when a session is removed from sessionStore.sessions", () => {
    const clearSpy = vi.spyOn(useAuditReadinessStore.getState(), "clearSession");
    // Seed: two sessions present.
    useSessionStore.setState({
      sessions: [
        { id: SESSION_A, title: "A", created_at: "", updated_at: "" } as Session,
        { id: SESSION_B, title: "B", created_at: "", updated_at: "" } as Session,
      ],
    });
    // Remove session A.
    useSessionStore.setState({
      sessions: [{ id: SESSION_B, title: "B", created_at: "", updated_at: "" } as Session],
    });
    expect(clearSpy).toHaveBeenCalledWith(SESSION_A);
    expect(clearSpy).not.toHaveBeenCalledWith(SESSION_B);
  });

  it("does not call clearSession on session addition", () => {
    const clearSpy = vi.spyOn(useAuditReadinessStore.getState(), "clearSession");
    useSessionStore.setState({ sessions: [{ id: SESSION_A, title: "A", created_at: "", updated_at: "" } as Session] });
    useSessionStore.setState({
      sessions: [
        { id: SESSION_A, title: "A", created_at: "", updated_at: "" } as Session,
        { id: SESSION_B, title: "B", created_at: "", updated_at: "" } as Session,
      ],
    });
    expect(clearSpy).not.toHaveBeenCalled();
  });

  it("calls clearSession exactly once per removed id, even if the array is rewritten", () => {
    const clearSpy = vi.spyOn(useAuditReadinessStore.getState(), "clearSession");
    useSessionStore.setState({
      sessions: [
        { id: SESSION_A, title: "A", created_at: "", updated_at: "" } as Session,
        { id: SESSION_B, title: "B", created_at: "", updated_at: "" } as Session,
      ],
    });
    useSessionStore.setState({ sessions: [] });
    expect(clearSpy).toHaveBeenCalledTimes(2);
    expect(clearSpy).toHaveBeenCalledWith(SESSION_A);
    expect(clearSpy).toHaveBeenCalledWith(SESSION_B);
  });

  it("clears audit readiness for sessions already present when init is called", () => {
    // Production startup is empty-first, but persist middleware or SSR
    // hydration would seed sessionStore before init. Verify the seed in
    // initStoreSubscriptions catches that case.
    _resetSubscriptionsForTesting();
    useSessionStore.setState({
      sessions: [{ id: SESSION_A, title: "A", created_at: "", updated_at: "" } as Session],
    });
    initStoreSubscriptions();
    const clearSpy = vi.spyOn(useAuditReadinessStore.getState(), "clearSession");

    // Now remove the session that was already present at init time.
    useSessionStore.setState({ sessions: [] });

    expect(clearSpy).toHaveBeenCalledWith(SESSION_A);
  });
});

describe("subscriptions — validation result side effects", () => {
  afterEach(() => {
    usePreferencesStore.setState(usePreferencesStore.getInitialState(), true);
  });
  beforeEach(() => {
    _resetSubscriptionsForTesting();
    // The review-note phrasing reads the pending kinds from this store; clear
    // it so no test inherits a previous test's pending map.
    useInterpretationEventsStore.setState({ pendingBySession: {} });
    vi.clearAllMocks();
  });

  /**
   * Drive the pending-interpretation-review branch and return the injected
   * note.  `kinds` seeds the pending events store (what the note's phrasing
   * reads); `blockerCount` defaults to one blocker per pending event, and is
   * decoupled only so the "events have not arrived yet" case can raise
   * blockers with an EMPTY pending map — the real lag window, since the
   * events arrive on a separate fetch.
   */
  function pendingReviewNote(
    kinds: readonly (InterpretationKind | null)[] | undefined,
    blockerCount: number = Math.max(1, kinds?.length ?? 0),
  ): string {
    const injectSystemMessage = vi.fn();
    useSessionStore.setState({
      activeSessionId: "sess-1",
      injectSystemMessage,
    } as never);
    useExecutionStore.setState({ validationResult: null } as never);
    if (kinds !== undefined) seedPendingKinds("sess-1", kinds);
    initStoreSubscriptions();

    useExecutionStore.setState({
      validationResult: {
        is_valid: false,
        checks: [],
        errors: [
          {
            component_type: "transform",
            component_id: "rate_node",
            message: "pending",
            error_code: "interpretation_review_pending",
          },
        ],
        warnings: [],
        readiness: {
          authoring_valid: true,
          execution_ready: false,
          completion_ready: true,
          blockers: Array.from({ length: blockerCount }, (_, index) => ({
            code: "interpretation_review_pending",
            component_id: `node_${index}`,
            component_type: "transform",
            detail: `node_${index}:cool`,
          })),
        },
      } as never,
    } as never);

    expect(injectSystemMessage).toHaveBeenCalled();
    const [message] = injectSystemMessage.mock.calls[0] as [string, string];
    return message;
  }

  it("injects local validation status but does not send raw validation errors to the LLM", () => {
    const injectSystemMessage = vi.fn();
    const sendMessage = vi.fn().mockResolvedValue(undefined);
    useSessionStore.setState({
      activeSessionId: "sess-1",
      injectSystemMessage,
      sendMessage,
    } as never);
    useExecutionStore.setState({ validationResult: null } as never);
    initStoreSubscriptions();

    // Act: set a failing validation result. The subscriber is synchronous —
    // no need for waitFor (mirrors the pattern in the existing subscriptions.test.ts).
    useExecutionStore.setState({
      validationResult: {
        is_valid: false,
        errors: [
          {
            component_type: "source",
            component_id: "csv_source",
            message: "Required field 'path' contains expanded value sk-live-secret",
          },
        ],
        warnings: [],
      } as never,
    } as never);

    expect(injectSystemMessage).toHaveBeenCalled();
    expect(sendMessage).not.toHaveBeenCalled();

    const [message, stableId] = injectSystemMessage.mock.calls[0] as [string, string];
    expect(message).toContain("Validation failed");
    // Humanised (elspeth-d9e5d157cb): the engineer-grade "[type] id:" prefix and
    // the raw internal component id no longer leak into the novice chat register.
    expect(message).not.toContain("[source]");
    expect(message).not.toContain("csv_source");
    expect(message).not.toContain("sent to the agent");
    expect(stableId).toBe("system-validation-current");
  });

  it("humanises a contract-violation error into a plain-language chat headline (no raw dump, no [type] id: prefix)", () => {
    const injectSystemMessage = vi.fn();
    const sendMessage = vi.fn().mockResolvedValue(undefined);
    useSessionStore.setState({
      activeSessionId: "sess-1",
      injectSystemMessage,
      sendMessage,
    } as never);
    useExecutionStore.setState({ validationResult: null } as never);
    initStoreSubscriptions();

    useExecutionStore.setState({
      validationResult: {
        is_valid: false,
        errors: [
          {
            component_type: "edge",
            component_id: "rater",
            error_code: "schema_contract_violation",
            message:
              "Schema contract violation: edge 'rater' → 'cleaner'\n  Consumer expects field 'score'",
          },
        ],
        warnings: [],
      } as never,
    } as never);

    const [message] = injectSystemMessage.mock.calls[0] as [string, string];
    expect(message).toContain("Validation failed");
    // The raw engine dump is replaced by a plain-language headline; the dump
    // and the internal-id prefix never reach the novice chat register.
    expect(message).toContain("incompatible data");
    expect(message).not.toContain("Schema contract violation");
    expect(message).not.toContain("[edge]");
    expect(message).not.toContain("rater");
  });

  it("does NOT inject system message or send a composer message for the structured empty_pipeline outcome", () => {
    // Regression: after exit_to_freeform the backend used to surface its
    // pydantic "ElspethSettings: source/sinks Field required" stack trace
    // here, which the subscription would (a) inject into chat and (b) POST
    // to /messages via the old automatic validation POST. Backend
    // now returns a structured ``empty_pipeline`` error_code; this guard
    // suppresses local chat noise for a user with no pipeline content.
    const injectSystemMessage = vi.fn();
    const sendMessage = vi.fn().mockResolvedValue(undefined);
    useSessionStore.setState({
      activeSessionId: "sess-1",
      injectSystemMessage,
      sendMessage,
    } as never);
    useExecutionStore.setState({ validationResult: null } as never);
    initStoreSubscriptions();

    useExecutionStore.setState({
      validationResult: {
        is_valid: false,
        errors: [
          {
            component_type: null,
            component_id: null,
            message: "Pipeline is empty. Add a data source and an output step to begin building.",
            suggestion: "Pick a data source like a CSV file or text input, and an output like CSV or JSON, then validate again.",
            error_code: "empty_pipeline",
          },
        ],
        warnings: [],
      } as never,
    } as never);

    expect(injectSystemMessage).not.toHaveBeenCalled();
    expect(sendMessage).not.toHaveBeenCalled();
  });

  it("does NOT inject a chat message for the partial missing_source / missing_sink outcome (mid-build steady state)", () => {
    // elspeth-901a404926: a source with no output (or vice-versa) is a normal
    // mid-build step. The rail strip carries the plain "Add an output step…"
    // guidance; injecting an alarmist "Validation failed" chat line on every
    // intermediate step would be noise, so it stays silent like empty_pipeline.
    const injectSystemMessage = vi.fn();
    const sendMessage = vi.fn().mockResolvedValue(undefined);
    useSessionStore.setState({
      activeSessionId: "sess-1",
      injectSystemMessage,
      sendMessage,
    } as never);
    useExecutionStore.setState({ validationResult: null } as never);
    initStoreSubscriptions();

    useExecutionStore.setState({
      validationResult: {
        is_valid: false,
        errors: [
          {
            component_type: null,
            component_id: null,
            message: "Add an output step so your pipeline has somewhere to send its results.",
            suggestion: "Pick an output like CSV or JSON and connect your last step to it, then validate again.",
            error_code: "missing_sink",
          },
        ],
        warnings: [],
      } as never,
    } as never);

    expect(injectSystemMessage).not.toHaveBeenCalled();
    expect(sendMessage).not.toHaveBeenCalled();
  });

  it("injects review-pending status but does NOT send a composer message for pending interpretation review", () => {
    const injectSystemMessage = vi.fn();
    const sendMessage = vi.fn().mockResolvedValue(undefined);
    useSessionStore.setState({
      activeSessionId: "sess-1",
      injectSystemMessage,
      sendMessage,
    } as never);
    useExecutionStore.setState({ validationResult: null } as never);
    // One pending vague_term review — the card renders BOTH the accept and
    // the amend control for this kind, so the note may name both.
    seedPendingKinds("sess-1", ["vague_term"]);
    initStoreSubscriptions();

    useExecutionStore.setState({
      validationResult: {
        is_valid: false,
        checks: [
          {
            name: "interpretation_review",
            passed: false,
            detail: "Interpretation review is pending for rate_node:cool.",
            affected_nodes: ["rate_node"],
            outcome_code: null,
          },
        ],
        errors: [
          {
            component_type: "transform",
            component_id: "rate_node",
            message: "Interpretation review is pending for 'cool'.",
            suggestion: "Resolve the pending interpretation review before running. If no review card is shown, send a composer message so the pending reviews are surfaced.",
            error_code: "interpretation_review_pending",
          },
        ],
        warnings: [],
        readiness: {
          authoring_valid: true,
          execution_ready: false,
          completion_ready: true,
          blockers: [
            {
              code: "interpretation_review_pending",
              component_id: "rate_node",
              component_type: "transform",
              detail: "rate_node:cool",
            },
          ],
        },
      } as never,
    } as never);

    expect(injectSystemMessage).toHaveBeenCalled();
    expect(sendMessage).not.toHaveBeenCalled();
    const [message, stableId] = injectSystemMessage.mock.calls[0] as [string, string];
    // Human-centric copy that points at the review cards, NOT a dump of the
    // raw validation blockers. The machine-facing component id / detail
    // ("rate_node", "rate_node:cool") must NOT leak into the chat message.
    // One vocabulary for one action (ux-review 2026-08-13): the click records
    // an attestation, so the prose says sign-off / Acknowledge / acknowledged
    // throughout.  "okay" understates what is recorded, and lowercase
    // "approved" is the name of a DIFFERENT control that all-vague_term sets
    // never render — both must stay out of every variant.
    expect(message).toContain("needs your sign-off");
    expect(message).not.toMatch(/\bokay\b/i);
    expect(message).not.toMatch(/\bapproved\b/i);
    expect(message).toContain("ready to run");
    expect(message).not.toContain("rate_node");
    // Anti-drift (elspeth-0a9f77dd75): the note names the review card's
    // EXACT rendered button labels via the shared constants, and the retired
    // inline-review vocabulary must not resurface.
    expect(message).toContain(`**${ACKNOWLEDGEMENT_ACCEPT_LABEL}**`);
    expect(message).toContain(`**${ACKNOWLEDGEMENT_AMEND_LABEL}**`);
    expect(message).not.toContain("Use mine");
    expect(message).not.toContain("pick **Use**");
    expect(stableId).toBe("system-validation-current");
  });

  it("names the card's button labels in the plural pending-review note too", () => {
    const message = pendingReviewNote(["vague_term", "vague_term"]);
    expect(message).toContain("2 choices");
    expect(message).toContain(`**${ACKNOWLEDGEMENT_ACCEPT_LABEL}**`);
    expect(message).toContain(`**${ACKNOWLEDGEMENT_AMEND_LABEL}**`);
    expect(message).not.toContain("Use mine");
    expect(message).not.toContain("pick **Use**");
  });

  // ── Kind-aware review-note phrasing (ux-review 2026-08-13) ────────────────
  //
  // The controls the AcknowledgementCard renders depend on the event kind, so
  // the note's one non-negotiable invariant is: NEVER name a control the
  // pending card(s) do not render.  Each case below therefore asserts BOTH
  // halves — the labels that must appear, and the labels that must not.
  //
  // `ABSENT_CONTROL_LABELS` is the whole vocabulary, so a future phrasing
  // change that reintroduces a wrong label fails here rather than passing on
  // an assertion that only checked the labels the old copy happened to use.
  const ABSENT_CONTROL_LABELS = [
    ACKNOWLEDGEMENT_ACCEPT_LABEL,
    ACKNOWLEDGEMENT_AMEND_LABEL,
    ACKNOWLEDGEMENT_APPROVE_LABEL,
    ACKNOWLEDGEMENT_VIEW_PROMPT_LABEL,
  ] as const;

  function expectNamesOnly(message: string, present: readonly string[]): void {
    for (const label of ABSENT_CONTROL_LABELS) {
      if (present.includes(label)) {
        expect(message).toContain(`**${label}**`);
      } else {
        expect(message).not.toContain(label);
      }
    }
  }

  it("names View prompt then Approve — never Acknowledge/Change… — when every pending review is a prompt template", () => {
    // Prompt-template cards render "View prompt" + "Approve"; neither
    // "Acknowledge" nor "Change…" exists on them.
    const message = pendingReviewNote(["llm_prompt_template"]);
    expect(message).toContain("one choice");
    expectNamesOnly(message, [
      ACKNOWLEDGEMENT_VIEW_PROMPT_LABEL,
      ACKNOWLEDGEMENT_APPROVE_LABEL,
    ]);
    // Copy framing the surrounding tests pin, preserved across all variants.
    expect(message).toContain("needs your sign-off");
    expect(message).not.toMatch(/\bokay\b/i);
    expect(message).toContain("ready to run");
  });

  it("keeps the View prompt/Approve phrasing in the plural prompt-template note", () => {
    const message = pendingReviewNote([
      "llm_prompt_template",
      "llm_prompt_template",
    ]);
    expect(message).toContain("2 choices");
    expectNamesOnly(message, [
      ACKNOWLEDGEMENT_VIEW_PROMPT_LABEL,
      ACKNOWLEDGEMENT_APPROVE_LABEL,
    ]);
  });

  it("drops the Change… half for kinds the card gives no amend affordance", () => {
    // supportsAmendment() gates "Change…" to vague_term / legacy-null cards;
    // a model-choice card renders the accept button alone.
    const message = pendingReviewNote(["llm_model_choice"]);
    expectNamesOnly(message, [ACKNOWLEDGEMENT_ACCEPT_LABEL]);
  });

  it("drops the Change… half as soon as ONE pending card lacks it", () => {
    // Mixed amendable + non-amendable: every card still renders the accept
    // button, so name that — but "Change…" is now absent from one card.
    const message = pendingReviewNote(["vague_term", "pipeline_decision"]);
    expectNamesOnly(message, [ACKNOWLEDGEMENT_ACCEPT_LABEL]);
  });

  it("names no control at all when a prompt-template review is mixed with another kind", () => {
    // No single button vocabulary is true of both cards, so the note falls
    // back to pointing at the cards' own buttons.
    const message = pendingReviewNote(["llm_prompt_template", "vague_term"]);
    expectNamesOnly(message, []);
    expect(message).toContain("buttons on each card");
    expect(message).toContain("need your sign-off");
    expect(message).not.toMatch(/\bokay\b/i);
    expect(message).toContain("ready to run");
  });

  it("names the missing query in chat from a reloaded draft with no card", () => {
    const draft = makeComposition(4, {
      is_valid: false,
      validation_errors: [{ component: "node:rate_node", error_code: "llm_user_prompt_missing", message: "Planner guidance" }],
      nodes: [{
        id: "rate_node", node_type: "transform", plugin: "llm", input: "reviews", on_success: "main", on_error: "discard",
        options: { queries: [{ name: "q01", template: "Rate it" }, { name: "q02", template: "  " }] },
      }],
    });
    useSessionStore.setState({ compositionState: draft });
    const message = pendingReviewNote([]);
    seedPendingKinds("sess-1", ["llm_model_choice"]);
    const updated = vi.mocked(useSessionStore.getState().injectSystemMessage).mock.lastCall![0];
    useSessionStore.setState({ compositionState: null });
    expect(message).toContain("The Rate Node step has no prompt for query “q02 (position 2)”. Provide the missing prompt in chat.");
    expect(message).not.toMatch(/card|q01|Planner guidance/i);
    expect(updated).toContain(message);
    expect(updated).toContain("one choice");
    expect(updated).not.toContain("ready to run");
  });

  it("points to the single visible card without assuming its position or the result of later checks", () => {
    const message = pendingReviewNote(["llm_prompt_template"]);
    expect(message).toContain("one choice");
    expect(message).toContain("the card");
    expect(message).not.toMatch(/above|your pipeline's ready/i);
  });

  it("does not send the user to chat while the cards are still loading", () => {
    useInterpretationEventsStore.setState({ pendingBySession: {} });
    const message = pendingReviewNote(undefined);
    expect(message).toBe("This pipeline needs your sign-off before it can run.");
    seedPendingKinds("sess-1", []);
    expect(vi.mocked(useSessionStore.getState().injectSystemMessage).mock.lastCall![0]).toContain("Ask in chat");
  });

  it("updates the sign-off note when the cards arrive after validation", () => {
    pendingReviewNote([]);
    seedPendingKinds("sess-1", ["vague_term", "vague_term"]);
    const last = vi.mocked(useSessionStore.getState().injectSystemMessage).mock.lastCall;
    expect(last?.[0]).toContain("2 choices");
    expect(last?.[1]).toBe("system-validation-current");
  });

  it("counts visible cards even when one blocker covers two choices, then updates as cards change", () => {
    const message = pendingReviewNote(["llm_prompt_template", "llm_prompt_template"], 1);
    expect(message).toContain("2 choices");
    expect(message).not.toContain("above");
    const inject = vi.mocked(useSessionStore.getState().injectSystemMessage);
    const visible = makePendingEvent("a", "llm_prompt_template");
    const hidden = makePendingEvent("b", "vague_term");
    hidden.interpretation_source = "auto_interpreted_opt_out";
    useInterpretationEventsStore.setState({ pendingBySession: { "sess-1": { a: visible, b: hidden } } });
    const [single, id] = inject.mock.lastCall!;
    expect(id).toBe("system-validation-current");
    expect(single).toContain("one choice");
    expect(single).not.toContain("above");
    expectNamesOnly(single, [ACKNOWLEDGEMENT_VIEW_PROMPT_LABEL, ACKNOWLEDGEMENT_APPROVE_LABEL]);
    const calls = inject.mock.calls.length;
    seedPendingKinds("sess-1", []);
    expect(inject.mock.calls.length, "the next validation speaks after the last sign-off").toBe(calls);
  });

  it("names no control when the pending events have not arrived yet", () => {
    // The events stream in on a separate fetch that can lag validation; with
    // no kinds known the note must not guess a button vocabulary.
    const message = pendingReviewNote([]);
    expectNamesOnly(message, []);
    expect(message).not.toMatch(/card|choice|above/i);
    expect(message).toContain("Ask in chat what needs your sign-off");
  });

  it("uses ONE attestation vocabulary across every pending-note variant", () => {
    // ux-review 2026-08-13: the note previously carried three verbs for one
    // action in a single sentence — "I'd like you to okay", "pick
    // **Acknowledge**", "once they're all approved".  The click records an
    // attestation the operator may later have to defend, so the whole family
    // must speak sign-off / Acknowledge / acknowledged.  Iterating every
    // phrasing family (not just the one the current copy happens to hit)
    // is what makes this a vocabulary invariant rather than a spot check.
    const variants: readonly (readonly InterpretationKind[])[] = [
      ["vague_term"],
      ["vague_term", "vague_term"],
      ["llm_prompt_template"],
      ["llm_prompt_template", "llm_prompt_template"],
      ["llm_model_choice"],
      ["vague_term", "pipeline_decision"],
      ["llm_prompt_template", "vague_term"],
      [],
    ];
    for (const kinds of variants) {
      const message = pendingReviewNote(kinds);
      expect(message).not.toMatch(/\bokay\b/i);
      // Lowercase "approved" is the softened form of the Approve control's
      // name; an all-vague_term set renders no Approve button at all.
      expect(message).not.toMatch(/\bapproved\b/i);
      expect(message).toMatch(/sign-off/);
    }
  });

  it("keeps the store layer off the React component graph", () => {
    // code-review 2026-08-13: subscriptions.ts was the only module under
    // stores/ importing from components/ — it pulled AcknowledgementCard.tsx
    // (and transitively CodeBlock + useInterpretationResolver) into the
    // store-bootstrap module just to reach four string constants.  The
    // constants now live in the React-free leaf acknowledgementLabels.ts.
    // The anti-drift guarantee is unchanged; only the dependency direction
    // moved, and this pin is what stops it moving back.
    const source = readFileSync(
      join(process.cwd(), "src/stores/subscriptions.ts"),
      "utf8",
    );
    expect(source).not.toMatch(/from\s+"@\/components\/chat\/AcknowledgementCard"/);
    expect(source).toMatch(
      /from\s+"@\/components\/chat\/acknowledgementLabels"/,
    );
    const leaf = readFileSync(
      join(process.cwd(), "src/components/chat/acknowledgementLabels.ts"),
      "utf8",
    );
    // A leaf that imported React (or any component) would reinstate the edge
    // through the back door.
    expect(leaf).not.toMatch(/from\s+"react"/);
    expect(leaf).not.toMatch(/\.tsx"/);
  });

  it.each([
    [null, "Run pipeline"],
    ["sess-1", "Continue to Run"],
    ["other-session", "Run pipeline"],
  ])("replaces the pending message with the correct run control for tutorial session %s", (tutorialSessionId, control) => {
    usePreferencesStore.setState({ tutorialStage: "build", tutorialSessionId });
    const injectSystemMessage = vi.fn();
    useSessionStore.setState({
      activeSessionId: "sess-1",
      injectSystemMessage,
    } as never);
    useExecutionStore.setState({ validationResult: null } as never);
    initStoreSubscriptions();

    // 1) Pending review surfaces the human "needs your okay" message.
    useExecutionStore.setState({
      validationResult: {
        is_valid: false,
        checks: [],
        errors: [
          {
            component_type: "transform",
            component_id: "rate_node",
            message: "pending",
            error_code: "interpretation_review_pending",
          },
        ],
        warnings: [],
        readiness: {
          authoring_valid: true,
          execution_ready: false,
          completion_ready: true,
          blockers: [
            {
              code: "interpretation_review_pending",
              component_id: "rate_node",
              component_type: "transform",
              detail: "rate_node:cool",
            },
          ],
        },
      } as never,
    } as never);

    // 2) All reviews resolved → clean valid result → the stale pending message
    //    is replaced (same stable id) by a ready-to-run nudge that names Run.
    useExecutionStore.setState({
      validationResult: {
        is_valid: true,
        checks: [],
        errors: [],
        warnings: [],
        readiness: {
          authoring_valid: true,
          execution_ready: true,
          completion_ready: true,
          blockers: [],
        },
      } as never,
    } as never);

    const calls = injectSystemMessage.mock.calls;
    const lastCall = calls[calls.length - 1] as [string, string];
    expect(lastCall[0]).toContain("ready");
    expect(lastCall[0]).toContain(control);
    if (control === "Continue to Run") expect(lastCall[0]).not.toContain("Run pipeline");
    // Names the CONTROL, never a place (ux-review 2026-08-13, the
    // elspeth-eba8820005 defect class): a locative is a second thing that can
    // contradict the layout, and this copy previously said "in the side
    // panel" while a sibling surface said "sidebar" and the source comment
    // said "side rail" — three names for one location.
    expect(lastCall[0]).not.toMatch(/side ?(panel|bar|rail)/i);
    // Attestation vocabulary, same as the pending note it replaces.
    expect(lastCall[0]).toContain("Every card acknowledged");
    expect(lastCall[1]).toBe("system-validation-current");
  });

  it("does NOT fire the ready-to-run nudge for an ordinary valid result", () => {
    const injectSystemMessage = vi.fn();
    useSessionStore.setState({
      activeSessionId: "sess-1",
      injectSystemMessage,
    } as never);
    useExecutionStore.setState({ validationResult: null } as never);
    initStoreSubscriptions();

    // A clean valid result with no preceding pending review must stay quiet —
    // the nudge is only for the just-resolved transition, not every compose.
    useExecutionStore.setState({
      validationResult: {
        is_valid: true,
        checks: [],
        errors: [],
        warnings: [],
        readiness: {
          authoring_valid: true,
          execution_ready: true,
          completion_ready: true,
          blockers: [],
        },
      } as never,
    } as never);

    expect(injectSystemMessage).not.toHaveBeenCalled();
  });

  it("injects local warning status without validation feedback egress", () => {
    const injectSystemMessage = vi.fn();
    const sendMessage = vi.fn().mockResolvedValue(undefined);
    useSessionStore.setState({
      activeSessionId: "sess-1",
      injectSystemMessage,
      sendMessage,
    } as never);
    useExecutionStore.setState({ validationResult: null } as never);
    initStoreSubscriptions();

    useExecutionStore.setState({
      validationResult: {
        is_valid: true,
        errors: [],
        warnings: [
          {
            component_type: "transform",
            component_id: "select_cols",
            message: "Identity passthrough detected",
          },
        ],
      } as never,
    } as never);

    expect(injectSystemMessage).toHaveBeenCalled();
    expect(sendMessage).not.toHaveBeenCalled();

    const [message] = injectSystemMessage.mock.calls[0] as [string, string];
    expect(message).toContain("Validation passed with warnings");
    expect(message).toContain("Identity passthrough detected");
    // Humanised: no "[type] id:" prefix / raw internal id (elspeth-d9e5d157cb).
    expect(message).not.toContain("[transform]");
    expect(message).not.toContain("select_cols");
  });

  // ── elspeth-ede84df6b3: component_type threading reaches the rendered ────
  // chat bullet's phrase, not just the phraseFor call signature.
  it("threads component_type through to the chat bullet's possessive phrase for a role-less generated id", () => {
    const injectSystemMessage = vi.fn();
    const sendMessage = vi.fn().mockResolvedValue(undefined);
    useSessionStore.setState({
      activeSessionId: "sess-1",
      injectSystemMessage,
      sendMessage,
    } as never);
    useExecutionStore.setState({ validationResult: null } as never);
    initStoreSubscriptions();

    useExecutionStore.setState({
      validationResult: {
        is_valid: false,
        errors: [
          {
            component_type: "source",
            component_id: "csv_refunds_a1b2",
            message: "Cannot resolve secret references: SOME_KEY",
          },
        ],
        warnings: [],
      } as never,
    } as never);

    const [message] = injectSystemMessage.mock.calls[0] as [string, string];
    // A role-less generated CSV id with no live-composition match must
    // resolve via the component_type hint to the READ-direction phrase, not
    // the write-direction guess the id substring alone (no role token) would
    // otherwise fall back to.
    expect(message).toContain("**read your CSV:**");
    expect(message).not.toContain("write a CSV");
  });

  it("fires side effects exactly once when the same result reference is set twice (reference-equality guard)", () => {
    const injectSystemMessage = vi.fn();
    useSessionStore.setState({ activeSessionId: "sess-1", injectSystemMessage } as never);
    const result = {
      is_valid: false,
      errors: [{ component_type: "source", component_id: "s1", message: "boom" }],
      warnings: [],
    };

    // Start from null so the first setState transitions null → result.
    useExecutionStore.setState({ validationResult: null } as never);
    initStoreSubscriptions();

    // First setState: null → result; previousValidationResult becomes result;
    // side effects fire once.
    useExecutionStore.setState({ validationResult: result } as never);

    // Second setState: result === previousValidationResult; guard must prevent
    // a second fire.  The subscriber fires (Zustand 1-arg subscribe fires on
    // every setState), but the reference-equality check should short-circuit.
    useExecutionStore.setState({ validationResult: result } as never);

    // Exactly one call — not zero (first fire happened), not two (second blocked).
    expect(injectSystemMessage).toHaveBeenCalledTimes(1);
  });

  it("refreshes the displayed finding when only its structured code changes", () => {
    const injectSystemMessage = vi.fn();
    useSessionStore.setState({ activeSessionId: "sess-1", injectSystemMessage } as never);
    useExecutionStore.setState({ validationResult: null } as never);
    initStoreSubscriptions();
    const error = { component_type: "source", component_id: "s1", message: "unchanged detail", suggestion: null };
    useExecutionStore.setState({ validationResult: { is_valid: false, errors: [{...error, error_code: null}], warnings: [] } } as never);
    useExecutionStore.setState({ validationResult: { is_valid: false, errors: [{...error, error_code: "schema_contract_violation"}], warnings: [] } } as never);
    expect(injectSystemMessage).toHaveBeenCalledTimes(2);
    expect(injectSystemMessage.mock.calls[1][0]).toContain("incompatible data");
  });

  it("does not repeat side effects for a fresh object with the same validation outcome", () => {
    const injectSystemMessage = vi.fn();
    const sendMessage = vi.fn().mockResolvedValue(undefined);
    useSessionStore.setState({
      activeSessionId: "sess-1",
      injectSystemMessage,
      sendMessage,
    } as never);
    useExecutionStore.setState({ validationResult: null } as never);
    initStoreSubscriptions();

    const first = {
      is_valid: false,
      errors: [{ component_type: "source", component_id: "s1", message: "boom" }],
      warnings: [],
    };
    const second = {
      is_valid: false,
      errors: [{ component_type: "source", component_id: "s1", message: "boom" }],
      warnings: [],
    };

    useExecutionStore.setState({ validationResult: first } as never);
    useExecutionStore.setState({ validationResult: second } as never);

    expect(injectSystemMessage).toHaveBeenCalledTimes(1);
    expect(sendMessage).not.toHaveBeenCalled();
  });
});

describe("auto-validate on composition-state version change", () => {
  beforeEach(() => {
    _resetSubscriptionsForTesting();
    useSessionStore.setState({
      activeSessionId: "sess-1",
      compositionState: null,
      sessions: [{ id: "sess-1", title: "x" } as never],
    } as never);
    useExecutionStore.setState({
      isExecuting: false,
      validationResult: null,
    } as never);
    initStoreSubscriptions();
  });

  it("fires validate when compositionState.version increments", async () => {
    const validate = vi.fn().mockResolvedValue(undefined);
    useExecutionStore.setState({ validate } as never);

    useSessionStore.setState({
      activeSessionId: "sess-1",
      compositionState: compositionWithSource(1) as never,
    } as never);

    await waitFor(() =>
      expect(validate).toHaveBeenCalledWith("sess-1", { expectedVersion: 1 }),
    );

    useSessionStore.setState({
      compositionState: compositionWithSource(2) as never,
    } as never);

    await waitFor(() => expect(validate).toHaveBeenCalledTimes(2));
  });

  it("does not auto-validate a metadata-only state", async () => {
    const validate = vi.fn().mockResolvedValue(undefined);
    useExecutionStore.setState({ validate } as never);

    useSessionStore.setState({
      activeSessionId: "sess-1",
      compositionState: {
        version: 1,
        sources: {},
        nodes: [],
        edges: [],
        outputs: [],
      } as never,
    } as never);

    await act(async () => {
      await Promise.resolve();
    });

    expect(validate).not.toHaveBeenCalled();
  });

  it("does not fire when version is unchanged and the verdict is held (reference change only)", async () => {
    const verdict = makeValidationResult();
    const validate = vi.fn(async () => {
      useExecutionStore.setState({ validationResult: verdict });
      return true;
    });
    useExecutionStore.setState({ validate } as never);

    useSessionStore.setState({
      compositionState: compositionWithSource(5) as never,
    } as never);
    await waitFor(() =>
      expect(validate).toHaveBeenCalledWith("sess-1", { expectedVersion: 5 }),
    );

    useSessionStore.setState({
      compositionState: compositionWithSource(5) as never,
    } as never);
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(validate).toHaveBeenCalledTimes(1);
    expect(useExecutionStore.getState().validationResult).toBe(verdict);
  });

  it("does NOT fire while executing", async () => {
    const validate = vi.fn().mockResolvedValue(undefined);
    useExecutionStore.setState({ validate, isExecuting: true } as never);

    useSessionStore.setState({
      compositionState: compositionWithSource(9) as never,
    } as never);

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(validate).not.toHaveBeenCalled();
  });

  it("does not fire when activeSessionId is null", async () => {
    const validate = vi.fn().mockResolvedValue(undefined);
    useExecutionStore.setState({ validate } as never);
    useSessionStore.setState({ activeSessionId: null } as never);

    useSessionStore.setState({
      compositionState: compositionWithSource(1) as never,
    } as never);

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(validate).not.toHaveBeenCalled();
  });

  it("re-fires after the in-flight validate settles if a newer version arrived (correctness loop)", async () => {
    let resolveFirst: (() => void) | null = null;
    const firstCallPromise = new Promise<void>((r) => {
      resolveFirst = r;
    });
    const validate = vi
      .fn()
      .mockImplementationOnce(() => firstCallPromise)
      .mockResolvedValue(undefined);
    useExecutionStore.setState({ validate } as never);

    useSessionStore.setState({
      compositionState: compositionWithSource(1) as never,
    } as never);
    await waitFor(() => expect(validate).toHaveBeenCalledTimes(1));

    useSessionStore.setState({
      compositionState: compositionWithSource(2) as never,
    } as never);

    expect(validate).toHaveBeenCalledTimes(1);

    resolveFirst!();
    await waitFor(() => expect(validate).toHaveBeenCalledTimes(2));
    expect(validate).toHaveBeenLastCalledWith("sess-1", { expectedVersion: 2 });
  });

  it("resets per-session tracking when activeSessionId changes (cross-session isolation)", async () => {
    const validate = vi.fn().mockResolvedValue(undefined);
    useExecutionStore.setState({ validate } as never);

    useSessionStore.setState({
      activeSessionId: "sess-A",
      compositionState: compositionWithSource(1) as never,
    } as never);
    await waitFor(() =>
      expect(validate).toHaveBeenCalledWith("sess-A", { expectedVersion: 1 }),
    );

    useSessionStore.setState({
      activeSessionId: "sess-B",
      compositionState: compositionWithSource(1) as never,
    } as never);
    await waitFor(() =>
      expect(validate).toHaveBeenCalledWith("sess-B", { expectedVersion: 1 }),
    );
  });

  it("does not cache a version as validated when validation suppresses a stale result", async () => {
    const validate = vi
      .fn()
      .mockResolvedValueOnce(false)
      .mockResolvedValue(undefined);
    useExecutionStore.setState({ validate } as never);

    useSessionStore.setState({
      activeSessionId: "sess-1",
      compositionState: compositionWithSource(1) as never,
    } as never);
    await waitFor(() => expect(validate).toHaveBeenCalledTimes(1));

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    useSessionStore.setState({ activeSessionId: null } as never);
    useSessionStore.setState({
      activeSessionId: "sess-1",
      compositionState: compositionWithSource(1) as never,
    } as never);

    await waitFor(() => expect(validate).toHaveBeenCalledTimes(2));
    expect(validate).toHaveBeenLastCalledWith("sess-1", { expectedVersion: 1 });
  });

  it("does not cache the failed version: a re-fired identical version retries instead of short-circuiting", async () => {
    // validate() returning false signals the catch path (backend 500 / network
    // error). The cache must stay empty so that re-firing the *same* version
    // triggers a second validate call.
    //
    // Discrimination:
    //   Fix:  cache empty after false → subscription re-runs on new object ref →
    //         lastValidatedVersionBySession.get('sess-1') === 1 is undefined===1
    //         → false → loop continues → validate called twice.
    //   Bug:  cache holds 1 → subscription re-runs → 1===1 → short-circuits →
    //         validate called only once. waitFor times out.
    const validate = vi
      .fn()
      .mockResolvedValueOnce(false)
      .mockResolvedValue(undefined);
    useExecutionStore.setState({ validate } as never);

    useSessionStore.setState({
      activeSessionId: "sess-1",
      compositionState: compositionWithSource(1) as never,
    } as never);
    await waitFor(() => expect(validate).toHaveBeenCalledTimes(1));

    // Re-fire version 1 with a new object reference so the zustand subscription
    // callback re-runs. The cache check (line 151) is what discriminates:
    // under the fix, cache is empty and validate fires again; under the bug,
    // cache holds 1 and the subscription short-circuits.
    useSessionStore.setState({
      compositionState: compositionWithSource(1) as never,
    } as never);

    await waitFor(() => expect(validate).toHaveBeenCalledTimes(2));
    expect(validate).toHaveBeenLastCalledWith("sess-1", { expectedVersion: 1 });
  });

  it("does not inject system message when the user switched sessions mid-validate (cross-session guard)", async () => {
    const injectSystemMessageSpy = vi.fn();
    const staleValidationResult = {
      is_valid: false,
      checks: [],
      errors: [
        {
          component_type: "source",
          component_id: "csv_source",
          message: "Missing path",
        } as never,
      ],
      warnings: [],
    };
    useSessionStore.setState({
      activeSessionId: "sess-A",
      sessions: [{ id: "sess-A" } as never, { id: "sess-B" } as never],
      injectSystemMessage: injectSystemMessageSpy,
    } as never);

    let resolveValidate: (() => void) | null = null;
    const validatePromise = new Promise<void>((r) => {
      resolveValidate = r;
    });
    const validate = vi.fn().mockImplementation(() => validatePromise);
    useExecutionStore.setState({ validate } as never);

    useSessionStore.setState({
      compositionState: compositionWithSource(1) as never,
    } as never);
    await waitFor(() =>
      expect(validate).toHaveBeenCalledWith("sess-A", { expectedVersion: 1 }),
    );

    useSessionStore.setState({ activeSessionId: "sess-B" } as never);

    useExecutionStore.setState({
      validationResult: staleValidationResult as never,
    } as never);
    resolveValidate!();

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(injectSystemMessageSpy).not.toHaveBeenCalled();
  });

  it("does not let a suppressed stale result consume the validation fingerprint", async () => {
    const injectSystemMessageSpy = vi.fn();
    const sameContentResult = {
      is_valid: false,
      checks: [],
      errors: [
        {
          component_type: "source",
          component_id: "csv_source",
          message: "Missing path",
        } as never,
      ],
      warnings: [],
    };
    useSessionStore.setState({
      activeSessionId: "sess-A",
      sessions: [{ id: "sess-A" } as never, { id: "sess-B" } as never],
      injectSystemMessage: injectSystemMessageSpy,
    } as never);

    let resolveValidate: (() => void) | null = null;
    const validatePromise = new Promise<void>((r) => {
      resolveValidate = r;
    });
    const validate = vi.fn().mockImplementation(() => validatePromise);
    useExecutionStore.setState({ validate } as never);

    useSessionStore.setState({
      compositionState: compositionWithSource(1) as never,
    } as never);
    await waitFor(() =>
      expect(validate).toHaveBeenCalledWith("sess-A", { expectedVersion: 1 }),
    );
    useSessionStore.setState({ activeSessionId: "sess-B" } as never);

    useExecutionStore.setState({ validationResult: sameContentResult as never } as never);
    resolveValidate!();
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(injectSystemMessageSpy).not.toHaveBeenCalled();

    useExecutionStore.setState({
      validationResult: { ...sameContentResult } as never,
    } as never);
    await waitFor(() => expect(injectSystemMessageSpy).toHaveBeenCalledTimes(1));
  });
});

// ── Fix A: auto-validate guard checks for a live run (running or pending) ────
//
// Discrimination: the old guard only checks isExecuting. If isExecuting is
// false but a run is live (progress.status "running", or "pending" while it
// is queued), the bug fires validate; the fix suppresses it.
describe("auto-validate guard respects a live run, running or pending (Fix A)", () => {
  beforeEach(() => {
    _resetSubscriptionsForTesting();
    useAuthStore.setState({ token: "tok", user: { user_id: "user-a" } as never });
    // compositionState starts null so no auto-validate fires during setup.
    useSessionStore.setState({
      activeSessionId: "sess-1",
      compositionState: null,
      sessions: [{ id: "sess-1", title: "x" } as never],
    } as never);
    useExecutionStore.setState({
      isExecuting: false,
      progress: null,
      validationResult: null,
    } as never);
    initStoreSubscriptions();
  });

  it.each(["running", "pending"])("does NOT auto-validate when progress.status is '%s'", async (status) => {
    const validate = vi.fn().mockResolvedValue(undefined);
    useExecutionStore.setState({ validate } as never);

    // Simulate: HTTP /execute returned 200 (isExecuting=false) but WS progress
    // is live, including the queued period.
    useExecutionStore.setState({
      isExecuting: false,
      progress: { status, source_rows_processed: 0, tokens_succeeded: 0,
        tokens_failed: 0, tokens_quarantined: 0, tokens_routed_success: 0,
        tokens_routed_failure: 0, accounting: null, recent_errors: [] } as never,
    } as never);

    // Bump the composition version — this fires the auto-validate subscription.
    // Bug: only checks isExecuting (false) → validate fires.
    // Live progress suppresses validation.
    useSessionStore.setState({
      compositionState: compositionWithSource(2) as never,
    } as never);

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(validate).not.toHaveBeenCalled();

    // Now clear the live progress — validate should fire.
    useExecutionStore.setState({ progress: null } as never);
    // Re-fire the same compositionState (new object ref) so the subscriber
    // callback runs again. The version is unchanged; what changed is the guard
    // condition (progress=null), which is checked from executionStore at fire
    // time. The blocked fire above returned at the guard without queuing
    // anything, so this fire queues version 2 itself and starts the loop.
    useSessionStore.setState({
      compositionState: compositionWithSource(2) as never,
    } as never);

    await waitFor(() => expect(validate).toHaveBeenCalledWith("sess-1", { expectedVersion: 2 }));
  });

  // The validate loop re-checks the live run before it consumes a queued
  // request, so a request queued during a live run is dropped there anyway
  // unless the run has ended by the time the loop reaches it. Ending the run
  // while the earlier validation is still in flight isolates the subscriber's
  // own guard: refused, version 2 never reaches the loop; queued, it is
  // validated once the run ends. The idle case shows that the loop does
  // consume a queued version inside this wait.
  it.each([
    ["idle", null, [1, 2]],
    ["running", "running", [1]],
    ["pending", "pending", [1]],
  ] as const)("queues a version published during an in-flight validation only when no run is live (%s)", async (_label, status, versions) => {
    let releaseFirst!: () => void;
    const first = new Promise<void>((resolve) => { releaseFirst = resolve; });
    const validate = vi.fn().mockReturnValueOnce(first).mockResolvedValue(undefined);
    useExecutionStore.setState({ validate } as never);

    useSessionStore.setState({ compositionState: compositionWithSource(1) as never } as never);
    expect(validate).toHaveBeenCalledTimes(1);
    useExecutionStore.setState({ progress: status === null ? null : ({ status } as never) } as never);
    useSessionStore.setState({ compositionState: compositionWithSource(2) as never } as never);
    useExecutionStore.setState({ progress: null } as never);
    releaseFirst();
    await act(async () => { await first; await Promise.resolve(); });

    expect(validatedVersions(validate)).toEqual(versions);
  });
});

// ── Fix B: lastValidatedVersionBySession cleared on session removal ───────────
//
// Discrimination: without the fix, re-adding a session with the same id and
// the same version skips auto-validate (cache hit). With the fix, the cache
// was cleared at removal, so re-adding triggers validate.
describe("lastValidatedVersionBySession cleared when session is removed (Fix B)", () => {
  beforeEach(() => {
    _resetSubscriptionsForTesting();
    useAuthStore.setState({ token: "tok", user: { user_id: "user-a" } as never });
    // compositionState starts null so no auto-validate fires during setup.
    useSessionStore.setState({
      activeSessionId: "sess-1",
      compositionState: null,
      sessions: [{ id: "sess-1", title: "x" } as never],
    } as never);
    useExecutionStore.setState({
      isExecuting: false,
      progress: null,
      validationResult: null,
    } as never);
    initStoreSubscriptions();
  });

  it("re-fires validate after a session is removed and re-added with the same version", async () => {
    const validate = vi.fn().mockResolvedValue(undefined);
    useExecutionStore.setState({ validate } as never);

    // Seed the cache: trigger the initial auto-validate for sess-1 / version 1.
    useSessionStore.setState({
      compositionState: compositionWithSource(1) as never,
    } as never);
    await waitFor(() =>
      expect(validate).toHaveBeenCalledWith("sess-1", { expectedVersion: 1 }),
    );
    expect(validate).toHaveBeenCalledTimes(1);

    // Remove sess-1 — Fix B: this clears the cache entry.
    // Bug: cache entry persists → re-adding with version 1 short-circuits.
    useSessionStore.setState({ sessions: [], activeSessionId: null } as never);

    // Re-add sess-1 with the same version 1.
    useSessionStore.setState({
      sessions: [{ id: "sess-1", title: "x" } as never],
      activeSessionId: "sess-1",
      compositionState: compositionWithSource(1) as never,
    } as never);

    // With the fix, cache was cleared at removal → validate fires again.
    await waitFor(() => expect(validate).toHaveBeenCalledTimes(2));
    expect(validate).toHaveBeenLastCalledWith("sess-1", { expectedVersion: 1 });
  });
});

// ── Fix C: per-user state resets on auth fingerprint change ──────────────────
//
// Discrimination: without the fix, the lastValidatedVersionBySession cache
// survives a user switch, so re-firing the same session/version with the new
// user short-circuits. With the fix, the cache is cleared on auth identity
// change, so validate fires for the new user.
//
// NOTE: UserProfile uses `user_id` (not `id`) — authIdentityFingerprint reads
// state.user?.user_id, confirmed from types/index.ts.
describe("per-user state resets on auth identity change (Fix C)", () => {
  beforeEach(() => {
    _resetSubscriptionsForTesting();
    // Establish user-a as the initial identity BEFORE init, so
    // previousAuthFingerprint is captured as "user-a" at init time.
    useAuthStore.setState({ token: "token-a", user: { user_id: "user-a" } as never });
    // compositionState starts null so no auto-validate fires during setup.
    useSessionStore.setState({
      activeSessionId: "sess-1",
      compositionState: null,
      sessions: [{ id: "sess-1", title: "x" } as never],
    } as never);
    useExecutionStore.setState({
      isExecuting: false,
      progress: null,
      validationResult: null,
    } as never);
    initStoreSubscriptions();
  });

  it("fires validate after user switches even when session/version are unchanged", async () => {
    const validate = vi.fn().mockResolvedValue(undefined);
    useExecutionStore.setState({ validate } as never);

    // Seed the cache: trigger the initial auto-validate for user-a / sess-1 / version 1.
    useSessionStore.setState({
      compositionState: compositionWithSource(1) as never,
    } as never);
    await waitFor(() =>
      expect(validate).toHaveBeenCalledWith("sess-1", { expectedVersion: 1 }),
    );
    expect(validate).toHaveBeenCalledTimes(1);

    // Switch to user-b — resetPerUserState() clears the cache.
    // Bug: cache survives → re-firing version 1 short-circuits.
    // Fix: cache cleared → validate fires again for user-b.
    useAuthStore.setState({ token: "token-b", user: { user_id: "user-b" } as never });

    // Re-fire compositionState (new object ref) to trigger the auto-validate
    // subscription. The session and version are unchanged.
    useSessionStore.setState({
      compositionState: compositionWithSource(1) as never,
    } as never);

    await waitFor(() => expect(validate).toHaveBeenCalledTimes(2));
    expect(validate).toHaveBeenLastCalledWith("sess-1", { expectedVersion: 1 });
  });
});

// ── requestValidate: forced manual validate entry point ───────────────────────
//
// Discrimination tests: requestValidate bypasses the automatic same-version
// cache while preserving the auto-validate subscriber's execution guards
// (isExecuting, progress.status). These tests also verify that requestValidate
// does NOT export or mutate the module-level state directly; it is a controlled
// entry point only.
describe("requestValidate — forced manual validate entry point", () => {
  beforeEach(() => {
    _resetSubscriptionsForTesting();
    useAuthStore.setState({ token: "tok", user: { user_id: "user-a" } as never });
    useSessionStore.setState({
      activeSessionId: "sess-1",
      // Default to a non-empty state so the hasCompositionContent guard
      // inside requestValidate does not short-circuit every test below.
      // The empty-state case has its own dedicated test further down.
      compositionState: compositionWithSource(0) as never,
      sessions: [{ id: "sess-1", title: "x" } as never],
    } as never);
    useExecutionStore.setState({
      isExecuting: false,
      progress: null,
      validationResult: null,
    } as never);
    initStoreSubscriptions();
  });

  it("skips validate when active compositionState has no content (post-exit_to_freeform metadata-only state)", async () => {
    // After exit_to_freeform the backend returns a state with version=N
    // but source=null nodes=[] outputs=[]. Without the guard, requestValidate
    // would queue validate and land the structured ``empty_pipeline``
    // failure — which the executionStore subscription used to broadcast
    // via injectSystemMessage and the old automatic validation POST
    // to /messages as role=user.
    const validate = vi.fn().mockResolvedValue(undefined);
    useExecutionStore.setState({ validate } as never);

    useSessionStore.setState({
      compositionState: { version: 1, sources: {}, nodes: [], edges: [], outputs: [] } as never,
    } as never);

    // Manually invoke as if from CommandPalette / Ctrl+Shift+V / CompletionSummary.
    requestValidate("sess-1", 1);

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(validate).not.toHaveBeenCalled();
  });

  it("revalidates an already-validated version when explicitly requested", async () => {
    // Seed the cache by triggering an auto-validate for version 1.
    const validate = vi.fn().mockResolvedValue(undefined);
    useExecutionStore.setState({ validate } as never);

    useSessionStore.setState({
      compositionState: compositionWithSource(1) as never,
    } as never);
    await waitFor(() =>
      expect(validate).toHaveBeenCalledWith("sess-1", { expectedVersion: 1 }),
    );
    expect(validate).toHaveBeenCalledTimes(1);

    // An explicit user action is not an automatic cache probe: the visible
    // Validate pipeline control must perform a fresh validation even when
    // auto-validation has already populated this version's cache entry.
    requestValidate("sess-1", 1);

    await waitFor(() => expect(validate).toHaveBeenCalledTimes(2));
    expect(validate).toHaveBeenLastCalledWith("sess-1", { expectedVersion: 1 });
  });

  it("enqueues validate when version is unvalidated", async () => {
    const validate = vi.fn().mockResolvedValue(undefined);
    useExecutionStore.setState({ validate } as never);

    // No auto-validate has fired; version 2 is unvalidated.
    requestValidate("sess-1", 2);

    await waitFor(() =>
      expect(validate).toHaveBeenCalledWith("sess-1", { expectedVersion: 2 }),
    );
    expect(validate).toHaveBeenCalledTimes(1);
  });

  it("skips validate when isExecuting is true", async () => {
    const validate = vi.fn().mockResolvedValue(undefined);
    useExecutionStore.setState({ validate, isExecuting: true } as never);

    requestValidate("sess-1", 3);

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(validate).not.toHaveBeenCalled();
  });

  it.each(["running", "pending"])("skips forced validate when progress.status is '%s'", async (status) => {
    const validate = vi.fn().mockResolvedValue(undefined);
    useExecutionStore.setState({
      validate,
      isExecuting: false,
      progress: {
        status,
        source_rows_processed: 0,
        tokens_succeeded: 0,
        tokens_failed: 0,
        tokens_quarantined: 0,
        tokens_routed_success: 0,
        tokens_routed_failure: 0,
        accounting: null,
        recent_errors: [],
      } as never,
    } as never);

    requestValidate("sess-1", 4);

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(validate).not.toHaveBeenCalled();
  });

  // Same isolation for the forced entry's own guard: the run ends while the
  // earlier validation is still in flight, so the loop's re-check would let a
  // queued request through. Refused at entry, version 2 is never validated.
  it.each([
    ["idle", null, [1, 2]],
    ["running", "running", [1]],
    ["pending", "pending", [1]],
  ] as const)("queues a forced validation requested during an in-flight validation only when no run is live (%s)", async (_label, status, versions) => {
    let releaseFirst!: () => void;
    const first = new Promise<void>((resolve) => { releaseFirst = resolve; });
    const validate = vi.fn().mockReturnValueOnce(first).mockResolvedValue(undefined);
    useExecutionStore.setState({ validate } as never);

    requestValidate("sess-1", 1);
    expect(validate).toHaveBeenCalledTimes(1);
    useExecutionStore.setState({ progress: status === null ? null : ({ status } as never) } as never);
    requestValidate("sess-1", 2);
    useExecutionStore.setState({ progress: null } as never);
    releaseFirst();
    await act(async () => { await first; await Promise.resolve(); });

    expect(validatedVersions(validate)).toEqual(versions);
  });

  // The queued version-2 request passes the entry guard (nothing is live yet);
  // only the loop's own check can drop it. The idle case shows the loop does
  // reach and consume the queued request inside the same wait, so the live
  // cases' single call is the guard's doing, not an early read.
  it.each([
    ["idle", null, [1, 2]],
    ["running", "running", [1]],
    ["pending", "pending", [1]],
  ] as const)("re-checks the live run when the loop reaches a queued forced validation (%s)", async (_label, status, versions) => {
    let releaseFirst!: () => void;
    const first = new Promise<void>((resolve) => { releaseFirst = resolve; });
    const validate = vi.fn().mockReturnValueOnce(first).mockResolvedValue(undefined);
    useExecutionStore.setState({ validate } as never);

    requestValidate("sess-1", 1);
    expect(validate).toHaveBeenCalledTimes(1);
    requestValidate("sess-1", 2);
    useExecutionStore.setState({ progress: status === null ? null : ({ status } as never) } as never);
    releaseFirst();
    await act(async () => { await first; await Promise.resolve(); });

    expect(validatedVersions(validate)).toEqual(versions);
  });
});

// The real executionStore.validate, captured before any test replaces it via
// setState. The resolve-path tests below drive it end to end (sequence and
// version guards included) against a stubbed api.validatePipeline, so a
// POST /validate count is the count of validatePipeline calls.
const realExecutionValidate = useExecutionStore.getState().validate;

function validationResultFor(isValid: boolean) {
  return {
    is_valid: isValid,
    checks: [],
    errors: isValid
      ? []
      : [{ component_id: null, component_type: null, message: "pending review", suggestion: null }],
    warnings: [],
    readiness: {
      authoring_valid: true,
      execution_ready: isValid,
      completion_ready: isValid,
      blockers: [],
    },
  } as never;
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

async function flushMicrotasks(): Promise<void> {
  await act(async () => {
    for (let i = 0; i < 6; i += 1) await Promise.resolve();
  });
}

describe("applyResolvedInterpretation — validation routed through the queue (Fix 2A)", () => {
  let validatePipeline: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    _resetSubscriptionsForTesting();
    vi.restoreAllMocks();
    useAuthStore.setState({ token: "tok", user: { user_id: "user-a" } as never });
    useSessionStore.setState({
      activeSessionId: "sess-1",
      compositionState: null,
      selectedNodeId: null,
      sessions: [{ id: "sess-1", title: "x" } as never],
      injectSystemMessage: vi.fn(),
    } as never);
    useExecutionStore.setState({
      validate: realExecutionValidate,
      isExecuting: false,
      progress: null,
      validationResult: null,
    } as never);
    useInterpretationEventsStore.setState({
      refreshAll: vi.fn().mockResolvedValue(undefined),
    } as never);
    validatePipeline = vi
      .spyOn(api, "validatePipeline")
      .mockResolvedValue(validationResultFor(true));
    initStoreSubscriptions();
  });

  /** Seed: version `v` auto-validated and landed (pending review → invalid). */
  async function seedValidated(version: number, state = compositionWithSource(version)) {
    validatePipeline.mockResolvedValueOnce(validationResultFor(false));
    useSessionStore.setState({ compositionState: state as never } as never);
    await waitFor(() => expect(validatePipeline).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect(useExecutionStore.getState().validationResult?.is_valid).toBe(false),
    );
    await flushMicrotasks();
    validatePipeline.mockClear();
  }

  it("accept/amend (version minted by the resolve) issues exactly ONE POST /validate", async () => {
    await seedValidated(1);
    const gate = deferred<never>();
    validatePipeline.mockReturnValueOnce(gate.promise);

    useSessionStore.getState().applyResolvedInterpretation(compositionWithSource(2) as never);

    expect(validatePipeline).toHaveBeenCalledTimes(1);
    gate.resolve(validationResultFor(true));
    await waitFor(() =>
      expect(useExecutionStore.getState().validationResult?.is_valid).toBe(true),
    );
    await flushMicrotasks();
    expect(validatePipeline).toHaveBeenCalledTimes(1);
  });

  it("negative control: the pre-fix direct validate() beside the version bump costs TWO POSTs", async () => {
    // Replays the old applyResolvedInterpretation body by hand: publish the
    // minted state (the subscriber queues + fires its POST), then call
    // executionStore.validate() directly. Pins the count Fix 2A removes, so
    // the one-POST assertion above cannot pass vacuously.
    await seedValidated(1);
    useSessionStore.setState({ compositionState: compositionWithSource(2) as never } as never);
    void useExecutionStore.getState().validate("sess-1");
    await flushMicrotasks();
    expect(validatePipeline).toHaveBeenCalledTimes(2);
  });

  it("opt-out (null resolve) issues exactly ONE POST for the unchanged version and the Run gate clears", async () => {
    await seedValidated(1);
    expect(useExecutionStore.getState().validationResult?.is_valid).toBe(false);

    useSessionStore.getState().applyResolvedInterpretation(null);

    await waitFor(() =>
      expect(useExecutionStore.getState().validationResult?.is_valid).toBe(true),
    );
    await flushMicrotasks();
    expect(validatePipeline).toHaveBeenCalledTimes(1);
    expect(useSessionStore.getState().compositionState?.version).toBe(1);
  });

  it("negative control: an unforced entry for the unchanged version would POST nothing", async () => {
    // Why the opt-out request must be forced: the version is already in the
    // queue's same-version cache, so a re-publish of it is skipped.
    await seedValidated(1);
    useSessionStore.setState({ compositionState: { ...compositionWithSource(1) } as never } as never);
    await flushMicrotasks();
    expect(validatePipeline).not.toHaveBeenCalled();
    expect(useExecutionStore.getState().validationResult?.is_valid).toBe(false);
  });

  it("content-equal accept (verdict carried forward, nothing in flight) still re-checks the gate with ONE POST", async () => {
    // The subscriber carries a landed verdict across a content-only bump
    // without POSTing. That verdict predates the resolve, so the forced
    // entry must still validate the minted version — once.
    await seedValidated(1, compositionAtNewVersion(1));

    useSessionStore.getState().applyResolvedInterpretation(compositionAtNewVersion(2) as never);

    await waitFor(() =>
      expect(useExecutionStore.getState().validationResult?.is_valid).toBe(true),
    );
    await flushMicrotasks();
    expect(validatePipeline).toHaveBeenCalledTimes(1);
  });

  it("rapid successive resolves keep one POST in flight and the latest version wins", async () => {
    await seedValidated(1);
    const first = deferred<never>();
    const second = deferred<never>();
    validatePipeline.mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise);

    useSessionStore.getState().applyResolvedInterpretation(compositionWithSource(2) as never);
    useSessionStore.getState().applyResolvedInterpretation(compositionWithSource(3) as never);
    useSessionStore.getState().applyResolvedInterpretation(compositionWithSource(4) as never);
    await flushMicrotasks();
    // v2 is in flight; v3 was superseded in the single pending slot by v4.
    expect(validatePipeline).toHaveBeenCalledTimes(1);

    // The v2 verdict lands after the composition moved to v4: stale, dropped.
    first.resolve(validationResultFor(false));
    await waitFor(() => expect(validatePipeline).toHaveBeenCalledTimes(2));
    expect(useExecutionStore.getState().validationResult).toBeNull();

    second.resolve(validationResultFor(true));
    await waitFor(() =>
      expect(useExecutionStore.getState().validationResult?.is_valid).toBe(true),
    );
    await flushMicrotasks();
    expect(validatePipeline).toHaveBeenCalledTimes(2);
  });

  it("a session switch mid-flight applies nothing cross-session and queues nothing for the new session", async () => {
    await seedValidated(1);
    const gate = deferred<never>();
    validatePipeline.mockReturnValueOnce(gate.promise);

    useSessionStore.getState().applyResolvedInterpretation(compositionWithSource(2) as never);
    expect(validatePipeline).toHaveBeenCalledTimes(1);
    useExecutionStore.setState({ validationResult: null } as never);
    useSessionStore.setState({ activeSessionId: "sess-2", compositionState: null } as never);

    gate.resolve(validationResultFor(true));
    await flushMicrotasks();
    expect(useExecutionStore.getState().validationResult).toBeNull();
    expect(validatePipeline).toHaveBeenCalledTimes(1);
  });

  it("a resolve while a run is executing does not POST (same guard as requestValidate)", async () => {
    await seedValidated(1);
    useExecutionStore.setState({ isExecuting: true } as never);

    useSessionStore.getState().applyResolvedInterpretation(null);
    useSessionStore.getState().applyResolvedInterpretation(compositionWithSource(2) as never);
    await flushMicrotasks();

    expect(validatePipeline).not.toHaveBeenCalled();
  });

  it("a null resolve on an empty composition does not POST", async () => {
    useSessionStore.setState({
      compositionState: { version: 5, sources: {}, nodes: [], edges: [], outputs: [] } as never,
    } as never);
    await flushMicrotasks();

    useSessionStore.getState().applyResolvedInterpretation(null);
    await flushMicrotasks();

    expect(validatePipeline).not.toHaveBeenCalled();
  });
});

// Reload-resilience (elspeth-90db33baac): on session activation the
// subscription must ask executionStore to rehydrate a live run (restore
// activeRunId + reattach the progress WebSocket).
describe("subscriptions — run rehydration on session activation", () => {
  beforeEach(() => {
    _resetSubscriptionsForTesting();
    vi.clearAllMocks();
  });

  it("fires rehydrateActiveRun when the active session changes to a session", () => {
    const rehydrateActiveRun = vi.fn().mockResolvedValue(undefined);
    useSessionStore.setState({ activeSessionId: null } as never);
    useExecutionStore.setState({ rehydrateActiveRun } as never);
    initStoreSubscriptions();

    useSessionStore.setState({ activeSessionId: SESSION_A } as never);

    expect(rehydrateActiveRun).toHaveBeenCalledTimes(1);
    expect(rehydrateActiveRun).toHaveBeenCalledWith(SESSION_A);
  });

  it("does not re-fire on unrelated sessionStore writes with the same active session", () => {
    const rehydrateActiveRun = vi.fn().mockResolvedValue(undefined);
    useSessionStore.setState({ activeSessionId: null, sessions: [] } as never);
    useExecutionStore.setState({ rehydrateActiveRun } as never);
    initStoreSubscriptions();

    useSessionStore.setState({ activeSessionId: SESSION_A } as never);
    useSessionStore.setState({
      sessions: [
        { id: SESSION_A, title: "A", created_at: "", updated_at: "" } as Session,
      ],
    } as never);

    expect(rehydrateActiveRun).toHaveBeenCalledTimes(1);
  });

  it("fires once per session activation when switching sessions", () => {
    const rehydrateActiveRun = vi.fn().mockResolvedValue(undefined);
    useSessionStore.setState({ activeSessionId: null } as never);
    useExecutionStore.setState({ rehydrateActiveRun } as never);
    initStoreSubscriptions();

    useSessionStore.setState({ activeSessionId: SESSION_A } as never);
    useSessionStore.setState({ activeSessionId: SESSION_B } as never);

    expect(rehydrateActiveRun).toHaveBeenNthCalledWith(1, SESSION_A);
    expect(rehydrateActiveRun).toHaveBeenNthCalledWith(2, SESSION_B);
  });

  it("does not fire when the active session becomes null", () => {
    const rehydrateActiveRun = vi.fn().mockResolvedValue(undefined);
    useSessionStore.setState({ activeSessionId: SESSION_A } as never);
    useExecutionStore.setState({ rehydrateActiveRun } as never);
    initStoreSubscriptions();

    useSessionStore.setState({ activeSessionId: null } as never);

    expect(rehydrateActiveRun).not.toHaveBeenCalled();
  });

  it("does not fire for the session already active when init runs (seeded tracker)", () => {
    const rehydrateActiveRun = vi.fn().mockResolvedValue(undefined);
    useSessionStore.setState({ activeSessionId: SESSION_A } as never);
    useExecutionStore.setState({ rehydrateActiveRun } as never);
    initStoreSubscriptions();

    // An unrelated write must not fire for the pre-init session.
    useSessionStore.setState({ sessions: [] } as never);

    expect(rehydrateActiveRun).not.toHaveBeenCalled();
  });
});

describe("validation after replacing a draft with equal content", () => {
  const original = makeComposition(2, { id: "original", session_id: SESSION_A });
  const restored = makeComposition(3, { id: "restored", session_id: SESSION_A });
  const ready = makeValidationResult();
  const validate = vi.fn<typeof api.validatePipeline>();

  beforeEach(async () => {
    _resetSubscriptionsForTesting();
    vi.restoreAllMocks();
    useSessionStore.setState(useSessionStore.getInitialState(), true);
    useExecutionStore.setState(useExecutionStore.getInitialState(), true);
    useExecutionStore.setState({ rehydrateActiveRun: vi.fn().mockResolvedValue(undefined) });
    useInterpretationEventsStore.setState({ refreshInBackground: vi.fn() });
    useSessionStore.setState({
      sessions: [SESSION_A, SESSION_B].map((id) => ({ id, title: id, created_at: "", updated_at: "" })),
      activeSessionId: SESSION_A,
      compositionStateLoaded: true,
    });
    vi.spyOn(api, "fetchCompositionProposals").mockResolvedValue([]);
    vi.spyOn(api, "fetchCompositionState").mockResolvedValue(restored);
    vi.spyOn(api, "fetchMessages").mockResolvedValue([]);
    vi.spyOn(api, "listBlobs").mockResolvedValue([]);
    vi.spyOn(api, "fetchComposerOperationFailures").mockImplementation(async (session_id) => ({
      session_id, items: [], next_cursor: null,
    }));
    vi.spyOn(api, "fetchComposerPreferences").mockImplementation(async (session_id) => ({
      session_id, trust_mode: "auto_commit", density_default: "medium",
      interpretation_review_disabled: false, updated_at: restored.created_at,
    }));
    vi.spyOn(api, "revertToVersion").mockResolvedValue(restored);
    vi.spyOn(api, "validatePipeline").mockImplementation(validate);
    validate.mockReset().mockResolvedValue(ready).mockResolvedValueOnce(makeValidationResult());
    initStoreSubscriptions();
    useSessionStore.setState({ compositionState: original });
    await flushMicrotasks();
    expect(validate.mock.calls).toEqual([[SESSION_A, "original"]]);
    expect(useExecutionStore.getState().validationResult?.is_valid).toBe(true);
    validate.mockClear();
  });

  afterEach(() => {
    _resetSubscriptionsForTesting();
    purgeComposerCustody();
    useInterpretationEventsStore.setState(useInterpretationEventsStore.getInitialState(), true);
    vi.restoreAllMocks();
  });

  async function expectRestoredVerdict() {
    await flushMicrotasks();
    expect(useSessionStore.getState().compositionState).toEqual(restored);
    expect(validate.mock.calls).toEqual([[SESSION_A, "restored"]]);
    expect(useExecutionStore.getState().validationResult).toBe(ready);
  }

  it("checks the new head after reverting", async () => {
    await useSessionStore.getState().revertToVersion("earlier");
    await expectRestoredVerdict();
  });

  it("checks a previously visited version once on return", async () => {
    vi.mocked(api.fetchCompositionState)
      .mockResolvedValueOnce(makeComposition(2, { id: "other", session_id: SESSION_B }))
      .mockResolvedValueOnce({ ...original });
    await useSessionStore.getState().selectSession(SESSION_B);
    await flushMicrotasks();
    expect(validate.mock.calls).toEqual([[SESSION_B, "other"]]);
    const returning = deferred<typeof ready>();
    validate.mockReturnValueOnce(returning.promise);
    await useSessionStore.getState().selectSession(SESSION_A);
    expect(useExecutionStore.getState().validationResult).toBeNull();
    returning.resolve(ready);
    await flushMicrotasks();
    expect(validate.mock.calls).toEqual([[SESSION_B, "other"], [SESSION_A, "original"]]);
    expect(useExecutionStore.getState().validationResult).toBe(ready);
  });

  it("clears before publishing the head recovered from an orphaned operation", async () => {
    retries.acquireSessionOperationRetry("session_fork", SESSION_A, ["message", "old"]);
    vi.spyOn(retries, "isSessionOperationRetryReplayable").mockReturnValueOnce(false);
    vi.spyOn(api, "fetchSessions").mockResolvedValue(useSessionStore.getState().sessions);
    vi.spyOn(api, "forkFromMessage").mockRejectedValueOnce({ status: 409 });
    const seen: (typeof ready | null)[] = [];
    const unsubscribe = useSessionStore.subscribe((state, previous) => {
      if (state.compositionState !== previous.compositionState) seen.push(useExecutionStore.getState().validationResult);
    });
    try {
      await useSessionStore.getState().forkFromMessage("message", "new");
      expect(seen).toEqual([null]);
      await expectRestoredVerdict();
    } finally {
      unsubscribe();
      retries.clearAllSessionOperationRetries();
    }
  });

  it("keeps a fresh verdict when a pending draft reload returns the now displayed head", async () => {
    const reload = deferred<typeof restored>();
    vi.mocked(api.fetchCompositionState).mockReturnValueOnce(reload.promise);
    useSessionStore.setState({ draftRefreshFailed: true, compositionStateLoaded: false });
    const refreshing = useSessionStore.getState().retryDraftRefresh();
    useExecutionStore.getState().clearValidation();
    useSessionStore.setState({ compositionState: restored });
    await expectRestoredVerdict();
    reload.resolve({ ...restored });
    await refreshing;
    await expectRestoredVerdict();
  });

  it.each(["before", "after"])("discards the old check when it finishes %s the revert publishes", async (order) => {
    const oldCheck = deferred<typeof ready>();
    const newCheck = deferred<typeof ready>();
    const revert = deferred<typeof restored>();
    vi.mocked(api.revertToVersion).mockReturnValueOnce(revert.promise);
    validate.mockReturnValueOnce(oldCheck.promise).mockReturnValueOnce(newCheck.promise);
    requestValidate(SESSION_A, original.version);
    const reverting = useSessionStore.getState().revertToVersion("earlier");
    const oldResult = makeValidationResult();
    if (order === "before") {
      oldCheck.resolve(oldResult);
      await flushMicrotasks();
      expect(useExecutionStore.getState().validationResult).toBe(oldResult);
    }
    revert.resolve(restored);
    await reverting;
    expect(useExecutionStore.getState().validationResult).toBeNull();
    if (order === "after") oldCheck.resolve(oldResult);
    await flushMicrotasks();
    expect(useExecutionStore.getState().validationResult).toBeNull();
    expect(validate.mock.calls).toEqual([[SESSION_A, "original"], [SESSION_A, "restored"]]);
    newCheck.resolve(ready);
    await flushMicrotasks();
    expect(useExecutionStore.getState().validationResult).toBe(ready);
  });

  it("checks the new head after an ordinary turn", async () => {
    authenticateComposerCustody({ principalId: "user", authProvider: "local" });
    vi.spyOn(observer, "submitAndObserveComposerOperation").mockResolvedValue({
      message: { id: "reply", session_id: SESSION_A, content: "Done", role: "assistant", tool_calls: null, created_at: restored.created_at },
      state: restored, proposals: [],
    });
    vi.spyOn(api, "fetchSessions").mockResolvedValue(useSessionStore.getState().sessions);
    await useSessionStore.getState().sendMessage("Keep the current settings");
    await expectRestoredVerdict();
  });

  it("checks the accepted proposal after refetching its head", async () => {
    vi.spyOn(api, "acceptCompositionProposal").mockResolvedValue({
      id: "proposal", session_id: SESSION_A, status: "committed", tool_name: "set_pipeline",
      tool_call_id: "call", summary: "Pipeline", rationale: "Keep settings", affects: [],
      arguments_redacted_json: {}, declared_order: restored.declared_order, audit_event_id: null,
      base_state_id: original.id, committed_state_id: restored.id,
      created_at: original.created_at, updated_at: restored.created_at,
    });
    await useSessionStore.getState().acceptProposal("proposal");
    await expectRestoredVerdict();
  });

  it("checks once across the import refetch and explicit import request", async () => {
    await useSessionStore.getState().selectSession(SESSION_A);
    requestValidateAfterImport(SESSION_A);
    await expectRestoredVerdict();
  });

  it("does not queue another import check while the first is in flight", async () => {
    const pending = deferred<typeof ready>();
    validate.mockReturnValueOnce(pending.promise);
    await useSessionStore.getState().selectSession(SESSION_A);
    requestValidateAfterImport(SESSION_A);
    expect(validate.mock.calls).toEqual([[SESSION_A, "restored"]]);
    pending.resolve(ready);
    await flushMicrotasks();
    expect(validate.mock.calls).toEqual([[SESSION_A, "restored"]]);
  });

  it("does not repeat a failed validation when the import refetch settles", async () => {
    validate.mockRejectedValueOnce({ status: 500 });
    await useSessionStore.getState().selectSession(SESSION_A);
    await flushMicrotasks();
    expect(useExecutionStore.getState().validationError).toBeTruthy();
    requestValidateAfterImport(SESSION_A);
    await flushMicrotasks();
    expect(validate.mock.calls).toEqual([[SESSION_A, "restored"]]);
    expect(useExecutionStore.getState().validationResult).toBeNull();
  });

  it("leaves a failed load alone until a draft is available", async () => {
    vi.mocked(api.fetchCompositionState).mockRejectedValueOnce({ status: 500 });
    await useSessionStore.getState().selectSession(SESSION_A);
    expect(useSessionStore.getState().compositionState).toBeNull();
    expect(useExecutionStore.getState().validationResult).toBeNull();
    expect(validate).not.toHaveBeenCalled();
    await useSessionStore.getState().selectSession(SESSION_A);
    await expectRestoredVerdict();
  });

  it("attempts a failed check once and leaves the retry to Validate", async () => {
    validate.mockRejectedValueOnce({ status: 500 });
    await useSessionStore.getState().revertToVersion("earlier");
    await useSessionStore.getState().loadCompositionProposals();
    await flushMicrotasks();
    expect(validate.mock.calls).toEqual([[SESSION_A, "restored"]]);
    expect(useExecutionStore.getState().validationError).toBeTruthy();
    expect(useExecutionStore.getState().validationResult).toBeNull();

    const retry = deferred<typeof ready>();
    validate.mockReturnValueOnce(retry.promise);
    requestValidate(SESSION_A, restored.version);
    await useSessionStore.getState().loadCompositionProposals();
    expect(useExecutionStore.getState().isValidating).toBe(true);
    retry.resolve(ready);
    await flushMicrotasks();
    expect(validate.mock.calls).toEqual([[SESSION_A, "restored"], [SESSION_A, "restored"]]);
    expect(useExecutionStore.getState().validationResult).toBe(ready);
  });

  it("discards the restored verdict when the session changes mid-check", async () => {
    const first = deferred<typeof ready>();
    const second = deferred<typeof ready>();
    validate.mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise);
    await useSessionStore.getState().revertToVersion("earlier");
    expect(validate.mock.calls).toEqual([[SESSION_A, "restored"]]);
    vi.mocked(api.fetchCompositionState).mockResolvedValueOnce(makeComposition(3, { id: "other", session_id: SESSION_B }));
    await useSessionStore.getState().selectSession(SESSION_B);
    first.resolve(ready);
    await flushMicrotasks();
    expect(useExecutionStore.getState().validationResult).toBeNull();
    expect(validate.mock.calls).toEqual([[SESSION_A, "restored"], [SESSION_B, "other"]]);
    const other = makeValidationResult();
    second.resolve(other);
    await flushMicrotasks();
    expect(useExecutionStore.getState().validationResult).toBe(other);
  });

  it("does not enqueue another attempt when a check yields no verdict", async () => {
    const pending = deferred<boolean>();
    const check = vi.spyOn(useExecutionStore.getState(), "validate").mockReturnValue(pending.promise);
    await useSessionStore.getState().revertToVersion("earlier");
    expect(check).toHaveBeenCalledTimes(1);
    pending.resolve(false);
    await flushMicrotasks();
    await useSessionStore.getState().loadCompositionProposals();
    await flushMicrotasks();
    expect(check).toHaveBeenCalledTimes(1);
    expect(useExecutionStore.getState().validationResult).toBeNull();
  });
});

describe("content-equal version bumps carry the verdict forward", () => {
  /** The cached readiness the badge, the Execute button and the ambient sync
   *  all match on `composition_version` before they will use. */
  function seedAuditSnapshot(sessionId: string, version: number): void {
    useAuditReadinessStore.setState({
      snapshotsBySession: {
        [sessionId]: {
          session_id: sessionId,
          composition_version: version,
        } as never,
      },
    } as never);
  }

  function snapshotVersion(sessionId: string): number | undefined {
    return useAuditReadinessStore.getState().snapshotsBySession[sessionId]
      ?.composition_version;
  }

  beforeEach(() => {
    _resetSubscriptionsForTesting();
    useAuditReadinessStore.setState({ snapshotsBySession: {} } as never);
    useSessionStore.setState({
      activeSessionId: "sess-1",
      compositionState: null,
      sessions: [{ id: "sess-1", title: "x" } as never],
    } as never);
    useExecutionStore.setState({
      isExecuting: false,
      progress: null,
      validationResult: null,
    } as never);
    initStoreSubscriptions();
  });

  it("does not clear validation on a content-equal version bump", async () => {
    const clearValidation = vi.fn();
    const validate = vi.fn().mockResolvedValue(undefined);
    useExecutionStore.setState({ validate } as never);

    useSessionStore.setState({
      compositionState: compositionAtNewVersion(1) as never,
    } as never);
    await waitFor(() => expect(validate).toHaveBeenCalledTimes(1));

    // Install the spy only now: the seeding write above legitimately clears
    // (there was no previous state to compare against).
    useExecutionStore.setState({ clearValidation } as never);
    useSessionStore.setState({
      compositionState: compositionAtNewVersion(2) as never,
    } as never);

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(clearValidation).not.toHaveBeenCalled();
  });

  it("does not fire /validate on a content-equal version bump, and carries the cache forward", async () => {
    const verdict = makeValidationResult();
    const validate = vi.fn(async () => {
      useExecutionStore.setState({ validationResult: verdict });
      return true;
    });
    useExecutionStore.setState({ validate } as never);

    useSessionStore.setState({
      compositionState: compositionAtNewVersion(1) as never,
    } as never);
    await waitFor(() =>
      expect(validate).toHaveBeenCalledWith("sess-1", { expectedVersion: 1 }),
    );

    useSessionStore.setState({
      compositionState: compositionAtNewVersion(2) as never,
    } as never);
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(validate).toHaveBeenCalledTimes(1);

    // Cache carried to 2: a THIRD content-equal bump must also skip, which is
    // only true if version 2 was recorded as validated rather than merely
    // ignored.
    useSessionStore.setState({
      compositionState: compositionAtNewVersion(3) as never,
    } as never);
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(validate).toHaveBeenCalledTimes(1);
    expect(useExecutionStore.getState().validationResult).toBe(verdict);
  });

  it("still clears and re-validates when the nodes change (interpretation Accept shape)", async () => {
    const clearValidation = vi.fn();
    const validate = vi.fn().mockResolvedValue(undefined);
    useExecutionStore.setState({ validate } as never);

    useSessionStore.setState({
      compositionState: compositionAtNewVersion(1) as never,
    } as never);
    await waitFor(() => expect(validate).toHaveBeenCalledTimes(1));

    useExecutionStore.setState({ clearValidation } as never);
    // An interpretation Accept rewrites a node's prompt_template — a `nodes`
    // change, so the verdict genuinely no longer describes this content.
    useSessionStore.setState({
      compositionState: {
        ...compositionAtNewVersion(2),
        nodes: [{ id: "n1", node_type: "transform", options: { prompt_template: "accepted" } }],
      } as never,
    } as never);

    await waitFor(() => expect(validate).toHaveBeenCalledTimes(2));
    expect(validate).toHaveBeenLastCalledWith("sess-1", { expectedVersion: 2 });
    expect(clearValidation).toHaveBeenCalled();
  });

  it("does not carry a verdict across sessions at the same version", async () => {
    const validate = vi.fn().mockResolvedValue(undefined);
    useExecutionStore.setState({ validate } as never);

    useSessionStore.setState({
      activeSessionId: "sess-A",
      sessions: [{ id: "sess-A", title: "a" } as never, { id: "sess-B", title: "b" } as never],
      compositionState: compositionAtNewVersion(1) as never,
    } as never);
    await waitFor(() =>
      expect(validate).toHaveBeenCalledWith("sess-A", { expectedVersion: 1 }),
    );

    // Identical content, different session: each session's admission is its
    // own, so the skip must not reach across.
    useSessionStore.setState({
      activeSessionId: "sess-B",
      compositionState: compositionAtNewVersion(2) as never,
    } as never);
    await waitFor(() =>
      expect(validate).toHaveBeenCalledWith("sess-B", { expectedVersion: 2 }),
    );
  });

  it("re-validates a content-equal bump whose predecessor never validated", async () => {
    // validate() resolving false is the suppressed/failed path: no verdict
    // landed, so there is nothing to carry forward and the next bump must
    // validate rather than inherit a cache entry that was never written.
    const validate = vi
      .fn()
      .mockResolvedValueOnce(false)
      .mockResolvedValue(undefined);
    useExecutionStore.setState({ validate } as never);

    useSessionStore.setState({
      compositionState: compositionAtNewVersion(1) as never,
    } as never);
    await waitFor(() => expect(validate).toHaveBeenCalledTimes(1));

    useSessionStore.setState({
      compositionState: compositionAtNewVersion(2) as never,
    } as never);

    await waitFor(() => expect(validate).toHaveBeenCalledTimes(2));
    expect(validate).toHaveBeenLastCalledWith("sess-1", { expectedVersion: 2 });
  });

  // ── The third version-keyed subscriber (review round 1, 2026-09-03) ───────
  //
  // `useAuditReadinessSync` is keyed on `compositionState.version` too, and
  // its snapshot is version-matched by the Checks badge, the ExecuteButton's
  // advisory readiness and the sync's own early return. Left alone it turned
  // every post-completion question into a "Checking" badge, an undefined
  // advisory snapshot and a second server-side validation + audit projection
  // — the same defect the two subscribers above were fixed for, on a surface
  // that only started bumping the version because of this lane.
  it("carries the audit-readiness snapshot forward on a content-equal bump", async () => {
    const validate = vi.fn().mockResolvedValue(undefined);
    useExecutionStore.setState({ validate } as never);
    useSessionStore.setState({
      compositionState: compositionAtNewVersion(1) as never,
    } as never);
    await waitFor(() => expect(validate).toHaveBeenCalledTimes(1));
    seedAuditSnapshot("sess-1", 1);

    useSessionStore.setState({
      compositionState: compositionAtNewVersion(2) as never,
    } as never);

    // Version-matched again ⇒ `loadSnapshot` early-returns (no GET), the
    // badge keeps its status, and ExecuteButton keeps its advisory snapshot.
    expect(snapshotVersion("sess-1")).toBe(2);
  });

  it("leaves the audit snapshot behind when the authored content changed", async () => {
    const validate = vi.fn().mockResolvedValue(undefined);
    useExecutionStore.setState({ validate } as never);
    useSessionStore.setState({
      compositionState: compositionAtNewVersion(1) as never,
    } as never);
    await waitFor(() => expect(validate).toHaveBeenCalledTimes(1));
    seedAuditSnapshot("sess-1", 1);

    useSessionStore.setState({
      compositionState: {
        ...compositionAtNewVersion(2),
        nodes: [{ id: "n1", node_type: "transform", options: {} }],
      } as never,
    } as never);

    // Stale by construction: the readiness was computed for other content, so
    // it must miss and be refetched.
    expect(snapshotVersion("sess-1")).toBe(1);
  });

  it("does not stamp a snapshot from some older version forward", async () => {
    const validate = vi.fn().mockResolvedValue(undefined);
    useExecutionStore.setState({ validate } as never);
    useSessionStore.setState({
      compositionState: compositionAtNewVersion(1) as never,
    } as never);
    await waitFor(() => expect(validate).toHaveBeenCalledTimes(1));
    // A snapshot for a version this bump's content-equality says nothing
    // about — carrying it would assert a readiness the server never gave.
    seedAuditSnapshot("sess-1", 0);

    useSessionStore.setState({
      compositionState: compositionAtNewVersion(2) as never,
    } as never);

    expect(snapshotVersion("sess-1")).toBe(0);
  });
});
