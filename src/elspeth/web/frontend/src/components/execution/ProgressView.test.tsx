import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ProgressView } from "./ProgressView";
import { useWebSocket } from "@/hooks/useWebSocket";
import { useExecutionStore } from "@/stores/executionStore";
import { usePreferencesStore } from "@/stores/preferencesStore";
import { useSessionStore } from "@/stores/sessionStore";
import { resetStore } from "@/test/store-helpers";
import { makeComposition } from "@/test/composerFixtures";
import { expectNoIdentifiersInDefaultDom } from "@/test/defaultDomPins";

vi.mock("@/hooks/useWebSocket", () => ({
  useWebSocket: vi.fn(),
}));

// Minimal RunProgress-shaped fixture; tests override only the fields they care
// about. The useWebSocket mock returns it untyped, mirroring the inline objects
// used by the other cases in this file.
function progressFixture(overrides: Record<string, unknown> = {}) {
  return {
    source_rows_processed: 0,
    tokens_succeeded: 0,
    tokens_failed: 0,
    tokens_quarantined: 0,
    tokens_routed_success: 0,
    tokens_routed_failure: 0,
    cancel_requested: false,
    accounting: null,
    recent_errors: [],
    status: "running",
    ...overrides,
  };
}

describe("ProgressView", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetStore(usePreferencesStore);
    resetStore(useSessionStore);
    // ProgressView reads wsStreamEnded straight from the execution store
    // rather than through the mocked useWebSocket hook, so this store has to
    // be reset here too or the banner cases below leak into every later test.
    resetStore(useExecutionStore);
  });

  it("renders live progress with explicit source and token units", () => {
    (useWebSocket as ReturnType<typeof vi.fn>).mockReturnValue({
      activeRunId: "run-1",
      wsDisconnected: false,
      progress: {
        source_rows_processed: 1,
        tokens_succeeded: 9_323,
        tokens_failed: 2,
        tokens_quarantined: 1,
        tokens_routed_success: 7,
        tokens_routed_failure: 2,
        accounting: null,
        recent_errors: [],
        status: "running",
      },
    });

    render(<ProgressView />);

    expect(screen.getByText("Source rows")).toBeInTheDocument();
    expect(screen.getByText("1")).toBeInTheDocument();
    expect(screen.getByText("Tokens succeeded")).toBeInTheDocument();
    expect(screen.getByText("9,323")).toBeInTheDocument();
    expect(screen.getByText("Tokens failed")).toBeInTheDocument();
    expect(screen.getByText("2")).toBeInTheDocument();
    expect(screen.getByText("7 routed success")).toBeInTheDocument();
    expect(screen.getByText("2 routed failure")).toBeInTheDocument();
    expect(screen.getByText("1 token quarantined at the source or discarded during processing")).toBeInTheDocument();
  });

  it("shows a cancelling state after cancel is requested", () => {
    (useWebSocket as ReturnType<typeof vi.fn>).mockReturnValue({
      activeRunId: "run-1",
      wsDisconnected: false,
      progress: {
        source_rows_processed: 1,
        tokens_succeeded: 0,
        tokens_failed: 0,
        tokens_quarantined: 0,
        tokens_routed_success: 0,
        tokens_routed_failure: 0,
        cancel_requested: true,
        accounting: null,
        recent_errors: [],
        status: "running",
      },
    });

    render(<ProgressView />);

    // The header is a ui/StatusBadge (elspeth-e1c5ad0b53); cancelling maps to
    // the cancelled colour family.
    const badge = screen.getByText("cancelling");
    expect(badge).toHaveClass("status-badge", "status-badge-cancelled");
    expect(screen.queryByRole("button", { name: "Cancel pipeline execution" })).not.toBeInTheDocument();
  });

  it("renders the completed_with_failures header with a warning icon and label", () => {
    (useWebSocket as ReturnType<typeof vi.fn>).mockReturnValue({
      activeRunId: "run-1",
      wsDisconnected: false,
      progress: progressFixture({ status: "completed_with_failures" }),
    });

    render(<ProgressView />);

    const badge = screen.getByText("completed with failures");
    // Not aliased to -completed (elspeth-cd885f4c4d): a partial failure keeps
    // its own warning-family class rather than the unqualified success tint.
    expect(badge).toHaveClass(
      "status-badge",
      "status-badge-completed_with_failures",
    );
    expect(badge.querySelector('[data-icon="status-warning"]')).toBeInTheDocument();
  });

  it("renders the empty header with an empty icon and label", () => {
    (useWebSocket as ReturnType<typeof vi.fn>).mockReturnValue({
      activeRunId: "run-1",
      wsDisconnected: false,
      progress: progressFixture({ status: "empty" }),
    });

    render(<ProgressView />);

    const badge = screen.getByText("empty");
    expect(badge).toHaveClass("status-badge", "status-badge-empty");
    expect(badge.querySelector('[data-icon="status-empty"]')).toBeInTheDocument();
  });

  it("shows closed accounting totals for structural-token DAG completions", () => {
    (useWebSocket as ReturnType<typeof vi.fn>).mockReturnValue({
      activeRunId: "run-1",
      wsDisconnected: false,
      progress: {
        source_rows_processed: 1,
        tokens_succeeded: 9_323,
        tokens_failed: 0,
        tokens_quarantined: 0,
        tokens_routed_success: 0,
        tokens_routed_failure: 0,
        cancel_requested: false,
        accounting: {
          source: { rows_processed: 1, rows_rejected: 0, rows_read: 1 },
          tokens: {
            emitted: 9_324,
            terminal: 9_324,
            succeeded: 9_323,
            failed: 0,
            structural: 1,
            pending: 0,
            abandoned: 0,
          },
          routing: {
            routed_success: 0,
            routed_failure: 0,
            quarantined: 0,
            discarded: 0,
          },
          collector_groups_failed: 0,
          integrity: {
            closure: "closed",
            missing_terminal_outcomes: 0,
            duplicate_terminal_outcomes: 0,
          },
        },
        recent_errors: [],
        status: "completed",
      },
    });

    render(<ProgressView />);

    expect(screen.getByLabelText("Run accounting")).toBeInTheDocument();
    expect(screen.getByText("Tokens emitted")).toBeInTheDocument();
    expect(screen.getAllByText("9,324")).toHaveLength(2);
    expect(screen.getByText("Tokens terminal")).toBeInTheDocument();
    expect(screen.getByText("Tokens structural")).toBeInTheDocument();
    expect(
      screen.getByText("Audit closure: complete — every row is accounted for."),
    ).toBeInTheDocument();
  });

  // M07 (WCAG 4.1.3): a single polite live region announces the run phase for
  // every terminal status, not just cancelled.
  it("announces the running phase through a polite live region", () => {
    (useWebSocket as ReturnType<typeof vi.fn>).mockReturnValue({
      activeRunId: "run-1",
      wsDisconnected: false,
      progress: progressFixture({ status: "running" }),
    });

    render(<ProgressView />);

    const region = screen.getByRole("status");
    expect(region).toHaveAttribute("aria-live", "polite");
    expect(region).toHaveTextContent("Pipeline running.");
  });

  // A pending (queued) run must announce DIFFERENTLY from running, otherwise the
  // pending→running transition produces no DOM text change and the polite live
  // region never tells a screen-reader user the run actually started.
  it("announces a pending run distinctly from a running run", () => {
    (useWebSocket as ReturnType<typeof vi.fn>).mockReturnValue({
      activeRunId: "run-1",
      wsDisconnected: false,
      progress: progressFixture({ status: "pending" }),
    });

    render(<ProgressView />);

    const region = screen.getByRole("status");
    expect(region).toHaveAttribute("aria-live", "polite");
    expect(region).toHaveTextContent("Pipeline queued.");
    expect(region).not.toHaveTextContent("Pipeline running.");
  });

  it("announces a completed terminal transition with totals via the live region", () => {
    (useWebSocket as ReturnType<typeof vi.fn>).mockReturnValue({
      activeRunId: "run-1",
      wsDisconnected: false,
      progress: progressFixture({
        status: "completed",
        source_rows_processed: 3,
        tokens_succeeded: 3,
        tokens_failed: 0,
      }),
    });

    render(<ProgressView />);

    const region = screen.getByRole("status");
    expect(region).toHaveAttribute("aria-live", "polite");
    expect(region).toHaveTextContent(/^Pipeline completed — 3 rows, 3 succeeded, 0 failed\.$/);
  });

  // The cases above each mount with their terminal status ALREADY set, so they
  // pin the announcement TEXT without ever performing the running -> terminal
  // transition their titles name. That leaves the mechanism unguarded: this is
  // the declared single terminal-announcement authority (M07), and a live
  // region only announces reliably when it pre-exists its content and the text
  // MUTATES inside it. Drive the real transition and hold the element across
  // it, so a refactor that remounts the region — restoring the unreliable
  // insert-with-content pattern — fails here rather than staying green.
  it("MUTATES the same live region across the running -> completed transition", () => {
    (useWebSocket as ReturnType<typeof vi.fn>).mockReturnValue({
      activeRunId: "run-1",
      wsDisconnected: false,
      progress: progressFixture({ status: "running" }),
    });

    const { rerender } = render(<ProgressView />);
    const region = screen.getByRole("status");
    expect(region).toHaveTextContent(/in progress|running/i);

    (useWebSocket as ReturnType<typeof vi.fn>).mockReturnValue({
      activeRunId: "run-1",
      wsDisconnected: false,
      progress: progressFixture({
        status: "completed",
        source_rows_processed: 3,
        tokens_succeeded: 3,
        tokens_failed: 0,
      }),
    });
    rerender(<ProgressView />);

    expect(screen.getByRole("status")).toBe(region);
    expect(region).toHaveTextContent(/Pipeline completed/);
  });

  it("distinguishes completed-with-failures in the live announcement", () => {
    (useWebSocket as ReturnType<typeof vi.fn>).mockReturnValue({
      activeRunId: "run-1",
      wsDisconnected: false,
      progress: progressFixture({
        status: "completed_with_failures",
        source_rows_processed: 4,
        tokens_succeeded: 3,
        tokens_failed: 1,
      }),
    });

    render(<ProgressView />);

    expect(screen.getByRole("status")).toHaveTextContent(
      /^Pipeline completed with failures — 4 rows, 3 succeeded, 1 failed\.$/,
    );
  });

  it("announces the end only once even if accounting arrives after the failure", () => {
    const mock = useWebSocket as ReturnType<typeof vi.fn>;
    const { rerender } = mountProgress({ status: "running" });
    const region = screen.getByRole("status");
    mock.mockReturnValue({
      activeRunId: "run-1", wsDisconnected: false,
      progress: progressFixture({
        status: "failed", source_rows_processed: null, tokens_succeeded: null, tokens_failed: null,
        tokens_quarantined: null, tokens_routed_success: null, tokens_routed_failure: null,
      }),
    });
    rerender(<ProgressView />);
    expect(region).toHaveTextContent(/^Pipeline failed\.$/);
    mock.mockReturnValue({
      activeRunId: "run-1", wsDisconnected: false,
      progress: progressFixture({ status: "failed", source_rows_processed: 7, tokens_failed: 6, tokens_succeeded: 1 }),
    });
    rerender(<ProgressView />);
    expect(screen.getByText("7")).toBeInTheDocument();
    expect(screen.getByRole("status")).toBe(region);
    expect(region).toHaveTextContent(/^Pipeline failed\.$/);
  });

  it("announces a failed terminal transition even when recent errors are present", () => {
    (useWebSocket as ReturnType<typeof vi.fn>).mockReturnValue({
      activeRunId: "run-1",
      wsDisconnected: false,
      progress: progressFixture({
        status: "failed",
        source_rows_processed: 5,
        tokens_succeeded: 1,
        tokens_failed: 4,
        recent_errors: [{ node_id: "rate_colours", message: "HTTP 400", row_id: null }],
      }),
    });

    render(<ProgressView />);

    const region = screen.getByRole("status");
    expect(region).toHaveAttribute("aria-live", "polite");
    expect(region).toHaveTextContent(/^Pipeline failed — 5 rows, 1 succeeded, 4 failed\.$/);
    expect(screen.getByText("1 recent error — view details")).toBeInTheDocument();
    expect(screen.queryByText(/1 row failed/)).not.toBeInTheDocument();
  });

  it("announces cancellation through the live region (visible message is visual-only)", () => {
    (useWebSocket as ReturnType<typeof vi.fn>).mockReturnValue({
      activeRunId: "run-1",
      wsDisconnected: false,
      progress: progressFixture({ status: "cancelled" }),
    });

    render(<ProgressView />);

    // The live region is the single announcement source; the visible
    // ``progress-cancelled-msg`` no longer carries a competing role.
    const region = screen.getByRole("status");
    expect(region).toHaveAttribute("aria-live", "polite");
    expect(region).not.toHaveTextContent(/cancelled/i);
    act(() => useExecutionStore.setState({ runs: [{
      id: "run-1", session_id: "sess-1", status: "cancelled", settlement: null, error: null, accounting: null,
      started_at: "2026-12-27T00:00:00Z", finished_at: "2026-12-27T00:00:01Z", composition_version: 1,
    }] }));
    expect(region).toHaveTextContent("Pipeline execution was cancelled.");
    expect(screen.getAllByText("Pipeline execution was cancelled.")).toHaveLength(2);
  });

  it("explains a stop during the model check", () => {
    const message = "The model service did not answer the start-up check before the run was stopped.";
    (useWebSocket as ReturnType<typeof vi.fn>).mockReturnValue({
      activeRunId: "run-1", wsDisconnected: false, progress: progressFixture({ status: "cancelled" }),
    });
    useExecutionStore.setState({ runs: [{ id: "run-1", status: "cancelled", error: message } as never] });
    render(<ProgressView />);
    expect(screen.getByRole("status")).toHaveTextContent(message);
    expect(screen.getAllByText(message)).toHaveLength(2);
  });

  it("uses a typed settlement for the visible and spoken terminal message", () => {
    const message = "This run was interrupted while reading its input. Its output is missing or incomplete. Run it again.";
    (useWebSocket as ReturnType<typeof vi.fn>).mockReturnValue({
      activeRunId: "run-1", wsDisconnected: false, progress: progressFixture({ status: "cancelled" }),
    });
    useExecutionStore.setState({ runs: [{ id: "run-1", status: "cancelled", settlement: "stopped_by_system", error: message } as never] });
    render(<ProgressView />);
    expect(screen.getByRole("status")).toHaveTextContent(message);
    expect(screen.getAllByText(message)).toHaveLength(2);
  });

  // R2-F5 (elspeth-139a345050): the striped bar carried role="progressbar"
  // with a hardcoded "in progress" label in EVERY state, including terminal
  // ones — so a finished run still visually and semantically claimed to be
  // in progress. The colored strip itself stays (intentional per the Phase
  // 2.2 colour mapping above), but a terminal run must not expose
  // role="progressbar" or the "in progress" label.
  it("does not expose role=progressbar once the run reaches a terminal state", () => {
    (useWebSocket as ReturnType<typeof vi.fn>).mockReturnValue({
      activeRunId: "run-1",
      wsDisconnected: false,
      progress: progressFixture({ status: "completed" }),
    });

    render(<ProgressView />);

    expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Pipeline execution in progress")).not.toBeInTheDocument();
  });

  it("keeps role=progressbar with the in-progress label while the run is running", () => {
    (useWebSocket as ReturnType<typeof vi.fn>).mockReturnValue({
      activeRunId: "run-1",
      wsDisconnected: false,
      progress: progressFixture({ status: "running" }),
    });

    render(<ProgressView />);

    expect(
      screen.getByRole("progressbar", { name: "Pipeline execution in progress" }),
    ).toBeInTheDocument();
  });

  it("labels the progressbar as queued before execution starts", () => {
    (useWebSocket as ReturnType<typeof vi.fn>).mockReturnValue({
      activeRunId: "run-1",
      wsDisconnected: false,
      progress: progressFixture({ status: "pending" }),
    });

    render(<ProgressView />);

    expect(
      screen.getByRole("progressbar", { name: "Pipeline execution queued" }),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText("Pipeline execution in progress")).not.toBeInTheDocument();
  });

  // Mid-run counters need an "in progress" affordance so the numbers don't
  // read as a settled final tally while the run is still going.
  it("shows a running affordance near the counters while the run is in progress", () => {
    (useWebSocket as ReturnType<typeof vi.fn>).mockReturnValue({
      activeRunId: "run-1",
      wsDisconnected: false,
      progress: progressFixture({ status: "running" }),
    });

    render(<ProgressView />);

    expect(screen.getByText("Running — counts so far")).toBeInTheDocument();
  });

  // The polite live region speaks when its text changes, so its text must
  // follow the phase alone: queued, then running, and nothing new while the
  // counters move within a phase.
  it("announces queued then running, and not on counter updates within a phase", () => {
    const mockedHook = useWebSocket as ReturnType<typeof vi.fn>;
    mockedHook.mockReturnValue({
      activeRunId: "run-1",
      wsDisconnected: false,
      progress: progressFixture({ status: "pending" }),
    });
    const { rerender } = render(<ProgressView />);
    const region = screen.getByRole("status");
    expect(region).toHaveTextContent("Pipeline queued.");

    mockedHook.mockReturnValue({
      activeRunId: "run-1",
      wsDisconnected: false,
      progress: progressFixture({ status: "running", source_rows_processed: 3, tokens_succeeded: 2 }),
    });
    rerender(<ProgressView />);
    expect(screen.getByRole("status")).toBe(region);
    expect(region).toHaveTextContent(/^Pipeline running\.$/);

    mockedHook.mockReturnValue({
      activeRunId: "run-1",
      wsDisconnected: false,
      progress: progressFixture({ status: "running", source_rows_processed: 7, tokens_succeeded: 6 }),
    });
    rerender(<ProgressView />);
    expect(screen.getByRole("status")).toBe(region);
    expect(region).toHaveTextContent(/^Pipeline running\.$/);
  });

  it("labels pending counters as queued rather than running", () => {
    (useWebSocket as ReturnType<typeof vi.fn>).mockReturnValue({
      activeRunId: "run-1",
      wsDisconnected: false,
      progress: progressFixture({ status: "pending" }),
    });

    render(<ProgressView />);

    expect(screen.getByText("Queued — waiting to start")).toBeInTheDocument();
    expect(screen.queryByText("Running — counts so far")).not.toBeInTheDocument();
    expect(screen.getByRole("progressbar", { name: "Pipeline execution queued" })).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("Pipeline queued.");
  });

  it("describes cancellation of a pending run as queued", () => {
    (useWebSocket as ReturnType<typeof vi.fn>).mockReturnValue({
      activeRunId: "run-1",
      wsDisconnected: false,
      progress: progressFixture({ status: "pending" }),
    });

    render(<ProgressView />);
    fireEvent.click(screen.getByRole("button", { name: "Cancel pipeline execution" }));

    expect(
      screen.getByText("Cancel the queued pipeline? This cannot be undone."),
    ).toBeInTheDocument();
  });

  it("hides the running affordance once the run is terminal", () => {
    (useWebSocket as ReturnType<typeof vi.fn>).mockReturnValue({
      activeRunId: "run-1",
      wsDisconnected: false,
      progress: progressFixture({ status: "completed" }),
    });

    render(<ProgressView />);

    expect(screen.queryByText("Running — counts so far")).not.toBeInTheDocument();
  });

  // Disconnect banner (polling audit 2026-09-22, finding 1). The two causes
  // are not interchangeable: one is a socket that is retrying by itself, the
  // other is a stream the server ended for good, where a REST status poll is
  // the only thing that will ever retire the run. Telling a user "Reconnecting"
  // when nothing is reconnecting is the visible half of that defect.
  it("says the connection is reconnecting while the socket is still retrying", () => {
    (useWebSocket as ReturnType<typeof vi.fn>).mockReturnValue({
      activeRunId: "run-1",
      wsDisconnected: true,
      progress: progressFixture({ status: "running" }),
    });

    render(<ProgressView />);

    expect(screen.getByText("Live progress connection lost. Reconnecting...")).toBeInTheDocument();
    expect(screen.queryByText(/connection ended/)).not.toBeInTheDocument();
  });

  it("says the connection ended once the stream is over and only the status poll remains", () => {
    (useWebSocket as ReturnType<typeof vi.fn>).mockReturnValue({
      activeRunId: "run-1",
      wsDisconnected: true,
      progress: progressFixture({ status: "running" }),
    });
    useExecutionStore.setState({ wsStreamEnded: true });

    render(<ProgressView />);

    expect(screen.getByText("Live progress connection ended. Checking run status...")).toBeInTheDocument();
    expect(screen.queryByText(/Reconnecting/)).not.toBeInTheDocument();
  });

  it.each([
    [undefined, /^Waiting for the audit database since \S.*\. Another program or run is using it\. The pipeline goes on by itself when it is free\.$/],
    [true, /^The cancel takes effect when the audit database is free\. The run has been waiting for it since \S.*, because another program or run is using it\.$/],
  ])("says why nothing moves while the run waits for the audit database (cancel requested: %s)", (cancel_requested, text) => {
    mountProgress({ status: "running", cancel_requested });
    expect(screen.queryByText(/audit database/)).not.toBeInTheDocument();
    act(() => useExecutionStore.setState({ auditWaitSince: new Date().toISOString() }));
    expect(screen.getByText(text)).toBeInTheDocument();
    act(() => useExecutionStore.setState({ auditWaitSince: null }));
    expect(screen.queryByText(/audit database/)).not.toBeInTheDocument();
  });

  it("gives the day of a wait that did not begin today", () => {
    useExecutionStore.setState({ auditWaitSince: new Date(2026, 2, 4, 14, 32).toISOString() });
    mountProgress({ status: "pending" });
    expect(screen.getByText(/since .*4.*32/)).toBeInTheDocument();
  });

  it.each([
    ["the connection is lost", { status: "running" }, true],
    ["the run has ended", { status: "completed" }, false],
  ])("says nothing about the audit database when %s", (_case, progress, wsDisconnected) => {
    useExecutionStore.setState({ auditWaitSince: new Date().toISOString() });
    (useWebSocket as ReturnType<typeof vi.fn>).mockReturnValue({
      activeRunId: "run-1",
      wsDisconnected,
      progress: progressFixture(progress),
    });
    render(<ProgressView />);
    expect(screen.queryByText(/audit database/)).not.toBeInTheDocument();
  });

  it("hides the disconnect banner entirely once the run is terminal", () => {
    (useWebSocket as ReturnType<typeof vi.fn>).mockReturnValue({
      activeRunId: "run-1",
      wsDisconnected: true,
      progress: progressFixture({ status: "completed" }),
    });
    useExecutionStore.setState({ wsStreamEnded: true });

    render(<ProgressView />);

    expect(screen.queryByText(/Live progress connection/)).not.toBeInTheDocument();
  });
});

function mountProgress(overrides: Record<string, unknown>) {
  (useWebSocket as ReturnType<typeof vi.fn>).mockReturnValue({
    activeRunId: "run-1",
    wsDisconnected: false,
    progress: progressFixture(overrides),
  });
  return render(<ProgressView />);
}

function accounting(integrity: Partial<{ closure: string; missing_terminal_outcomes: number; duplicate_terminal_outcomes: number }>) {
  return {
    source: { rows_processed: 1, rows_rejected: 0, rows_read: 1 },
    tokens: { emitted: 4, terminal: 4, succeeded: 4, failed: 0, structural: 0, pending: 0, abandoned: 0 },
    routing: { routed_success: 0, routed_failure: 0, quarantined: 0, discarded: 0 },
    collector_groups_failed: 0,
    integrity: { closure: "closed", missing_terminal_outcomes: 0, duplicate_terminal_outcomes: 0, ...integrity },
  };
}

describe("detail level (elspeth-05a240b82a)", () => {
  beforeEach(() => {
    resetStore(usePreferencesStore);
    resetStore(useExecutionStore);
    useSessionStore.setState({ compositionState: null } as never);
  });

  it("keeps the closure verdict visible and collapses the accounting grid by default", () => {
    const { container } = mountProgress({ status: "completed", accounting: accounting({}) });
    expect(screen.getByText("Audit closure: complete — every row is accounted for.")).toBeInTheDocument();
    const detail = screen.getByText("Accounting detail").closest("details") as HTMLElement;
    expect(detail).not.toBeNull();
    expect(detail).not.toHaveAttribute("open");
    expect(within(detail).getByText("Tokens emitted")).toBeInTheDocument();
    expect(within(detail).getByText("Collector groups failed")).toBeInTheDocument();
    expectNoIdentifiersInDefaultDom(container);
  });

  it("shows failed collector groups separately from failed tokens", () => {
    usePreferencesStore.setState({ showAdvanced: true });
    mountProgress({ status: "completed_with_failures", accounting: { ...accounting({}), collector_groups_failed: 1 } });
    const detail = screen.getByText("Accounting detail").closest("details") as HTMLElement;
    expect(within(detail).getByText("Collector groups failed").nextElementSibling).toHaveTextContent("1");
  });

  it("opens the grid when show_advanced is on, and keeps integrity warnings out of the disclosure", () => {
    usePreferencesStore.setState({ showAdvanced: true });
    mountProgress({ status: "completed", accounting: accounting({ closure: "open", missing_terminal_outcomes: 2 }) });
    expect(screen.getByText("Accounting detail").closest("details")).toHaveAttribute("open");
    expect(screen.getByText("Missing terminal").closest("details")).toBeNull();
  });

  it("explains that the quarantine count includes processing discards", () => {
    mountProgress({ status: "completed_with_failures", tokens_quarantined: 3, tokens_failed: 3 });
    expect(screen.getByText("3 tokens quarantined at the source or discarded during processing", { selector: "span" })).toHaveAttribute(
      "title",
      "A source can send a row to a quarantine output. A processing step can discard it instead.",
    );
  });

  it("reports a run error without claiming a row failed or announcing unknown counts", () => {
    mountProgress({
      status: "failed",
      source_rows_processed: null, tokens_succeeded: null, tokens_failed: null,
      tokens_quarantined: null, tokens_routed_success: null, tokens_routed_failure: null,
      recent_errors: [{ node_id: null, row_id: null, message: "Processing stopped." }],
    });
    expect(screen.getByRole("status")).toHaveTextContent(/^Pipeline failed\.$/);
    expect(screen.queryByText("Source rows")).not.toBeInTheDocument();
    expect(screen.queryByText("Tokens failed")).not.toBeInTheDocument();
    expect(screen.getByText("1 recent error — view details")).toBeInTheDocument();
    expect(screen.getByText("Processing stopped.")).toBeInTheDocument();
  });

  it("does not turn multiple reports for the same row into multiple failures", () => {
    mountProgress({
      recent_errors: [
        { node_id: null, row_id: "r-1", message: "First report" },
        { node_id: null, row_id: "r-1", message: "Second report" },
      ],
    });
    expect(screen.queryByText(/rows? failed/i)).not.toBeInTheDocument();
    expect(screen.getByText("2 recent errors — view details")).toBeInTheDocument();
  });

  it("labels discarded tokens separately from source rows", () => {
    const counts = accounting({});
    counts.routing.discarded = 2;
    counts.tokens.failed = 2;
    counts.tokens.succeeded = 2;
    mountProgress({ status: "completed_with_failures", accounting: counts, tokens_failed: 2 });
    expect(screen.getByText("Tokens discarded at a gate or output").nextElementSibling).toHaveTextContent("2");
  });

  it("summarises the recent-errors feed to a count and resolves node ids in the disclosure", () => {
    useSessionStore.setState({ compositionState: makeComposition(2) } as never);
    mountProgress({
      status: "failed",
      tokens_failed: 2,
      recent_errors: [
        { node_id: "select_columns", message: "boom", row_id: "r-1" },
        { node_id: "select_columns", message: "boom again", row_id: "r-2" },
      ],
    });
    const details = screen.getByText("2 recent errors — view details").closest("details") as HTMLElement;
    expect(details).not.toBeNull();
    expect(details).not.toHaveAttribute("open");
    expect(within(details).queryAllByText(/^select_columns$/)).toHaveLength(0);
  });
});
