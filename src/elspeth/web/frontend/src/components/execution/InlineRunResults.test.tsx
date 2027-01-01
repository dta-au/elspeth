import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";

import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { InlineRunResults } from "./InlineRunResults";
import { ProgressView } from "./ProgressView";
import { REQUEST_RUN_EVENT } from "@/lib/composer-events";
import { useExecutionStore } from "@/stores/executionStore";
import { useSessionStore } from "@/stores/sessionStore";
import { useAuthStore } from "@/stores/authStore";
import { usePreferencesStore } from "@/stores/preferencesStore";
import { resetStore } from "@/test/store-helpers";
import {
  EXECUTION_BLOCKED_VALIDATION_READINESS,
  makeValidationResult,
} from "@/test/composerFixtures";
import { _resetNarrativeModeCacheForTesting } from "@/hooks/useNarrativeMode";
import * as apiClient from "@/api/client";
import { TERMINAL_RUN_STATUS_VALUES, type Run, type TerminalRunStatus } from "@/types/index";

vi.mock("@/components/execution/ProgressView", async (importOriginal) => {
  const { ProgressView } = await importOriginal<typeof import("./ProgressView")>();
  return {
    ProgressView: vi.fn(ProgressView),
  };
});

vi.mock("@/components/inspector/RunOutputsPanel", () => ({
  RunOutputsPanel: ({ runId }: { runId: string }) => (
    <div data-testid="run-outputs-stub" data-run-id={runId} />
  ),
}));

vi.mock("@/components/composer/NarrativeResults", () => ({
  NarrativeResults: () => <div data-testid="narrative-results-stub" />,
}));

const productionLoadRuns = useExecutionStore.getState().loadRuns;

/** Every class name any stylesheet in the tree declares a rule for.
 *  Deliberately over-approximating (it scans whole files, not parsed
 *  selectors), so it can only ever be too permissive — a class it reports as
 *  defined might be a false positive, but a class it omits is genuinely
 *  undefined. cwd-relative "src" per the repo idiom: vitest runs from the
 *  frontend root, and styles/tokenReferences.test.ts reads stylesheets the
 *  same way. */
function definedCssClassNames(root = "src"): Set<string> {
  const found = new Set<string>();
  for (const entry of readdirSync(root)) {
    const path = join(root, entry);
    if (statSync(path).isDirectory()) {
      for (const name of definedCssClassNames(path)) found.add(name);
    } else if (entry.endsWith(".css")) {
      const css = readFileSync(path, "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
      for (const selector of css.matchAll(/\.(-?[_a-zA-Z][\w-]*)/g)) {
        found.add(selector[1]);
      }
    }
  }
  return found;
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((promiseResolve, promiseReject) => {
    resolve = promiseResolve;
    reject = promiseReject;
  });
  return { promise, resolve, reject };
}

const COMPLETE_ACCOUNTING = {
  source: { rows_processed: 3, rows_rejected: 0, rows_read: 3 },
  sources: { source: { rows_processed: 3, rows_rejected: 0, rows_read: 3 } },
  tokens: { emitted: 3, terminal: 3, succeeded: 3, failed: 0, structural: 0, pending: 0, abandoned: 0 },
  routing: { routed_success: 0, routed_failure: 0, quarantined: 0, discarded: 0 },
  integrity: { closure: "closed", missing_terminal_outcomes: 0, duplicate_terminal_outcomes: 0 },
};

describe("InlineRunResults", () => {
  beforeEach(() => {
    resetStore(usePreferencesStore);
    _resetNarrativeModeCacheForTesting();
    vi.restoreAllMocks();
    vi.mocked(ProgressView).mockImplementation(() => <div data-testid="progress-view-stub" />);
    // Default: empty catalog so useNarrativeMode resolves to false unless
    // a specific test overrides it. Without these stubs the hook would
    // make a real fetch against the unconfigured test API client.
    vi.spyOn(apiClient, "fetchPluginPolicy").mockResolvedValue({
      data: {
        principal_scope: "local:test-user",
        snapshot_fingerprint: "test-snapshot",
        policy_hash: "test-policy",
        available_plugin_ids: [],
        capability_groups: [],
        selections: [],
        control_modes: [],
      },
      snapshotFingerprint: "test-snapshot",
    });
    vi.spyOn(apiClient, "listTransforms").mockResolvedValue({ data: [], snapshotFingerprint: "test-snapshot" });
    vi.spyOn(apiClient, "listSources").mockResolvedValue({ data: [], snapshotFingerprint: "test-snapshot" });
    vi.spyOn(apiClient, "listSinks").mockResolvedValue({ data: [], snapshotFingerprint: "test-snapshot" });
    useAuthStore.setState({
      token: "test-token",
      user: {
        user_id: "test-user",
        username: "test-user",
        display_name: null,
        email: null,
        groups: [],
      },
      isLoading: false,
    } as never);
    useSessionStore.setState({ compositionState: null } as never);
    useExecutionStore.setState({
      runs: [],
      activeRunId: null,
      progress: null,
      diagnosticsByRunId: {},
      diagnosticsLoadingByRunId: {},
      diagnosticsEvaluatingByRunId: {},
      diagnosticsErrorByRunId: {},
      diagnosticsExplanationByRunId: {},
      diagnosticsWorkingViewByRunId: {},
      validationResult: null,
      pendingFanoutGuard: null,
      pendingFanoutSessionId: null,
      isValidating: false,
      isExecuting: false,
      wsDisconnected: false,
      error: null,
      loadRuns: productionLoadRuns,
    } as never);
    useSessionStore.setState({
      activeSessionId: "sess-1",
    } as never);
  });

  it("renders nothing when there are no runs", () => {
    const { container } = render(<InlineRunResults />);
    expect(container).toBeEmptyDOMElement();
  });

  it("renders the artifact empty state only when explicitly requested", async () => {
    useExecutionStore.setState({
      loadRuns: vi.fn().mockResolvedValue("loaded"),
    } as never);
    render(<InlineRunResults showEmptyState />);

    await waitFor(() => {
      expect(screen.getByText("No runs yet.")).toHaveClass("empty-state");
    });
    // Without runAvailable there is no run affordance — the tutorial shell
    // mounts no REQUEST_RUN_EVENT owner, so a button here would dispatch
    // into a zero-listener surface (elspeth-553a6fb81d).
    expect(
      screen.queryByRole("button", { name: "Run pipeline" }),
    ).not.toBeInTheDocument();
  });

  it("renders the inline Run affordance when runAvailable and routes it through REQUEST_RUN_EVENT", async () => {
    useExecutionStore.setState({
      loadRuns: vi.fn().mockResolvedValue("loaded"),
      // runAvailable only proves the REQUEST_RUN_EVENT owner is MOUNTED; the
      // owner still drops an inadmissible run, so the button additionally
      // requires the readiness fact that owner gates on.
      validationResult: makeValidationResult(),
    } as never);
    const onRequestRun = vi.fn();
    window.addEventListener(REQUEST_RUN_EVENT, onRequestRun);
    render(<InlineRunResults showEmptyState runAvailable />);

    const runButton = await screen.findByRole("button", {
      name: "Run pipeline",
    });
    expect(
      screen.getByText("No runs yet. Run the pipeline to see its results here."),
    ).toBeInTheDocument();

    fireEvent.click(runButton);

    // The dispatch is the whole affordance: gating, egress disclosure, and
    // execute() all stay with the single REQUEST_RUN_EVENT owner
    // (ExecuteButton — see 'routes an external run intent through the
    // egress disclosure' in ExecuteButton.test.tsx).
    expect(onRequestRun).toHaveBeenCalledTimes(1);
    window.removeEventListener(REQUEST_RUN_EVENT, onRequestRun);
  });

  // runAvailable gates the LISTENER, execution_ready gates ADMISSION. The
  // affordance needs both: the REQUEST_RUN_EVENT owner (ExecuteButton)
  // requires `readiness.execution_ready === true` inside canExecute and
  // silently drops the event otherwise, so a button rendered on mount-alone
  // would be a dead control that reports nothing back to the operator.
  it.each([
    ["no validation has run", null],
    [
      "validation ran but execution is blocked",
      makeValidationResult({
        is_valid: false,
        readiness: EXECUTION_BLOCKED_VALIDATION_READINESS,
      }),
    ],
  ])(
    "offers directional copy instead of a dead Run button when %s",
    async (_label, validationResult) => {
      useExecutionStore.setState({
        loadRuns: vi.fn().mockResolvedValue("loaded"),
        validationResult,
      } as never);
      const onRequestRun = vi.fn();
      window.addEventListener(REQUEST_RUN_EVENT, onRequestRun);
      render(<InlineRunResults showEmptyState runAvailable />);

      await waitFor(() => {
        expect(
          screen.getByText(
            "No runs yet. Once validation passes, use Run pipeline to start one.",
          ),
        ).toHaveClass("empty-state");
      });
      // The copy names the control, never a place: there is no "sidebar" in
      // this layout (the run control is in the sticky bottom action bar of
      // this same pane), and a location word re-opens the defect class.
      expect(screen.queryByText(/sidebar|side panel|side rail/i)).toBeNull();
      expect(
        screen.queryByRole("button", { name: "Run pipeline" }),
      ).not.toBeInTheDocument();
      expect(onRequestRun).not.toHaveBeenCalled();
      window.removeEventListener(REQUEST_RUN_EVENT, onRequestRun);
    },
  );

  it("keeps the plain empty state when runAvailable is explicitly false (tutorial shell)", async () => {
    useExecutionStore.setState({
      loadRuns: vi.fn().mockResolvedValue("loaded"),
    } as never);
    render(<InlineRunResults showEmptyState runAvailable={false} />);

    await waitFor(() => {
      expect(screen.getByText("No runs yet.")).toHaveClass("empty-state");
    });
    expect(
      screen.queryByRole("button", { name: "Run pipeline" }),
    ).not.toBeInTheDocument();
  });

  it("shows neutral loading until the current session's empty history settles", async () => {
    const history = deferred<"loaded">();
    useExecutionStore.setState({
      loadRuns: vi.fn().mockReturnValue(history.promise),
    } as never);

    render(<InlineRunResults showEmptyState />);
    expect(screen.getByText("Loading runs…")).toHaveClass("empty-state");
    expect(screen.queryByText("No runs yet.")).not.toBeInTheDocument();

    await act(async () => {
      history.resolve("loaded");
      await history.promise;
    });
    expect(screen.getByText("No runs yet.")).toHaveClass("empty-state");
  });

  // elspeth-0ee1973592. `.artifact-empty` shipped at five call sites in this
  // component while NO stylesheet defined it, so every empty and loading
  // state in the Run panel rendered as a bare UA paragraph. The assertions
  // above are existence tests — they pin the class NAME and would have passed
  // unchanged against the defect. This one reads the CSS corpus from disk
  // (the styles/tokenReferences.test.ts idiom; vitest runs with `css: false`,
  // so a computed-style assertion is impossible in jsdom) and requires every
  // class these states render to be DEFINED somewhere in the barrel.
  it("renders every empty and loading state through classes the stylesheets define", async () => {
    const definedClasses = definedCssClassNames();
    // Guards the parser itself: a regex that matched nothing would make the
    // assertions below vacuous rather than failing.
    expect(definedClasses.has("empty-state")).toBe(true);

    function assertClassesDefined(root: Element | null): void {
      expect(root).not.toBeNull();
      const elements = [root as Element, ...root!.querySelectorAll("[class]")];
      const rendered = new Set(
        elements.flatMap((element) => [...element.classList]),
      );
      expect(rendered.size).toBeGreaterThan(0);
      expect(
        [...rendered].filter((name) => !definedClasses.has(name)),
        "classes rendered by an InlineRunResults empty/loading state that no " +
          "stylesheet defines — render the designed primitive instead of a " +
          "name only the TSX knows about",
      ).toEqual([]);
    }

    // 1. Loading: history request in flight.
    const pending = deferred<"loaded">();
    useExecutionStore.setState({
      loadRuns: vi.fn().mockReturnValue(pending.promise),
    } as never);
    let view = render(<InlineRunResults showEmptyState />);
    expect(screen.getByText("Loading runs…")).toBeInTheDocument();
    assertClassesDefined(view.container.firstElementChild);
    await act(async () => {
      pending.resolve("loaded");
      await pending.promise;
    });
    view.unmount();

    // 2. Unavailable: message plus a Retry action.
    useExecutionStore.setState({
      loadRuns: vi.fn().mockResolvedValue("unavailable"),
    } as never);
    view = render(<InlineRunResults showEmptyState />);
    await screen.findByText("Run history unavailable.");
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
    assertClassesDefined(view.container.firstElementChild);
    view.unmount();

    // 3. Settled with no runs and no run affordance.
    useExecutionStore.setState({
      loadRuns: vi.fn().mockResolvedValue("loaded"),
    } as never);
    view = render(<InlineRunResults showEmptyState />);
    await screen.findByText("No runs yet.");
    assertClassesDefined(view.container.firstElementChild);
    view.unmount();

    // 4. Settled with the inline Run affordance (message plus action).
    useExecutionStore.setState({
      loadRuns: vi.fn().mockResolvedValue("loaded"),
      validationResult: makeValidationResult(),
    } as never);
    view = render(<InlineRunResults showEmptyState runAvailable />);
    await screen.findByRole("button", { name: "Run pipeline" });
    assertClassesDefined(view.container.firstElementChild);
    view.unmount();

    // 5. Settled with directional copy instead of a dead Run button.
    useExecutionStore.setState({
      loadRuns: vi.fn().mockResolvedValue("loaded"),
      validationResult: null,
    } as never);
    view = render(<InlineRunResults showEmptyState runAvailable />);
    await screen.findByText(
      "No runs yet. Once validation passes, use Run pipeline to start one.",
    );
    assertClassesDefined(view.container.firstElementChild);
    view.unmount();
  });

  it("renders loaded history without flashing the empty state", async () => {
    const history = deferred<void>();
    const loadRuns = vi.fn(async () => {
      await history.promise;
      useExecutionStore.setState({
        runs: [
          { id: "run-loaded", session_id: "sess-1", status: "completed" },
        ],
      } as never);
      return "loaded" as const;
    });
    useExecutionStore.setState({ loadRuns } as never);

    render(<InlineRunResults showEmptyState />);
    expect(screen.getByText("Loading runs…")).toBeInTheDocument();

    await act(async () => {
      history.resolve();
      await history.promise;
    });
    await waitFor(() => {
      expect(screen.getByTestId("run-outputs-stub")).toHaveAttribute(
        "data-run-id",
        "run-loaded",
      );
    });
    expect(screen.queryByText("No runs yet.")).not.toBeInTheDocument();
  });

  it("shows a settled run's message after reload, when no progress is attached", async () => {
    const message = "This run was interrupted while reading its input. Its output is missing or incomplete. Run it again.";
    const loadRuns = vi.fn(async () => "loaded" as const);
    useExecutionStore.setState({
      loadRuns,
      activeRunId: null,
      progress: null,
      runs: [
        {
          id: "run-settled",
          session_id: "sess-1",
          status: "cancelled",
          settlement: "stopped_by_system",
          error: message,
        },
      ],
    } as never);

    render(<InlineRunResults />);

    expect(await screen.findByTestId("run-settlement-message")).toHaveTextContent(message);
    expect(screen.queryByTestId("progress-view-stub")).not.toBeInTheDocument();
  });

  it("says that a run's record is damaged and never that the run is running", async () => {
    const message = "This run's record is damaged. An administrator has to repair the record.";
    useExecutionStore.setState({
      loadRuns: vi.fn(async () => "loaded" as const),
      activeRunId: null,
      progress: null,
      runs: [
        {
          id: "run-damaged",
          session_id: "sess-1",
          status: "running",
          accounting: null,
          accounting_corruption: { landscape_run_id: "run-damaged", violations: [message] },
        },
      ],
    } as never);

    render(<InlineRunResults />);

    expect(await screen.findByTestId("run-damaged-message")).toHaveTextContent(message);
    expect(screen.queryByTestId("progress-view-stub")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Hide run results" }));
    expect(screen.getByText("Record damaged")).toBeInTheDocument();
    expect(screen.queryByText(/running/i)).not.toBeInTheDocument();
  });

  it("keeps an ordinary cancelled run without a settlement message after reload", async () => {
    const loadRuns = vi.fn(async () => "loaded" as const);
    useExecutionStore.setState({
      loadRuns,
      activeRunId: null,
      progress: null,
      runs: [
        {
          id: "run-user-cancel",
          session_id: "sess-1",
          status: "cancelled",
          settlement: null,
          error: "raw diagnostic text",
        },
      ],
    } as never);

    render(<InlineRunResults />);

    await waitFor(() => {
      expect(screen.getByTestId("run-outputs-stub")).toHaveAttribute("data-run-id", "run-user-cancel");
    });
    expect(screen.queryByTestId("run-settlement-message")).not.toBeInTheDocument();
    expect(screen.queryByText("raw diagnostic text")).not.toBeInTheDocument();
  });

  it("shows unavailable with Retry when the initial history request fails", async () => {
    vi.spyOn(apiClient, "fetchRuns").mockRejectedValue(new Error("offline"));
    useExecutionStore.setState({ loadRuns: productionLoadRuns } as never);

    render(<InlineRunResults showEmptyState />);
    expect(screen.getByText("Loading runs…")).toBeInTheDocument();

    await waitFor(() => {
      expect(screen.getByText("Run history unavailable.")).toBeInTheDocument();
    });
    expect(screen.getByRole("button", { name: "Retry" })).toBeEnabled();
    expect(screen.queryByText("No runs yet.")).not.toBeInTheDocument();
  });

  it("retries an unavailable history request through loading to empty", async () => {
    const retry = deferred<"loaded">();
    const loadRuns = vi
      .fn()
      .mockResolvedValueOnce("unavailable")
      .mockReturnValueOnce(retry.promise);
    useExecutionStore.setState({ loadRuns } as never);
    const user = userEvent.setup();
    render(<InlineRunResults showEmptyState />);
    expect(
      await screen.findByText("Run history unavailable."),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(screen.getByText("Loading runs…")).toBeInTheDocument();
    expect(loadRuns).toHaveBeenCalledTimes(2);

    await act(async () => {
      retry.resolve("loaded");
      await retry.promise;
    });
    expect(screen.getByText("No runs yet.")).toBeInTheDocument();
  });

  it("does not let a stale session load mark the new session as settled", async () => {
    const first = deferred<"stale">();
    const second = deferred<"loaded">();
    const loadRuns = vi.fn((sessionId: string) =>
      sessionId === "sess-1" ? first.promise : second.promise,
    );
    useExecutionStore.setState({ loadRuns } as never);
    render(<InlineRunResults showEmptyState />);
    expect(screen.getByText("Loading runs…")).toBeInTheDocument();

    act(() => {
      useSessionStore.setState({ activeSessionId: "sess-2" } as never);
    });
    expect(screen.getByText("Loading runs…")).toBeInTheDocument();
    await act(async () => {
      first.resolve("stale");
      await first.promise;
    });
    expect(screen.getByText("Loading runs…")).toBeInTheDocument();
    expect(screen.queryByText("No runs yet.")).not.toBeInTheDocument();

    await act(async () => {
      second.resolve("loaded");
      await second.promise;
    });
    expect(screen.getByText("No runs yet.")).toBeInTheDocument();
  });

  it("continues to render cached runs when a refresh is unavailable", async () => {
    useExecutionStore.setState({
      runs: [
        { id: "run-cached", session_id: "sess-1", status: "completed" },
      ],
      loadRuns: vi.fn().mockResolvedValue("unavailable"),
    } as never);

    render(<InlineRunResults showEmptyState />);

    expect(screen.getByTestId("run-outputs-stub")).toHaveAttribute(
      "data-run-id",
      "run-cached",
    );
    await waitFor(() => {
      expect(screen.queryByText("Loading runs…")).not.toBeInTheDocument();
    });
    expect(
      screen.queryByText("Run history unavailable."),
    ).not.toBeInTheDocument();
  });

  it("keeps the default embedded mode empty when history is unavailable", async () => {
    useExecutionStore.setState({
      loadRuns: vi.fn().mockResolvedValue("unavailable"),
    } as never);
    const { container } = render(<InlineRunResults />);

    await waitFor(() => {
      expect(useExecutionStore.getState().loadRuns).toHaveBeenCalled();
    });
    expect(container).toBeEmptyDOMElement();
  });

  it("renders ProgressView for an active running run", () => {
    useExecutionStore.setState({
      activeRunId: "run-A",
      progress: {
        status: "running",
      } as never,
      runs: [{ id: "run-A", status: "running" } as never],
    } as never);
    render(<InlineRunResults />);
    expect(screen.getByTestId("progress-view-stub")).toBeInTheDocument();
  });

  it("renders RunOutputsPanel for a terminal active run", () => {
    useExecutionStore.setState({
      activeRunId: "run-B",
      progress: {
        status: "completed",
      } as never,
      runs: [{ id: "run-B", status: "completed" } as never],
    } as never);
    render(<InlineRunResults />);
    expect(screen.getByTestId("run-outputs-stub")).toHaveAttribute(
      "data-run-id",
      "run-B",
    );
  });

  const headlines = {
    completed: "Pipeline completed.",
    completed_with_failures: "Pipeline completed with failures.",
    failed: "Pipeline failed.",
    cancelled: "Pipeline execution was cancelled.",
    empty: "Pipeline completed — no rows processed.",
  } satisfies Record<TerminalRunStatus, string>;

  function finishedRun(status: TerminalRunStatus, failed: number, rejected: number): Run {
    const succeeded = status === "empty" || status === "failed" ? 0 : 1;
    const processed = succeeded + failed;
    const source = { rows_processed: processed, rows_rejected: rejected, rows_read: processed + rejected };
    return {
      id: "run-final", session_id: "sess-1", status, composition_version: 1,
      started_at: "2026-05-24T08:00:00Z", finished_at: "2026-05-24T08:01:00Z",
      error: status === "failed" ? "Processing stopped." : null,
      accounting: {
        source, sources: { source },
        tokens: { emitted: processed, terminal: processed, succeeded, failed, structural: 0, pending: 0, abandoned: 0 },
        routing: { routed_success: 0, routed_failure: failed, quarantined: 0, discarded: 0 },
        collector_groups_failed: status === "completed_with_failures" && failed === 0 ? 1 : 0,
        integrity: { closure: "closed", missing_terminal_outcomes: 0, duplicate_terminal_outcomes: 0 },
      },
      discard_summary: rejected ? {
        total: rejected, validation_errors: rejected, transform_errors: 0, gate_errors: 0, sink_discards: 0,
        stages: [{ stage: "source_validation", node_id: "orders", count: rejected }],
      } : null,
    };
  }

  for (const status of TERMINAL_RUN_STATUS_VALUES) {
    // Completed and empty runs cannot have failed tokens. A collector
    // group can fail even when all individual tokens succeeded.
    for (const failed of status === "completed" || status === "empty" ? [0] : [0, 2]) {
      it.each([0, 1])(`leads with ${status} for ${failed} failed tokens and %i rejected rows`, async (rejected) => {
        useExecutionStore.setState({
          runs: [finishedRun(status, failed, rejected)],
          loadRuns: vi.fn().mockResolvedValue("loaded"),
        });
        vi.spyOn(apiClient, "fetchRunDiagnostics").mockRejectedValue(new Error("Unavailable"));
        await act(async () => { render(<InlineRunResults />); });
        const message = screen.getByRole(rejected ? "alert" : "status");
        expect(message.textContent?.slice(0, headlines[status].length)).toBe(headlines[status]);
        if (rejected) {
          expect(message).toHaveTextContent("1 row discarded at source validation");
        } else {
          expect(message).not.toHaveTextContent(/discard/i);
        }
      });
    }
  }

  it.each(["expanded", "collapsed", "late discards"])(
    "announces the failure in one place with %s results",
    async (mode) => {
      vi.mocked(ProgressView).mockReset();
      const run = finishedRun("failed", 1, 0);
      if (!run.accounting) throw new Error("Expected accounting");
      run.accounting.routing.routed_failure = 0;
      run.accounting.routing.discarded = 1;
      const progress = {
        status: "running" as const, source_rows_processed: 1, tokens_succeeded: 0, tokens_failed: 0,
        tokens_quarantined: 0, tokens_routed_success: 0, tokens_routed_failure: 0,
        accounting: null, recent_errors: [],
      };
      useExecutionStore.setState({
        activeRunId: run.id, progress, runs: [{ ...run, status: "running", accounting: null, error: null }],
        loadRuns: vi.fn().mockResolvedValue("loaded"),
      });
      await act(async () => { render(<InlineRunResults />); });
      const region = screen.getByRole("status");
      if (mode === "collapsed") {
        fireEvent.click(screen.getByRole("button", { name: "Hide run results" }));
        expect(screen.getByRole("status")).toBe(region);
        expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
      }
      const discarded = {
        ...run,
        discard_summary: { total: 1, validation_errors: 0, gate_errors: 1, sink_discards: 0, transform_errors: 0 },
      };
      const finalProgress = { ...progress, status: "failed" as const, tokens_failed: 1, accounting: run.accounting };
      await act(async () => {
        useExecutionStore.setState({
          progress: mode === "late discards" ? {
            status: "failed", accounting: null, recent_errors: [],
            source_rows_processed: null, tokens_succeeded: null, tokens_failed: null,
            tokens_quarantined: null, tokens_routed_success: null, tokens_routed_failure: null,
          } : finalProgress,
          runs: [mode === "late discards" ? { ...run, accounting: null } : discarded],
        });
      });
      if (mode === "expanded") {
        expect(screen.getByRole("alert")).toHaveTextContent(/^Pipeline failed\./);
        expect(screen.getByText("Pipeline failed.", { selector: "strong" })).not.toHaveAttribute("aria-hidden");
        expect(screen.getByRole("status")).toBe(region);
        expect(region).toBeEmptyDOMElement();
      } else {
        expect(screen.getByRole("status")).toBe(region);
        expect(region).toHaveTextContent(/^Pipeline failed/);
        if (mode === "collapsed") {
          expect(screen.queryByRole("alert")).not.toBeInTheDocument();
          expect(screen.getByText("Failed · 1 row · 0 succeeded · 1 failed · 1 discarded")).not.toHaveAttribute("role");
        } else {
          act(() => useExecutionStore.setState({ runs: [discarded], progress: finalProgress }));
          expect(screen.getByRole("alert")).toHaveTextContent(/^Pipeline failed\./);
          expect(screen.getByText("Pipeline failed.", { selector: "strong" })).toHaveAttribute("aria-hidden", "true");
          expect(region).toHaveTextContent(/^Pipeline failed\.$/);
        }
      }
    },
  );

  it("reports the failure before every discard stage, including repeated stages", async () => {
    const run = finishedRun("failed", 4, 2);
    if (!run.accounting) throw new Error("Expected accounting");
    run.accounting.routing.routed_failure = 0;
    run.accounting.routing.discarded = 3;
    run.accounting.routing.quarantined = 1;
    run.discard_summary = {
      total: 6, validation_errors: 2, transform_errors: 1, gate_errors: 2, sink_discards: 1,
      stages: [
        { stage: "source_validation", node_id: "orders", count: 1 },
        { stage: "source_validation", node_id: "returns", count: 1 },
        { stage: "gate_evaluation", node_id: "threshold", count: 2 },
        { stage: "sink_discard", node_id: "report", count: 1 },
        { stage: "transform_validation", node_id: "clean", count: 1, reason: "missing_field",
          reason_text: "A required field was missing.", rows: [] },
      ],
    };
    useExecutionStore.setState({ runs: [run], loadRuns: vi.fn().mockResolvedValue("loaded") });
    vi.spyOn(apiClient, "fetchRunDiagnostics").mockRejectedValue(new Error("Unavailable"));
    await act(async () => { render(<InlineRunResults />); });
    const warning = screen.getByRole("alert");
    expect(warning).toHaveTextContent(/^Pipeline failed\./);
    expect(warning).not.toHaveTextContent(/completed/i);
    expect(warning).toHaveTextContent("1 row discarded at source validation (orders)");
    expect(warning).toHaveTextContent("1 row discarded at source validation (returns)");
    expect(warning).toHaveTextContent("2 discarded at a gate (threshold).");
    expect(warning).toHaveTextContent("1 discarded at an output (report).");
    expect(warning).toHaveTextContent("An output refused these. See the run diagnostics for the reason.");
    expect(warning).not.toHaveTextContent("The output could not be written");
    expect(warning).toHaveTextContent("1 discarded during processing.");
    expect(warning).toHaveTextContent("1 at clean — A required field was missing.");
    expect(warning).not.toHaveTextContent(/\btokens?\b/i);
    expect(warning).toHaveTextContent("A required field was missing.");
  });

  // Run-list figures from three type_coerce runs. The processing failures
  // count towards quarantined, while the gate failure counts towards discarded.
  function processingRun(succeeded: number, step: number, gate: number, rejected: number): Run {
    const run = finishedRun("completed_with_failures", step + gate, rejected);
    const processed = succeeded + step + gate;
    const source = { rows_processed: processed, rows_rejected: rejected, rows_read: processed + rejected };
    if (!run.accounting) throw new Error("Expected accounting");
    run.accounting.source = source;
    run.accounting.sources = { rows: source };
    run.accounting.tokens = { ...run.accounting.tokens, emitted: processed, terminal: processed, succeeded };
    run.accounting.routing = { routed_success: gate ? succeeded : 0, routed_failure: 0, discarded: gate, quarantined: step };
    run.discard_summary = {
      total: rejected + step + gate, validation_errors: rejected, gate_errors: gate, transform_errors: step, sink_discards: 0,
    };
    return run;
  }

  it.each([
    [processingRun(2, 1, 0, 0), "3 rows · 2 succeeded · 1 failed · 1 discarded"],
    [processingRun(0, 2, 0, 0), "2 rows · 0 succeeded · 2 failed · 2 discarded"],
    [processingRun(6, 2, 1, 1), "9 rows · 6 succeeded · 3 failed · 1 row discarded at the source · 3 discarded later"],
  ] as const)("includes processing discards in collapsed results %#", async (run, expected) => {
    useExecutionStore.setState({ runs: [run], loadRuns: vi.fn().mockResolvedValue("loaded") });
    vi.spyOn(apiClient, "fetchRunDiagnostics").mockRejectedValue(new Error("Unavailable"));
    await act(async () => { render(<InlineRunResults />); });
    expect(screen.getByRole("alert")).toHaveTextContent(`${run.discard_summary?.transform_errors} discarded during processing.`);
    fireEvent.click(screen.getByRole("button", { name: "Hide run results" }));
    expect(screen.getByText(`Completed with failures · ${expected}`)).not.toHaveAttribute("role");
  });

  it("limits the warning to known categories while stage details are unavailable", async () => {
    const run = processingRun(6, 2, 1, 1);
    run.discard_summary = null;
    useExecutionStore.setState({ runs: [run], loadRuns: vi.fn().mockResolvedValue("loaded") });
    await act(async () => { render(<InlineRunResults />); });
    const warning = screen.getByRole("alert");
    expect(warning).toHaveTextContent(/^Pipeline completed with failures\./);
    expect(warning).toHaveTextContent("1 row rejected at the source.");
    expect(warning).toHaveTextContent("1 discarded at a gate or an output.");
    expect(warning).not.toHaveTextContent(/\d+ rows? discarded|\d+ discarded\./);
    fireEvent.click(screen.getByRole("button", { name: "Hide run results" }));
    expect(screen.getByText(
      "Completed with failures · 9 rows · 6 succeeded · 3 failed",
    )).not.toHaveAttribute("role");
  });

  it("keeps source and later discards distinct when only the discard summary is available", async () => {
    const run = finishedRun("failed", 2, 1);
    run.accounting = null;
    run.discard_summary = {
      total: 3, validation_errors: 1, gate_errors: 2, transform_errors: 0, sink_discards: 0,
    };
    useExecutionStore.setState({ runs: [run], loadRuns: vi.fn().mockResolvedValue("loaded") });
    vi.spyOn(apiClient, "fetchRunDiagnostics").mockRejectedValue(new Error("Unavailable"));
    await act(async () => { render(<InlineRunResults />); });
    fireEvent.click(screen.getByRole("button", { name: "Hide run results" }));
    expect(screen.getByText("Failed · 1 row discarded at the source · 2 discarded later")).toBeInTheDocument();
  });

  it.each(["loading", "empty", "error"])("describes %s rejection diagnostics", async (state) => {
    const run = finishedRun("failed", 0, 1);
    const request = deferred<Awaited<ReturnType<typeof apiClient.fetchRunDiagnostics>>>();
    vi.spyOn(apiClient, "fetchRunDiagnostics").mockReturnValue(request.promise);
    useExecutionStore.setState({ runs: [run], loadRuns: vi.fn().mockResolvedValue("loaded") });
    await act(async () => { render(<InlineRunResults />); });
    const warning = screen.getByRole("alert");
    const loading = "Loading recorded rejection reasons…";
    const pointer = "See run diagnostics for the recorded rejection reasons.";
    if (state === "loading") {
      expect(warning).toHaveTextContent(loading);
      expect(warning).not.toHaveTextContent(pointer);
      return;
    }
    await act(async () => {
      if (state === "error") request.reject(new Error("Unavailable"));
      else request.resolve({
        run_id: run.id, landscape_run_id: "landscape-final", run_status: run.status, cancel_requested: false,
        summary: {
          token_count: 0, preview_limit: 50, preview_truncated: false, discard_count: 0,
          state_counts: {}, operation_counts: {}, latest_activity_at: null,
        },
        tokens: [], operations: [], artifacts: [], discards: [], failure_detail: null,
      });
    });
    expect(warning).not.toHaveTextContent(loading);
    expect(warning).toHaveTextContent(pointer);
  });

  it("warns when an empty run discarded source-validation rows", async () => {
    // Source-validation discards have no token trail, so the banner fetches
    // the recorded reasons from the diagnostics discards section
    // (elspeth-43f52d69a4) instead of pointing at a page that used to hold
    // nothing for this stage.
    vi.spyOn(apiClient, "fetchRunDiagnostics").mockResolvedValue({
      run_id: "run-empty",
      landscape_run_id: "run-empty",
      run_status: "empty",
      cancel_requested: false,
      summary: {
        token_count: 0,
        preview_limit: 50,
        preview_truncated: false,
        discard_count: 2,
        state_counts: {},
        operation_counts: {},
        latest_activity_at: null,
      },
      tokens: [],
      operations: [],
      artifacts: [],
      discards: [
        {
          stage: "source_validation",
          node_id: "source_csv_upload",
          schema_mode: "fixed",
          error:
            "1 validation error: amount: Input should be a valid integer [int_parsing]",
          created_at: "2026-05-24T08:00:00.500Z",
        },
        {
          stage: "source_validation",
          node_id: "source_csv_upload",
          schema_mode: "fixed",
          error:
            "1 validation error: amount: Input should be a valid integer [int_parsing]",
          created_at: "2026-05-24T08:00:00.600Z",
        },
      ],
      failure_detail: null,
    });
    useExecutionStore.setState({
      activeRunId: null,
      progress: null,
      runs: [
        {
          id: "run-empty",
          session_id: "sess-1",
          status: "empty",
          discard_summary: {
            total: 2,
            validation_errors: 2,
            transform_errors: 0,
            gate_errors: 0,
            sink_discards: 0,
            stages: [
              {
                stage: "source_validation",
                node_id: "source_csv_upload",
                count: 2,
              },
            ],
          },
        } as never,
      ],
    } as never);

    render(<InlineRunResults />);

    const warning = screen.getByRole("alert");
    expect(warning).toHaveTextContent(/2 rows discarded at source validation/i);
    expect(warning).toHaveTextContent(/source_csv_upload/i);
    expect(warning).toHaveTextContent(/^Pipeline completed — no rows processed\./);
    // The recorded (already-scrubbed) reason renders once the diagnostics
    // fetch resolves; identical reasons collapse to one entry.
    await waitFor(() => {
      expect(screen.getByRole("alert")).toHaveTextContent(/recorded rejection reason:/i);
    });
    expect(screen.getByRole("alert")).toHaveTextContent(/int_parsing/);
  });

  it.each([2, 0])("shows unreadable failure details without a row list for %i discards", (count) => {
    useExecutionStore.setState({
      activeRunId: null,
      progress: null,
      runs: [
        {
          id: "run-unreadable",
          session_id: "sess-1",
          status: "completed_with_failures",
          discard_summary: {
            total: count,
            validation_errors: 0,
            transform_errors: count,
            gate_errors: 0,
            sink_discards: 0,
            transform_details_error: {
              error_type: "AuditIntegrityError",
              message: "Invalid transform failure details in the audit record.",
            },
            stages: [],
          },
        } as never,
      ],
    });

    render(<InlineRunResults />);

    const warning = screen.getByRole("alert");
    if (count) {
      expect(warning).toHaveTextContent("2 discarded during processing.");
    } else {
      expect(warning).not.toHaveTextContent("discarded");
    }
    expect(warning).toHaveTextContent("Failure details could not be read.");
    expect(warning).toHaveTextContent("Invalid transform failure details in the audit record.");
    expect(warning).not.toHaveTextContent(/showing|source row index/i);
    expect(warning.querySelector("ul")).toBeNull();
  });

  it("names the transform node, source position and recorded reason", () => {
    useExecutionStore.setState({
      activeRunId: null,
      progress: null,
      runs: [
        {
          id: "run-transform-discard",
          session_id: "sess-1",
          status: "completed_with_failures",
          discard_summary: {
            total: 1,
            validation_errors: 0,
            transform_errors: 1,
            gate_errors: 0,
            sink_discards: 0,
            stages: [
              {
                stage: "transform_validation",
                node_id: "normalize_url",
                count: 1,
                reason: "validation_failed",
                reason_text: "The row failed validation.",
                rows: [{ row_id: "row-a", source_row_index: 17, token_id: "token-a" }],
              },
            ],
          },
        } as never,
      ],
    } as never);

    render(<InlineRunResults />);

    const warning = screen.getByRole("alert");
    expect(warning).toHaveTextContent("1 discarded during processing.");
    expect(warning).toHaveTextContent(/normalize_url/i);
    expect(warning).toHaveTextContent("The row failed validation.");
    expect(warning).toHaveTextContent("Source row index 17");
    expect(warning).toHaveTextContent("row-a");
  });

  it("explains a shutdown alongside another reason and bounds positions across the run", () => {
    useExecutionStore.setState({
      runs: [
        {
          id: "run-stopped",
          session_id: "sess-1",
          status: "completed_with_failures",
          discard_summary: {
            total: 9,
            validation_errors: 0,
            transform_errors: 9,
            gate_errors: 0,
            sink_discards: 0,
            stages: [
              {
                stage: "transform_validation",
                node_id: "clean",
                count: 8,
                reason: "missing_field",
                reason_text: "A required field was missing.",
                rows: [1, 2, 3, 4, 5].map((index) => ({
                  row_id: `row-${index}`,
                  token_id: `token-${index}`,
                  source_row_index: index,
                })),
              },
              {
                stage: "transform_validation",
                node_id: "next_step",
                count: 1,
                reason: "cancelled_after_partial_work",
                reason_text: "Stopped during shutdown after an earlier step ran. The row was not retried to avoid repeating that step.",
                rows: [{ row_id: "row-cut", source_row_index: 0, token_id: "token-cut" }],
              },
            ],
          },
        } as never,
      ],
    });

    render(<InlineRunResults />);

    const warning = screen.getByRole("alert");
    expect(warning).toHaveTextContent("9 discarded during processing.");
    expect(warning).toHaveTextContent("Stopped during shutdown after an earlier step ran");
    expect(warning).toHaveTextContent("not retried");
    expect(warning).not.toHaveTextContent(/transform validation|common causes/i);
    expect(warning).toHaveTextContent("A required field was missing.");
    expect(warning).toHaveTextContent("Showing 5 of 9");
    const rows = screen.getAllByRole("listitem");
    expect(rows).toHaveLength(5);
    expect(rows[0]).toHaveTextContent("Source row index 0 (row-cut) at next_step");
    expect(rows[0]).toHaveTextContent("not retried");
    expect(rows[4]).toHaveTextContent("Source row index 4");
    expect(warning).not.toHaveTextContent("row-5");
  });

  it("warns with the gate node when expression evaluation discards rows", () => {
    useExecutionStore.setState({
      activeRunId: null,
      progress: null,
      runs: [
        {
          id: "run-gate-error-discard",
          session_id: "sess-1",
          status: "completed_with_failures",
          discard_summary: {
            total: 1,
            validation_errors: 0,
            transform_errors: 0,
            gate_errors: 1,
            sink_discards: 0,
            stages: [
              {
                stage: "gate_evaluation",
                node_id: "threshold",
                count: 1,
              },
            ],
          },
        } as never,
      ],
    } as never);

    render(<InlineRunResults />);

    const warning = screen.getByRole("alert");
    expect(warning).toHaveTextContent(/1 discarded at a gate/i);
    expect(warning).toHaveTextContent(/threshold/i);
    expect(warning).toHaveTextContent("A gate could not evaluate its condition for these. See the run diagnostics for the reason.");
    expect(warning).not.toHaveTextContent(/incompatible runtime types/i);
  });

  it("does not warn for an empty run with zero discard rows", () => {
    useExecutionStore.setState({
      activeRunId: null,
      progress: null,
      runs: [
        {
          id: "run-empty-clean",
          session_id: "sess-1",
          status: "empty",
          discard_summary: null,
        } as never,
      ],
    } as never);

    render(<InlineRunResults />);

    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.getByTestId("run-outputs-stub")).toHaveAttribute(
      "data-run-id",
      "run-empty-clean",
    );
  });

  it("keeps terminal active run status visible", () => {
    useExecutionStore.setState({
      activeRunId: "run-failed",
      progress: {
        status: "failed",
        recent_errors: [{ message: "boom", node_id: "llm", row_id: null }],
      } as never,
      runs: [],
    } as never);

    render(<InlineRunResults />);

    expect(screen.getByTestId("progress-view-stub")).toBeInTheDocument();
    expect(screen.getByTestId("run-outputs-stub")).toHaveAttribute(
      "data-run-id",
      "run-failed",
    );
  });

  it("renders RunOutputsPanel for the most recent terminal run when there is no active run", () => {
    useExecutionStore.setState({
      activeRunId: null,
      progress: null,
      runs: [
        { id: "run-latest", status: "completed" } as never,
        { id: "run-older", status: "failed" } as never,
      ],
    } as never);
    render(<InlineRunResults />);
    expect(screen.getByTestId("run-outputs-stub")).toHaveAttribute(
      "data-run-id",
      "run-latest",
    );
  });

  it("exposes a runs drawer button when historical runs exist", () => {
    useExecutionStore.setState({
      activeRunId: null,
      runs: [
        { id: "run-old-1", status: "completed" } as never,
        { id: "run-old-2", status: "completed" } as never,
      ],
    } as never);
    render(<InlineRunResults />);
    expect(
      screen.getByRole("button", { name: /runs \(2\)/i }),
    ).toBeInTheDocument();
  });

  it("includes the current terminal run in the runs drawer when other runs exist", async () => {
    usePreferencesStore.setState({ showAdvanced: true });
    useExecutionStore.setState({
      activeRunId: "run-done",
      progress: {
        status: "completed",
      } as never,
      runs: [
        { id: "run-done", session_id: "sess-1", status: "completed" } as never,
        { id: "run-failed", session_id: "sess-1", status: "failed" } as never,
      ],
    } as never);
    const user = userEvent.setup();

    render(<InlineRunResults />);
    expect(screen.getByTestId("run-outputs-stub")).toHaveAttribute(
      "data-run-id",
      "run-done",
    );
    await user.click(screen.getByRole("button", { name: /runs \(2\)/i }));

    expect(screen.getByText("run-done")).toBeInTheDocument();
    expect(screen.getByText("run-failed")).toBeInTheDocument();
  });

  it("does not count an in-flight run as a past run", () => {
    useExecutionStore.setState({
      activeRunId: "run-A",
      progress: {
        status: "running",
      } as never,
      runs: [{ id: "run-A", session_id: "sess-1", status: "running" } as never],
    } as never);
    render(<InlineRunResults />);
    expect(screen.getByTestId("progress-view-stub")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /past runs/i }),
    ).not.toBeInTheDocument();
  });

  // elspeth-90db33baac: an unattached live run (no activeRunId/WebSocket in
  // this tab — reload race, or a run started from another tab) must reach the
  // drawer, where the REST-backed Cancel works without in-memory state.
  it("routes an unattached live run into the past-runs drawer so it stays cancellable", async () => {
    usePreferencesStore.setState({ showAdvanced: true });
    useExecutionStore.setState({
      activeRunId: null,
      progress: null,
      runs: [
        { id: "run-orphan", session_id: "sess-1", status: "running" } as never,
      ],
    } as never);
    const user = userEvent.setup();

    render(<InlineRunResults />);
    await user.click(screen.getByRole("button", { name: /runs \(1\)/i }));

    expect(screen.getByText("run-orphan")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /^Cancel Run 1 · /i }),
    ).toBeInTheDocument();
  });

  it("shows only terminal runs in the past-runs drawer while another run is active", async () => {
    usePreferencesStore.setState({ showAdvanced: true });
    useExecutionStore.setState({
      activeRunId: "run-active",
      progress: {
        status: "running",
      } as never,
      runs: [
        { id: "run-active", session_id: "sess-1", status: "running" } as never,
        { id: "run-old-1", session_id: "sess-1", status: "completed" } as never,
      ],
    } as never);
    const user = userEvent.setup();

    render(<InlineRunResults />);
    await user.click(screen.getByRole("button", { name: /runs \(1\)/i }));

    expect(screen.getByText("run-old-1")).toBeInTheDocument();
    expect(screen.queryByText("run-active")).not.toBeInTheDocument();
  });

  it.each(["completed_with_failures", "failed"])(
    "says which source of a %s run was not read to its end",
    (status) => {
      const sentence =
        "source 'orders' was not read to its end: the quoted field in the record that starts at line 12 is never closed. Reading stopped there; the rest was not read.";
      useExecutionStore.setState({
        activeRunId: null,
        progress: null,
        runs: [
          {
            id: "run-cut-short",
            session_id: "sess-1",
            status,
            accounting: { ...COMPLETE_ACCOUNTING, sources_cut_short: [sentence] },
          } as never,
        ],
      } as never);

      render(<InlineRunResults />);

      expect(screen.getByRole("alert")).toHaveTextContent(
        `Not all of the input was read.S${sentence.slice(1)}`,
      );
    },
  );

  it("says nothing about unread input when every source was read to its end", () => {
    useExecutionStore.setState({
      activeRunId: null,
      progress: null,
      runs: [
        {
          id: "run-whole",
          session_id: "sess-1",
          status: "completed",
          accounting: { ...COMPLETE_ACCOUNTING, sources_cut_short: [] },
        } as never,
      ],
    } as never);

    render(<InlineRunResults />);

    expect(screen.queryByTestId("run-sources-cut-short")).not.toBeInTheDocument();
    expect(screen.queryByText("Resume notice from Landscape")).not.toBeInTheDocument();
  });

  it("shows the notice while a resumed run is working", () => {
    useExecutionStore.setState({
      activeRunId: "r1",
      activeRunSessionId: "sess-1",
      runs: [{ id: "r1", session_id: "sess-1", status: "running", resume_notice: "Resume notice from Landscape" } as never],
    });
    render(<InlineRunResults />);
    expect(screen.getByText("Resume notice from Landscape")).toBeVisible();
  });

  it("collapses run results behind a compact retained summary", async () => {
    useExecutionStore.setState({
      activeRunId: null,
      progress: null,
      runs: [
        {
          id: "run-latest",
          session_id: "sess-1",
          status: "completed",
          accounting: {
            source: { rows_processed: 3, rows_rejected: 0, rows_read: 3 },
            sources: { source: { rows_processed: 3, rows_rejected: 0, rows_read: 3 } },
            tokens: {
              emitted: 3,
              terminal: 3,
              succeeded: 3,
              failed: 0,
              structural: 0,
              pending: 0,
              abandoned: 0,
            },
            routing: {
              routed_success: 0,
              routed_failure: 0,
              quarantined: 0,
              discarded: 0,
            },
            integrity: {
              closure: "closed",
              missing_terminal_outcomes: 0,
              duplicate_terminal_outcomes: 0,
            },
          },
        } as never,
      ],
    } as never);
    const user = userEvent.setup();

    render(<InlineRunResults />);
    expect(screen.getByTestId("run-outputs-stub")).toBeInTheDocument();

    await user.click(
      screen.getByRole("button", { name: /hide run results/i }),
    );

    expect(screen.queryByTestId("run-outputs-stub")).not.toBeInTheDocument();
    expect(screen.getByText(/Completed/i)).toBeInTheDocument();
    expect(screen.getByText(/3 rows/i)).toBeInTheDocument();
    expect(screen.getByText("Completed · 3 rows · 3 succeeded · 0 failed")).toBeInTheDocument();

    await user.click(
      screen.getByRole("button", { name: /show run results/i }),
    );
    expect(screen.getByTestId("run-outputs-stub")).toBeInTheDocument();
  });

  it("opens and closes the runs drawer", async () => {
    usePreferencesStore.setState({ showAdvanced: true });
    useExecutionStore.setState({
      activeRunId: null,
      runs: [
        { id: "run-latest", session_id: "sess-1", status: "completed" } as never,
        { id: "run-old-1", session_id: "sess-1", status: "completed" } as never,
      ],
    } as never);
    const user = userEvent.setup();

    render(<InlineRunResults />);
    await user.click(screen.getByRole("button", { name: /runs/i }));

    expect(screen.getByRole("dialog", { name: /pipeline runs/i })).toBeInTheDocument();
    expect(screen.getByText("run-latest")).toBeInTheDocument();
    expect(screen.getByText("run-old-1")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /close runs/i }));
    expect(
      screen.queryByRole("dialog", { name: /pipeline runs/i }),
    ).not.toBeInTheDocument();
  });

  it("hides the runs drawer button when no runs exist", () => {
    useExecutionStore.setState({
      activeRunId: null,
      runs: [],
    } as never);
    render(<InlineRunResults />);
    expect(
      screen.queryByRole("button", { name: /runs/i }),
    ).not.toBeInTheDocument();
  });

  it("shows live progress while the active run row is still loading", () => {
    useExecutionStore.setState({
      activeRunId: "run-ghost",
      progress: {
        status: "running",
      } as never,
      runs: [],
    } as never);
    render(<InlineRunResults />);
    expect(screen.getByTestId("progress-view-stub")).toBeInTheDocument();
  });

  it("loads the active session's runs when mounted", async () => {
    const loadRuns = vi.fn().mockResolvedValue("loaded");
    useExecutionStore.setState({ loadRuns } as never);

    render(<InlineRunResults />);

    await waitFor(() => {
      expect(loadRuns).toHaveBeenCalledWith("sess-1");
    });
  });

  it("stops polling run history when its owner unmounts", async () => {
    vi.useFakeTimers();
    const loadRuns = vi.fn().mockResolvedValue("loaded");
    useExecutionStore.setState({
      loadRuns,
      runs: [
        { id: "run-live", session_id: "sess-1", status: "running" } as never,
      ],
    } as never);
    const view = render(<InlineRunResults />);

    await act(async () => Promise.resolve());
    expect(loadRuns).toHaveBeenCalledTimes(1);
    act(() => vi.advanceTimersByTime(3000));
    expect(loadRuns).toHaveBeenCalledTimes(2);

    view.unmount();
    act(() => vi.advanceTimersByTime(6000));
    expect(loadRuns).toHaveBeenCalledTimes(2);
    vi.useRealTimers();
  });

  // ==========================================================================
  // Phase 6B Task 7 — narrative-mode XOR dispatch (plan 19b:359, 19b:365).
  //
  // When a composition contains a plugin tagged "narrative-summary" in the
  // catalog, the terminal-run output slot must render <NarrativeResults />
  // *rather than* the existing tabular <RunOutputsPanel />. The two are
  // mutually exclusive at the composition level — XOR, not stacked.
  // ==========================================================================

  it("renders NarrativeResults instead of RunOutputsPanel when a composition plugin has the narrative-summary tag (plan 19b:359, 19b:365)", async () => {
    vi.spyOn(apiClient, "listTransforms").mockResolvedValue({
      data: [{ name: "batch_classifier_metrics", capability_tags: ["narrative-summary"] } as any],
      snapshotFingerprint: "test-snapshot",
    });
    useSessionStore.setState({
      compositionState: {
        sources: {},
        nodes: [
          {
            id: "n1",
            node_type: "transform",
            plugin: "batch_classifier_metrics",
            input: "src",
            on_success: null,
            on_error: null,
            options: {},
          },
        ],
        edges: [],
        outputs: [],
        metadata: { name: "demo", description: "" },
        version: 1,
      },
    } as never);
    useExecutionStore.setState({
      activeRunId: "run-narr",
      progress: { status: "completed" } as never,
      runs: [{ id: "run-narr", status: "completed" } as never],
    } as never);

    render(<InlineRunResults />);

    // NarrativeResults must render…
    await waitFor(() => {
      expect(screen.getByTestId("narrative-results-stub")).toBeInTheDocument();
    });
    // …and the tabular RunOutputsPanel must NOT (XOR, not stacked).
    expect(screen.queryByTestId("run-outputs-stub")).not.toBeInTheDocument();
  });

  it("renders RunOutputsPanel and not NarrativeResults when no composition plugin carries the narrative-summary tag", async () => {
    vi.spyOn(apiClient, "listTransforms").mockResolvedValue({
      data: [{ name: "passthrough", capability_tags: [] } as any],
      snapshotFingerprint: "test-snapshot",
    });
    useSessionStore.setState({
      compositionState: {
        sources: {},
        nodes: [
          {
            id: "n1",
            node_type: "transform",
            plugin: "passthrough",
            input: "src",
            on_success: null,
            on_error: null,
            options: {},
          },
        ],
        edges: [],
        outputs: [],
        metadata: { name: "demo", description: "" },
        version: 1,
      },
    } as never);
    useExecutionStore.setState({
      activeRunId: "run-tabular",
      progress: { status: "completed" } as never,
      runs: [{ id: "run-tabular", status: "completed" } as never],
    } as never);

    render(<InlineRunResults />);

    // Tabular RunOutputsPanel must render…
    await waitFor(() => {
      expect(screen.getByTestId("run-outputs-stub")).toHaveAttribute(
        "data-run-id",
        "run-tabular",
      );
    });
    // …and NarrativeResults must NOT.
    expect(screen.queryByTestId("narrative-results-stub")).not.toBeInTheDocument();
  });
});
