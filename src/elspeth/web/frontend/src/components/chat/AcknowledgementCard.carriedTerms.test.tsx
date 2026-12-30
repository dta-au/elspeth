// ============================================================================
// AcknowledgementCard — what the prompt card shows at each term slot of a
// structured prompt.
//
// A carried term has no card of its own waiting: this prompt card is the
// only step before a run uses the term's definition at its new place. So:
//
//   - A slot whose frozen `event_id` is set shows THAT event's
//     `accepted_value` in place, whole, and distinguishes a user answer
//     from a definition used without review.
//   - A slot with `event_id: null` shows live status only.
//   - Fail closed: an event that is not loaded, or does not match the slot
//     (wrong term, wrong kind, not resolved, no accepted value), or values
//     that do not reproduce the snapshot's rendered `prompt_template`, leaves
//     the card with no Approve and a stated reason.
//
// States (i)-(vi) cover what the card can and cannot know about each slot.
// ============================================================================

import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { AcknowledgementCard } from "./AcknowledgementCard";
import { AcknowledgementStack } from "./AcknowledgementStack";
import { makeComposition } from "@/test/composerFixtures";
import { useInterpretationEventsStore } from "@/stores/interpretationEventsStore";
import { useSessionStore } from "@/stores/sessionStore";
import { resetStore } from "@/test/store-helpers";
import type { InterpretationEvent, PromptReviewSnapshotResponse } from "@/types/interpretation";

vi.mock("@/api/interpretationHistory", () => import("@/test/interpretationHistoryDouble"));
vi.mock("@/api/client", () => ({
  listInterpretationEvents: vi.fn(),
  resolveInterpretation: vi.fn(),
  optOutOfInterpretations: vi.fn(),
  getPromptReviewSnapshot: vi.fn(),
}));

import * as api from "@/api/client";

const SESSION = "sess-1";
const NODE = "node-1";
const ANCHOR = "e".repeat(64);
const PENDING_TEXT = "pending interpretation";

const CATEGORY_DRAFT = "narrow categories";
const AUDIENCE_DRAFT = "LLM DRAFT for the audience";
const AUDIENCE_AMENDED = "new enterprise users";

const DEFINED_COPY = "Check the definitions where they appear. Approve this card to confirm the wording around them.";
const WITHOUT_REVIEW = "used without your review because you stopped reviews";
const WITHOUT_REVIEW_KEY = "Used without your review because you stopped reviews";
const MIXED_OWN_CARD_COPY = "A term marked “reviewed in its own card” has its value approved in that card.";
const OWN_CARD_ONLY_COPY =
  "A marked term is reviewed in its own card, which approves its value; this card approves the prompt around it.";

function baseEvent(overrides: Partial<InterpretationEvent>): InterpretationEvent {
  return {
    id: "evt-x",
    session_id: SESSION,
    composition_state_id: "state-1",
    affected_node_id: NODE,
    tool_call_id: "tool-1",
    user_term: null,
    kind: "vague_term",
    llm_draft: null,
    accepted_value: null,
    choice: "pending",
    created_at: "2026-11-19T00:00:00Z",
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
    ...overrides,
  };
}

const PROMPT_EVENT = baseEvent({
  id: "evt-prompt",
  kind: "llm_prompt_template",
  user_term: "llm_prompt_template:node-1",
  llm_draft: "Bounded preview",
});

/** The term events as `GET /interpretations?status=all` returns them once resolved. */
const CATEGORY_EVENT = baseEvent({
  id: "evt-cat",
  user_term: "category",
  llm_draft: CATEGORY_DRAFT,
  accepted_value: CATEGORY_DRAFT,
  choice: "accepted_as_drafted",
  resolved_at: "2026-11-19T00:01:00Z",
});
const SETTLED_CATEGORY = baseEvent({
  ...CATEGORY_EVENT,
  choice: "opted_out",
  interpretation_source: "auto_interpreted_opt_out",
});
const OPT_OUT = baseEvent({
  id: "evt-opt-out", composition_state_id: null, affected_node_id: null, tool_call_id: null,
  user_term: null, kind: null, llm_draft: null, accepted_value: null,
  choice: "opted_out", interpretation_source: "auto_interpreted_opt_out", resolved_at: "2026-11-19T00:00:00Z",
});
const AUDIENCE_EVENT = baseEvent({
  id: "evt-aud",
  user_term: "audience",
  llm_draft: AUDIENCE_DRAFT,
  accepted_value: AUDIENCE_AMENDED,
  choice: "amended",
  resolved_at: "2026-11-19T00:02:00Z",
});

type Part = string | { ref: string };
interface Requirement {
  id: string;
  event_id: string | null;
  user_term: string | null;
}

const CAT_REQ: Requirement = { id: "req-cat", event_id: "evt-cat", user_term: "category" };
const AUD_REQ: Requirement = { id: "req-aud", event_id: "evt-aud", user_term: "audience" };

/** The run's value at each slot, as the server renders the snapshot's prompt_template. */
const RUN_VALUES: Record<string, string> = { "req-cat": CATEGORY_DRAFT, "req-aud": AUDIENCE_AMENDED };

/**
 * A structured snapshot surface. `prompt_template` is rendered the way the
 * server renders it: each slot naming an event gets that term's recorded
 * value, each slot with a null event gets "pending interpretation".
 */
function structuredSurface(
  parts: Part[],
  requirements: Requirement[],
  extra: Record<string, unknown> = {},
): Record<string, unknown> {
  const byId = new Map(requirements.map((requirement) => [requirement.id, requirement]));
  const rendered = parts
    .map((part) => {
      if (typeof part === "string") return part;
      return byId.get(part.ref)?.event_id === null ? PENDING_TEXT : RUN_VALUES[part.ref];
    })
    .join("");
  return {
    prompt_template: rendered,
    prompt_template_parts: parts.map((part) =>
      typeof part === "string"
        ? { kind: "text", text: part }
        : { kind: "interpretation_ref", requirement_id: part.ref },
    ),
    interpretation_requirements: requirements,
    ...extra,
  };
}

function snapshotOf(surface: Record<string, unknown>): PromptReviewSnapshotResponse {
  return {
    version: 1,
    session_id: SESSION,
    node_id: NODE,
    event_id: PROMPT_EVENT.id,
    authored_surface: surface,
    bindings: [],
    anchor: ANCHOR,
    effective_artifact_hash: null,
    is_live_review: true,
  };
}

/** Two terms in one sentence. */
const TWO_TERMS: Part[] = ["Sort {{ row.text }} into ", { ref: "req-cat" }, " for ", { ref: "req-aud" }, "."];

function setEvents(pending: InterpretationEvent[], resolved: InterpretationEvent[]) {
  useInterpretationEventsStore.setState({
    pendingBySession: { [SESSION]: Object.fromEntries(pending.map((event) => [event.id, event])) },
    resolvedBySession: { [SESSION]: resolved },
  });
}

async function openCard(surface: Record<string, unknown>): Promise<HTMLElement> {
  const user = userEvent.setup();
  vi.mocked(api.getPromptReviewSnapshot).mockResolvedValue(snapshotOf(surface));
  render(<AcknowledgementCard event={PROMPT_EVENT} sessionId={SESSION} stepLabel="Classify" showAmend={false} />);
  await user.click(screen.getByRole("button", { name: "View prompt" }));
  const region = screen.getByRole("region", { name: /prompt template review/i });
  await waitFor(() => expect(region.querySelectorAll("mark.ack-card-prompt-slot").length).toBeGreaterThan(0));
  return region;
}

/** The visible text of each slot mark (the sr-only prefix removed). */
function slotTexts(region: HTMLElement): string[] {
  return Array.from(region.querySelectorAll("mark.ack-card-prompt-slot")).map((mark) => {
    const clone = mark.cloneNode(true) as HTMLElement;
    clone.querySelectorAll(".visually-hidden").forEach((hidden) => hidden.remove());
    return clone.textContent ?? "";
  });
}

function srPrefixes(region: HTMLElement): string[] {
  return Array.from(region.querySelectorAll("mark .visually-hidden")).map((hidden) => hidden.textContent ?? "");
}

function notes(region: HTMLElement): string[] {
  return Array.from(region.querySelectorAll(".ack-card-prompt-pending-note")).map((note) => note.textContent ?? "");
}

function legend(region: HTMLElement): string[] {
  return Array.from(region.querySelectorAll(".ack-card-prompt-legend li")).map((item) => item.textContent ?? "");
}

function approveButton(): HTMLElement {
  return screen.getByRole("button", { name: /approve the llm prompt template/i });
}

const drafted = (term: string, value: string) => `[“${term}”, approved earlier, accepted as drafted: ${value}]`;
const amended = (term: string, value: string) => `[“${term}”, approved earlier, amended by you: ${value}]`;
const ownCard = (term: string, status: string) => `[“${term}”, reviewed in its own card: ${status}]`;
const notShown = (term: string) => `[“${term}”, definition cannot be shown]`;

/** Approve is offered and sends the snapshot's anchor. */
async function expectApprovable(): Promise<InterpretationEvent> {
  const user = userEvent.setup();
  const answer = baseEvent({
    ...PROMPT_EVENT, choice: "accepted_as_drafted", accepted_value: PROMPT_EVENT.llm_draft, resolved_at: "2026-11-19T00:03:00Z",
  });
  vi.mocked(api.resolveInterpretation).mockResolvedValue({
    event: answer,
    new_state: makeComposition(2, { session_id: SESSION }),
  });
  const approve = approveButton();
  expect(approve).not.toHaveAttribute("aria-disabled");
  await user.click(approve);
  await waitFor(() => expect(api.resolveInterpretation).toHaveBeenCalledTimes(1));
  expect(api.resolveInterpretation).toHaveBeenCalledWith(SESSION, PROMPT_EVENT.id, {
    choice: "accepted_as_drafted",
    reviewed_anchor: ANCHOR,
  });
  return answer;
}

/** No Approve: gated with the stated reason, and a click sends nothing. */
async function expectFailClosed(reason: string): Promise<void> {
  const user = userEvent.setup();
  const approve = approveButton();
  expect(approve).toHaveAttribute("aria-disabled", "true");
  const note = document.querySelector<HTMLElement>(".ack-card-gate-note");
  expect(note?.textContent).toBe(reason);
  expect(approve.getAttribute("aria-describedby")).toBe(note?.id);
  await user.click(approve);
  expect(api.resolveInterpretation).not.toHaveBeenCalled();
}

const notLoaded = (term: string) =>
  `The definition of “${term}” is not loaded, so this prompt cannot be approved. Reload the session to load it. If this stays, ask Composer to write this prompt again.`;
const mismatched = (term: string) =>
  `The definition of “${term}” does not match this prompt review, so it cannot be approved. Reload the session to see the current review.`;
const RENDER_MISMATCH =
  "The definitions do not match the wording of this prompt, so it cannot be approved. Reload the session to see the current review.";

beforeEach(() => {
  resetStore(useInterpretationEventsStore);
  useSessionStore.setState({ compositionState: null });
  vi.mocked(api.listInterpretationEvents).mockReset();
  vi.mocked(api.resolveInterpretation).mockReset();
  vi.mocked(api.getPromptReviewSnapshot).mockReset();
});

describe("prompt card after stopping interpretation reviews", () => {
  const parts: Part[] = ["Sort into ", { ref: "req-cat" }, "."];
  const category = `[“category”, ${WITHOUT_REVIEW}: ${CATEGORY_DRAFT}]`;
  const prefix = `interpretation slot, ${WITHOUT_REVIEW}: `;

  it("keeps the file card pending after refreshAll until you view and approve the prompt", async () => {
    const user = userEvent.setup();
    const marker = { blob_ref: "blob-1", mode: "inline_content", sha256: "a".repeat(64) };
    const text = "Classify each row.";
    const snapshot = snapshotOf(structuredSurface(parts, [CAT_REQ], { system_prompt: marker }));
    snapshot.bindings = [{
      field_path: "system_prompt", blob_id: marker.blob_ref, content_sha256: marker.sha256,
      encoding: "utf-8", byte_length: text.length, filename: "prompt.txt", creation_modality: "verbatim",
      created_by: "user", provenance: {}, text,
    }];
    snapshot.effective_artifact_hash = "c".repeat(64);
    vi.mocked(api.getPromptReviewSnapshot).mockResolvedValue(snapshot);
    vi.mocked(api.listInterpretationEvents).mockResolvedValue([OPT_OUT, SETTLED_CATEGORY, PROMPT_EVENT]);
    await useInterpretationEventsStore.getState().refreshAll(SESSION);
    expect(api.listInterpretationEvents).toHaveBeenCalledWith(SESSION, "all");
    const loaded = useInterpretationEventsStore.getState();
    expect(loaded.optedOutBySession[SESSION]).toBe(true);
    expect(loaded.resolvedBySession[SESSION]).toEqual([OPT_OUT, SETTLED_CATEGORY]);
    expect(loaded.resolvedCountBySession[SESSION].opted_out).toBe(1);
    expect(loaded.pendingBySession[SESSION]).toEqual({ [PROMPT_EVENT.id]: PROMPT_EVENT });

    render(<AcknowledgementStack sessionId={SESSION} />);
    expect(approveButton()).toHaveAttribute("aria-disabled", "true");
    await user.click(screen.getByRole("button", { name: "View prompt" }));
    const region = screen.getByRole("region", { name: /prompt template review/i });
    await waitFor(() => expect(region).toHaveTextContent("File: prompt.txt"));
    expect(region).toHaveTextContent(text);
    expect(slotTexts(region)).toEqual([category]);
    expect(srPrefixes(region)).toEqual([prefix]);
    expect(region.querySelectorAll("pre.ack-card-prompt-pre")[1].textContent).toBe(`Sort into ${prefix}${category}.`);
    expect(legend(region)).toEqual([WITHOUT_REVIEW_KEY]);
    expect(notes(region)).toEqual([DEFINED_COPY]);
    expect(region).not.toHaveTextContent(/approved|accepted/i);
    expect(region.querySelector(".ack-card-prompt-slot--accepted")).toBeNull();
    expect(api.resolveInterpretation).not.toHaveBeenCalled();

    const answer = await expectApprovable();
    await waitFor(() => expect(screen.queryByTestId("acknowledgement-card")).not.toBeInTheDocument());
    const resolved = useInterpretationEventsStore.getState();
    expect(resolved.pendingBySession[SESSION]).toEqual({});
    expect(resolved.resolvedBySession[SESSION]).toEqual([OPT_OUT, SETTLED_CATEGORY, answer]);
  });

  it("distinguishes a term used without review from a term you amended", async () => {
    setEvents([], [SETTLED_CATEGORY, AUDIENCE_EVENT]);
    const region = await openCard(structuredSurface(TWO_TERMS, [CAT_REQ, AUD_REQ]));
    expect(slotTexts(region)).toEqual([category, amended("audience", AUDIENCE_AMENDED)]);
    expect(srPrefixes(region)).toEqual([prefix, "interpretation slot, accepted: "]);
    expect(legend(region)).toEqual(["Accepted — its own review is approved", WITHOUT_REVIEW_KEY]);
    expect(notes(region)).toEqual([DEFINED_COPY]);
    await expectApprovable();
  });

  it("shows only the status for an unlinked term used without review", async () => {
    setEvents([], [SETTLED_CATEGORY]);
    const region = await openCard(structuredSurface(parts, [{ ...CAT_REQ, event_id: null }]));
    expect(slotTexts(region)).toEqual([`[“category”, ${WITHOUT_REVIEW}]`]);
    expect(srPrefixes(region)).toEqual([prefix]);
    expect(legend(region)).toEqual([WITHOUT_REVIEW_KEY]);
    expect(notes(region)).toEqual([]);
    expect(region).not.toHaveTextContent(CATEGORY_DRAFT);
    expect(region).not.toHaveTextContent(/approved|accepted|own card/i);
  });

  it("requires the term used without review to reproduce the rendered prompt", async () => {
    setEvents([], [SETTLED_CATEGORY, AUDIENCE_EVENT]);
    const region = await openCard(structuredSurface(TWO_TERMS, [CAT_REQ, AUD_REQ], {
      prompt_template: "Sort {{ row.text }} into broad categories for new enterprise users.",
    }));
    expect(slotTexts(region)).toEqual([notShown("category"), notShown("audience")]);
    expect(region).not.toHaveTextContent(CATEGORY_DRAFT);
    expect(region).not.toHaveTextContent(AUDIENCE_AMENDED);
    await expectFailClosed(RENDER_MISMATCH);
  });

  it.each([
    ["superseded", { choice: "superseded" }],
    ["abandoned", { choice: "abandoned" }],
    ["from another source", { interpretation_source: "user_approved" }],
    ["without a value", { accepted_value: null }],
    ["of another kind", { kind: "llm_model_choice" }],
    ["for another term", { user_term: "audience" }],
  ] as const)("requires a matching definition when the event is %s", async (_case, overrides) => {
    setEvents([], [{ ...SETTLED_CATEGORY, ...overrides }]);
    const region = await openCard(structuredSurface(parts, [CAT_REQ]));
    expect(slotTexts(region)).toEqual([notShown("category")]);
    expect(region).not.toHaveTextContent(CATEGORY_DRAFT);
    await expectFailClosed(mismatched("category"));
  });
});

describe("prompt card — each slot by state (i)-(vi)", () => {
  it("names no author while a carried term is missing or when it was amended", async () => {
    const event = { ...PROMPT_EVENT, surface_origin: "composer_llm" as const };
    setEvents([], [CATEGORY_EVENT]);
    vi.mocked(api.getPromptReviewSnapshot).mockResolvedValue(snapshotOf(structuredSurface(TWO_TERMS, [CAT_REQ, AUD_REQ])));
    await act(async () => {
      render(<AcknowledgementCard event={event} sessionId={SESSION} stepLabel="Classify" />);
    });
    expect(approveButton()).toHaveAccessibleDescription(notLoaded("audience"));
    expect(screen.getByTestId("acknowledgement-card")).not.toHaveTextContent("The LLM wrote");
    act(() => setEvents([], [CATEGORY_EVENT, AUDIENCE_EVENT]));
    expect(screen.getByTestId("acknowledgement-card")).toHaveTextContent("This step's instruction is waiting for your approval.");
    expect(approveButton()).toHaveAccessibleDescription(/View prompt shows the instruction/);
    await userEvent.setup().click(screen.getByRole("button", { name: "View prompt" }));
    expect(slotTexts(screen.getByRole("region", { name: /prompt template review/i }))).toContain(amended("audience", AUDIENCE_AMENDED));
  });

  it("(i) a term pending when the card was made: reviewed in its own card, pending, no definition", async () => {
    setEvents([baseEvent({ id: "evt-cat-open", user_term: "category", llm_draft: CATEGORY_DRAFT })], []);
    const region = await openCard(
      structuredSurface(TWO_TERMS, [{ ...CAT_REQ, event_id: null }, { ...AUD_REQ, event_id: null }]),
    );
    expect(slotTexts(region)).toEqual([ownCard("category", "pending"), ownCard("audience", "status not shown here")]);
    expect(region).not.toHaveTextContent(CATEGORY_DRAFT);
    expect(notes(region)).toEqual([OWN_CARD_ONLY_COPY]);
    await expectApprovable();
  });

  it("(ii) a null slot whose term resolved later: accepted, and the live value is never shown", async () => {
    setEvents([], [{ ...CATEGORY_EVENT, accepted_value: "LIVE VALUE" }]);
    const region = await openCard(structuredSurface(["Sort into ", { ref: "req-cat" }, "."], [{ ...CAT_REQ, event_id: null }]));
    expect(slotTexts(region)).toEqual([ownCard("category", "accepted")]);
    expect(region).not.toHaveTextContent("LIVE VALUE");
    await expectApprovable();
  });

  it("(iii) a carried term accepted as drafted: its accepted value in place, marked approved earlier", async () => {
    setEvents([], [CATEGORY_EVENT]);
    const region = await openCard(structuredSurface(["Sort into ", { ref: "req-cat" }, "."], [CAT_REQ]));
    expect(slotTexts(region)).toEqual([drafted("category", CATEGORY_DRAFT)]);
    expect(srPrefixes(region)).toEqual(["interpretation slot, accepted: "]);
    expect(region.querySelector("mark.ack-card-prompt-slot--accepted")).not.toBeNull();
    expect(notes(region)).toEqual([DEFINED_COPY]);
    await expectApprovable();
  });

  it("(iv) a carried term the user amended: the amendment in place, never the LLM's draft", async () => {
    setEvents([], [AUDIENCE_EVENT]);
    const region = await openCard(structuredSurface(["Write for ", { ref: "req-aud" }, "."], [AUD_REQ]));
    expect(slotTexts(region)).toEqual([amended("audience", AUDIENCE_AMENDED)]);
    expect(region).not.toHaveTextContent(AUDIENCE_DRAFT);
    await expectApprovable();
  });

  it("(v) a duplicated slot: one event fills every place the term appears", async () => {
    setEvents([], [AUDIENCE_EVENT]);
    const region = await openCard(
      structuredSurface(["For ", { ref: "req-aud" }, ", and again for ", { ref: "req-aud" }, "."], [AUD_REQ]),
    );
    expect(slotTexts(region)).toEqual([amended("audience", AUDIENCE_AMENDED), amended("audience", AUDIENCE_AMENDED)]);
    await expectApprovable();
  });

  it("(vi) a re-drafted term beside a carried one: the carried term shows its definition, the other its own card", async () => {
    const redrafted = baseEvent({ id: "evt-cat-2", user_term: "category", llm_draft: "narrow categories v2" });
    // The OLD category review is still in the list; the null slot must not take its value.
    setEvents([redrafted], [CATEGORY_EVENT, AUDIENCE_EVENT]);
    const region = await openCard(structuredSurface(TWO_TERMS, [{ ...CAT_REQ, event_id: null }, AUD_REQ]));
    expect(slotTexts(region)).toEqual([ownCard("category", "pending"), amended("audience", AUDIENCE_AMENDED)]);
    expect(region).not.toHaveTextContent(CATEGORY_DRAFT);
    expect(region).not.toHaveTextContent("narrow categories v2");
    expect(notes(region)).toEqual([DEFINED_COPY, MIXED_OWN_CARD_COPY]);
    await expectApprovable();
  });

  it("(vi, pending) the re-drafted term's own card open alone: pending beside the carried definition", async () => {
    const redrafted = baseEvent({ id: "evt-cat-2", user_term: "category", llm_draft: "narrow categories v2" });
    setEvents([redrafted], [AUDIENCE_EVENT]);
    const region = await openCard(structuredSurface(TWO_TERMS, [{ ...CAT_REQ, event_id: null }, AUD_REQ]));
    expect(slotTexts(region)).toEqual([ownCard("category", "pending"), amended("audience", AUDIENCE_AMENDED)]);
    expect(srPrefixes(region)).toEqual(["interpretation slot, pending: ", "interpretation slot, accepted: "]);
  });

  it("two terms in one sentence, both carried", async () => {
    setEvents([], [CATEGORY_EVENT, AUDIENCE_EVENT]);
    const region = await openCard(structuredSurface(TWO_TERMS, [CAT_REQ, AUD_REQ]));
    expect(slotTexts(region)).toEqual([drafted("category", CATEGORY_DRAFT), amended("audience", AUDIENCE_AMENDED)]);
    expect(region.querySelector("pre.ack-card-prompt-pre")?.textContent).toBe(
      `Sort {{ row.text }} into interpretation slot, accepted: ${drafted("category", CATEGORY_DRAFT)} for ` +
        `interpretation slot, accepted: ${amended("audience", AUDIENCE_AMENDED)}.`,
    );
    await expectApprovable();
  });

  it("shows a long amended definition whole", async () => {
    const long = `${"long amended definition ".repeat(340)}END-OF-DEFINITION`;
    expect(new TextEncoder().encode(long).length).toBeGreaterThan(8000);
    RUN_VALUES["req-aud"] = long;
    try {
      setEvents([], [{ ...AUDIENCE_EVENT, accepted_value: long }]);
      const region = await openCard(structuredSurface(["Write for ", { ref: "req-aud" }, "."], [AUD_REQ]));
      expect(slotTexts(region)).toEqual([amended("audience", long)]);
      await expectApprovable();
    } finally {
      RUN_VALUES["req-aud"] = AUDIENCE_AMENDED;
    }
  });

  it("follows the slot's event id, not the term: an earlier review of the same term is not shown", async () => {
    const older = { ...AUDIENCE_EVENT, id: "evt-aud-old", accepted_value: "OLDER VALUE", choice: "accepted_as_drafted" as const };
    setEvents([], [older, AUDIENCE_EVENT]);
    const region = await openCard(structuredSurface(["Write for ", { ref: "req-aud" }, "."], [AUD_REQ]));
    expect(slotTexts(region)).toEqual([amended("audience", AUDIENCE_AMENDED)]);
    expect(region).not.toHaveTextContent("OLDER VALUE");
  });
});

describe("prompt card — fail closed on a slot naming an event", () => {
  const ONE_SLOT = structuredSurface(["Write for ", { ref: "req-aud" }, "."], [AUD_REQ]);

  it("the event is not loaded", async () => {
    setEvents([], []);
    const region = await openCard(ONE_SLOT);
    expect(slotTexts(region)).toEqual([notShown("audience")]);
    expect(srPrefixes(region)).toEqual(["interpretation slot, status not shown here: "]);
    // No sentence claims the term is reviewed in its own card: the gate note says why.
    expect(notes(region)).toEqual([]);
    await expectFailClosed(notLoaded("audience"));
  });

  it("beside a term reviewed in its own card, the copy speaks only of that term", async () => {
    setEvents([baseEvent({ id: "evt-cat-open", user_term: "category" })], []);
    const region = await openCard(structuredSurface(TWO_TERMS, [{ ...CAT_REQ, event_id: null }, AUD_REQ]));
    expect(slotTexts(region)).toEqual([ownCard("category", "pending"), notShown("audience")]);
    expect(notes(region)).toEqual([MIXED_OWN_CARD_COPY]);
    await expectFailClosed(notLoaded("audience"));
  });

  it("becomes approvable once the event list loads, after the prompt is viewed", async () => {
    setEvents([], []);
    const region = await openCard(ONE_SLOT);
    await expectFailClosed(notLoaded("audience"));
    act(() => setEvents([], [AUDIENCE_EVENT]));
    expect(slotTexts(region)).toEqual([amended("audience", AUDIENCE_AMENDED)]);
    await expectApprovable();
  });

  it.each([
    ["names another term", { user_term: "category" }],
    ["is not a vague term", { kind: "llm_model_choice" as const }],
    ["is still pending", { choice: "pending" as const, accepted_value: null, resolved_at: null }],
    ["was superseded", { choice: "superseded" as const }],
    ["has no accepted value", { accepted_value: null }],
  ])("the event %s", async (_case, overrides) => {
    const wrong = { ...AUDIENCE_EVENT, ...overrides };
    setEvents(wrong.choice === "pending" ? [wrong] : [], wrong.choice === "pending" ? [] : [wrong]);
    const region = await openCard(ONE_SLOT);
    expect(slotTexts(region)).toEqual([notShown("audience")]);
    expect(region).not.toHaveTextContent(AUDIENCE_AMENDED);
    await expectFailClosed(mismatched("audience"));
  });

  it("the values do not reproduce the snapshot's rendered prompt", async () => {
    setEvents([], [CATEGORY_EVENT, AUDIENCE_EVENT]);
    const surface = { ...structuredSurface(TWO_TERMS, [CAT_REQ, AUD_REQ]), prompt_template: "Sort {{ row.text }} into narrow categories for SOMEONE ELSE." };
    const region = await openCard(surface);
    expect(slotTexts(region)).toEqual([notShown("category"), notShown("audience")]);
    expect(region).not.toHaveTextContent(AUDIENCE_AMENDED);
    await expectFailClosed(RENDER_MISMATCH);
  });

  it("the snapshot carries no rendered prompt to check against", async () => {
    setEvents([], [AUDIENCE_EVENT]);
    const { prompt_template: _dropped, ...surface } = ONE_SLOT;
    const region = await openCard(surface);
    expect(slotTexts(region)).toEqual([notShown("audience")]);
    await expectFailClosed(RENDER_MISMATCH);
  });
});

describe("prompt card — the legend for a definition that cannot be shown", () => {
  const NOT_SHOWN_KEY = "Definition not shown: see the note above";
  const UNKNOWN_KEY = "Status not shown here — see its own card";

  it("keys a not-shown slot as such, not as a term with its own card", async () => {
    setEvents([], []);
    const region = await openCard(structuredSurface(["Write for ", { ref: "req-aud" }, "."], [AUD_REQ]));
    expect(legend(region)).toEqual([NOT_SHOWN_KEY]);
  });

  it("keeps the unknown-status key only for a null-event slot whose status is unknown", async () => {
    setEvents([], []);
    const region = await openCard(structuredSurface(TWO_TERMS, [{ ...CAT_REQ, event_id: null }, AUD_REQ]));
    expect(slotTexts(region)).toEqual([ownCard("category", "status not shown here"), notShown("audience")]);
    expect(legend(region)).toEqual([UNKNOWN_KEY, NOT_SHOWN_KEY]);
  });

  it("beside a pending own-card term, keys pending and not shown", async () => {
    setEvents([baseEvent({ id: "evt-cat-open", user_term: "category" })], []);
    const region = await openCard(structuredSurface(TWO_TERMS, [{ ...CAT_REQ, event_id: null }, AUD_REQ]));
    expect(legend(region)).toEqual(["Pending — awaiting its own review", NOT_SHOWN_KEY]);
  });

  it("a shown definition is keyed as accepted", async () => {
    setEvents([], [AUDIENCE_EVENT]);
    const region = await openCard(structuredSurface(["Write for ", { ref: "req-aud" }, "."], [AUD_REQ]));
    expect(legend(region)).toEqual(["Accepted — its own review is approved"]);
  });
});

describe("prompt card — long and reordered prompts", () => {
  it("a long prompt with a system prompt shows both definitions in place", async () => {
    // The rendered prompt is over 5000 chars and has a system prompt; the
    // card shows both definitions even though the bounded llm_draft holds neither.
    const padded = `Sort {{ row.text }} ${"with careful attention to detail ".repeat(150)}into `;
    const surface = structuredSurface([padded, { ref: "req-cat" }, " for ", { ref: "req-aud" }, "."], [CAT_REQ, AUD_REQ], {
      system_prompt: "You classify rows.",
    });
    expect((surface.prompt_template as string).length).toBeGreaterThan(5000);
    setEvents([], [CATEGORY_EVENT, AUDIENCE_EVENT]);
    const region = await openCard(surface);
    expect(PROMPT_EVENT.llm_draft).not.toContain(AUDIENCE_AMENDED);
    expect(region).toHaveTextContent("You classify rows.");
    expect(slotTexts(region)).toEqual([drafted("category", CATEGORY_DRAFT), amended("audience", AUDIENCE_AMENDED)]);
    // The definitions sit in the user prompt, after the padded text.
    const userPrompt = region.querySelectorAll("pre.ack-card-prompt-pre")[1];
    expect(userPrompt.textContent).toContain(`into interpretation slot, accepted: ${drafted("category", CATEGORY_DRAFT)}`);
    await expectApprovable();
  });

  it("a multi-query node with sixty long-named queries", async () => {
    const queries = Array.from({ length: 60 }, (_, index) => ({
      name: `classification_query_with_a_rather_long_descriptive_name_${index}`,
    }));
    const surface = structuredSurface(TWO_TERMS, [CAT_REQ, AUD_REQ], { queries });
    setEvents([], [CATEGORY_EVENT, AUDIENCE_EVENT]);
    const region = await openCard(surface);
    expect(region).toHaveTextContent("Query 'classification_query_with_a_rather_long_descriptive_name_59': uses the node-level prompt_template");
    expect(slotTexts(region)).toEqual([drafted("category", CATEGORY_DRAFT), amended("audience", AUDIENCE_AMENDED)]);
    await expectApprovable();
  });

  it("a carried term moved, duplicated and put under a negation shows its definition at every place", async () => {
    // Requirements are listed once each, in first-use order.
    const surface = structuredSurface(
      ["Never put {{ row.text }} for ", { ref: "req-aud" }, "; ignore ", { ref: "req-cat" }, " and also ", { ref: "req-aud" }, "."],
      [AUD_REQ, CAT_REQ],
    );
    setEvents([], [CATEGORY_EVENT, AUDIENCE_EVENT]);
    const region = await openCard(surface);
    expect(slotTexts(region)).toEqual([
      amended("audience", AUDIENCE_AMENDED),
      drafted("category", CATEGORY_DRAFT),
      amended("audience", AUDIENCE_AMENDED),
    ]);
    const pieces = Array.from(region.querySelectorAll("pre.ack-card-prompt-pre > span")).map((span) => span.textContent);
    expect(pieces).toEqual(["Never put {{ row.text }} for ", "; ignore ", " and also ", "."]);
    await expectApprovable();
  });
});
