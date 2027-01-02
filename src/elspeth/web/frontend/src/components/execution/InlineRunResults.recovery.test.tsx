import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "@/api/client";
import { ExecuteButton } from "@/components/sidebar/ExecuteButton";
import { ChecksView } from "@/components/workspace/ChecksView";
import { REQUEST_ARTIFACT_VIEW_EVENT } from "@/lib/composer-events";
import { connectToRun, type WebSocketCallbacks } from "@/api/websocket";
import { useExecutionStore } from "@/stores/executionStore";
import { useSessionStore } from "@/stores/sessionStore";
import type { Run, RunAccounting } from "@/types/index";
import { InlineRunResults } from "./InlineRunResults";
import { RunOutcomeNotice } from "./RunOutcomeNotice";

vi.mock("@/api/websocket", () => ({ connectToRun: vi.fn(() => ({ close: vi.fn() })) }));
vi.mock("@/components/audit/AuditReadinessPanel", () => ({ AuditReadinessPanel: () => null }));
vi.mock("@/components/inspector/RunOutputsPanel", () => ({ RunOutputsPanel: () => null }));
vi.mock("@/hooks/useNarrativeMode", () => ({ useNarrativeMode: () => ({ narrativeMode: false }) }));

const run: Run = {
  id: "run-1", session_id: "s1", status: "running", accounting: null, error: null,
  started_at: "2026-12-27T00:00:00Z", finished_at: null, composition_version: 1,
};
const source = { rows_processed: 3, rows_rejected: 0, rows_read: 3 };
const accounting: RunAccounting = {
  source, sources: { rows: source },
  tokens: { emitted: 3, terminal: 3, succeeded: 2, failed: 1, structural: 0, pending: 0, abandoned: 0 },
  routing: { routed_success: 0, routed_failure: 0, quarantined: 1, discarded: 0 },
  collector_groups_failed: 0,
  integrity: { closure: "closed", missing_terminal_outcomes: 0, duplicate_terminal_outcomes: 0 },
};
const discard_summary = { total: 1, validation_errors: 0, transform_errors: 1, gate_errors: 0, sink_discards: 0 };
const event = { run_id: run.id, timestamp: "2026-12-27T00:01:00Z" };
const live = {
  source_rows_processed: 900, tokens_succeeded: 890, tokens_failed: 10,
  tokens_quarantined: 0, tokens_routed_success: 0, tokens_routed_failure: 0,
};
const waiting = "Final counts are not loaded yet.";
const unavailable = "Final counts could not be loaded. Open the Run tab again to retry.";
const store = useExecutionStore.getState;

async function advance(ms: number) {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
}

async function follow() {
  const reads = vi.spyOn(api, "fetchRuns").mockResolvedValue([run]);
  const view = render(<InlineRunResults />);
  await advance(0);
  const socket = vi.mocked(connectToRun).mock.calls[0][2];
  act(() => socket.onProgress({ ...event, event_type: "progress", data: live }, live));
  expect(screen.getByText("900")).toBeInTheDocument();
  expect(reads).toHaveBeenCalledTimes(1);
  reads.mockClear();
  return { reads, socket, view };
}

async function finish(socket: WebSocketCallbacks, how: "failed" | "cancelled" | "REST" | "queued") {
  await act(async () => {
    if (how === "REST") {
      await store().cancel(run.id);
    } else if (how === "failed") {
      const data = { status: "failed" as const, detail: "Processing stopped.", node_id: null };
      socket.onFailed({ ...event, event_type: "failed", data }, data);
    } else {
      const counts = how === "queued" ? { ...live, source_rows_processed: 0, tokens_succeeded: 0, tokens_failed: 0 } : live;
      const data = { status: "cancelled" as const, ...counts };
      socket.onCancelled({ ...event, event_type: "cancelled", data }, data);
    }
  });
}

describe("final run counts", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    store().reset();
    vi.mocked(connectToRun).mockClear();
    useSessionStore.setState({ activeSessionId: "s1", compositionState: null });
    vi.spyOn(api, "listBlobs").mockResolvedValue([]);
    vi.spyOn(api, "cancelRun").mockResolvedValue({ status: "cancelled", cancel_requested: false });
  });

  afterEach(() => {
    cleanup();
    store().reset();
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  const holds = [
    ["storage", false, "Storage is unavailable. Wait, or cancel this run."],
    ["access", false, "A key this run needs is not available at the moment. If you removed it, put the same key back under API keys & secrets. Otherwise wait, or cancel this run."],
    ["waiting", false, "This run is waiting. Wait, or cancel it."],
    ["cannot_continue", false, "This run cannot continue. Cancel it and start again. Rows that were already written stay in the output."],
    ["storage", true, "Your cancellation is saved. Wait for it to finish."],
  ] as const;

  it.each(holds)("shows %s on reload, in history and at another start (cancelling %s)", async (hold, cancel_requested, message) => {
    const held = { ...run, hold, cancel_requested };
    vi.spyOn(api, "fetchRuns").mockResolvedValue([held]);
    render(<InlineRunResults />);
    await advance(0);
    expect(screen.getByRole("status")).toHaveTextContent(message);
    expect(screen.getByText(message)).toBeVisible();
    if (!cancel_requested) expect(screen.getByRole("button", { name: "Cancel pipeline execution" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Runs (1)" }));
    expect(within(screen.getByRole("dialog")).getByText(message)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Close runs" }));
    const error = api.apiErrorFromBody(409, {
      error_type: "run_already_active", run_id: run.id, detail: "Already running", hold, cancel_requested,
    });
    vi.spyOn(api, "executePipeline").mockRejectedValue(error);
    await act(async () => { await store().execute("s1"); });
    expect(screen.getByRole("status")).toHaveTextContent(message);
    expect(store().error).toBeNull();
    cleanup();
    store().reset();
    vi.mocked(api.fetchRuns).mockRejectedValueOnce(new Error("History unavailable"));
    await store().execute("s1");
    expect(store().error).toBe(message);
    vi.mocked(api.fetchRuns).mockResolvedValue([{ ...run, status: "cancelled", hold: null }]);
    await act(async () => { await store().loadRuns("s1"); });
    expect(store().error).toBeNull();
  });

  it.each(["storage", null] as const)("follows an unattached conflict with hold %s through a change and completion", async (hold) => {
    const reads = vi.spyOn(api, "fetchRuns").mockResolvedValue([{ ...run, hold }]);
    vi.spyOn(api, "executePipeline").mockRejectedValue(api.apiErrorFromBody(409, {
      error_type: "run_already_active", run_id: run.id, detail: "Already running", hold, cancel_requested: false,
    }));
    const request = vi.fn();
    window.addEventListener(REQUEST_ARTIFACT_VIEW_EVENT, request);
    try {
      expect(store().activeRunId).toBeNull();
      expect(await store().execute("s1")).toBeNull();
      await advance(0);
      expect(store().activeRunId).toBe(run.id);
      expect(request.mock.calls[0][0].detail).toEqual({ tab: "run", focusMode: false, sessionId: "s1" });
      render(<><ExecuteButton /><InlineRunResults /></>);
      await advance(0);
      expect(connectToRun).toHaveBeenCalledTimes(1);
      if (hold) expect(screen.getByText(holds[0][2])).toBeVisible();
      reads.mockClear().mockResolvedValue([{ ...run, hold: "waiting" }]);
      await advance(3000);
      expect(reads).toHaveBeenCalledTimes(1);
      expect(screen.queryByText(holds[0][2])).not.toBeInTheDocument();
      expect(screen.getByRole("status")).toHaveTextContent(holds[2][2]);
      reads.mockResolvedValue([{ ...run, status: "cancelled", hold: null, accounting }]);
      await advance(3000);
      expect(screen.queryByText(holds[2][2])).not.toBeInTheDocument();
      expect(store().progress?.status).toBe("cancelled");
      expect(store().error).toBeNull();
    } finally {
      window.removeEventListener(REQUEST_ARTIFACT_VIEW_EVENT, request);
    }
  });

  it("retries an unavailable conflict history on the Run tab's live poll", async () => {
    let finishEarlier!: (runs: Run[]) => void;
    const earlier = new Promise<Run[]>((resolve) => { finishEarlier = resolve; });
    const reads = vi.spyOn(api, "fetchRuns").mockReturnValueOnce(earlier)
      .mockRejectedValue(new Error("History unavailable"));
    const previous = store().loadRuns("s1");
    vi.spyOn(api, "executePipeline").mockRejectedValue(api.apiErrorFromBody(409, {
      error_type: "run_already_active", run_id: run.id, hold: "storage", cancel_requested: false,
    }));
    await store().execute("s1");
    finishEarlier([]);
    expect(await previous).toBe("stale");
    render(<InlineRunResults showEmptyState />);
    await advance(0);
    expect(store().error).toBe(holds[0][2]);
    reads.mockResolvedValue([{ ...run, hold: "storage" }]);
    await advance(3000);
    expect(store().activeRunId).toBe(run.id);
    expect(store().error).toBeNull();
    expect(screen.getByRole("status")).toHaveTextContent(holds[0][2]);
  });

  it("announces the shared error once while Checks and Run are both available", () => {
    useExecutionStore.setState({ error: holds[0][2] });
    render(<><ExecuteButton /><ChecksView runAvailable /></>);
    expect(screen.getAllByText(holds[0][2])).toHaveLength(2);
    expect(screen.getByRole("alert")).toHaveTextContent(holds[0][2]);
  });

  it("announces each change once and replaces the hold when work ends", async () => {
    const { reads } = await follow();
    const region = screen.getByRole("status");
    const spoken: string[] = [];
    const observer = new MutationObserver(() => spoken.push(region.textContent ?? ""));
    observer.observe(region, { childList: true, characterData: true, subtree: true });
    for (const [hold, cancel_requested, message] of holds) {
      reads.mockResolvedValue([{ ...run, hold, cancel_requested }]);
      for (let i = 0; i < 2; i++) await act(async () => { await store().loadRuns("s1"); });
      expect(screen.getByRole("status")).toBe(region);
      expect(region).toHaveTextContent(message);
    }
    observer.disconnect();
    expect(spoken).toEqual(holds.map(([, , message]) => message));
    reads.mockResolvedValue([{ ...run, status: "cancelled", hold: null }]);
    await act(async () => { await store().loadRuns("s1"); });
    expect(region).toHaveTextContent("Pipeline execution was cancelled.");
    expect(screen.queryByText(holds[4][2])).not.toBeInTheDocument();
  });

  it("explains a held run even before this tab attaches", async () => {
    useExecutionStore.setState({ runs: [{ ...run, hold: "access" }] });
    vi.spyOn(api, "fetchRuns").mockRejectedValue(new Error("History unavailable"));
    render(<InlineRunResults />);
    await advance(0);
    expect(store().activeRunId).toBeNull();
    expect(screen.getByRole("status")).toHaveTextContent(holds[1][2]);
  });

  it.each(["failed", "cancelled", "REST"] as const)("recovers a lost list read after %s", async (how) => {
    const { reads, socket } = await follow();
    const status = how === "failed" ? "failed" : "cancelled";
    reads.mockRejectedValueOnce(new Error("Offline")).mockResolvedValue([{ ...run, status, accounting, discard_summary }]);
    await finish(socket, how);
    expect(screen.queryByText("900")).not.toBeInTheDocument();
    expect(screen.getByText(waiting)).toBeInTheDocument();
    expect(reads).toHaveBeenCalledTimes(1);
    await advance(3000);
    expect(screen.queryByText(waiting)).not.toBeInTheDocument();
    expect(screen.getByText("Source rows").nextElementSibling).toHaveTextContent("3");
    expect(screen.getByRole("alert")).toHaveTextContent("1 discarded during processing.");
    await advance(600_000);
    expect(reads).toHaveBeenCalledTimes(2);
  });

  it("keeps the failed outcome and retries when the stored row still says running", async () => {
    const { reads, socket } = await follow();
    await finish(socket, "failed");
    expect(store().progress?.status).toBe("failed");
    reads.mockResolvedValue([{ ...run, status: "failed", accounting }]);
    // Let every retry deadline pass in one turn. Each tick must consult
    // the current store even before React commits the updated panel.
    await advance(600_000);
    expect(store().progress).toMatchObject({ status: "failed", source_rows_processed: 3 });
    expect(reads).toHaveBeenCalledTimes(2);
  });

  it("stops polling when the live poll itself supplies the final counts", async () => {
    const { reads } = await follow();
    reads.mockResolvedValue([{ ...run, status: "failed", accounting }]);
    await advance(15_000);
    expect(store().progress).toMatchObject({ status: "failed", source_rows_processed: 3 });
    expect(reads).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(/Final counts/)).not.toBeInTheDocument();
  });

  it("backs off, stops at five minutes and tries again on reopening the tab", async () => {
    const { reads, socket, view } = await follow();
    reads.mockResolvedValue([{ ...run, status: "failed" }]);
    await finish(socket, "failed");
    await advance(8999);
    expect(reads).toHaveBeenCalledTimes(2);
    await advance(1);
    expect(reads).toHaveBeenCalledTimes(3);
    await advance(290_999);
    expect(screen.getByText(waiting)).toBeInTheDocument();
    await advance(1);
    expect(screen.getByText(unavailable)).toBeInTheDocument();
    expect(screen.queryByText(waiting)).not.toBeInTheDocument();
    expect(reads).toHaveBeenCalledTimes(9);
    await advance(300_000);
    expect(reads).toHaveBeenCalledTimes(9);
    view.unmount();
    reads.mockResolvedValue([{ ...run, status: "failed", accounting }]);
    render(<InlineRunResults />);
    await advance(0);
    expect(reads).toHaveBeenCalledTimes(10);
    expect(screen.queryByText(unavailable)).not.toBeInTheDocument();
    expect(screen.getByText("Source rows").nextElementSibling).toHaveTextContent("3");
  });

  it("stops retrying on an accounting corruption marker", async () => {
    const { reads, socket } = await follow();
    reads.mockRejectedValueOnce(new Error("Offline")).mockResolvedValue([
      { ...run, status: "failed", accounting_corruption: { landscape_run_id: "l", violations: ["closure"] } },
    ]);
    await finish(socket, "failed");
    await advance(600_000);
    expect(reads).toHaveBeenCalledTimes(2);
    expect(store().runs[0].accounting_corruption?.violations).toEqual(["closure"]);
    expect(screen.queryByText(/Final counts/)).not.toBeInTheDocument();
  });

  it("replaces the pending retry with the next run's live poll", async () => {
    const { reads, socket } = await follow();
    await finish(socket, "failed");
    await advance(1000);
    expect(screen.getByText(waiting)).toBeInTheDocument();
    const next = { ...run, id: "run-2" };
    reads.mockResolvedValue([next]);
    act(() => store().attachLiveRunIfUnattached("s1", [next]));
    expect(screen.queryByText(waiting)).not.toBeInTheDocument();
    await advance(2000);
    expect(reads).toHaveBeenCalledTimes(1);
    await advance(1000);
    expect(reads).toHaveBeenCalledTimes(2);
    expect(store().activeRunId).toBe(next.id);
    expect(screen.getByRole("progressbar")).toBeInTheDocument();
  });

  it.each(["unmount", "session change"])("removes the pending retry on %s", async (change) => {
    const { reads, socket, view } = await follow();
    reads.mockResolvedValue([{ ...run, status: "cancelled", settlement: null }]);
    await finish(socket, "cancelled");
    expect(screen.getByText(waiting)).toBeInTheDocument();
    if (change === "unmount") view.unmount();
    else {
      reads.mockResolvedValue([]);
      await act(async () => { useSessionStore.setState({ activeSessionId: "s2" }); });
      expect(screen.queryByText(waiting)).not.toBeInTheDocument();
    }
    await advance(600_000);
    expect(reads.mock.calls.map(([session]) => session)).toEqual(change === "unmount" ? ["s1"] : ["s1", "s2"]);
  });

  it.each(["socket", "REST", "off-tab"])("shows an update before start through %s, history and reload", async (how) => {
    const pending: Run = { ...run, status: "pending", hold: "storage" };
    const message = "Not started. ELSPETH was updated before this run began, and nothing was processed. Start it again.";
    const ended: Run = { ...run, status: "cancelled", settlement: "not_started", error: message, hold: null };
    const reads = vi.spyOn(api, "fetchRuns").mockResolvedValue([pending]);
    const view = render(<InlineRunResults />);
    render(<RunOutcomeNotice />);
    await advance(0);
    const progress = within(screen.getByRole("region", { name: "Pipeline run results" })).getByRole("status");
    const outcome = screen.getByTestId("run-outcome-status-region");
    const spoken: string[] = [];
    const observer = new MutationObserver(() => spoken.push(progress.textContent ?? "", outcome.textContent ?? ""));
    for (const region of [progress, outcome]) observer.observe(region, { childList: true, characterData: true, subtree: true });
    if (how === "off-tab") view.unmount();
    if (how !== "REST") {
      reads.mockRejectedValueOnce(new Error("Offline"));
      await finish(vi.mocked(connectToRun).mock.calls[0][2], "queued");
    } else {
      vi.mocked(api.cancelRun).mockResolvedValue({ status: "cancelled", cancel_requested: false, settlement: "not_started", error: message });
      await act(async () => { await store().cancel(run.id); });
    }
    await advance(0);
    expect(document.body).not.toHaveTextContent(/cancelled/i);
    expect(outcome).toHaveTextContent(how === "REST" ? message : "Run ended.");
    reads.mockResolvedValue([ended]);
    await advance(1000);
    observer.disconnect();
    expect(spoken.join(" ")).not.toMatch(/cancelled/i);
    expect(outcome).toHaveTextContent(message);
    if (how === "off-tab") {
      expect(document.querySelector(".run-outcome-notice")).toHaveTextContent(message);
      return;
    }
    expect(progress).toHaveTextContent(message);
    expect(document.body).not.toHaveTextContent(/cancelled/i);
    expect(screen.getByText("Not started")).toBeVisible();
    expect(document.querySelector(".progress-cancelled-msg")).toHaveTextContent(message);
    expect(document.querySelector(".run-outcome-notice")).toHaveTextContent(message);
    expect(screen.queryByText(waiting)).not.toBeInTheDocument();
    expect(screen.queryByText(holds[0][2])).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Hide run results" }));
    expect(screen.getByText("Not started")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Runs (1)" }));
    const history = within(screen.getByRole("dialog"));
    expect(history.getByText("Not started")).toBeVisible();
    expect(history.getByText(message)).toBeVisible();
    expect(document.body).not.toHaveTextContent(/cancelled/i);
    cleanup();
    store().reset();
    render(<InlineRunResults />);
    await advance(0);
    expect(screen.getByRole("status")).toHaveTextContent(message);
    expect(document.body).not.toHaveTextContent(/cancelled/i);
  });

  it.each(["REST", "socket", "confirmed"])("announces an ordinary queued cancellation immediately through %s", async (how) => {
    const reads = vi.spyOn(api, "fetchRuns").mockResolvedValue([{ ...run, status: "pending", cancel_requested: how === "socket" }]);
    render(<InlineRunResults />);
    await advance(0);
    if (how === "confirmed") reads.mockResolvedValue([{ ...run, status: "cancelled", settlement: null }]);
    else reads.mockRejectedValueOnce(new Error("Offline"));
    await finish(vi.mocked(connectToRun).mock.calls[0][2], how === "socket" ? "queued" : "REST");
    expect(screen.getByRole("status")).toHaveTextContent("Pipeline execution was cancelled.");
    expect(screen.getByText("cancelled")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Hide run results" }));
    expect(screen.getByText("Cancelled")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Runs (1)" }));
    expect(within(screen.getByRole("dialog")).getByText("cancelled")).toBeVisible();
  });

  it.each(["event", "list"])("speaks a late settlement once with the %s first", async (first) => {
    const { reads, socket } = await follow();
    const region = screen.getByRole("status");
    const spoken: string[] = [];
    const observer = new MutationObserver(() => spoken.push(region.textContent ?? ""));
    observer.observe(region, { childList: true, characterData: true, subtree: true });
    const settled: Run = { ...run, status: "cancelled", settlement: "stopped_by_system", error: "Interrupted while reading input." };
    if (first === "list") {
      reads.mockResolvedValue([{ ...run, status: "cancelled", settlement: null }]);
      await act(async () => { await store().loadRuns("s1"); });
    }
    await finish(socket, "cancelled");
    reads.mockResolvedValue([settled]);
    await act(async () => { await store().loadRuns("s1"); });
    reads.mockResolvedValue([{ ...settled, accounting, discard_summary }]);
    await act(async () => { await store().loadRuns("s1"); });
    observer.disconnect();
    expect(screen.getByRole("status")).toBe(region);
    expect(spoken).toEqual([first === "list" ? "Pipeline execution was cancelled." : "Run ended.", settled.error]);
    expect(screen.getByText("Pipeline execution was cancelled.", { selector: "strong" })).toHaveAttribute("aria-hidden", "true");
  });

  it("speaks the settlement even when the alert announced the cancellation", async () => {
    const { reads } = await follow();
    const region = screen.getByRole("status");
    const cancelled: Run = { ...run, status: "cancelled", accounting, discard_summary };
    reads.mockResolvedValue([cancelled]);
    await advance(3000);
    expect(screen.getByRole("alert")).toHaveTextContent(/^Pipeline execution was cancelled\./);
    expect(region).toBeEmptyDOMElement();
    reads.mockResolvedValue([{ ...cancelled, settlement: "stopped_by_system", error: "Interrupted while reading input." }]);
    await act(async () => { await store().loadRuns("s1"); });
    expect(screen.getByRole("status")).toBe(region);
    expect(region).toHaveTextContent(/^Interrupted while reading input\.$/);
  });

  it("reloads the active session after cancelling an unfollowed run without taking ownership", async () => {
    useExecutionStore.setState({ runs: [run] });
    const reads = vi.spyOn(api, "fetchRuns").mockResolvedValue([{ ...run, status: "cancelled", accounting, discard_summary }]);
    await store().cancel(run.id);
    expect(reads.mock.calls).toEqual([["s1"]]);
    expect(store().runs[0]).toMatchObject({ status: "cancelled", accounting, discard_summary });
    expect(store().activeRunId).toBeNull();
    expect(store().lastRunOutcome).toBeNull();
  });

  it("does not reload an unrelated session when cancelling a run from another session", async () => {
    useExecutionStore.setState({ runs: [{ ...run, session_id: "s2" }] });
    const reads = vi.spyOn(api, "fetchRuns").mockResolvedValue([]);
    await store().cancel(run.id);
    expect(reads).not.toHaveBeenCalled();
  });
});
