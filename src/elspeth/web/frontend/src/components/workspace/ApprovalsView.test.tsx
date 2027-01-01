import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fetchInterpretationHistory } from "@/api/interpretationHistory";

import { useInterpretationEventsStore } from "@/stores/interpretationEventsStore";
import { useSessionStore } from "@/stores/sessionStore";
import { compositionStateAuthorityFields } from "@/test/composerFixtures";
import { resetStore } from "@/test/store-helpers";
import type { CompositionState } from "@/types";
import type { InterpretationEvent } from "@/types/interpretation";
import { ApprovalsView } from "./ApprovalsView";

vi.mock("@/api/interpretationHistory");

const event: InterpretationEvent = {
  id: "approval", session_id: "session-1", composition_state_id: "state",
  affected_node_id: "summarize_page", tool_call_id: "tool",
  kind: "pipeline_decision", user_term: "prompt_injection_shield_recommendation",
  llm_draft: "Review untrusted page content.", accepted_value: "Review untrusted\npage content.",
  choice: "accepted_as_drafted", created_at: "2026-09-20T07:00:00Z",
  resolved_at: "2026-09-20T07:01:00Z", actor: "user:owner:1",
  interpretation_source: "user_approved", model_identifier: "planner",
  model_version: "1", provider: "provider", composer_skill_hash: "hash",
  arguments_hash: "hash", hash_domain_version: "v2",
  runtime_model_identifier_at_resolve: null, runtime_model_version_at_resolve: null,
  approved_prompt_artifact_hash: null,
};

const state: CompositionState = {
  id: "state", ...compositionStateAuthorityFields, version: 1,
  sources: {}, outputs: [], edges: [], metadata: { name: null, description: null },
  nodes: [{
    id: "summarize_page", node_type: "transform", plugin: "llm",
    input: "pages", on_success: "results", on_error: "discard",
    options: { profile: "sonnet" },
  }],
};

function seed(events: InterpretationEvent[]): void {
  useSessionStore.setState({ activeSessionId: "session-1", compositionState: state } as never);
  useInterpretationEventsStore.setState({ resolvedBySession: { "session-1": events } } as never);
}

describe("ApprovalsView", () => {
  beforeEach(() => {
    vi.mocked(fetchInterpretationHistory).mockReset();
    resetStore(useSessionStore);
    resetStore(useInterpretationEventsStore);
  });

  it("shows the approvals table: Name, Approved value, Approved at", () => {
    seed([event]);
    render(<ApprovalsView />);

    const region = screen.getByRole("region", { name: "Approvals" });
    expect(within(region).getByRole("heading", { level: 2, name: "Approvals" })).toBeInTheDocument();
    expect(within(region).getAllByRole("columnheader").map((th) => th.textContent)).toEqual([
      "Name", "Approved value", "Approved at",
    ]);
    const row = within(region).getByRole("row", { name: /Prompt injection protection for summarize_page/ });
    expect(row).toHaveTextContent("Now: profile sonnet");
    expect(within(row).getByText("Review untrusted page content.").closest("td")).toHaveClass("graph-approvals-value");
    expect(row.querySelector("time")).toHaveAttribute("datetime", "2026-09-20T07:01:00Z");
    // The whole panel is available here, so no 12rem scroller caps the table.
    expect(region.querySelector(".graph-detail-table-scroll")).toBeNull();
  });

  it("leaves out retired interpretations and says so when nothing is approved", () => {
    seed([{ ...event, choice: "superseded", accepted_value: null }]);
    render(<ApprovalsView />);
    expect(screen.getByText(/Nothing has been approved for this pipeline yet/)).toBeInTheDocument();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });

  it("shows the empty state without a session", () => {
    useSessionStore.setState({ activeSessionId: null });
    render(<ApprovalsView />);
    expect(screen.getByRole("status")).toHaveTextContent("Nothing has been approved for this pipeline yet.");
  });

  it("keeps the approval count during a background refresh", () => {
    seed([event]);
    useInterpretationEventsStore.setState({
      refreshOrderBySession: { "session-1": { started: 2, applied: 1, history: { request: 2, result: "loading" } } },
    });
    render(<ApprovalsView />);
    expect(screen.getByRole("status")).toHaveTextContent("1 approved, 0 automatic");
  });

  it.each([false, true])("keeps loading, failure and keyboard retry distinct from empty (pending failed %s)", async pendingFailed => {
    const user = userEvent.setup();
    seed([]);
    useInterpretationEventsStore.setState({ resolvedBySession: {}, refreshFailedBySession: { "session-1": pendingFailed } });
    vi.mocked(fetchInterpretationHistory).mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValueOnce({ events: [], omitted_ids: [] });
    render(<ApprovalsView />);
    expect(screen.getByRole("status")).toHaveTextContent(/loading/i);
    expect(screen.queryByText(/Nothing has been approved/)).toBeNull();
    expect(fetchInterpretationHistory).toHaveBeenCalledWith("session-1");
    const retry = await screen.findByRole("button", { name: /retry/i });
    expect(screen.getByRole("alert")).toHaveTextContent(/load/i);
    expect(screen.queryByText(/Nothing has been approved/)).toBeNull();
    retry.focus();
    await user.keyboard("{Enter}");
    expect(await screen.findByText(/Nothing has been approved/)).toBeInTheDocument();
  });

  it("excludes the opt-out marker and never substitutes a draft for a missing definition", () => {
    seed([
      { ...event, id: "marker", kind: null, choice: "opted_out", interpretation_source: "auto_interpreted_opt_out",
        user_term: null, accepted_value: null, llm_draft: null, affected_node_id: null, composition_state_id: null },
      { ...event, choice: "opted_out", interpretation_source: "auto_interpreted_no_surfaces",
        user_term: null, accepted_value: null, llm_draft: null, affected_node_id: null, composition_state_id: null },
    ]);
    render(<ApprovalsView />);
    expect(screen.getByRole("status")).toHaveTextContent("0 approved, 1 automatic");
    expect(screen.getByText("No definition was recorded.")).toBeVisible();
    expect(screen.queryByRole("table")).toBeNull();
  });

  it("omits a damaged approval without losing its sibling or labelling automatic choices as approvals", () => {
    seed([event, { ...event, id: "broken", accepted_value: null },
      { ...event, id: "auto", choice: "opted_out", interpretation_source: "auto_interpreted_opt_out", llm_draft: "recorded", accepted_value: "recorded" }]);
    render(<ApprovalsView />);
    expect(screen.getByRole("status")).toHaveTextContent(/incomplete.*1/i);
    expect(screen.getAllByRole("row")).toHaveLength(2);
    expect(screen.getByRole("table")).not.toHaveTextContent("recorded");
    expect(screen.getByText("recorded")).toBeInTheDocument();
    expect(screen.queryByText(/Nothing has been approved/)).toBeNull();
  });

  it.each([false, true])("keeps omissions until replacement history arrives (overlapping reads %s)", async overlapping => {
    seed([]);
    let finish!: () => void;
    vi.mocked(fetchInterpretationHistory).mockResolvedValueOnce({ events: [], omitted_ids: [event.id] })
      .mockImplementationOnce(() => new Promise(resolve => { finish = () => resolve({ events: [], omitted_ids: [] }); }));
    const { refreshAll } = useInterpretationEventsStore.getState();
    const first = refreshAll("session-1");
    if (!overlapping) await first;
    const refresh = refreshAll("session-1");
    await first;
    render(<ApprovalsView />);
    expect(screen.getByRole("status")).toHaveTextContent("Omitted 1 unreadable record");
    await act(async () => { finish(); await refresh; });
    expect(screen.getByRole("status")).toHaveTextContent("Nothing has been approved");
  });

  it("reports a failed refresh alongside the last known omissions", async () => {
    seed([]);
    vi.mocked(fetchInterpretationHistory).mockResolvedValueOnce({ events: [event], omitted_ids: ["a", "b"] })
      .mockRejectedValueOnce(new Error("offline"));
    const { refreshAll } = useInterpretationEventsStore.getState();
    await refreshAll("session-1");
    render(<ApprovalsView />);
    expect(screen.getByRole("status")).toHaveTextContent("Omitted 2 unreadable records");
    await act(async () => { await expect(refreshAll("session-1")).rejects.toThrow("offline"); });
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("Could not load approval history");
    expect(alert).toHaveTextContent("Omitted 2 unreadable records");
    expect(screen.getByRole("table")).toBeVisible();
  });

  it("retires a previously visible value and reports the gap even when every event is unreadable", async () => {
    seed([event]);
    vi.mocked(fetchInterpretationHistory).mockResolvedValueOnce({ events: [], omitted_ids: [event.id] });
    await useInterpretationEventsStore.getState().refreshAll("session-1");
    render(<ApprovalsView />);
    expect(screen.getByRole("status")).toHaveTextContent(/incomplete.*1/i);
    expect(screen.queryByText(/Nothing has been approved/)).toBeNull();
    expect(screen.queryByRole("table")).toBeNull();
  });
});
