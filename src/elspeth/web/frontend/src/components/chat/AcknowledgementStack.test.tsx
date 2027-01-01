
import { describe, it, expect, beforeEach, vi } from "vitest";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { axe, toHaveNoViolations } from "jest-axe";
import { AcknowledgementStack } from "./AcknowledgementStack";
import { useInterpretationEventsStore } from "@/stores/interpretationEventsStore";
import { useSessionStore } from "@/stores/sessionStore";
import { resetStore } from "@/test/store-helpers";
import { expectNoIdentifiersInDefaultDom } from "@/test/defaultDomPins";
import type {
  InterpretationEvent,
  InterpretationResolveResponse,
} from "@/types/interpretation";
import type { CompositionState, NodeSpec } from "@/types/index";
import { compositionStateAuthorityFields } from "@/test/composerFixtures";

expect.extend(toHaveNoViolations);

vi.mock("@/api/interpretationHistory", () => import("@/test/interpretationHistoryDouble"));
vi.mock("@/api/client", () => ({
  listInterpretationEvents: vi.fn(),
  resolveInterpretation: vi.fn(),
  optOutOfInterpretations: vi.fn(),
  // Each prompt card loads its stored review snapshot; default to one whose
  // template is the card's own preview text.
  getPromptReviewSnapshot: vi.fn((sessionId: string, eventId: string) => Promise.resolve({
    version: 1, session_id: sessionId, node_id: "node-1", event_id: eventId,
    authored_surface: { prompt_template: "Stored snapshot template." }, bindings: [],
    anchor: "a".repeat(64), effective_artifact_hash: null, is_live_review: true,
  })),
}));

import * as api from "@/api/client";

const SID = "11111111-1111-1111-1111-111111111111";

const risk = "Whoever writes the text could steer the model toward a decision that benefits them.";
const shieldDecision: InterpretationEvent["decision"] = {
  shown_by_value: true,
  llm_gave_text: true,
  facts: [
    { name: "llm_step", value: "Rate rows", label: null },
    { name: "shield_risk", value: risk, label: null },
    { name: "whole_row", value: "All columns", label: null },
  ],
};

function makeEvent(
  id: string,
  overrides: Partial<InterpretationEvent> = {},
): InterpretationEvent {
  return {
    id,
    session_id: SID,
    composition_state_id: "22222222-2222-2222-2222-222222222222",
    affected_node_id: "node-1",
    tool_call_id: "tool-1",
    user_term: "cool",
    kind: "vague_term",
    llm_draft: "interesting and engaging",
    accepted_value: null,
    choice: "pending",
    created_at: "2026-06-22T00:00:00Z",
    resolved_at: null,
    actor: "system:composer",
    interpretation_source: "user_approved",
    surface_origin: "composer_llm",
    model_identifier: "anthropic/claude-opus-4-7",
    model_version: "20260518",
    provider: "anthropic",
    composer_skill_hash: "0".repeat(64),
    arguments_hash: null,
    hash_domain_version: null,
    runtime_model_identifier_at_resolve: null,
    runtime_model_version_at_resolve: null,
    approved_prompt_artifact_hash: null,
    ...overrides,
  };
}

function makeNode(id: string, plugin: string): NodeSpec {
  return {
    id,
    node_type: "transform",
    plugin,
    input: "rows",
    on_success: null,
    on_error: null,
    options: {},
  };
}

function makeCompositionState(nodes: NodeSpec[]): CompositionState {
  return {
    id: "state-1",
    ...compositionStateAuthorityFields,
    version: 1,
    sources: {},
    nodes,
    edges: [],
    outputs: [],
    metadata: { name: null, description: null },
  };
}

function seedPending(events: InterpretationEvent[]): void {
  const map: Record<string, InterpretationEvent> = {};
  for (const event of events) map[event.id] = event;
  useInterpretationEventsStore.setState({ pendingBySession: { [SID]: map } });
}

beforeEach(() => {
  resetStore(useInterpretationEventsStore);
  vi.clearAllMocks();
  useSessionStore.setState({ compositionState: null });
});

describe("AcknowledgementStack — projection", () => {
  it.each(["yaml_import", "state_revert", null] as const)("shows decisions without attributing origin %s to the LLM", (surface_origin) => {
    seedPending([
      makeEvent("model", { surface_origin, kind: "llm_model_choice", llm_draft: "my-model" }),
      makeEvent("choice", {
        surface_origin, kind: "pipeline_decision", user_term: "drop_raw_html_fields", llm_draft: "Keep only links.",
        decision: { shown_by_value: true, llm_gave_text: true, facts: [{ name: "mapping", label: "url", value: "address" }] },
      }),
    ]);
    render(<AcknowledgementStack sessionId={SID} />);
    expect(screen.getByText("my-model")).toBeVisible();
    expect(screen.getByText(/Keep only links/)).toBeVisible();
    expect(screen.getByTestId("acknowledgement-stack")).not.toHaveTextContent(/the LLM/i);
    expect(screen.getByText("2 decisions — acknowledge each")).toBeVisible();
  });

  it("uses a neutral count when one prompt needs a snapshot to establish authorship", async () => {
    seedPending([makeEvent("term"), makeEvent("prompt", { kind: "llm_prompt_template" })]);
    await act(async () => { render(<AcknowledgementStack sessionId={SID} />); });
    expect(screen.getByText("2 decisions — acknowledge each")).toBeVisible();
  });

  it("renders pending decisions as native rows in the labelled approvals section", () => {
    seedPending([makeEvent("e1"), makeEvent("e2")]);
    render(<AcknowledgementStack sessionId={SID} />);
    const approvals = screen.getByRole("region", { name: "Interpretation approvals" });
    const list = within(approvals).getByRole("list");
    expect(list.tagName).toBe("UL");
    const rows = within(list).getAllByRole("listitem");
    expect(rows).toHaveLength(2);
    expect(rows.every((row) => row.tagName === "LI")).toBe(true);
  });

  it("renders one card per pending user_approved event with a count header", () => {
    seedPending([makeEvent("e1"), makeEvent("e2")]);
    render(<AcknowledgementStack sessionId={SID} />);

    expect(screen.getAllByTestId("acknowledgement-card")).toHaveLength(2);
    expect(
      screen.getByText("2 decisions the LLM made — acknowledge each"),
    ).toBeTruthy();
  });

  it("renders nothing when there are no pending events", () => {
    useInterpretationEventsStore.setState({ pendingBySession: { [SID]: {} } });
    const { container } = render(<AcknowledgementStack sessionId={SID} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("ignores opt-out / no-surface rows (only user_approved pending)", () => {
    seedPending([
      makeEvent("e1"),
      makeEvent("e2", { interpretation_source: "auto_interpreted_opt_out" }),
    ]);
    render(<AcknowledgementStack sessionId={SID} />);
    expect(screen.getAllByTestId("acknowledgement-card")).toHaveLength(1);
  });
});

describe("AcknowledgementStack — ordering", () => {
  it("orders cards by pipeline step, then created_at", () => {
    useSessionStore.setState({
      compositionState: makeCompositionState([
        makeNode("llm", "llm"),
        makeNode("web_scrape", "web_scrape"),
      ]),
    });
    // e1 targets node "web_scrape" (later step) but was created earlier; e2
    // targets node "llm" (earlier step). Step order must win → llm
    // (Summarise) before web_scrape (Fetch). Both ids are trivially their own
    // plugin name, so they resolve via the plugin verb, not their id (R2-F8b:
    // every id is author-chosen — there is no Composer id generator — so a
    // real author-given name like `extract_invoice` would be title-cased
    // instead; see interpretationStepLabel.test.ts).
    seedPending([
      makeEvent("e1", {
        affected_node_id: "web_scrape",
        kind: "llm_model_choice",
        created_at: "2026-06-20T00:00:00Z",
      }),
      makeEvent("e2", {
        affected_node_id: "llm",
        kind: "llm_model_choice",
        created_at: "2026-06-22T00:00:00Z",
      }),
    ]);
    render(<AcknowledgementStack sessionId={SID} />);

    const titles = screen
      .getAllByTestId("acknowledgement-card")
      .map((card) => card.querySelector(".ack-card-title")?.textContent);
    expect(titles).toEqual(["Summarise step · model", "Fetch step · model"]);
  });
});

describe("AcknowledgementStack — accessibility", () => {
  it("keeps the Change control and its labelled input outside script mode", async () => {
    const user = userEvent.setup();
    seedPending([makeEvent("e1")]);
    render(<AcknowledgementStack sessionId={SID} />);

    const change = screen.getByRole("button", { name: "Change the interpretation of cool" });
    const accept = screen.getByRole("button", { name: /acknowledge the llm's interpretation of cool/i });
    await user.tab();
    expect(accept).toHaveFocus();
    await user.tab();
    expect(change).toHaveFocus();
    await user.keyboard("{Enter}");
    const input = screen.getByRole("textbox", { name: "What did you mean by cool?" });
    expect(input).toHaveFocus();
  });

  it("does not host its own role='status' announce (the decision panel owns it)", () => {
    // The stack returns null when empty, so a live region mounted INSIDE it
    // would be inserted with its content already present on the 0->1
    // transition — the documented-unreliable polite-announce pattern. The
    // count announce is therefore the decision panel's
    // job (covered below). This guards against regressing to an in-stack status.
    seedPending([makeEvent("e1"), makeEvent("e2")]);
    render(<AcknowledgementStack sessionId={SID} />);
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("does NOT move focus on mount (persistent stack must not yank focus)", () => {
    seedPending([makeEvent("e1")]);
    render(<AcknowledgementStack sessionId={SID} />);
    expect(document.activeElement).toBe(document.body);
  });

  it("has no axe violations", async () => {
    seedPending([makeEvent("e1")]);
    const { container } = render(<AcknowledgementStack sessionId={SID} />);
    expect(await axe(container)).toHaveNoViolations();
  });
});

describe("AcknowledgementStack — foot-of-stack opt-out", () => {
  const other = "33333333-3333-3333-3333-333333333333";
  const stopButton = () => screen.getByRole("button", { name: /stop reviewing interpretations this session/i });
  const confirmButton = () => screen.getByRole("button", { name: /stop reviewing for this session/i });

  function twoSessions() {
    const user = userEvent.setup();
    useInterpretationEventsStore.setState({
      pendingBySession: {
        [SID]: { first: makeEvent("first") },
        [other]: { second: makeEvent("second", { session_id: other }) },
      },
    });
    const onResolved = vi.fn();
    const onFocusFallback = vi.fn();
    const stack = (sessionId: string) => (
      <AcknowledgementStack sessionId={sessionId} onResolved={onResolved} onFocusFallback={onFocusFallback} />
    );
    const { rerender } = render(stack(SID));
    return { user, switchTo: (id: string) => rerender(stack(id)), onResolved, onFocusFallback };
  }

  it("dismisses the confirmation on a session change, including on return", async () => {
    const { user, switchTo } = twoSessions();
    await user.click(stopButton());
    expect(screen.getByRole("alertdialog")).toBeInTheDocument();
    switchTo(other);
    expect(screen.queryByRole("alertdialog")).toBeNull();
    switchTo(SID);
    expect(screen.queryByRole("alertdialog")).toBeNull();
  });

  it.each([false, true])("retires the confirmation when reviews stop elsewhere (reset preference %s)", async (reset) => {
    const { user, switchTo } = twoSessions();
    await user.click(stopButton());
    expect(screen.getByRole("alertdialog")).toBeInTheDocument();
    act(() => { useInterpretationEventsStore.setState({ optedOutBySession: { [SID]: true } }); });
    expect(screen.queryByRole("alertdialog")).toBeNull();
    if (reset) {
      act(() => { useInterpretationEventsStore.setState({ optedOutBySession: {} }); });
      expect(screen.queryByRole("alertdialog")).toBeNull();
    }
    switchTo(other);
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(stopButton()).toBeEnabled();
  });

  it("clears a displayed opt-out error on a session change", async () => {
    const { user, switchTo } = twoSessions();
    vi.mocked(api.optOutOfInterpretations).mockRejectedValueOnce({ status: 500, detail: "Try again" });
    await user.click(stopButton());
    await user.click(confirmButton());
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    switchTo(other);
    expect(screen.queryByRole("alert")).toBeNull();
    switchTo(SID);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it.each(["success", "failure"])("keeps a late %s separate from the next session's confirmation", async (outcome) => {
    const { user, switchTo, onResolved, onFocusFallback } = twoSessions();
    let finish!: () => void;
    const waiting = new Promise<void>((resolve) => { finish = resolve; });
    vi.mocked(api.optOutOfInterpretations).mockImplementationOnce(async () => {
      await waiting;
      if (outcome === "failure") throw new Error("Try again");
      return { session_id: SID, interpretation_review_disabled: true, opted_out_at: "2026-06-22T01:00:00Z" };
    });
    await user.click(stopButton());
    await user.click(confirmButton());
    expect(stopButton()).toBeDisabled();
    switchTo(other);
    expect(stopButton()).toBeEnabled();
    await user.click(stopButton());
    const dialog = screen.getByRole("alertdialog");
    await act(async () => { finish(); });
    expect(screen.getByRole("alertdialog")).toBe(dialog);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(onResolved).not.toHaveBeenCalled();
    expect(onFocusFallback).not.toHaveBeenCalled();
  });

  it("keeps the second request in flight until its own answer arrives", async () => {
    const { user, switchTo } = twoSessions();
    let finishFirst!: () => void;
    let finishSecond!: () => void;
    vi.mocked(api.optOutOfInterpretations)
      .mockImplementationOnce(() => new Promise((_, reject) => { finishFirst = () => reject(new Error("First")); }))
      .mockImplementationOnce(() => new Promise((_, reject) => { finishSecond = () => reject(new Error("Second")); }));
    await user.click(stopButton());
    await user.click(confirmButton());
    switchTo(other);
    await user.click(stopButton());
    await user.click(confirmButton());
    expect(stopButton()).toBeDisabled();
    await act(async () => { finishFirst(); });
    expect(stopButton()).toBeDisabled();
    expect(screen.queryByRole("alert")).toBeNull();
    await act(async () => { finishSecond(); });
    expect(stopButton()).toBeEnabled();
    expect(screen.getByRole("alert")).toBeInTheDocument();
  });

  it("keeps a decision answerable after reviews stop and closes the opt-out dialog", async () => {
    const user = userEvent.setup();
    const card = makeEvent("shield", {
      kind: "pipeline_decision",
      user_term: "prompt_injection_shield_recommendation",
      llm_draft: "Run without a prompt shield.",
      decision: shieldDecision,
    });
    seedPending([card]);
    vi.mocked(api.resolveInterpretation).mockResolvedValueOnce({
      event: { ...card, choice: "accepted_as_drafted", accepted_value: card.llm_draft },
      new_state: makeCompositionState([]),
    });
    render(<AcknowledgementStack sessionId={SID} />);
    const stop = /stop reviewing interpretations this session/i;
    await user.click(screen.getByRole("button", { name: stop }));
    expect(screen.getByRole("alertdialog")).toBeInTheDocument();
    act(() => { useInterpretationEventsStore.setState({ optedOutBySession: { [SID]: true } }); });
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(screen.queryByRole("button", { name: stop })).toBeNull();

    expect(screen.getByText(risk)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Acknowledge the pipeline decision" }));
    await waitFor(() => expect(screen.queryByTestId("acknowledgement-card")).toBeNull());
    expect(useInterpretationEventsStore.getState().resolvedBySession[SID][0].id).toBe(card.id);
  });

  it("keeps an outstanding shield decision on screen after confirming Stop reviewing", async () => {
    const user = userEvent.setup();
    const card = makeEvent("shield", {
      kind: "pipeline_decision", user_term: "prompt_injection_shield_recommendation",
      llm_draft: "Run without a prompt shield.",
      decision: shieldDecision,
    });
    seedPending([card]);
    vi.mocked(api.optOutOfInterpretations).mockResolvedValueOnce({
      session_id: SID, interpretation_review_disabled: true, opted_out_at: "2026-06-22T01:00:00Z",
    });
    vi.mocked(api.listInterpretationEvents).mockResolvedValue([card]);
    render(<AcknowledgementStack sessionId={SID} />);
    await user.click(screen.getByRole("button", { name: /stop reviewing interpretations this session/i }));
    await user.click(screen.getByRole("button", { name: /stop reviewing for this session/i }));
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(screen.getByText(risk)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Acknowledge the pipeline decision" })).toBeEnabled();
  });

  it("renders exactly one opt-out link", () => {
    seedPending([makeEvent("e1"), makeEvent("e2")]);
    render(<AcknowledgementStack sessionId={SID} />);
    expect(
      screen.getAllByRole("button", {
        name: /stop reviewing interpretations this session/i,
      }),
    ).toHaveLength(1);
  });

  it("opens a session-scope confirm, then calls optOut and fires onResolved(null, null)", async () => {
    const user = userEvent.setup();
    vi.mocked(api.optOutOfInterpretations).mockResolvedValue({
      session_id: SID,
      interpretation_review_disabled: true,
      opted_out_at: "2026-06-22T01:00:00Z",
    });
    const onResolved = vi.fn();
    vi.mocked(api.listInterpretationEvents).mockResolvedValueOnce([]);
    seedPending([makeEvent("e1")]);
    render(<AcknowledgementStack sessionId={SID} onResolved={onResolved} />);

    await user.click(
      screen.getByRole("button", {
        name: /stop reviewing interpretations this session/i,
      }),
    );
    const dialog = screen.getByRole("alertdialog");
    expect(dialog.textContent).toMatch(/this session/i);
    expect(dialog.textContent).toMatch(
      /still ask about the identity of web requests, an LLM step without a prompt shield, and a prompt read from a file/i,
    );
    await user.click(
      screen.getByRole("button", { name: /stop reviewing for this session/i }),
    );

    await waitFor(() => {
      expect(api.optOutOfInterpretations).toHaveBeenCalledWith(SID);
    });
    expect(onResolved).toHaveBeenCalledWith(null, null);
  });

  it("maps an opt-out failure to an error banner", async () => {
    const user = userEvent.setup();
    vi.mocked(api.optOutOfInterpretations).mockRejectedValue({
      status: 500,
      detail: "boom",
    });
    seedPending([makeEvent("e1")]);
    render(<AcknowledgementStack sessionId={SID} />);

    await user.click(
      screen.getByRole("button", {
        name: /stop reviewing interpretations this session/i,
      }),
    );
    await user.click(
      screen.getByRole("button", { name: /stop reviewing for this session/i }),
    );

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toMatch(/could not resolve interpretation/i);
  });
});

describe("AcknowledgementStack — a card whose pipeline changed", () => {
  const replaced = {
    status: 409,
    error_type: "interpretation_superseded",
    detail: "The pipeline changed since this card was made.",
  };

  it("says so and shows the current card in its place", async () => {
    seedPending([makeEvent("old", { llm_draft: "earlier words" })]);
    vi.mocked(api.resolveInterpretation).mockRejectedValueOnce(replaced);
    vi.mocked(api.listInterpretationEvents).mockResolvedValueOnce([makeEvent("new", { llm_draft: "current words" })]);
    render(<AcknowledgementStack sessionId={SID} />);

    await userEvent.click(screen.getByRole("button", { name: /acknowledge/i }));

    expect(await screen.findByText(/current words/)).toBeTruthy();
    expect(screen.queryByText(/earlier words/)).toBeNull();
    expect(screen.getByRole("alert")).toHaveTextContent(/pipeline changed since this card was made/i);
    expect(screen.queryByText(/already resolved/i)).toBeNull();
  });

  it("still says so when no decision is needed any more", async () => {
    seedPending([makeEvent("old")]);
    vi.mocked(api.resolveInterpretation).mockRejectedValueOnce(replaced);
    vi.mocked(api.listInterpretationEvents).mockResolvedValueOnce([]);
    render(<AcknowledgementStack sessionId={SID} />);

    await userEvent.click(screen.getByRole("button", { name: /acknowledge/i }));

    await waitFor(() => expect(screen.queryByTestId("acknowledgement-card")).toBeNull());
    expect(screen.getByRole("alert")).toHaveTextContent(/pipeline changed since this card was made/i);
  });
});

describe("AcknowledgementStack — prompt card from the stored snapshot", () => {
  // The verifier's two-tab sequence (verify-A A1): this tab still holds v5,
  // where system_prompt is "A"; another tab moved the server to v6 ("B") and
  // surfaced the card. The card must show and approve the server's snapshot,
  // never this tab's stale compositionState.
  it("shows the snapshot surfaced by the other tab and approves its anchor", async () => {
    const user = userEvent.setup();
    const anchor = "6".repeat(64);
    useSessionStore.setState({
      compositionState: makeCompositionState([{
        ...makeNode("llm", "llm"),
        options: { system_prompt: "A (stale tab)", prompt_template: "Stale tab template." },
      }]),
    });
    vi.mocked(api.getPromptReviewSnapshot).mockResolvedValueOnce({
      version: 1, session_id: SID, node_id: "llm", event_id: "e1",
      authored_surface: { system_prompt: "B (server)", prompt_template: "Server template." }, bindings: [],
      anchor, effective_artifact_hash: null, is_live_review: true,
    });
    const event = makeEvent("e1", { kind: "llm_prompt_template", affected_node_id: "llm", user_term: null, llm_draft: "Bounded preview." });
    seedPending([event]);
    vi.mocked(api.resolveInterpretation).mockResolvedValue({
      event: { ...event, choice: "accepted_as_drafted", accepted_value: event.llm_draft, resolved_at: "2026-06-22T01:00:00Z" },
      new_state: makeCompositionState([]),
    });
    render(<AcknowledgementStack sessionId={SID} />);

    await user.click(screen.getByRole("button", { name: "View prompt" }));
    const region = screen.getByRole("region", { name: /prompt template review/i });
    await waitFor(() => expect(region).toHaveTextContent("B (server)"));
    expect(region).toHaveTextContent("Server template.");
    expect(region).not.toHaveTextContent("stale tab");
    expect(region).not.toHaveTextContent("Stale tab template.");
    await user.click(screen.getByRole("button", { name: /approve the llm prompt template/i }));
    await waitFor(() => expect(api.resolveInterpretation).toHaveBeenCalledWith(
      SID, "e1", { choice: "accepted_as_drafted", reviewed_anchor: anchor },
    ));
  });

  // A pending inline prompt card whose rendered text changes (a sibling
  // vague term resolved) is superseded server-side, and a NEW card is issued
  // with its own snapshot. That snapshot's frozen skeleton carries the
  // resolved slot's event_id, so the slot shows that event's approved
  // definition; the still-open slot's event_id stays null.
  it("renders a re-issued prompt card from its own snapshot, with the resolved slot's definition from its frozen event_id", async () => {
    const user = userEvent.setup();
    const oldAnchor = "0".repeat(64);
    const newAnchor = "9".repeat(64);
    const parts = [
      { kind: "text", text: "Summarise " },
      { kind: "interpretation_ref", requirement_id: "req-topic" },
      { kind: "text", text: " in a " },
      { kind: "interpretation_ref", requirement_id: "req-tone" },
      { kind: "text", text: " tone." },
    ];
    const snapshots: Record<string, Awaited<ReturnType<typeof api.getPromptReviewSnapshot>>> = {
      "p-old": {
        version: 1, session_id: SID, node_id: "node-1", event_id: "p-old",
        authored_surface: {
          prompt_template: "Summarise OLD RENDER pending interpretation in a pending interpretation tone.",
          prompt_template_parts: parts,
          interpretation_requirements: [
            { id: "req-topic", event_id: null, user_term: "the key points" },
            { id: "req-tone", event_id: null, user_term: "punchy" },
          ],
        },
        bindings: [], anchor: oldAnchor, effective_artifact_hash: null, is_live_review: true,
      },
      "p-new": {
        version: 1, session_id: SID, node_id: "node-1", event_id: "p-new",
        authored_surface: {
          // The server's re-rendered text carries the accepted value; the
          // card shows the frozen event's value and checks it against this.
          prompt_template: "Summarise pending interpretation in a RE-RENDERED VALUE tone.",
          prompt_template_parts: parts,
          interpretation_requirements: [
            { id: "req-topic", event_id: null, user_term: "the key points" },
            { id: "req-tone", event_id: "v-tone", user_term: "punchy" },
          ],
        },
        bindings: [], anchor: newAnchor, effective_artifact_hash: null, is_live_review: true,
      },
    };
    vi.mocked(api.getPromptReviewSnapshot).mockImplementation((_sid, eventId) => Promise.resolve(snapshots[eventId]));
    const oldCard = makeEvent("p-old", { kind: "llm_prompt_template", user_term: null, llm_draft: "Old preview." });
    const newCard = makeEvent("p-new", { kind: "llm_prompt_template", user_term: null, llm_draft: "New preview." });
    const topic = makeEvent("v-topic", { user_term: "the key points" });
    const tone = makeEvent("v-tone", { user_term: "punchy" });
    // An earlier review of the same term on the same node, retired before.
    // It makes the node-and-term lookup ambiguous, so "accepted" below can
    // only come from the frozen event_id.
    const retiredTone = makeEvent("v-tone-old", { user_term: "punchy", choice: "superseded" });
    vi.mocked(api.resolveInterpretation).mockResolvedValue({
      event: { ...newCard, choice: "accepted_as_drafted", accepted_value: newCard.llm_draft, resolved_at: "2026-06-22T02:00:00Z" },
      new_state: makeCompositionState([]),
    });
    seedPending([oldCard, topic, tone]);
    useInterpretationEventsStore.setState({ resolvedBySession: { [SID]: [retiredTone] } });
    render(<AcknowledgementStack sessionId={SID} />);

    await user.click(screen.getByRole("button", { name: "View prompt" }));
    await waitFor(() => expect(screen.getByRole("region", { name: /prompt template review/i })).toHaveTextContent("Summarise"));

    // The tone review is accepted; the server supersedes the old prompt card
    // and issues a new one.
    act(() => {
      seedPending([newCard, topic]);
      useInterpretationEventsStore.setState({
        resolvedBySession: {
          [SID]: [retiredTone, { ...tone, choice: "amended", accepted_value: "RE-RENDERED VALUE" }, { ...oldCard, choice: "superseded" }],
        },
      });
    });

    expect(screen.queryAllByRole("button", { name: "View prompt" })).toHaveLength(1);
    await user.click(screen.getByRole("button", { name: "View prompt" }));
    const region = screen.getByRole("region", { name: /prompt template review/i });
    await waitFor(() => expect(region.querySelectorAll("mark.ack-card-prompt-slot")).toHaveLength(2));
    expect(api.getPromptReviewSnapshot).toHaveBeenLastCalledWith(SID, "p-new", expect.anything());
    const slots = Array.from(region.querySelectorAll("mark.ack-card-prompt-slot")).map((mark) => {
      const clone = mark.cloneNode(true) as HTMLElement;
      clone.querySelectorAll(".visually-hidden").forEach((hidden) => hidden.remove());
      return clone.textContent;
    });
    expect(slots).toEqual([
      "[“the key points”, reviewed in its own card: pending]",
      "[“punchy”, approved earlier, amended by you: RE-RENDERED VALUE]",
    ]);
    expect(region).not.toHaveTextContent("OLD RENDER");

    await user.click(screen.getByRole("button", { name: /approve the llm prompt template/i }));
    await waitFor(() => expect(api.resolveInterpretation).toHaveBeenCalledTimes(1));
    expect(api.resolveInterpretation).toHaveBeenCalledWith(
      SID, "p-new", { choice: "accepted_as_drafted", reviewed_anchor: newAnchor },
    );
  });
});

describe("AcknowledgementStack — removed node label (elspeth-93f5621f18)", () => {
  it("names a deleted node by the step it was, and keeps the raw id on a data attribute", () => {
    // An event whose affected node is absent from the loaded composition.
    useSessionStore.setState({ compositionState: makeCompositionState([]) });
    seedPending([makeEvent("e-ghost", { kind: "llm_prompt_template", affected_node_id: "ghost_node" })]);
    const { container } = render(<AcknowledgementStack sessionId={SID} />);
    expect(
      screen.getByRole("heading", { name: "Removed step (was Ghost Node) · prompt" }),
    ).toBeInTheDocument();
    const card = screen.getByTestId("acknowledgement-card");
    expect(card).toHaveAttribute("data-affected-node-id", "ghost_node");
    // The ghost id is the author's own NAME for the step, so title-casing it
    // into the heading is not an identifier leak — the raw form still lives
    // only on data-affected-node-id.
    expect(card).not.toHaveTextContent("ghost_node");
    // The wave's acceptance gate, on the surface this task most changes: the
    // raw id survives ONLY on data-affected-node-id, which the pin does not
    // inspect (it reads text nodes and aria-labels).
    expectNoIdentifiersInDefaultDom(container);
  });

  it("gives two cards for two different removed nodes distinct titles (ux M-2)", () => {
    // The defect: both read "Removed step · prompt", with the only
    // disambiguator on data-affected-node-id — a forensic home invisible to
    // every audience, so a user with two pending cards could not tell which
    // deleted step each was about.
    useSessionStore.setState({ compositionState: makeCompositionState([]) });
    seedPending([
      makeEvent("e-one", { kind: "llm_prompt_template", affected_node_id: "extract_invoice" }),
      makeEvent("e-two", { kind: "llm_prompt_template", affected_node_id: "rate_coolness" }),
    ]);
    const { container } = render(<AcknowledgementStack sessionId={SID} />);

    expect(
      screen.getByRole("heading", { name: "Removed step (was Extract Invoice) · prompt" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "Removed step (was Rate Coolness) · prompt" }),
    ).toBeInTheDocument();
    expectNoIdentifiersInDefaultDom(container);
  });
});

describe("AcknowledgementStack — focus restoration", () => {
  it("wraps focus to the first remaining row when the last row resolves", async () => {
    const user = userEvent.setup();
    const first = makeEvent("e1", { user_term: "first" });
    const last = makeEvent("e2", { user_term: "last" });
    seedPending([first, last]);
    vi.mocked(api.resolveInterpretation).mockResolvedValue({
      event: { ...last, choice: "accepted_as_drafted", accepted_value: last.llm_draft },
      new_state: makeCompositionState([]),
    });
    render(<AcknowledgementStack sessionId={SID} />);
    await user.click(screen.getByRole("button", { name: /acknowledge the llm's interpretation of last/i }));
    await waitFor(() => expect(screen.getAllByTestId("acknowledgement-card")).toHaveLength(1));
    expect(screen.getByRole("button", { name: /acknowledge the llm's interpretation of first/i })).toHaveFocus();
  });

  it("returns focus to the parent fallback after the final approval", async () => {
    const user = userEvent.setup();
    const last = makeEvent("e1");
    seedPending([last]);
    vi.mocked(api.resolveInterpretation).mockResolvedValue({
      event: { ...last, choice: "accepted_as_drafted", accepted_value: last.llm_draft },
      new_state: makeCompositionState([]),
    });
    const onFocusFallback = vi.fn();
    render(<AcknowledgementStack sessionId={SID} onFocusFallback={onFocusFallback} />);
    await user.click(screen.getByRole("button", { name: /acknowledge the llm's interpretation of cool/i }));
    await waitFor(() => expect(onFocusFallback).toHaveBeenCalledTimes(1));
  });

  // Pins the comment-documented fallback (stack effect: disabled button →
  // section): after a sibling resolves, a still-gated prompt card's Approve
  // is disabled, so focus lands on the card's labelled <section>.
  it("falls back to a still-gated prompt card's section after a sibling resolves", async () => {
    const user = userEvent.setup();
    const first = makeEvent("e1", { created_at: "2026-06-20T00:00:00Z" });
    const gated = makeEvent("e2", {
      kind: "llm_prompt_template",
      user_term: null,
      llm_draft: "Classify {{ x }}.",
      created_at: "2026-06-22T00:00:00Z",
    });
    seedPending([first, gated]);
    const response: InterpretationResolveResponse = {
      event: {
        ...first,
        choice: "accepted_as_drafted",
        accepted_value: first.llm_draft,
        resolved_at: "2026-06-22T01:00:00Z",
      },
      new_state: makeCompositionState([]),
    };
    vi.mocked(api.resolveInterpretation).mockResolvedValue(response);
    render(<AcknowledgementStack sessionId={SID} />);

    await user.click(
      screen.getByRole("button", {
        name: /acknowledge the llm's interpretation of cool/i,
      }),
    );

    await waitFor(() => {
      expect(screen.getAllByTestId("acknowledgement-card")).toHaveLength(1);
    });
    expect(document.activeElement).toBe(
      document.getElementById("ack-card-e2"),
    );
  });
});
