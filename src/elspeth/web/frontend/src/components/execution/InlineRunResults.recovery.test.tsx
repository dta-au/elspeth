import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "@/api/client";
import { connectToRun, type WebSocketCallbacks } from "@/api/websocket";
import { useExecutionStore } from "@/stores/executionStore";
import { useSessionStore } from "@/stores/sessionStore";
import type { Run, RunAccounting } from "@/types/index";
import { InlineRunResults } from "./InlineRunResults";

vi.mock("@/api/websocket", () => ({ connectToRun: vi.fn(() => ({ close: vi.fn() })) }));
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

async function finish(socket: WebSocketCallbacks, how: "failed" | "cancelled" | "REST") {
  await act(async () => {
    if (how === "REST") {
      await store().cancel(run.id);
    } else if (how === "failed") {
      const data = { status: "failed" as const, detail: "Processing stopped.", node_id: null };
      socket.onFailed({ ...event, event_type: "failed", data }, data);
    } else {
      const data = { status: "cancelled" as const, ...live };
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

  it("speaks a late settlement once, including across later accounting updates", async () => {
    const { reads, socket } = await follow();
    const region = screen.getByRole("status");
    const spoken: string[] = [];
    const observer = new MutationObserver(() => spoken.push(region.textContent ?? ""));
    observer.observe(region, { childList: true, characterData: true, subtree: true });
    const settled: Run = { ...run, status: "cancelled", settlement: "stopped_by_system", error: "Interrupted while reading input." };
    await finish(socket, "cancelled");
    reads.mockResolvedValue([settled]);
    await act(async () => { await store().loadRuns("s1"); });
    reads.mockResolvedValue([{ ...settled, accounting, discard_summary }]);
    await act(async () => { await store().loadRuns("s1"); });
    observer.disconnect();
    expect(screen.getByRole("status")).toBe(region);
    expect(spoken).toEqual(["Pipeline execution was cancelled.", settled.error]);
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
