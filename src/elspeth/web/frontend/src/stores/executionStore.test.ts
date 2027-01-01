import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { createElement } from "react";
import { act, render, screen } from "@testing-library/react";
import { ProgressView } from "@/components/execution/ProgressView";
import keyed from "@/test/fixtures/keyed-execution.json";
import { useExecutionStore } from "./executionStore";
import { authenticateComposerCustody, purgeComposerCustody } from "./composerOperationCustody";
import { useInterpretationEventsStore } from "./interpretationEventsStore";
import { useSessionStore } from "./sessionStore";
import { connectToRun } from "@/api/websocket";
import { advanceAuthGeneration } from "@/api/authSession";
import {
  EXECUTION_BLOCKED_VALIDATION_READINESS,
  makeValidationResult,
} from "@/test/composerFixtures";
import { resetStore } from "@/test/store-helpers";
import type {
  Run,
  RunAccounting,
  RunDiagnostics,
  RunDiagnosticsEvaluation,
  RunEvent,
  RunProgress,
  ValidationResult,
} from "@/types/index";
import type { InterpretationEvent } from "@/types/interpretation";

// Mock the API client
vi.mock("@/api/interpretationHistory", () => import("@/test/interpretationHistoryDouble"));
vi.mock("@/api/client", () => ({
  validatePipeline: vi.fn(),
  listInterpretationEvents: vi.fn().mockResolvedValue([]),
  executePipeline: vi.fn(),
  cancelRun: vi.fn(),
  createRunWebSocketTicket: vi.fn(),
  fetchRuns: vi.fn().mockResolvedValue([]),
  fetchRunDiagnostics: vi.fn(),
  evaluateRunDiagnostics: vi.fn(),
}));

vi.mock("@/api/websocket", () => ({
  connectToRun: vi.fn(),
}));

const READY_READINESS = {
  authoring_valid: true,
  execution_ready: true,
  completion_ready: true,
  blockers: [],
};
const BLOCKED_READINESS = {
  authoring_valid: false,
  execution_ready: false,
  completion_ready: false,
  blockers: [],
};

function resetInterpretationStore(): void {
  resetStore(useInterpretationEventsStore);
}

beforeEach(() => {
  sessionStorage.clear();
  authenticateComposerCustody({ principalId: "execution-user", authProvider: "local" });
});
afterEach(() => purgeComposerCustody());

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((promiseResolve, promiseReject) => {
    resolve = promiseResolve;
    reject = promiseReject;
  });

  return { promise, resolve, reject };
}

describe("executionStore.validate", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useExecutionStore.getState().reset();
    resetInterpretationStore();
    useSessionStore.setState({
      activeSessionId: "session-1",
      compositionState: { id: "state-1", version: 1, sources: {}, nodes: [], edges: [], outputs: [] },
    } as never);
  });

  it("stores validation result on success", async () => {
    const result: ValidationResult = {
      is_valid: true,
      summary: "All checks passed",
      checks: [],
      errors: [],
      warnings: [],
      readiness: READY_READINESS,
    };

    const { validatePipeline } = await import("@/api/client");
    (validatePipeline as ReturnType<typeof vi.fn>).mockResolvedValue(result);

    await useExecutionStore.getState().validate("session-1");

    const state = useExecutionStore.getState();
    expect(validatePipeline).toHaveBeenCalledWith("session-1", "state-1");
    expect(state.validationResult).toEqual(result);
    expect(state.isValidating).toBe(false);
  });

  it("refreshes review cards repaired by backend validation", async () => {
    const result: ValidationResult = {
      is_valid: false,
      summary: "Review required",
      checks: [],
      errors: [],
      warnings: [],
      readiness: BLOCKED_READINESS,
    };
    const { validatePipeline } = await import("@/api/client");
    (validatePipeline as ReturnType<typeof vi.fn>).mockResolvedValue(result);
    const refreshAll = vi.fn(async () => {});
    useInterpretationEventsStore.setState({ refreshAll } as never);

    await useExecutionStore.getState().validate("session-1");

    expect(refreshAll).toHaveBeenCalledWith("session-1");
  });

  it("stores validation result on failure without side effects", async () => {
    const failedResult: ValidationResult = {
      is_valid: false,
      summary: "Validation failed",
      checks: [],
      errors: [
        {
          component_id: "llm_extract",
          component_type: "transform",
          message: "Missing required option: model",
          suggestion: "Add a model option",
        },
      ],
      warnings: [],
      readiness: {
        ...BLOCKED_READINESS,
        blockers: [
          {
            code: "settings_load",
            component_id: "llm_extract",
            component_type: "transform",
            detail: "llm_extract",
            suggestion: null,
            note: null,
          },
        ],
      },
    };

    const { validatePipeline } = await import("@/api/client");
    (validatePipeline as ReturnType<typeof vi.fn>).mockResolvedValue(failedResult);

    await useExecutionStore.getState().validate("session-1");

    // Validation stores the result; orchestration (system messages, LLM
    // feedback) remains in subscriptions. The only cross-store action is the
    // review-card refresh pinned separately above.
    const state = useExecutionStore.getState();
    expect(state.validationResult).toEqual(failedResult);
    expect(state.isValidating).toBe(false);
    expect(state.error).toBeNull();
  });

  it("blocks execution until the pending interpretation review is resolved", async () => {
    const { executePipeline } = await import("@/api/client");
    useInterpretationEventsStore.setState({
      pendingBySession: {
        "session-1": {
          "evt-1": makeInterpretationEvent({
            kind: "llm_model_choice",
            affected_node_id: "label_colors",
            llm_draft: "openai/gpt-4.1",
          }),
        },
      },
      resolvedCountBySession: {},
      resolvedBySession: {},
      optedOutBySession: {},
    });

    const runId = await useExecutionStore.getState().execute("session-1");

    const state = useExecutionStore.getState();
    expect(runId).toBeNull();
    expect(executePipeline).not.toHaveBeenCalled();
    expect(state.isExecuting).toBe(false);
    expect(state.error).toBe(
      "Set the LLM model choice for label_colors before running.",
    );
  });

  it("sets error state when API call fails", async () => {
    const { validatePipeline } = await import("@/api/client");
    (validatePipeline as ReturnType<typeof vi.fn>).mockRejectedValue({
      status: 500,
      detail: "Internal server error",
    });

    const result = await useExecutionStore.getState().validate("session-1");

    const state = useExecutionStore.getState();
    expect(state.validationResult).toBeNull();
    expect(state.isValidating).toBe(false);
    expect(state.error).toContain("internal error");
    expect(state.validationError).toBe(
      "Validation encountered an internal error. Please try again.",
    );
    // Catch path must return false so the caller does not cache this version.
    expect(result).toBe(false);
  });

  it("does not store a validation result that resolves after the user switches sessions", async () => {
    const staleResult: ValidationResult = {
      is_valid: true,
      summary: "Stale session result",
      checks: [],
      errors: [],
      warnings: [],
      readiness: READY_READINESS,
    };
    let resolveValidation: (result: ValidationResult) => void = () => {};
    const pendingValidation = new Promise<ValidationResult>((resolve) => {
      resolveValidation = resolve;
    });
    const { validatePipeline } = await import("@/api/client");
    (validatePipeline as ReturnType<typeof vi.fn>).mockReturnValue(pendingValidation);

    const validatePromise = useExecutionStore.getState().validate("session-1");
    useSessionStore.setState({ activeSessionId: "session-2" } as never);
    resolveValidation(staleResult);
    await validatePromise;

    const state = useExecutionStore.getState();
    expect(state.validationResult).toBeNull();
    expect(state.isValidating).toBe(false);
  });

  it("does not store a validation result after the composition version changes", async () => {
    const staleResult: ValidationResult = {
      is_valid: false,
      summary: "Stale version result",
      checks: [],
      errors: [
        {
          component_id: "source",
          component_type: "source",
          message: "Missing path on the old snapshot",
          suggestion: null,
        },
      ],
      warnings: [],
      readiness: {
        ...BLOCKED_READINESS,
        blockers: [
          {
            code: "settings_load",
            component_id: "source",
            component_type: "source",
            detail: "source",
            suggestion: null,
            note: null,
          },
        ],
      },
    };
    let resolveValidation: (result: ValidationResult) => void = () => {};
    const pendingValidation = new Promise<ValidationResult>((resolve) => {
      resolveValidation = resolve;
    });
    const { validatePipeline } = await import("@/api/client");
    (validatePipeline as ReturnType<typeof vi.fn>).mockReturnValue(pendingValidation);

    const validatePromise = useExecutionStore.getState().validate("session-1");
    useSessionStore.setState({
      compositionState: { version: 2, sources: {}, nodes: [], edges: [], outputs: [] },
    } as never);
    resolveValidation(staleResult);
    const applied = await validatePromise;

    const state = useExecutionStore.getState();
    expect(applied).toBe(false);
    expect(state.validationResult).toBeNull();
    expect(state.isValidating).toBe(false);
  });
});

function makeRun(overrides: Partial<Run> & { error?: string | null } = {}): Run {
  return {
    id: "run-1",
    session_id: "session-1",
    status: "running",
    accounting: null,
    started_at: "2026-04-26T05:31:57.000Z",
    finished_at: null,
    composition_version: 1,
    ...overrides,
  } as Run;
}

function makeInterpretationEvent(
  overrides: Partial<InterpretationEvent> = {},
): InterpretationEvent {
  return {
    id: "evt-1",
    session_id: "session-1",
    composition_state_id: "state-1",
    affected_node_id: "llm_classify",
    tool_call_id: "tc-1",
    user_term: "cool",
    kind: "vague_term",
    llm_draft: "engaging",
    accepted_value: null,
    choice: "pending",
    created_at: "2026-04-26T05:31:57.000Z",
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

function makeAccounting(overrides: Partial<RunAccounting> = {}): RunAccounting {
  return {
    source: { rows_processed: 1, rows_rejected: 0, rows_read: 1 },
    sources: { source: { rows_processed: 1, rows_rejected: 0, rows_read: 1 } },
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
    ...overrides,
  };
}

describe("executionStore.execute", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useExecutionStore.getState().reset();
    resetInterpretationStore();
    useSessionStore.setState({
      activeSessionId: "session-1",
      compositionState: { id: "state-1", version: 1, sources: {}, nodes: [], edges: [], outputs: [] },
    } as never);
  });

  it("recovers a lost admission by key after reactivation and uses a fresh key for a subsequent launch", async () => {
    authenticateComposerCustody({ principalId: "first-user", authProvider: "local" });
    const { executePipeline } = await import("@/api/client");
    vi.mocked(executePipeline).mockRejectedValueOnce(new TypeError("connection lost"))
      .mockResolvedValue({ run_id: "run-1" });
    try {
      await useExecutionStore.getState().execute("session-1");
      const args = vi.mocked(executePipeline).mock.calls[0];
      expect(args[4]).toMatch(/^[a-f0-9-]{36}$/);
      useExecutionStore.getState().reset();
      await useExecutionStore.getState().execute("session-1");
      expect(vi.mocked(executePipeline).mock.calls[1][4]).toBe(args[4]);
      await useExecutionStore.getState().execute("session-1");
      expect(vi.mocked(executePipeline).mock.calls[2][4]).not.toBe(args[4]);
    } finally {
      purgeComposerCustody();
    }
  });

  it("holds the request when tab storage cannot retain a key", async () => {
    const { executePipeline } = await import("@/api/client");
    const failure = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new DOMException("Full", "QuotaExceededError"); });
    try {
      expect(await useExecutionStore.getState().execute("session-1")).toBeNull();
      expect(executePipeline).not.toHaveBeenCalled();
      expect(useExecutionStore.getState().error).toMatch(/browser session storage/i);
    } finally {
      failure.mockRestore();
    }
  });

  it.each([
    ["loadRuns", "running"], ["loadRuns", "completed"],
    ["rehydrateActiveRun", "running"], ["rehydrateActiveRun", "completed"],
  ] as const)("retires only the admitted key when %s observes a %s run", async (read, status) => {
    const { executePipeline, fetchRuns } = await import("@/api/client");
    const launch = vi.mocked(executePipeline).mockRejectedValue({ status: 504 });
    const sessionId = keyed.session_id;
    useSessionStore.setState({ activeSessionId: sessionId });
    const storage = "elspeth_execution:" + JSON.stringify(["local", "execution-user", sessionId, "state-1"]);
    sessionStorage.setItem(storage, keyed.execution_key);
    await useExecutionStore.getState().execute(sessionId);
    expect(launch.mock.calls[0][4]).toBe(keyed.execution_key);
    useExecutionStore.getState().reset();
    const own = makeRun({ session_id: sessionId, id: keyed.run_id, status });
    // Neither another run for this very revision nor a matching row from another session confirms this key.
    vi.mocked(fetchRuns).mockResolvedValueOnce([
      { ...own, id: crypto.randomUUID(), status: "completed" }, { ...own, session_id: crypto.randomUUID(), status: "completed" },
    ]);
    await useExecutionStore.getState()[read](sessionId);
    expect(sessionStorage.getItem(storage)).toBe(keyed.execution_key);
    authenticateComposerCustody({ principalId: "other-user", authProvider: "local" });
    vi.mocked(fetchRuns).mockResolvedValueOnce([own]);
    await useExecutionStore.getState()[read](sessionId);
    expect(sessionStorage.getItem(storage)).toBe(keyed.execution_key);
    authenticateComposerCustody({ principalId: "execution-user", authProvider: "local" });
    useExecutionStore.getState().reset();
    vi.mocked(fetchRuns).mockResolvedValueOnce([own]);
    await useExecutionStore.getState()[read](sessionId);
    expect(sessionStorage.getItem(storage)).toBeNull();
    if (own.status === "running") {
      expect(useExecutionStore.getState().activeRunId).toBe(own.id);
      vi.mocked(fetchRuns).mockResolvedValueOnce([{ ...own, status: "completed" }]);
      await useExecutionStore.getState().loadRuns(sessionId);
      expect(useExecutionStore.getState().progress?.status).toBe("completed");
    } else {
      expect(useExecutionStore.getState().lastRunOutcome).toBeNull();
    }
    await useExecutionStore.getState().execute(sessionId);
    expect(launch.mock.calls[1][4]).toMatch(/^[a-f0-9-]{36}$/);
    expect(launch.mock.calls[1][4]).not.toBe(keyed.execution_key);
  });

  it.each(["loadRuns", "rehydrateActiveRun"] as const)("discards an outstanding %s from the previous login", async (read) => {
    const { fetchRuns } = await import("@/api/client");
    const sessionId = keyed.session_id;
    useSessionStore.setState({ activeSessionId: sessionId });
    const oldRead = deferred<Run[]>();
    vi.mocked(fetchRuns).mockReturnValueOnce(oldRead.promise);
    const history = useExecutionStore.getState()[read](sessionId);
    advanceAuthGeneration();
    authenticateComposerCustody({ principalId: "other-user", authProvider: "local" });
    const storage = "elspeth_execution:" + JSON.stringify(["local", "other-user", sessionId, "state-1"]);
    sessionStorage.setItem(storage, keyed.execution_key);
    oldRead.resolve([makeRun({ id: keyed.run_id, session_id: sessionId })]);
    await history;
    expect(useExecutionStore.getState().runs).toEqual([]);
    expect(sessionStorage.getItem(storage)).toBe(keyed.execution_key);
  });

  it.each(["", "malformed"])("replaces an invalid stored execution key (%j) before dispatch", async (corrupt) => {
    const { executePipeline } = await import("@/api/client");
    const launch = vi.mocked(executePipeline).mockRejectedValue({ status: 502 });
    const storage = 'elspeth_execution:["local","execution-user","session-1","state-1"]';
    sessionStorage.setItem(storage, corrupt);
    await useExecutionStore.getState().execute("session-1");
    expect(launch.mock.calls[0][4]).toMatch(/^[a-f0-9-]{36}$/);
    expect(sessionStorage.getItem(storage)).toBe(launch.mock.calls[0][4]);
  });

  it("keeps an already observed completion when its 202 arrives after history", async () => {
    const { executePipeline, fetchRuns } = await import("@/api/client");
    const delayed = deferred<{ run_id: string }>();
    vi.mocked(executePipeline).mockReturnValueOnce(delayed.promise);
    const sessionId = keyed.session_id;
    useSessionStore.setState({ activeSessionId: sessionId });
    sessionStorage.setItem("elspeth_execution:" + JSON.stringify(["local", "execution-user", sessionId, "state-1"]), keyed.execution_key);
    const launch = useExecutionStore.getState().execute(sessionId);
    const own = makeRun({ id: keyed.run_id, session_id: sessionId });
    vi.mocked(fetchRuns).mockResolvedValueOnce([own]).mockResolvedValue([{ ...own, status: "completed" }]);
    await useExecutionStore.getState().loadRuns(sessionId);
    await useExecutionStore.getState().loadRuns(sessionId);
    expect(useExecutionStore.getState().lastRunOutcome?.runId).toBe(keyed.run_id);
    useExecutionStore.getState().acknowledgeRunOutcome();
    delayed.resolve({ run_id: keyed.run_id });
    expect(await launch).toBe(keyed.run_id);
    expect(useExecutionStore.getState().progress?.status).toBe("completed");
    expect(useExecutionStore.getState().lastRunOutcome).toBeNull();
    expect(connectToRun).toHaveBeenCalledTimes(1);
  });

  it.each([true, false])("retires retry guidance once a lost response is resolved by history (history first %s)", async (historyFirst) => {
    const { executePipeline, fetchRuns } = await import("@/api/client");
    const lost = deferred<{ run_id: string }>();
    vi.mocked(executePipeline).mockReturnValueOnce(lost.promise);
    const sessionId = keyed.session_id;
    useSessionStore.setState({ activeSessionId: sessionId });
    sessionStorage.setItem("elspeth_execution:" + JSON.stringify(["local", "execution-user", sessionId, "state-1"]), keyed.execution_key);
    const launch = useExecutionStore.getState().execute(sessionId);
    const own = makeRun({ id: keyed.run_id, session_id: sessionId, status: "completed" });
    vi.mocked(fetchRuns).mockResolvedValueOnce([own]);
    if (historyFirst) await useExecutionStore.getState().loadRuns(sessionId);
    lost.reject({ status: 504, detail: "Gateway timeout" });
    await launch;
    if (!historyFirst) {
      expect(useExecutionStore.getState().error).toContain("Retry this revision");
      await useExecutionStore.getState().loadRuns(sessionId);
    }
    expect(useExecutionStore.getState().error).toBeNull();
    expect(useExecutionStore.getState().lastRunOutcome).toBeNull();
  });

  it("retries admission contention with its original key and retires a key bound to another revision", async () => {
    const { executePipeline } = await import("@/api/client");
    const launch = vi.mocked(executePipeline)
      .mockRejectedValueOnce({ status: 409, error_type: "execution_admission_busy" })
      .mockRejectedValueOnce({ status: 409, error_type: "execution_key_conflict" })
      .mockRejectedValueOnce({ status: 502 });
    await useExecutionStore.getState().execute("session-1");
    await useExecutionStore.getState().execute("session-1");
    expect(launch.mock.calls[1][4]).toBe(launch.mock.calls[0][4]);
    await useExecutionStore.getState().execute("session-1");
    expect(launch.mock.calls[2][4]).not.toBe(launch.mock.calls[0][4]);
  });

  it("holds a gateway failure for replay and isolates other revisions and principals", async () => {
    const { executePipeline } = await import("@/api/client");
    const send = vi.mocked(executePipeline).mockRejectedValue({ status: 502, detail: "Bad gateway" });
    const first = useSessionStore.getState().compositionState!;
    await useExecutionStore.getState().execute("session-1");
    expect(useExecutionStore.getState().error).toMatch(/retry this revision/i);
    useSessionStore.setState({ compositionState: { ...first, id: "state-2" } });
    await useExecutionStore.getState().execute("session-1");
    expect(send.mock.calls[1][4]).not.toBe(send.mock.calls[0][4]);
    useSessionStore.setState({ compositionState: first });
    authenticateComposerCustody({ principalId: "second-user", authProvider: "local" });
    await useExecutionStore.getState().execute("session-1");
    expect(send.mock.calls[2][4]).not.toBe(send.mock.calls[0][4]);
    authenticateComposerCustody({ principalId: "execution-user", authProvider: "local" });
    await useExecutionStore.getState().execute("session-1");
    expect(send.mock.calls[3][4]).toBe(send.mock.calls[0][4]);
  });

  it("shows queued progress after execute resolves while the run row is pending", async () => {
    const { executePipeline, fetchRuns } = await import("@/api/client");
    vi.mocked(executePipeline).mockResolvedValue({ run_id: "run-1" });
    vi.mocked(fetchRuns).mockResolvedValue([makeRun({ status: "pending" })]);
    vi.mocked(connectToRun).mockReturnValue({ close: vi.fn() } as never);

    expect(await useExecutionStore.getState().execute("session-1")).toBe("run-1");
    await useExecutionStore.getState().loadRuns("session-1");
    render(createElement(ProgressView));

    expect(screen.getByText("Queued — waiting to start")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("Pipeline queued.");
  });

  // execute() starts its own run-list read and does not await it. The three
  // cases below hold that read open, so what it does on arrival is observed
  // against whatever happened in between. Each first waits for the read to
  // land in `runs`, so a "still pending" or "still running" assertion cannot
  // pass merely because the read had not applied yet.
  it("keeps running progress when the execute-started pending read resolves after a progress event", async () => {
    const { executePipeline, fetchRuns } = await import("@/api/client");
    const startRead = deferred<Run[]>();
    vi.mocked(executePipeline).mockResolvedValue({ run_id: "run-1" });
    vi.mocked(fetchRuns).mockReturnValueOnce(startRead.promise);
    vi.mocked(connectToRun).mockReturnValue({ close: vi.fn() } as never);

    expect(await useExecutionStore.getState().execute("session-1")).toBe("run-1");
    expect(fetchRuns).toHaveBeenCalledTimes(1);
    expect(useExecutionStore.getState().progress?.status).toBe("pending");
    const handlers = vi.mocked(connectToRun).mock.calls[0][2];
    const event = {
      run_id: "run-1",
      timestamp: "2026-04-26T05:32:00.000Z",
      event_type: "progress",
      data: { source_rows_processed: 3, tokens_succeeded: 2, tokens_failed: 0,
        tokens_quarantined: 0, tokens_routed_success: 0, tokens_routed_failure: 0 },
    } satisfies RunEvent;
    handlers.onProgress(event, event.data);
    expect(useExecutionStore.getState().progress?.status).toBe("running");

    startRead.resolve([makeRun({ status: "pending" })]);
    await vi.waitFor(() =>
      expect(useExecutionStore.getState().runs.map((run) => run.status)).toEqual(["pending"]),
    );

    expect(useExecutionStore.getState().progress?.status).toBe("running");
    expect(useExecutionStore.getState().progress?.source_rows_processed).toBe(3);
  });

  it("records a terminal first poll directly from the pending execute seed", async () => {
    const { executePipeline, fetchRuns } = await import("@/api/client");
    const startRead = deferred<Run[]>();
    vi.mocked(executePipeline).mockResolvedValue({ run_id: "run-1" });
    vi.mocked(fetchRuns).mockReturnValueOnce(startRead.promise);
    vi.mocked(connectToRun).mockReturnValue({ close: vi.fn() } as never);

    expect(await useExecutionStore.getState().execute("session-1")).toBe("run-1");
    expect(useExecutionStore.getState().progress?.status).toBe("pending");

    startRead.resolve([
      makeRun({ status: "completed", finished_at: "2026-04-26T05:32:08.000Z" }),
    ]);
    await vi.waitFor(() =>
      expect(useExecutionStore.getState().runs.map((run) => run.status)).toEqual(["completed"]),
    );

    const state = useExecutionStore.getState();
    expect(state.progress?.status).toBe("completed");
    expect(state.lastRunOutcome).toEqual({
      runId: "run-1",
      status: "completed",
      sessionId: "session-1",
    });
  });

  it("does not promote a replacement active run from the previous run's outstanding read", async () => {
    const { executePipeline, fetchRuns } = await import("@/api/client");
    const firstRunRead = deferred<Run[]>();
    const secondRunRead = deferred<Run[]>();
    vi.mocked(executePipeline)
      .mockResolvedValueOnce({ run_id: "run-1" })
      .mockResolvedValueOnce({ run_id: "run-2" });
    vi.mocked(fetchRuns)
      .mockReturnValueOnce(firstRunRead.promise)
      .mockReturnValueOnce(secondRunRead.promise);
    vi.mocked(connectToRun).mockReturnValue({ close: vi.fn() } as never);

    expect(await useExecutionStore.getState().execute("session-1")).toBe("run-1");
    expect(await useExecutionStore.getState().execute("session-1")).toBe("run-2");
    expect(fetchRuns).toHaveBeenCalledTimes(2);
    expect(useExecutionStore.getState().activeRunId).toBe("run-2");
    expect(useExecutionStore.getState().progress?.status).toBe("pending");

    // The first run's read was issued before the replacement and still reports
    // that run as running. It is the newest read so far, so it applies.
    firstRunRead.resolve([makeRun({ id: "run-1", status: "running" })]);
    await vi.waitFor(() =>
      expect(useExecutionStore.getState().runs.map((run) => run.id)).toEqual(["run-1"]),
    );

    expect(useExecutionStore.getState().activeRunId).toBe("run-2");
    expect(useExecutionStore.getState().progress?.status).toBe("pending");

    secondRunRead.resolve([
      makeRun({ id: "run-2", status: "pending" }),
      makeRun({ id: "run-1", status: "cancelled", finished_at: "2026-04-26T05:32:08.000Z" }),
    ]);
    await vi.waitFor(() =>
      expect(useExecutionStore.getState().runs.map((run) => run.id)).toEqual(["run-2", "run-1"]),
    );
    expect(useExecutionStore.getState().progress?.status).toBe("pending");
  });

  it("retires a confirmed key after navigation and keeps the late success out of the active session", async () => {
    const { executePipeline, fetchRuns } = await import("@/api/client");
    const pendingExecute = deferred<{ run_id: string }>();
    const send = vi.mocked(executePipeline)
      .mockReturnValueOnce(pendingExecute.promise)
      .mockResolvedValueOnce({ run_id: "run-new" });
    (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue([]);

    const executePromise = useExecutionStore.getState().execute("session-1");
    useSessionStore.setState({ activeSessionId: "session-2" } as never);
    pendingExecute.resolve({ run_id: "run-stale" });
    const runId = await executePromise;

    const state = useExecutionStore.getState();
    expect(runId).toBeNull();
    expect(state.activeRunId).toBeNull();
    expect(state.progress).toBeNull();
    expect(state.isExecuting).toBe(false);
    expect(fetchRuns).not.toHaveBeenCalled();
    expect(connectToRun).not.toHaveBeenCalled();

    useSessionStore.setState({ activeSessionId: "session-1" });
    expect(await useExecutionStore.getState().execute("session-1")).toBe("run-new");
    expect(send.mock.calls[1][4]).not.toBe(send.mock.calls[0][4]);
  });

  it("preserves a newer launch key when a duplicate confirmation arrives late", async () => {
    const { executePipeline } = await import("@/api/client");
    const original = deferred<{ run_id: string }>();
    const newer = deferred<{ run_id: string }>();
    const send = vi.mocked(executePipeline)
      .mockReturnValueOnce(original.promise)
      .mockResolvedValueOnce({ run_id: "run-original" })
      .mockReturnValueOnce(newer.promise)
      .mockResolvedValueOnce({ run_id: "run-new" });

    const first = useExecutionStore.getState().execute("session-1");
    expect(await useExecutionStore.getState().execute("session-1")).toBe("run-original");
    expect(send.mock.calls[1][4]).toBe(send.mock.calls[0][4]);
    const replacement = useExecutionStore.getState().execute("session-1");
    const replacementKey = send.mock.calls[2][4];
    expect(replacementKey).not.toBe(send.mock.calls[0][4]);

    original.resolve({ run_id: "run-original" });
    expect(await first).toBeNull();
    expect(useExecutionStore.getState().isExecuting).toBe(true);
    newer.reject(new TypeError("connection lost"));
    expect(await replacement).toBeNull();
    expect(await useExecutionStore.getState().execute("session-1")).toBe("run-new");
    expect(send.mock.calls[3][4]).toBe(replacementKey);
  });

  it("drops a late fanout guard after the active session changes", async () => {
    const { executePipeline } = await import("@/api/client");
    const pendingExecute = deferred<never>();
    const guard = {
      ack_token: "ack-line-explode",
      risk_level: "high" as const,
      summary: "LLM transform fanout needs confirmation.",
      risks: [],
    };
    (executePipeline as ReturnType<typeof vi.fn>).mockReturnValue(
      pendingExecute.promise,
    );

    const executePromise = useExecutionStore.getState().execute("session-1");
    useSessionStore.setState({ activeSessionId: "session-2" } as never);
    pendingExecute.reject({
      status: 428,
      detail: guard.summary,
      error_type: "execution_fanout_ack_required",
      fanout_guard: guard,
    });
    const runId = await executePromise;

    const state = useExecutionStore.getState();
    expect(runId).toBeNull();
    expect(state.pendingFanoutGuard).toBeNull();
    expect(state.pendingFanoutSessionId).toBeNull();
    expect(state.error).toBeNull();
    expect(state.isExecuting).toBe(false);
  });

  it("drops a late execution error after the active session changes", async () => {
    const { executePipeline } = await import("@/api/client");
    const pendingExecute = deferred<never>();
    (executePipeline as ReturnType<typeof vi.fn>).mockReturnValue(
      pendingExecute.promise,
    );

    const executePromise = useExecutionStore.getState().execute("session-1");
    useSessionStore.setState({ activeSessionId: "session-2" } as never);
    pendingExecute.reject({
      status: 500,
      detail: "old session failed",
    });
    const runId = await executePromise;

    const state = useExecutionStore.getState();
    expect(runId).toBeNull();
    expect(state.error).toBeNull();
    expect(state.isExecuting).toBe(false);
  });

  it("shows the backend's fixed drift copy for an interpretation_review_drift 409", async () => {
    const { executePipeline } = await import("@/api/client");
    const driftDetail =
      "The approved llm_prompt_template review for transform 'rate_coolness' " +
      "no longer matches the current pipeline, so the run was not started.";
    (executePipeline as ReturnType<typeof vi.fn>).mockRejectedValue({
      status: 409,
      detail: driftDetail,
      error_type: "interpretation_review_drift",
    });

    const runId = await useExecutionStore.getState().execute("session-1");

    const state = useExecutionStore.getState();
    expect(runId).toBeNull();
    expect(state.isExecuting).toBe(false);
    expect(state.error).toBe(driftDetail);
  });

  it("returns the run refusal while the open decisions are still loading", async () => {
    const { executePipeline, listInterpretationEvents } = await import("@/api/client");
    const pending = deferred<InterpretationEvent[]>();
    vi.mocked(listInterpretationEvents).mockReturnValueOnce(pending.promise);
    vi.mocked(executePipeline).mockRejectedValueOnce({
      status: 422, detail: "Review the open cards.", error_type: "interpretation_placeholder_unresolved",
    });
    expect(await useExecutionStore.getState().execute("session-1")).toBeNull();
    expect(listInterpretationEvents).toHaveBeenCalledWith("session-1", "all");
    expect(useExecutionStore.getState().isExecuting).toBe(false);
    expect(useExecutionStore.getState().error).toBe("Review the open cards.");
    pending.resolve([]);
    await vi.waitFor(() => expect(useInterpretationEventsStore.getState().pendingBySession["session-1"]).toEqual({}));
  });

  it("keeps the refusal and known cards when the background request fails", async () => {
    const { executePipeline, listInterpretationEvents } = await import("@/api/client");
    const launch = deferred<Awaited<ReturnType<typeof executePipeline>>>();
    vi.mocked(executePipeline).mockReturnValueOnce(launch.promise);
    vi.mocked(listInterpretationEvents).mockRejectedValueOnce(new Error("Offline"));
    const attempt = useExecutionStore.getState().execute("session-1");
    const card = makeInterpretationEvent({ session_id: "session-1" });
    useInterpretationEventsStore.getState().addPendingEvent("session-1", card);
    launch.reject({ status: 422, detail: "Review the open cards.", error_type: "interpretation_placeholder_unresolved" });
    expect(await attempt).toBeNull();
    await vi.waitFor(() => expect(useInterpretationEventsStore.getState().refreshFailedBySession["session-1"]).toBe(true));
    expect(useExecutionStore.getState().error).toBe("Review the open cards.");
    expect(useInterpretationEventsStore.getState().pendingBySession["session-1"]).toEqual({ [card.id]: card });
  });

  it("fetches the open cards when the server refuses a run because of an open decision", async () => {
    const { executePipeline, listInterpretationEvents } = await import("@/api/client");
    const refusal = "Unresolved interpretation review(s). Decide on the open cards, then run the pipeline again.";
    vi.mocked(executePipeline).mockRejectedValueOnce({
      status: 422,
      detail: refusal,
      error_type: "interpretation_placeholder_unresolved",
    });
    const card = makeInterpretationEvent({
      session_id: "session-1",
      kind: "pipeline_decision",
      user_term: "prompt_injection_shield_recommendation",
    });
    vi.mocked(listInterpretationEvents).mockResolvedValueOnce([card]);
    useInterpretationEventsStore.setState({ optedOutBySession: { "session-1": true } });

    expect(await useExecutionStore.getState().execute("session-1")).toBeNull();
    expect(useExecutionStore.getState().error).toBe(refusal);
    await vi.waitFor(() => {
      expect(useInterpretationEventsStore.getState().pendingBySession["session-1"]).toEqual({ [card.id]: card });
    });

    // The card now stops the next attempt on the page, before any request.
    expect(await useExecutionStore.getState().execute("session-1")).toBeNull();
    expect(executePipeline).toHaveBeenCalledTimes(1);
  });

  it.each([undefined, "future_conflict"])("preserves a non-run conflict detail (%s)", async (errorType) => {
    const { executePipeline } = await import("@/api/client");
    vi.mocked(executePipeline).mockRejectedValue({
      status: 409,
      detail: "Session operation is already active",
      error_type: errorType,
    });

    expect(await useExecutionStore.getState().execute("session-1")).toBeNull();
    expect(useExecutionStore.getState().error).toBe("Session operation is already active");
    expect(useExecutionStore.getState().isExecuting).toBe(false);
  });

  it("shows active-run copy only for the run-already-active discriminator", async () => {
    const { executePipeline } = await import("@/api/client");
    (executePipeline as ReturnType<typeof vi.fn>).mockRejectedValue({
      status: 409,
      detail: "run already active",
      error_type: "run_already_active",
    });

    const runId = await useExecutionStore.getState().execute("session-1");

    const state = useExecutionStore.getState();
    expect(runId).toBeNull();
    expect(state.error).toBe("A run is already in progress for this pipeline.");
  });

  it.each([
    ["the session's own run is damaged", "session-1", "This run's record is damaged."],
    ["another session's run is damaged", "session-2", "A run is already in progress for this pipeline."],
  ])("names the damage that keeps a new run out only when %s", async (_case, sessionId, message) => {
    const { executePipeline } = await import("@/api/client");
    vi.mocked(executePipeline).mockRejectedValue({
      status: 409,
      detail: "run already active",
      error_type: "run_already_active",
    });
    useExecutionStore.setState({
      runs: [
        makeRun({
          id: "run-damaged",
          session_id: sessionId,
          status: "running",
          accounting: null,
          accounting_corruption: { landscape_run_id: "run-damaged", violations: ["This run's record is damaged."] },
        }),
      ],
    });

    expect(await useExecutionStore.getState().execute("session-1")).toBeNull();
    expect(useExecutionStore.getState().error).toBe(message);
  });

  it("does not point a transport failure at the run results panel", async () => {
    const { executePipeline } = await import("@/api/client");
    vi.mocked(executePipeline).mockRejectedValue(new TypeError("Failed to fetch"));

    expect(await useExecutionStore.getState().execute("session-1")).toBeNull();
    const state = useExecutionStore.getState();
    expect(state.error).toBe(
      "Could not confirm whether the run started. Retry this revision in this tab to recover the run.",
    );
    expect(state.activeRunId).toBeNull();
    expect(state.isExecuting).toBe(false);
  });

  it.each([
    ["approval_required", "Approval is required before this pipeline can run."],
    ["approval_binding_mismatch", "The approval no longer matches this pipeline. Request a new approval."],
  ])("shows %s as an approval refusal, not an active run", async (errorType, expected) => {
    const { executePipeline } = await import("@/api/client");
    (executePipeline as ReturnType<typeof vi.fn>).mockRejectedValue({
      status: 409,
      error_type: errorType,
      detail: `Run admission refused: ${errorType}`,
    });

    expect(await useExecutionStore.getState().execute("session-1")).toBeNull();
    expect(useExecutionStore.getState().error).toBe(expected);
    expect(useExecutionStore.getState().pendingApproval).toBe(expected);
    useExecutionStore.getState().clearValidation();
    expect(useExecutionStore.getState().pendingApproval).toBeNull();
  });
});

function makeDiagnostics(overrides: Partial<RunDiagnostics> = {}): RunDiagnostics {
  return {
    run_id: "run-1",
    landscape_run_id: "run-1",
    run_status: "running",
    cancel_requested: false,
    summary: {
      token_count: 1,
      preview_limit: 50,
      preview_truncated: false,
      discard_count: 0,
      state_counts: { completed: 1 },
      operation_counts: { source_load: 1 },
      latest_activity_at: null,
    },
    tokens: [
      {
        token_id: "token-1",
        row_id: "row-1",
        source_node_id: "source_primary",
        row_index: 0,
        lineage: [],
        join_group_id: null,
        step_in_pipeline: null,
        created_at: "2026-04-26T05:31:58.000Z",
        terminal_outcome: "completed",
        states: [
          {
            state_id: "state-1",
            token_id: "token-1",
            node_id: "extract",
            step_index: 1,
            attempt: 0,
            status: "completed",
            duration_ms: 125,
            started_at: "2026-04-26T05:31:58.000Z",
            completed_at: "2026-04-26T05:31:59.000Z",
            error: null,
            success_reason: null,
          },
        ],
      },
    ],
    operations: [],
    artifacts: [],
    discards: [],
    failure_detail: null,
    ...overrides,
  };
}

describe("executionStore failed run events", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useExecutionStore.getState().reset();
    resetInterpretationStore();
  });

  it("passes an authenticated ticket provider to the websocket client", async () => {
    const close = vi.fn();
    (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close });
    const { createRunWebSocketTicket } = await import("@/api/client");
    (createRunWebSocketTicket as ReturnType<typeof vi.fn>).mockResolvedValue({
      ticket: "opaque-ws-ticket",
      expires_at: "2026-06-22T12:00:30.000Z",
    });

    useExecutionStore.getState().connectWebSocket("run-1");

    expect(connectToRun).toHaveBeenCalledTimes(1);
    expect(connectToRun).toHaveBeenCalledWith(
      "run-1",
      expect.any(Function),
      expect.objectContaining({
        onAuthFailure: expect.any(Function),
      }),
    );
    const ticketProvider = (connectToRun as ReturnType<typeof vi.fn>).mock.calls[0][1] as () => Promise<string>;
    await expect(ticketProvider()).resolves.toBe("opaque-ws-ticket");
    expect(createRunWebSocketTicket).toHaveBeenCalledWith("run-1");
  });

  it("signs out with the expiry reason when the run socket closes for authentication", async () => {
    const { useAuthStore } = await import("./authStore");
    const logout = vi.fn().mockResolvedValue(undefined);
    const realLogout = useAuthStore.getState().logout;
    useAuthStore.setState({ logout });
    try {
      (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close: vi.fn() });
      useExecutionStore.setState({ activeRunId: "run-1" });
      useExecutionStore.getState().connectWebSocket("run-1");
      const handlers = (connectToRun as ReturnType<typeof vi.fn>).mock.calls[0][2];
      handlers.onAuthFailure();
      expect(logout).toHaveBeenCalledWith({ expired: true });
    } finally {
      useAuthStore.setState({ logout: realLogout });
    }
  });

  it("preserves terminal failed event detail in progress and run list", () => {
    const close = vi.fn();
    (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close });
    useExecutionStore.setState({
      runs: [makeRun()],
      activeRunId: "run-1",
      progress: {
        source_rows_processed: 0,
        tokens_succeeded: 0,
        tokens_failed: 0,
        tokens_quarantined: 0,
        tokens_routed_success: 0,
        tokens_routed_failure: 0,
        accounting: null,
        recent_errors: [],
        status: "running",
      },
    });

    useExecutionStore.getState().connectWebSocket("run-1");
    const handlers = (connectToRun as ReturnType<typeof vi.fn>).mock.calls[0][2];
    const failedEvent: RunEvent = {
      run_id: "run-1",
      timestamp: "2026-04-26T05:31:58.000Z",
      event_type: "failed",
      data: {
        status: "failed",
        detail: "Pipeline execution failed (FrameworkBugError)",
        node_id: null,
      },
    };

    handlers.onFailed(failedEvent, failedEvent.data);

    const state = useExecutionStore.getState();
    expect(state.progress?.status).toBe("failed");
    expect(state.progress?.recent_errors[0]).toEqual({
      message: "Pipeline execution failed (FrameworkBugError)",
      node_id: null,
      row_id: null,
    });
    expect(state.runs[0]).toMatchObject({
      status: "failed",
      error: "Pipeline execution failed (FrameworkBugError)",
    });
  });
});

describe("executionStore fanout guard", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useExecutionStore.getState().reset();
    resetInterpretationStore();
    useSessionStore.setState({
      activeSessionId: "session-1",
      compositionState: { id: "state-1", version: 1, sources: {}, nodes: [], edges: [], outputs: [] },
    } as never);
  });

  const guard = {
    ack_token: "ack-line-explode",
    risk_level: "high" as const,
    summary: "LLM transform 'classify_line' may make an unknown number of OpenRouter calls.",
    risks: [
      {
        node_id: "classify_line",
        provider: "openrouter",
        model: "openai/gpt-4o-mini",
        credential_ref: "secret_ref:OPENROUTER_API_KEY",
        estimated_provider_calls: null,
        provider_calls_per_row: 1,
        upstream_fanout: ["transform:explode_lines:line_explode"],
        risk_level: "high" as const,
        message: "LLM transform 'classify_line' may make one OpenRouter call per expanded row.",
      },
    ],
  };

  it("holds a 428 fanout guard for explicit user confirmation", async () => {
    const { executePipeline } = await import("@/api/client");
    (executePipeline as ReturnType<typeof vi.fn>).mockRejectedValue({
      status: 428,
      detail: guard.summary,
      error_type: "execution_fanout_ack_required",
      fanout_guard: guard,
    });

    const runId = await useExecutionStore.getState().execute("session-1");

    const state = useExecutionStore.getState();
    expect(runId).toBeNull();
    expect(executePipeline).toHaveBeenCalledWith(
      "session-1",
      undefined,
      undefined,
      "state-1",
      expect.any(String),
    );
    expect(state.pendingFanoutGuard).toEqual(guard);
    expect(state.pendingFanoutSessionId).toBe("session-1");
    expect(state.isExecuting).toBe(false);
    expect(state.error).toBeNull();
  });

  it("retries execution with the accepted fanout guard token", async () => {
    const { executePipeline } = await import("@/api/client");
    (executePipeline as ReturnType<typeof vi.fn>)
      .mockRejectedValueOnce({
        status: 428,
        detail: guard.summary,
        error_type: "execution_fanout_ack_required",
        fanout_guard: guard,
      })
      .mockResolvedValueOnce({ run_id: "run-1" });

    useExecutionStore.setState({ validationResult: makeValidationResult() });
    await useExecutionStore.getState().execute("session-1");
    const runId = await useExecutionStore.getState().confirmFanoutExecution();

    const state = useExecutionStore.getState();
    expect(runId).toBe("run-1");
    expect(executePipeline).toHaveBeenLastCalledWith(
      "session-1",
      {
        accepted: true,
        token: "ack-line-explode",
      },
      undefined,
      "state-1",
      vi.mocked(executePipeline).mock.calls[0][4],
    );
    expect(state.pendingFanoutGuard).toBeNull();
    expect(state.pendingFanoutSessionId).toBeNull();
    expect(state.activeRunId).toBe("run-1");
  });

  it("requires a fresh review if the revision changes before fanout confirmation", async () => {
    const { executePipeline } = await import("@/api/client");
    vi.mocked(executePipeline).mockRejectedValueOnce({
      status: 428, error_type: "execution_fanout_ack_required", fanout_guard: guard,
    });
    useExecutionStore.setState({ validationResult: makeValidationResult() });
    await useExecutionStore.getState().execute("session-1");
    const state = useSessionStore.getState().compositionState!;
    useSessionStore.setState({ compositionState: { ...state, id: "changed-state" } });
    expect(await useExecutionStore.getState().confirmFanoutExecution()).toBeNull();
    expect(executePipeline).toHaveBeenCalledTimes(1);
  });

  it("settles a stale fanout guard without executing when live readiness is false", async () => {
    const { executePipeline } = await import("@/api/client");
    (executePipeline as ReturnType<typeof vi.fn>).mockRejectedValueOnce({
      status: 428,
      detail: guard.summary,
      error_type: "execution_fanout_ack_required",
      fanout_guard: guard,
    });

    useExecutionStore.setState({ validationResult: makeValidationResult() });
    await useExecutionStore.getState().execute("session-1");
    useExecutionStore.getState().setValidationResult(
      makeValidationResult({
        readiness: EXECUTION_BLOCKED_VALIDATION_READINESS,
      }),
    );

    const runId = await useExecutionStore.getState().confirmFanoutExecution();

    const state = useExecutionStore.getState();
    expect(runId).toBeNull();
    expect(executePipeline).toHaveBeenCalledTimes(1);
    expect(state.pendingFanoutGuard).toBeNull();
    expect(state.pendingFanoutSessionId).toBeNull();
    expect(state.isExecuting).toBe(false);
    expect(state.error).toBe(
      "This pipeline is no longer ready to run. Validate it again before executing.",
    );
  });

  it("settles a stale fanout guard without executing when readiness is missing", async () => {
    const { executePipeline } = await import("@/api/client");
    (executePipeline as ReturnType<typeof vi.fn>).mockRejectedValueOnce({
      status: 428,
      detail: guard.summary,
      error_type: "execution_fanout_ack_required",
      fanout_guard: guard,
    });

    useExecutionStore.setState({ validationResult: makeValidationResult() });
    await useExecutionStore.getState().execute("session-1");
    useExecutionStore.getState().setValidationResult({
      is_valid: true,
      checks: [],
      errors: [],
      warnings: [],
    } as unknown as ValidationResult);

    const runId = await useExecutionStore.getState().confirmFanoutExecution();

    const state = useExecutionStore.getState();
    expect(runId).toBeNull();
    expect(executePipeline).toHaveBeenCalledTimes(1);
    expect(state.pendingFanoutGuard).toBeNull();
    expect(state.pendingFanoutSessionId).toBeNull();
    expect(state.isExecuting).toBe(false);
    expect(state.error).toBe(
      "This pipeline is no longer ready to run. Validate it again before executing.",
    );
  });

  it("settles the guard synchronously at dispatch so the dialog closes atomically (elspeth-8363555f05)", async () => {
    const { executePipeline } = await import("@/api/client");
    let resolveDispatch: (value: { run_id: string }) => void = () => {};
    (executePipeline as ReturnType<typeof vi.fn>)
      .mockRejectedValueOnce({
        status: 428,
        detail: guard.summary,
        error_type: "execution_fanout_ack_required",
        fanout_guard: guard,
      })
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveDispatch = resolve;
          }),
      );

    useExecutionStore.setState({ validationResult: makeValidationResult() });
    await useExecutionStore.getState().execute("session-1");

    const confirmPromise = useExecutionStore.getState().confirmFanoutExecution();

    // BEFORE the dispatch resolves: the guard is already settled, so the
    // ConfirmDialog (mounted solely off pendingFanoutGuard) is gone — no
    // second Execute activation, and no Cancel affordance that would read
    // as a successful cancellation while the request is in flight.
    const inFlight = useExecutionStore.getState();
    expect(inFlight.pendingFanoutGuard).toBeNull();
    expect(inFlight.pendingFanoutSessionId).toBeNull();

    resolveDispatch({ run_id: "run-atomic" });
    expect(await confirmPromise).toBe("run-atomic");
    expect(useExecutionStore.getState().activeRunId).toBe("run-atomic");
  });

  it("makes a second confirmation during dispatch a no-op instead of a duplicate run", async () => {
    const { executePipeline } = await import("@/api/client");
    let resolveDispatch: (value: { run_id: string }) => void = () => {};
    (executePipeline as ReturnType<typeof vi.fn>)
      .mockRejectedValueOnce({
        status: 428,
        detail: guard.summary,
        error_type: "execution_fanout_ack_required",
        fanout_guard: guard,
      })
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveDispatch = resolve;
          }),
      );

    useExecutionStore.setState({ validationResult: makeValidationResult() });
    await useExecutionStore.getState().execute("session-1");

    const first = useExecutionStore.getState().confirmFanoutExecution();
    const second = useExecutionStore.getState().confirmFanoutExecution();

    expect(await second).toBeNull();
    resolveDispatch({ run_id: "run-once" });
    expect(await first).toBe("run-once");
    // 1 initial 428 + exactly 1 acknowledged dispatch — never a duplicate.
    expect(executePipeline).toHaveBeenCalledTimes(2);
  });

  it("restores the guard when the acknowledged dispatch itself returns a fresh 428", async () => {
    const { executePipeline } = await import("@/api/client");
    const freshGuard = { ...guard, ack_token: "ack-rotated" };
    (executePipeline as ReturnType<typeof vi.fn>)
      .mockRejectedValueOnce({
        status: 428,
        detail: guard.summary,
        error_type: "execution_fanout_ack_required",
        fanout_guard: guard,
      })
      .mockRejectedValueOnce({
        status: 428,
        detail: freshGuard.summary,
        error_type: "execution_fanout_ack_required",
        fanout_guard: freshGuard,
      });

    useExecutionStore.setState({ validationResult: makeValidationResult() });
    await useExecutionStore.getState().execute("session-1");
    const runId = await useExecutionStore.getState().confirmFanoutExecution();

    const state = useExecutionStore.getState();
    expect(runId).toBeNull();
    // Atomic settle must not dead-end a rotated token: the fresh guard
    // re-arms the dialog for a new explicit confirmation.
    expect(state.pendingFanoutGuard).toEqual(freshGuard);
    expect(state.pendingFanoutSessionId).toBe("session-1");
  });
});

describe("executionStore secret guard", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useExecutionStore.getState().reset();
    resetInterpretationStore();
    useSessionStore.setState({
      activeSessionId: "session-1",
      compositionState: { id: "state-1", version: 1, sources: {}, nodes: [], edges: [], outputs: [] },
    } as never);
  });

  const secretGuard = {
    ack_token: "secret-ack-1",
    summary: "This run uses 1 stored secret.",
    wirings: [
      {
        secret_name: "OPENROUTER_API_KEY",
        component_id: "classify_line",
        component_type: "transform" as const,
        plugin: "llm_transform",
        option_key: "api_key",
        address: null,
      },
    ],
  };

  const fanoutGuard = {
    ack_token: "fanout-ack-1",
    risk_level: "high" as const,
    summary: "LLM transform 'classify_line' may make an unknown number of OpenRouter calls.",
    risks: [],
  };

  it("holds a 428 secret guard for explicit user approval", async () => {
    const { executePipeline } = await import("@/api/client");
    (executePipeline as ReturnType<typeof vi.fn>).mockRejectedValue({
      status: 428,
      detail: secretGuard.summary,
      error_type: "execution_secret_approval_required",
      secret_guard: secretGuard,
    });

    const runId = await useExecutionStore.getState().execute("session-1");

    const state = useExecutionStore.getState();
    expect(runId).toBeNull();
    expect(executePipeline).toHaveBeenCalledWith(
      "session-1",
      undefined,
      undefined,
      "state-1",
      expect.any(String),
    );
    expect(state.pendingSecretGuard).toEqual(secretGuard);
    expect(state.pendingSecretSessionId).toBe("session-1");
    expect(state.isExecuting).toBe(false);
    expect(state.error).toBeNull();
  });

  it("retries execution with the approved secret guard token", async () => {
    const { executePipeline } = await import("@/api/client");
    (executePipeline as ReturnType<typeof vi.fn>)
      .mockRejectedValueOnce({
        status: 428,
        detail: secretGuard.summary,
        error_type: "execution_secret_approval_required",
        secret_guard: secretGuard,
      })
      .mockResolvedValueOnce({ run_id: "run-1" });

    useExecutionStore.setState({ validationResult: makeValidationResult() });
    await useExecutionStore.getState().execute("session-1");
    const runId = await useExecutionStore.getState().confirmSecretExecution();

    const state = useExecutionStore.getState();
    expect(runId).toBe("run-1");
    expect(executePipeline).toHaveBeenLastCalledWith(
      "session-1",
      undefined,
      {
        accepted: true,
        token: "secret-ack-1",
      },
      "state-1",
      vi.mocked(executePipeline).mock.calls[0][4],
    );
    expect(state.pendingSecretGuard).toBeNull();
    expect(state.pendingSecretSessionId).toBeNull();
    expect(state.activeRunId).toBe("run-1");
  });

  it("carries both tokens when the fanout guard fires after the secret approval", async () => {
    const { executePipeline } = await import("@/api/client");
    (executePipeline as ReturnType<typeof vi.fn>)
      .mockRejectedValueOnce({
        status: 428,
        detail: secretGuard.summary,
        error_type: "execution_secret_approval_required",
        secret_guard: secretGuard,
      })
      .mockRejectedValueOnce({
        status: 428,
        detail: fanoutGuard.summary,
        error_type: "execution_fanout_ack_required",
        fanout_guard: fanoutGuard,
      })
      .mockResolvedValueOnce({ run_id: "run-1" });

    useExecutionStore.setState({ validationResult: makeValidationResult() });
    await useExecutionStore.getState().execute("session-1");
    const secretRunId = await useExecutionStore
      .getState()
      .confirmSecretExecution();

    // The approved secret dispatch hit the fanout guard: no run yet, the
    // fanout dialog arms, and the approved secret token is held for the
    // acknowledged re-send.
    expect(secretRunId).toBeNull();
    const armed = useExecutionStore.getState();
    expect(armed.pendingSecretGuard).toBeNull();
    expect(armed.pendingFanoutGuard).toEqual(fanoutGuard);
    expect(armed.pendingFanoutSessionId).toBe("session-1");

    const runId = await useExecutionStore.getState().confirmFanoutExecution();

    const state = useExecutionStore.getState();
    expect(runId).toBe("run-1");
    expect(executePipeline).toHaveBeenLastCalledWith(
      "session-1",
      {
        accepted: true,
        token: "fanout-ack-1",
      },
      {
        accepted: true,
        token: "secret-ack-1",
      },
      "state-1",
      vi.mocked(executePipeline).mock.calls[0][4],
    );
    expect(state.pendingFanoutGuard).toBeNull();
    expect(state.pendingFanoutSessionId).toBeNull();
    expect(state.activeRunId).toBe("run-1");
  });

  it("settles a stale secret guard without executing when live readiness is false", async () => {
    const { executePipeline } = await import("@/api/client");
    (executePipeline as ReturnType<typeof vi.fn>).mockRejectedValueOnce({
      status: 428,
      detail: secretGuard.summary,
      error_type: "execution_secret_approval_required",
      secret_guard: secretGuard,
    });

    useExecutionStore.setState({ validationResult: makeValidationResult() });
    await useExecutionStore.getState().execute("session-1");
    useExecutionStore.getState().setValidationResult(
      makeValidationResult({
        readiness: EXECUTION_BLOCKED_VALIDATION_READINESS,
      }),
    );

    const runId = await useExecutionStore.getState().confirmSecretExecution();

    const state = useExecutionStore.getState();
    expect(runId).toBeNull();
    expect(executePipeline).toHaveBeenCalledTimes(1);
    expect(state.pendingSecretGuard).toBeNull();
    expect(state.pendingSecretSessionId).toBeNull();
    expect(state.isExecuting).toBe(false);
    expect(state.error).toBe(
      "This pipeline is no longer ready to run. Validate it again before executing.",
    );
  });

  it("restores the guard when the approved dispatch itself returns a fresh 428", async () => {
    const { executePipeline } = await import("@/api/client");
    const freshGuard = { ...secretGuard, ack_token: "secret-ack-rotated" };
    (executePipeline as ReturnType<typeof vi.fn>)
      .mockRejectedValueOnce({
        status: 428,
        detail: secretGuard.summary,
        error_type: "execution_secret_approval_required",
        secret_guard: secretGuard,
      })
      .mockRejectedValueOnce({
        status: 428,
        detail: freshGuard.summary,
        error_type: "execution_secret_approval_required",
        secret_guard: freshGuard,
      });

    useExecutionStore.setState({ validationResult: makeValidationResult() });
    await useExecutionStore.getState().execute("session-1");
    const runId = await useExecutionStore.getState().confirmSecretExecution();

    const state = useExecutionStore.getState();
    expect(runId).toBeNull();
    // Atomic settle must not dead-end a re-keyed token: the fresh guard
    // re-arms the dialog for a new explicit approval.
    expect(state.pendingSecretGuard).toEqual(freshGuard);
    expect(state.pendingSecretSessionId).toBe("session-1");
  });

  it("drops a late secret guard after the active session changes", async () => {
    const { executePipeline } = await import("@/api/client");
    const pendingExecute = deferred<never>();
    (executePipeline as ReturnType<typeof vi.fn>).mockReturnValue(
      pendingExecute.promise,
    );

    const executePromise = useExecutionStore.getState().execute("session-1");
    useSessionStore.setState({ activeSessionId: "session-2" } as never);
    pendingExecute.reject({
      status: 428,
      detail: secretGuard.summary,
      error_type: "execution_secret_approval_required",
      secret_guard: secretGuard,
    });
    const runId = await executePromise;

    const state = useExecutionStore.getState();
    expect(runId).toBeNull();
    expect(state.pendingSecretGuard).toBeNull();
    expect(state.pendingSecretSessionId).toBeNull();
    expect(state.error).toBeNull();
    expect(state.isExecuting).toBe(false);
  });
});

describe("executionStore.cancel", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useExecutionStore.getState().reset();
    resetInterpretationStore();
  });

  it("marks an active run as cancelling while the backend drains work", async () => {
    const { cancelRun } = await import("@/api/client");
    (cancelRun as ReturnType<typeof vi.fn>).mockResolvedValue({
      status: "running",
      cancel_requested: true,
    });
    useExecutionStore.setState({
      runs: [makeRun()],
      activeRunId: "run-1",
      progress: {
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
      },
    });

    await useExecutionStore.getState().cancel("run-1");

    const state = useExecutionStore.getState();
    expect(state.runs[0].cancel_requested).toBe(true);
    expect(state.progress?.cancel_requested).toBe(true);
    // Nothing terminal happened, so no outcome may be recorded — otherwise
    // the toast and badge would fire on a run that is still draining.
    expect(state.lastRunOutcome).toBeNull();
  });

  // Cancelling a not-yet-started run takes the backend's non-Event branch:
  // status flips to "cancelled" in the response with NO run-event broadcast.
  // Writing that into progress without recording the outcome strands the run
  // twice — the toast waits on the WS 60s idle recheck, AND the loadRuns
  // degraded-path reconciliation is disarmed by the very write (it is gated
  // on progress NOT already being terminal). Net effect before this guard:
  // no Run-tab badge at all and a toast up to a minute late.
  it("records the terminal outcome when the response cancels a not-yet-started run", async () => {
    const { cancelRun } = await import("@/api/client");
    (cancelRun as ReturnType<typeof vi.fn>).mockResolvedValue({
      status: "cancelled",
      cancel_requested: false,
    });
    useExecutionStore.setState({
      runs: [makeRun({ status: "pending" })],
      activeRunId: "run-1",
      activeRunSessionId: "session-launch",
      progress: {
        source_rows_processed: 0,
        tokens_succeeded: 0,
        tokens_failed: 0,
        tokens_quarantined: 0,
        tokens_routed_success: 0,
        tokens_routed_failure: 0,
        cancel_requested: false,
        accounting: null,
        recent_errors: [],
        status: "pending",
      },
    });
    // A session switch after launch must not re-route the outcome: the
    // stamp, not the session store, is the routing key.
    useSessionStore.setState({ activeSessionId: "session-other" } as never);

    await useExecutionStore.getState().cancel("run-1");

    const state = useExecutionStore.getState();
    expect(state.progress?.status).toBe("cancelled");
    expect(state.lastRunOutcome).toEqual({
      runId: "run-1",
      status: "cancelled",
      sessionId: "session-launch",
    });
  });

  it("does not record an outcome for a cancelled run this tab does not own", async () => {
    const { cancelRun } = await import("@/api/client");
    (cancelRun as ReturnType<typeof vi.fn>).mockResolvedValue({
      status: "cancelled",
      cancel_requested: false,
    });
    useExecutionStore.setState({
      runs: [makeRun({ id: "run-other", status: "pending" })],
      activeRunId: "run-1",
      activeRunSessionId: "session-launch",
      progress: null,
    });

    await useExecutionStore.getState().cancel("run-other");

    const state = useExecutionStore.getState();
    expect(state.runs[0].status).toBe("cancelled");
    // The always-mounted surfaces speak for the ACTIVE run only.
    expect(state.lastRunOutcome).toBeNull();
  });
});

describe("executionStore WebSocket lifecycle", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useExecutionStore.getState().reset();
    resetInterpretationStore();
  });

  it("shows one model wait, clears it on recovery and stays silent after reconnecting to another process", () => {
    vi.mocked(connectToRun).mockReturnValue({ close: vi.fn() });
    useExecutionStore.getState().attachLiveRunIfUnattached("session-1", [makeRun()]);
    const handlers = vi.mocked(connectToRun).mock.calls[0][2];
    const { container } = render(createElement(ProgressView));
    const start = new Date();
    start.setHours(14, 3, 0, 0);
    const end = new Date(start);
    end.setHours(15);
    const time = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" });
    const since = start.toISOString();
    const until = end.toISOString();
    const away = `The model service is not answering or is busy since ${time.format(start)}.`;
    const limit = `The retry limit for this row is ${time.format(end)}.`;
    act(() => handlers.onModelWait?.({ kind: "service_away", since, until }));
    expect(screen.getByText(`${away} The run goes on by itself. ${limit}`)).toBeInTheDocument();
    act(() => handlers.onModelWait?.({ kind: "one_request", since, until }));
    expect(screen.getByText(
      `The model service has failed on one row since ${time.format(start)}. If it goes on failing, the row goes to the error output and the run goes on. ${limit}`,
    )).toBeInTheDocument();
    expect(screen.getAllByText(/model service/)).toHaveLength(1);
    for (const [wait, message] of [
      [{ kind: "key_refused", key_entry: "MODEL" }, "The model service has refused the key MODEL for step score since 14:03."],
      [{ kind: "no_credit" }, "The model service reports no credit since 14:03. The run waits and goes on by itself once there is credit again."],
      [{ kind: "key_refused", key_entry: null }, "The model service has refused the key for step score since 14:03."],
    ] as const) {
      const advice = wait.kind === "key_refused"
        ? " The run resumes automatically only if the service accepts that same key again. To stop the run, select Cancel, then Cancel pipeline. Start it again with the new key."
        : "";
      act(() => handlers.onModelWait?.({ ...wait, since, until, step: "score" }));
      expect(screen.getByText(`${message}${advice} ${limit} If the problem persists until then, the run gives up on this row and continues.`)).toBeInTheDocument();
      act(() => handlers.onModelWait?.({ ...wait, since, until: null, step: "score" }));
      expect(screen.getByText(message + advice)).toBeInTheDocument();
      expect(container).not.toHaveTextContent(limit);
      expect(container).not.toHaveTextContent("gives up");
    }
    expect(container).not.toHaveTextContent("MODEL");
    act(() => handlers.onModelWait?.(null));
    expect(screen.queryByText(/model service/)).not.toBeInTheDocument();
    act(() => handlers.onModelWait?.({ kind: "startup", since, until: null }));
    expect(screen.getByText(
      `${away} The run repeats its start-up check automatically until the service answers. You can stop the run at any time.`,
    )).toBeInTheDocument();
    act(() => handlers.onDisconnected?.());
    expect(useExecutionStore.getState().modelWait).toBeNull();
    act(() => handlers.onConnected?.());
    expect(container).toHaveTextContent(/running/i);
    expect(container).not.toHaveTextContent(/model service|stalled|running normally/i);
    act(() => useExecutionStore.getState().connectWebSocket("run-1"));
    act(() => handlers.onModelWait?.({ kind: "service_away", since, until }));
    expect(useExecutionStore.getState().modelWait).toBeNull();
  });

  it("drops the model wait when cancellation is requested, even with a late frame", async () => {
    const { cancelRun } = await import("@/api/client");
    vi.mocked(cancelRun).mockResolvedValueOnce({ status: "running", cancel_requested: true });
    vi.mocked(connectToRun).mockReturnValue({ close: vi.fn() });
    useExecutionStore.getState().attachLiveRunIfUnattached("session-1", [makeRun()]);
    const handlers = vi.mocked(connectToRun).mock.calls[0][2];
    const wait = { kind: "startup", since: new Date().toISOString(), until: null } as const;
    handlers.onModelWait?.(wait);
    expect(useExecutionStore.getState().modelWait).toEqual(wait);
    await useExecutionStore.getState().cancel("run-1");
    expect(useExecutionStore.getState().modelWait).toBeNull();
    handlers.onModelWait?.(wait);
    expect(useExecutionStore.getState().modelWait).toBeNull();
  });

  it("marks the active run disconnected during reconnect and clears it after the socket recovers", () => {
    const close = vi.fn();
    (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close });
    useExecutionStore.setState({
      runs: [makeRun()],
      activeRunId: "run-1",
      progress: {
        source_rows_processed: 0,
        tokens_succeeded: 0,
        tokens_failed: 0,
        tokens_quarantined: 0,
        tokens_routed_success: 0,
        tokens_routed_failure: 0,
        accounting: null,
        recent_errors: [],
        status: "running",
      },
    });

    useExecutionStore.getState().connectWebSocket("run-1");
    const handlers = (connectToRun as ReturnType<typeof vi.fn>).mock.calls[0][2];

    const since = "2026-04-26T05:31:00.000Z";
    handlers.onWaiting(since);
    expect(useExecutionStore.getState().auditWaitSince).toBe(since);

    handlers.onDisconnected();
    expect(useExecutionStore.getState().wsDisconnected).toBe(true);
    // Nobody knows while the connection is lost. The new one says it again.
    expect(useExecutionStore.getState().auditWaitSince).toBeNull();

    handlers.onConnected();
    expect(useExecutionStore.getState().wsDisconnected).toBe(false);

    handlers.onDisconnected();
    handlers.onWaiting(since);
    const progressEvent: RunEvent = {
      run_id: "run-1",
      timestamp: "2026-04-26T05:32:00.000Z",
      event_type: "progress",
      data: {
        source_rows_processed: 3,
        tokens_succeeded: 2,
        tokens_failed: 0,
        tokens_quarantined: 0,
        tokens_routed_success: 1,
        tokens_routed_failure: 0,
      },
    };
    handlers.onProgress(progressEvent, progressEvent.data);
    expect(useExecutionStore.getState().wsDisconnected).toBe(false);
    // The server says when the wait ends. An event does not.
    expect(useExecutionStore.getState().auditWaitSince).toBe(since);
    handlers.onWaiting(null);
    expect(useExecutionStore.getState().auditWaitSince).toBeNull();

    // The run is still live, but this connection was replaced.
    useExecutionStore.getState().connectWebSocket("run-1");
    handlers.onWaiting(since);
    expect(useExecutionStore.getState().auditWaitSince).toBeNull();
  });

  it("surfaces run-unavailable websocket closes without leaving reconnect state active", () => {
    const close = vi.fn();
    (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close });
    useExecutionStore.setState({
      runs: [makeRun()],
      activeRunId: "run-1",
      wsDisconnected: true,
    });

    useExecutionStore.getState().connectWebSocket("run-1");
    const handlers = (connectToRun as ReturnType<typeof vi.fn>).mock.calls[0][2];

    handlers.onRunUnavailable();

    expect(useExecutionStore.getState().wsDisconnected).toBe(false);
    expect(useExecutionStore.getState().error).toBe(
      "Run is unavailable or you do not have access.",
    );
  });

  // Store-owned recovery after the stream ends (polling audit 2026-09-22,
  // finding 1). Until now the only REST fallback was InlineRunResults' 3s
  // loop, which unmounts with the Run tab, so a 1011 close off the Run tab
  // left the run live-looking until the next visit.
  describe("recovery poll after the stream ends", () => {
    function armLiveRun(): void {
      useExecutionStore.setState({
        runs: [makeRun()],
        activeRunId: "run-1",
        activeRunSessionId: "session-1",
        progress: {
          source_rows_processed: 0,
          tokens_succeeded: 0,
          tokens_failed: 0,
          tokens_quarantined: 0,
          tokens_routed_success: 0,
          tokens_routed_failure: 0,
          accounting: null,
          recent_errors: [],
          status: "running",
        },
      });
      useSessionStore.setState({ activeSessionId: "session-1" } as never);
    }

    beforeEach(() => {
      vi.useFakeTimers();
    });

    afterEach(() => {
      useExecutionStore.getState().reset();
      vi.useRealTimers();
    });

    it("polls run status with no Run tab mounted until the run reports terminal", async () => {
      const { fetchRuns } = await import("@/api/client");
      (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close: vi.fn() });
      (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue([makeRun()]);
      armLiveRun();
      useExecutionStore.getState().connectWebSocket("run-1");
      const handlers = (connectToRun as ReturnType<typeof vi.fn>).mock.calls[0][2];

      handlers.onStreamEnded();

      await vi.advanceTimersByTimeAsync(3000);
      expect(fetchRuns).toHaveBeenCalledTimes(1);
      expect(useExecutionStore.getState().progress?.status).toBe("running");

      (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue([
        makeRun({ status: "completed", finished_at: "2026-04-26T05:40:00.000Z" }),
      ]);
      await vi.advanceTimersByTimeAsync(3000);
      expect(fetchRuns).toHaveBeenCalledTimes(2);
      expect(useExecutionStore.getState().progress?.status).toBe("completed");
      expect(useExecutionStore.getState().lastRunOutcome).toEqual({
        runId: "run-1",
        status: "completed",
        sessionId: "session-1",
      });

      // Terminal reached: the poll retires itself rather than hammering REST.
      await vi.advanceTimersByTimeAsync(9000);
      expect(fetchRuns).toHaveBeenCalledTimes(2);
    });

    it("does not poll when the stream ends on an already-terminal run", async () => {
      const { fetchRuns } = await import("@/api/client");
      (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close: vi.fn() });
      armLiveRun();
      useExecutionStore.getState().connectWebSocket("run-1");
      const handlers = (connectToRun as ReturnType<typeof vi.fn>).mock.calls[0][2];
      useExecutionStore.setState((state) => ({
        progress: { ...state.progress!, status: "completed" },
      }));

      handlers.onStreamEnded();

      await vi.advanceTimersByTimeAsync(9000);
      expect(fetchRuns).not.toHaveBeenCalled();
    });

    it("retires the recovery poll when a new connection supersedes it", async () => {
      const { fetchRuns } = await import("@/api/client");
      (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close: vi.fn() });
      (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue([makeRun()]);
      armLiveRun();
      useExecutionStore.getState().connectWebSocket("run-1");
      const handlers = (connectToRun as ReturnType<typeof vi.fn>).mock.calls[0][2];
      handlers.onStreamEnded();

      useExecutionStore.getState().connectWebSocket("run-2");

      await vi.advanceTimersByTimeAsync(9000);
      expect(fetchRuns).not.toHaveBeenCalled();
    });

    it("retires the recovery poll on reset", async () => {
      const { fetchRuns } = await import("@/api/client");
      (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close: vi.fn() });
      (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue([makeRun()]);
      armLiveRun();
      useExecutionStore.getState().connectWebSocket("run-1");
      const handlers = (connectToRun as ReturnType<typeof vi.fn>).mock.calls[0][2];
      handlers.onStreamEnded();

      useExecutionStore.getState().reset();

      await vi.advanceTimersByTimeAsync(9000);
      expect(fetchRuns).not.toHaveBeenCalled();
    });

    // A degraded server is exactly when a read outlasts the interval, and
    // overlapping reads answer out of order. The guard is module-global, so
    // both tests below settle every read they start before finishing —
    // otherwise a pending claim leaks into the next test.
    function deferredRuns(): { promise: Promise<Run[]>; resolve: (runs: Run[]) => void } {
      let resolve!: (runs: Run[]) => void;
      const promise = new Promise<Run[]>((r) => {
        resolve = r;
      });
      return { promise, resolve };
    }

    it("never starts a second read while one is still pending", async () => {
      const { fetchRuns } = await import("@/api/client");
      (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close: vi.fn() });
      const slow = deferredRuns();
      (fetchRuns as ReturnType<typeof vi.fn>).mockReturnValueOnce(slow.promise);
      (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue([makeRun()]);
      armLiveRun();
      useExecutionStore.getState().connectWebSocket("run-1");
      const handlers = (connectToRun as ReturnType<typeof vi.fn>).mock.calls[0][2];
      handlers.onStreamEnded();

      await vi.advanceTimersByTimeAsync(3000);
      expect(fetchRuns).toHaveBeenCalledTimes(1);

      // Three more ticks elapse with the first read still outstanding.
      await vi.advanceTimersByTimeAsync(9000);
      expect(fetchRuns).toHaveBeenCalledTimes(1);

      // Once it settles, the next tick reads again.
      slow.resolve([makeRun()]);
      await vi.advanceTimersByTimeAsync(3000);
      expect(fetchRuns).toHaveBeenCalledTimes(2);
    });

    it("stops waiting on a read that never settles once it goes stale", async () => {
      const { fetchRuns } = await import("@/api/client");
      (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close: vi.fn() });
      const hung = deferredRuns();
      (fetchRuns as ReturnType<typeof vi.fn>).mockReturnValueOnce(hung.promise);
      (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue([makeRun()]);
      armLiveRun();
      useExecutionStore.getState().connectWebSocket("run-1");
      const handlers = (connectToRun as ReturnType<typeof vi.fn>).mock.calls[0][2];
      handlers.onStreamEnded();

      await vi.advanceTimersByTimeAsync(3000);
      expect(fetchRuns).toHaveBeenCalledTimes(1);

      // Inside the 30s bound the hung read still holds the poll off...
      await vi.advanceTimersByTimeAsync(27_000);
      expect(fetchRuns).toHaveBeenCalledTimes(1);

      // ...and past it recovery resumes rather than stopping for good.
      await vi.advanceTimersByTimeAsync(3000);
      expect(fetchRuns).toHaveBeenCalledTimes(2);

      hung.resolve([makeRun()]);
      await vi.advanceTimersByTimeAsync(0);
    });
  });
});

describe("executionStore.loadRuns", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useExecutionStore.getState().reset();
    resetInterpretationStore();
    useSessionStore.setState({ activeSessionId: "session-1" } as never);
  });

  it("returns loaded after applying the current session's run list", async () => {
    const { fetchRuns } = await import("@/api/client");
    const currentRuns = [makeRun({ id: "run-current" })];
    (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue(currentRuns);

    const outcome = await useExecutionStore.getState().loadRuns("session-1");

    expect(outcome).toBe("loaded");
    expect(useExecutionStore.getState().runs).toEqual(currentRuns);
  });

  it("drops a run-list response that resolves after the active session changes", async () => {
    const { fetchRuns } = await import("@/api/client");
    const pendingRuns = deferred<Run[]>();
    (fetchRuns as ReturnType<typeof vi.fn>).mockReturnValue(pendingRuns.promise);
    const currentRun = makeRun({
      id: "run-session-2",
      session_id: "session-2",
    });
    useExecutionStore.setState({ runs: [currentRun] });

    const loadPromise = useExecutionStore.getState().loadRuns("session-1");
    useSessionStore.setState({ activeSessionId: "session-2" } as never);
    pendingRuns.resolve([
      makeRun({
        id: "run-stale-session-1",
        session_id: "session-1",
      }),
    ]);
    const outcome = await loadPromise;

    expect(outcome).toBe("stale");
    expect(useExecutionStore.getState().runs).toEqual([currentRun]);
  });

  it("returns unavailable without discarding cached runs when fetching fails", async () => {
    const { fetchRuns } = await import("@/api/client");
    const cachedRun = makeRun({ id: "run-cached" });
    useExecutionStore.setState({ runs: [cachedRun] });
    (fetchRuns as ReturnType<typeof vi.fn>).mockRejectedValue(
      new Error("network down"),
    );

    const outcome = await useExecutionStore.getState().loadRuns("session-1");

    expect(outcome).toBe("unavailable");
    expect(useExecutionStore.getState().runs).toEqual([cachedRun]);
  });
});

// Reload-resilience (elspeth-90db33baac): a page reload during a running
// pipeline used to lose activeRunId + the WebSocket, leaving the run
// uncancellable from the UI. rehydrateActiveRun (fired from
// stores/subscriptions.ts on session activation) must reattach both.
describe("executionStore.rehydrateActiveRun", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useExecutionStore.getState().reset();
    resetInterpretationStore();
    useSessionStore.setState({ activeSessionId: "session-1" } as never);
  });

  it("restores activeRunId, seeds progress, and reconnects the WebSocket when a running run exists", async () => {
    const { fetchRuns } = await import("@/api/client");
    const liveRun = makeRun({ id: "run-live", status: "running" });
    (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue([
      makeRun({ id: "run-old", status: "completed" }),
      liveRun,
    ]);
    (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close: vi.fn() });

    await useExecutionStore.getState().rehydrateActiveRun("session-1");

    const state = useExecutionStore.getState();
    expect(state.runs).toHaveLength(2);
    expect(state.activeRunId).toBe("run-live");
    expect(state.progress?.status).toBe("running");
    expect(state.progress?.cancel_requested).toBe(false);
    expect(connectToRun).toHaveBeenCalledTimes(1);
    expect(connectToRun).toHaveBeenCalledWith(
      "run-live",
      expect.any(Function),
      expect.any(Object),
    );
  });

  it("does not attach a run whose record is damaged, and attaches it once the record is repaired", async () => {
    const { fetchRuns } = await import("@/api/client");
    const damaged = makeRun({
      id: "run-damaged",
      status: "running",
      accounting: null,
      accounting_corruption: { landscape_run_id: "run-damaged", violations: ["This run's record is damaged."] },
    });
    (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue([damaged]);
    (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close: vi.fn() });

    await useExecutionStore.getState().rehydrateActiveRun("session-1");

    expect(useExecutionStore.getState().runs).toHaveLength(1);
    expect(useExecutionStore.getState().activeRunId).toBeNull();
    expect(useExecutionStore.getState().progress).toBeNull();
    expect(connectToRun).not.toHaveBeenCalled();

    (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue([{ ...damaged, accounting_corruption: null }]);
    await useExecutionStore.getState().loadRuns("session-1");

    expect(useExecutionStore.getState().activeRunId).toBe("run-damaged");
    expect(connectToRun).toHaveBeenCalledTimes(1);
  });

  it("lets go of the run it follows when the list reports its record damaged", async () => {
    const { fetchRuns } = await import("@/api/client");
    const live = makeRun({ id: "run-live", status: "running" });
    const close = vi.fn();
    (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue([live]);
    (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close });
    await useExecutionStore.getState().rehydrateActiveRun("session-1");
    expect(useExecutionStore.getState().activeRunId).toBe("run-live");

    (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue([
      {
        ...live,
        accounting: null,
        accounting_corruption: { landscape_run_id: "run-live", violations: ["This run's record is damaged."] },
      },
    ]);
    await useExecutionStore.getState().loadRuns("session-1");

    expect(useExecutionStore.getState().activeRunId).toBeNull();
    expect(useExecutionStore.getState().progress).toBeNull();
    expect(close).toHaveBeenCalled();
    expect(connectToRun).toHaveBeenCalledTimes(1);
  });

  // The launch-session stamp has TWO write sites and only execute()'s was
  // covered. rehydrate is the page-reload-during-a-live-run path — precisely
  // where a terminal WS event arrives later — so an unstamped rehydrate makes
  // applyRunEvent copy sessionId: null into lastRunOutcome, RunOutcomeNotice
  // dispatch {tab:"run", sessionId:null}, and ArtifactWorkspace DROP the
  // intent as a session mismatch: "View run" silently no-ops while still
  // acknowledging the toast away.
  it("stamps the rehydrated session as the run's launch session", async () => {
    const { fetchRuns } = await import("@/api/client");
    (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue([
      makeRun({ id: "run-live", status: "running" }),
    ]);
    (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close: vi.fn() });

    await useExecutionStore.getState().rehydrateActiveRun("session-1");

    expect(useExecutionStore.getState().activeRunSessionId).toBe("session-1");
  });

  it("routes a terminal event after rehydration to the rehydrated session, not null", async () => {
    const { fetchRuns } = await import("@/api/client");
    (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue([
      makeRun({ id: "run-live", status: "running" }),
    ]);
    (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close: vi.fn() });

    await useExecutionStore.getState().rehydrateActiveRun("session-1");

    // rehydrateActiveRun opens the socket itself; take the handlers it
    // registered rather than re-connecting, so this exercises the real
    // reload path end to end.
    const handlers = (connectToRun as ReturnType<typeof vi.fn>).mock
      .calls[0][2] as Record<
      string,
      (event: RunEvent, data: RunEvent["data"]) => void
    >;
    const completedEvent: RunEvent = {
      run_id: "run-live",
      timestamp: "2026-04-26T05:32:08.000Z",
      event_type: "completed",
      data: {
        status: "completed",
        accounting: makeAccounting(),
        landscape_run_id: "landscape-run-1",
      },
    };

    handlers.onComplete(completedEvent, completedEvent.data);

    expect(useExecutionStore.getState().lastRunOutcome).toEqual({
      runId: "run-live",
      status: "completed",
      sessionId: "session-1",
    });
  });

  it("also reattaches a queued (pending) run", async () => {
    const { fetchRuns } = await import("@/api/client");
    (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue([
      makeRun({ id: "run-queued", status: "pending" }),
    ]);
    (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close: vi.fn() });

    await useExecutionStore.getState().rehydrateActiveRun("session-1");

    expect(useExecutionStore.getState().activeRunId).toBe("run-queued");
    expect(useExecutionStore.getState().progress?.status).toBe("pending");
    expect(connectToRun).toHaveBeenCalledWith(
      "run-queued",
      expect.any(Function),
      expect.any(Object),
    );
  });

  it("moves an attached queued run to running on a poll without a progress event", async () => {
    const { fetchRuns } = await import("@/api/client");
    vi.mocked(fetchRuns).mockResolvedValueOnce([makeRun({ id: "run-queued", status: "pending" })])
      .mockResolvedValueOnce([makeRun({ id: "run-queued", status: "running" })]);
    vi.mocked(connectToRun).mockReturnValue({ close: vi.fn() } as never);

    await useExecutionStore.getState().rehydrateActiveRun("session-1");
    expect(useExecutionStore.getState().progress?.status).toBe("pending");
    await useExecutionStore.getState().loadRuns("session-1");
    expect(useExecutionStore.getState().progress?.status).toBe("running");
    expect(connectToRun).toHaveBeenCalledTimes(1);
  });

  it("does not connect when every run is terminal", async () => {
    const { fetchRuns } = await import("@/api/client");
    (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue([
      makeRun({ id: "run-done", status: "completed" }),
      makeRun({ id: "run-bad", status: "failed" }),
    ]);

    await useExecutionStore.getState().rehydrateActiveRun("session-1");

    const state = useExecutionStore.getState();
    expect(state.runs).toHaveLength(2);
    expect(state.activeRunId).toBeNull();
    expect(state.progress).toBeNull();
    expect(connectToRun).not.toHaveBeenCalled();
  });

  it("does not stomp a run that execute() already owns", async () => {
    const { fetchRuns } = await import("@/api/client");
    (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue([
      makeRun({ id: "run-live", status: "running" }),
    ]);
    useExecutionStore.setState({ activeRunId: "run-live" });

    await useExecutionStore.getState().rehydrateActiveRun("session-1");

    expect(connectToRun).not.toHaveBeenCalled();
  });

  // A run this tab did not start — an agent, the API, another browser tab —
  // begins while the session is already open, so no session change ever fires
  // rehydrateActiveRun. The Run tab's own poll (loadRuns) is the only thing
  // that sees it. Unattached, the tab rendered a bare toolbar whose only
  // content was the "Runs (n)" drawer, with no live progress until a reload.
  it("attaches to a live run the runs poll discovers mid-session", async () => {
    const { fetchRuns } = await import("@/api/client");
    (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue([
      makeRun({ id: "run-external", status: "running" }),
    ]);
    (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close: vi.fn() });

    await useExecutionStore.getState().loadRuns("session-1");

    const state = useExecutionStore.getState();
    expect(state.activeRunId).toBe("run-external");
    expect(state.activeRunSessionId).toBe("session-1");
    expect(state.progress?.status).toBe("running");
    expect(connectToRun).toHaveBeenCalledTimes(1);

    // The 3s poll keeps firing while the run is live: it must not reconnect.
    await useExecutionStore.getState().loadRuns("session-1");
    expect(connectToRun).toHaveBeenCalledTimes(1);
  });

  it("moves from a finished run to a newer live one, but never off a run still in flight", async () => {
    const { fetchRuns } = await import("@/api/client");
    (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue([
      makeRun({ id: "run-new", status: "running" }),
      makeRun({ id: "run-mine", status: "running" }),
    ]);
    (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close: vi.fn() });
    const inFlight = { status: "running" } as never;
    useExecutionStore.setState({ activeRunId: "run-mine", progress: inFlight });

    await useExecutionStore.getState().loadRuns("session-1");
    expect(useExecutionStore.getState().activeRunId).toBe("run-mine");
    expect(connectToRun).not.toHaveBeenCalled();

    useExecutionStore.setState({ activeRunId: "run-mine", progress: { status: "completed" } as never });
    (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue([
      makeRun({ id: "run-new", status: "running" }),
      makeRun({ id: "run-mine", status: "completed" }),
    ]);
    await useExecutionStore.getState().loadRuns("session-1");
    expect(useExecutionStore.getState().activeRunId).toBe("run-new");
    expect(connectToRun).toHaveBeenCalledTimes(1);
  });

  it("drops a response that resolves after the active session changes", async () => {
    const { fetchRuns } = await import("@/api/client");
    const pendingRuns = deferred<Run[]>();
    (fetchRuns as ReturnType<typeof vi.fn>).mockReturnValue(pendingRuns.promise);

    const rehydratePromise = useExecutionStore
      .getState()
      .rehydrateActiveRun("session-1");
    useSessionStore.setState({ activeSessionId: "session-2" } as never);
    pendingRuns.resolve([makeRun({ id: "run-live", status: "running" })]);
    await rehydratePromise;

    expect(useExecutionStore.getState().activeRunId).toBeNull();
    expect(connectToRun).not.toHaveBeenCalled();
  });

  it("swallows fetch failures (non-critical, polling retries)", async () => {
    const { fetchRuns } = await import("@/api/client");
    (fetchRuns as ReturnType<typeof vi.fn>).mockRejectedValue(
      new Error("network down"),
    );

    await expect(
      useExecutionStore.getState().rehydrateActiveRun("session-1"),
    ).resolves.toBeUndefined();
    expect(useExecutionStore.getState().activeRunId).toBeNull();
  });
});

// Pre-run egress disclosure opt-out (elspeth-c18ad229cc): per-session,
// in-memory, survives reset() (which fires on every session switch) and is
// flushed only by clearRunDisclosureAcks (auth identity change).
describe("executionStore run-disclosure acknowledgements", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useExecutionStore.getState().clearRunDisclosureAcks();
    useExecutionStore.getState().reset();
  });

  it("records an acknowledgement per session and preserves it across reset()", () => {
    useExecutionStore.getState().acknowledgeRunDisclosure("sess-1");
    expect(
      useExecutionStore.getState().runDisclosureAckBySession["sess-1"],
    ).toBe(true);
    expect(
      useExecutionStore.getState().runDisclosureAckBySession["sess-2"],
    ).toBeUndefined();

    useExecutionStore.getState().reset();
    expect(
      useExecutionStore.getState().runDisclosureAckBySession["sess-1"],
    ).toBe(true);
  });

  it("clearRunDisclosureAcks flushes every acknowledgement", () => {
    useExecutionStore.getState().acknowledgeRunDisclosure("sess-1");
    useExecutionStore.getState().acknowledgeRunDisclosure("sess-2");
    useExecutionStore.getState().clearRunDisclosureAcks();
    expect(useExecutionStore.getState().runDisclosureAckBySession).toEqual({});
  });
});

// Terminal-outcome surfacing (elspeth-3a7b7c7b37): lastRunOutcome is the
// only run-lifecycle fact readable by always-mounted surfaces (the
// RunOutcomeNotice toast, the Run-tab badge). It must carry the backend's
// VERBATIM terminal status, only for the run this tab owns.
describe("executionStore lastRunOutcome", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useExecutionStore.getState().reset();
    resetInterpretationStore();
    useSessionStore.setState({ activeSessionId: "session-1" } as never);
  });

  type RunEventHandler = (event: RunEvent, data: RunEvent["data"]) => void;

  // Seeds the post-launch state execute() itself writes: activeRunId AND the
  // launch session stamp that travels with it. The stamp is the ONLY session
  // an outcome may carry — the tests below never let the session store's
  // activeSessionId stand in for it.
  function seedActiveRun(
    launchSessionId: string = "session-1",
  ): Record<string, RunEventHandler> {
    const close = vi.fn();
    (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close });
    useExecutionStore.setState({
      runs: [makeRun()],
      activeRunId: "run-1",
      activeRunSessionId: launchSessionId,
      progress: {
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
      },
    });
    useExecutionStore.getState().connectWebSocket("run-1");
    return (connectToRun as ReturnType<typeof vi.fn>).mock
      .calls[0][2] as Record<string, RunEventHandler>;
  }

  it("records the verbatim backend status for a completed_with_failures run", () => {
    const handlers = seedActiveRun();
    const completedEvent: RunEvent = {
      run_id: "run-1",
      timestamp: "2026-04-26T05:32:08.000Z",
      event_type: "completed",
      data: {
        status: "completed_with_failures",
        accounting: makeAccounting(),
        landscape_run_id: "landscape-run-1",
      },
    };

    handlers.onComplete(completedEvent, completedEvent.data);

    expect(useExecutionStore.getState().lastRunOutcome).toEqual({
      runId: "run-1",
      status: "completed_with_failures",
      sessionId: "session-1",
    });
  });

  it("records a FAILED terminal outcome for the active run", () => {
    const handlers = seedActiveRun();
    const failedEvent: RunEvent = {
      run_id: "run-1",
      timestamp: "2026-04-26T05:32:08.000Z",
      event_type: "failed",
      data: {
        status: "failed",
        detail: "Pipeline execution failed (FrameworkBugError)",
        node_id: null,
      },
    };

    handlers.onFailed(failedEvent, failedEvent.data);

    expect(useExecutionStore.getState().lastRunOutcome).toEqual({
      runId: "run-1",
      status: "failed",
      sessionId: "session-1",
    });
  });

  it("records a cancelled terminal outcome for the active run", () => {
    const handlers = seedActiveRun();
    const cancelledEvent: RunEvent = {
      run_id: "run-1",
      timestamp: "2026-04-26T05:32:08.000Z",
      event_type: "cancelled",
      data: {
        status: "cancelled",
        source_rows_processed: 1,
        tokens_succeeded: 0,
        tokens_failed: 0,
        tokens_quarantined: 0,
        tokens_routed_success: 0,
        tokens_routed_failure: 0,
      },
    };

    handlers.onCancelled(cancelledEvent, cancelledEvent.data);

    expect(useExecutionStore.getState().lastRunOutcome).toEqual({
      runId: "run-1",
      status: "cancelled",
      sessionId: "session-1",
    });
  });

  it("does not record an outcome from a terminal event for a non-active run", () => {
    const handlers = seedActiveRun();
    const staleEvent: RunEvent = {
      run_id: "run-other",
      timestamp: "2026-04-26T05:32:08.000Z",
      event_type: "failed",
      data: { status: "failed", detail: "stale", node_id: null },
    };

    handlers.onFailed(staleEvent, staleEvent.data);

    expect(useExecutionStore.getState().lastRunOutcome).toBeNull();
  });

  it("does not record an outcome from non-terminal progress events", () => {
    const handlers = seedActiveRun();
    const progressEvent: RunEvent = {
      run_id: "run-1",
      timestamp: "2026-04-26T05:32:00.000Z",
      event_type: "progress",
      data: {
        source_rows_processed: 3,
        tokens_succeeded: 2,
        tokens_failed: 0,
        tokens_quarantined: 0,
        tokens_routed_success: 0,
        tokens_routed_failure: 0,
      },
    };

    handlers.onProgress(progressEvent, progressEvent.data);

    expect(useExecutionStore.getState().lastRunOutcome).toBeNull();
  });

  it("acknowledgeRunOutcome clears the outcome", () => {
    useExecutionStore.setState({
      lastRunOutcome: { runId: "run-1", status: "completed", sessionId: "session-1" },
    });

    useExecutionStore.getState().acknowledgeRunOutcome();

    expect(useExecutionStore.getState().lastRunOutcome).toBeNull();
  });

  it("dismissError clears only the stored error", () => {
    const outcome = { runId: "run-1", status: "failed", sessionId: "session-1" } as const;
    const keptValidationResult = makeValidationResult({ is_valid: true });
    useExecutionStore.setState({
      error: "A run is already in progress for this pipeline.",
      validationError: "kept",
      lastRunOutcome: outcome,
      // dismissError is the Run-button "Dismiss" affordance for a launch
      // failure; it must not also cancel an in-flight run's spinner or
      // discard the last validation result out from under the Checks tab
      // (the store's own `dismissError` docstring: "One field, one
      // acknowledgement").
      validationResult: keptValidationResult,
      isExecuting: true,
    });

    useExecutionStore.getState().dismissError();

    const state = useExecutionStore.getState();
    expect(state.error).toBeNull();
    expect(state.validationError).toBe("kept");
    expect(state.lastRunOutcome).toEqual(outcome);
    expect(state.validationResult).toBe(keptValidationResult);
    expect(state.isExecuting).toBe(true);
  });

  it("reset clears the outcome", () => {
    useExecutionStore.setState({
      lastRunOutcome: { runId: "run-1", status: "failed", sessionId: "session-1" },
    });

    useExecutionStore.getState().reset();

    expect(useExecutionStore.getState().lastRunOutcome).toBeNull();
  });

  it("a fresh launch supersedes an unacknowledged outcome", async () => {
    const { executePipeline, fetchRuns } = await import("@/api/client");
    (executePipeline as ReturnType<typeof vi.fn>).mockResolvedValue({
      run_id: "run-2",
    });
    (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue([]);
    (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close: vi.fn() });
    useSessionStore.setState({
      activeSessionId: "session-1",
      compositionState: { id: "state-1", version: 1, sources: {}, nodes: [], edges: [], outputs: [] },
    } as never);
    useExecutionStore.setState({
      lastRunOutcome: { runId: "run-1", status: "failed", sessionId: "session-1" },
    });

    const runId = await useExecutionStore.getState().execute("session-1");

    expect(runId).toBe("run-2");
    expect(useExecutionStore.getState().lastRunOutcome).toBeNull();
  });

  // The session-switch window (elspeth-3a7b7c7b37): a session switch commits
  // useSessionStore.activeSessionId BEFORE useSession's passive effect calls
  // reset(), so a WS terminal event can land while activeSessionId already
  // names the NEW session but the store still owns the OLD run. Reading the
  // session store at event time mis-files the outcome under the session the
  // user just moved to, where RunOutcomeNotice would surface a stranger's
  // run. The launch stamp is the only attribution that survives that window.
  it("stamps the LAUNCH session, not the session active when the terminal event lands", () => {
    const handlers = seedActiveRun("session-A");
    useSessionStore.setState({ activeSessionId: "session-B" } as never);
    const completedEvent: RunEvent = {
      run_id: "run-1",
      timestamp: "2026-04-26T05:32:08.000Z",
      event_type: "completed",
      data: {
        status: "completed",
        accounting: makeAccounting(),
        landscape_run_id: "landscape-run-1",
      },
    };

    handlers.onComplete(completedEvent, completedEvent.data);

    expect(useExecutionStore.getState().lastRunOutcome).toEqual({
      runId: "run-1",
      status: "completed",
      sessionId: "session-A",
    });
  });

  it("execute stamps the launching session onto activeRunSessionId", async () => {
    const { executePipeline, fetchRuns } = await import("@/api/client");
    (executePipeline as ReturnType<typeof vi.fn>).mockResolvedValue({
      run_id: "run-2",
    });
    (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue([]);
    (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close: vi.fn() });
    useSessionStore.setState({
      activeSessionId: "session-1",
      compositionState: { id: "state-1", version: 1, sources: {}, nodes: [], edges: [], outputs: [] },
    } as never);

    await useExecutionStore.getState().execute("session-1");

    expect(useExecutionStore.getState().activeRunSessionId).toBe("session-1");
  });

  it("reset clears the launch session stamp with the run", () => {
    useExecutionStore.setState({
      activeRunId: "run-1",
      activeRunSessionId: "session-1",
    });

    useExecutionStore.getState().reset();

    expect(useExecutionStore.getState().activeRunId).toBeNull();
    expect(useExecutionStore.getState().activeRunSessionId).toBeNull();
  });
});

// Degraded-path reconciliation (elspeth-3a7b7c7b37): when the WebSocket drops
// its terminal event, the 3s loadRuns poll is the only remaining evidence the
// run finished. loadRuns must convert that evidence into the same two facts
// the WS branch writes — a recorded outcome and a reconciled progress.status —
// and must do so ONLY for the run this tab owns.
describe("executionStore loadRuns degraded-path reconciliation", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useExecutionStore.getState().reset();
    resetInterpretationStore();
    useSessionStore.setState({ activeSessionId: "session-1" } as never);
  });

  function inFlightProgress() {
    return {
      source_rows_processed: 2,
      tokens_succeeded: 1,
      tokens_failed: 0,
      tokens_quarantined: 0,
      tokens_routed_success: 0,
      tokens_routed_failure: 0,
      cancel_requested: true,
      accounting: null,
      recent_errors: [],
      status: "running",
    } satisfies RunProgress;
  }

  it.each(["failed", "cancelled"] as const)(
    "clears all live figures on %s, then uses the final accounting even after a duplicate event",
    async (status) => {
      const { fetchRuns } = await import("@/api/client");
      const pending = deferred<Run[]>();
      vi.mocked(fetchRuns).mockReturnValueOnce(pending.promise);
      vi.mocked(connectToRun).mockReturnValue({ close: vi.fn() });
      const snapshot = makeAccounting();
      useExecutionStore.setState({
        runs: [makeRun({ accounting: snapshot })],
        activeRunId: "run-1", activeRunSessionId: "session-1",
        progress: {
          ...inFlightProgress(), accounting: snapshot, tokens_failed: 1,
          tokens_quarantined: 1, tokens_routed_success: 1, tokens_routed_failure: 1,
        },
      });
      useExecutionStore.getState().connectWebSocket("run-1");
      const handlers = vi.mocked(connectToRun).mock.calls[0][2];
      const send = () => {
        const envelope = { run_id: "run-1", timestamp: "2026-04-26T05:32:08.000Z" };
        if (status === "failed") {
          const data = { status, detail: "Processing stopped.", node_id: null };
          handlers.onFailed({ ...envelope, event_type: status, data }, data);
        } else {
          const data = {
            status, source_rows_processed: 3, tokens_succeeded: 1, tokens_failed: 1,
            tokens_quarantined: 0, tokens_routed_success: 1, tokens_routed_failure: 0,
          };
          handlers.onCancelled({ ...envelope, event_type: status, data }, data);
        }
      };
      send();
      expect(useExecutionStore.getState().progress).toMatchObject({
        status, accounting: null, source_rows_processed: null, tokens_succeeded: null, tokens_failed: null,
        tokens_quarantined: null, tokens_routed_success: null, tokens_routed_failure: null,
      });
      expect(useExecutionStore.getState().runs[0].accounting).toBeNull();
      const accounting = makeAccounting({
        tokens: { ...snapshot.tokens, succeeded: 9320, failed: 3 },
        routing: { routed_success: 4, routed_failure: 2, quarantined: 1, discarded: 0 },
      });
      const final = makeRun({ status, accounting, error: status === "failed" ? "Processing stopped." : null });
      pending.resolve([final]);
      await pending.promise;
      const expected = {
        status, accounting, source_rows_processed: 1, tokens_succeeded: 9320, tokens_failed: 3,
        tokens_quarantined: 1, tokens_routed_success: 4, tokens_routed_failure: 2,
      };
      expect(useExecutionStore.getState().progress).toMatchObject(expected);
      vi.mocked(fetchRuns).mockResolvedValueOnce([final]);
      send();
      expect(useExecutionStore.getState().progress).toMatchObject(expected);
    },
  );

  it("removes live figures on a terminal cancel response without accounting", async () => {
    const { cancelRun, fetchRuns } = await import("@/api/client");
    const pending = deferred<Run[]>();
    vi.mocked(fetchRuns).mockReturnValueOnce(pending.promise);
    vi.mocked(cancelRun).mockResolvedValueOnce({ status: "cancelled", cancel_requested: false });
    useExecutionStore.setState({
      runs: [makeRun({ accounting: makeAccounting() })], activeRunId: "run-1", activeRunSessionId: "session-1",
      progress: { ...inFlightProgress(), accounting: makeAccounting() },
    });
    await useExecutionStore.getState().cancel("run-1");
    expect(useExecutionStore.getState().progress).toMatchObject({
      status: "cancelled", source_rows_processed: null, accounting: null,
    });
    expect(useExecutionStore.getState().runs[0].accounting).toBeNull();
    pending.resolve([makeRun({ status: "cancelled", accounting: makeAccounting() })]);
    await pending.promise;
    expect(useExecutionStore.getState().progress).toMatchObject({
      status: "cancelled", source_rows_processed: 1, tokens_succeeded: 9323,
    });
  });

  it("moves queued progress forward when the active run row is running", async () => {
    const { fetchRuns } = await import("@/api/client");
    vi.mocked(fetchRuns).mockResolvedValue([makeRun({ status: "running" })]);
    useExecutionStore.setState({
      activeRunId: "run-1",
      activeRunSessionId: "session-1",
      progress: { ...inFlightProgress(), status: "pending" },
    });

    await useExecutionStore.getState().loadRuns("session-1");

    const state = useExecutionStore.getState();
    expect(state.progress?.status).toBe("running");
    expect(state.lastRunOutcome).toBeNull();
    expect(state.progress?.source_rows_processed).toBe(2);
  });

  it("does not promote pending active progress from another run's running row", async () => {
    const { fetchRuns } = await import("@/api/client");
    // The other run's row comes first, so a selection that matched on status
    // rather than on the active run id would find it before the active row.
    vi.mocked(fetchRuns).mockResolvedValueOnce([
      makeRun({ id: "run-other", status: "running" }),
      makeRun({ status: "pending" }),
    ]);
    useExecutionStore.setState({
      activeRunId: "run-1",
      activeRunSessionId: "session-1",
      progress: { ...inFlightProgress(), status: "pending" },
    });

    expect(await useExecutionStore.getState().loadRuns("session-1")).toBe("loaded");

    const state = useExecutionStore.getState();
    expect(state.runs.map((run) => run.id)).toEqual(["run-other", "run-1"]);
    expect(state.activeRunId).toBe("run-1");
    expect(state.progress?.status).toBe("pending");
  });

  it("keeps event-driven running progress through a stale pending poll", async () => {
    const { fetchRuns } = await import("@/api/client");
    vi.mocked(fetchRuns).mockResolvedValue([makeRun({ status: "pending" })]);
    vi.mocked(connectToRun).mockReturnValue({ close: vi.fn() } as never);
    useExecutionStore.setState({
      activeRunId: "run-1",
      activeRunSessionId: "session-1",
      progress: { ...inFlightProgress(), status: "pending" },
    });
    useExecutionStore.getState().connectWebSocket("run-1");
    const handlers = vi.mocked(connectToRun).mock.calls[0][2];
    const event = {
      run_id: "run-1",
      timestamp: "2026-04-26T05:32:00.000Z",
      event_type: "progress",
      data: { source_rows_processed: 3, tokens_succeeded: 2, tokens_failed: 0,
        tokens_quarantined: 0, tokens_routed_success: 0, tokens_routed_failure: 0 },
    } satisfies RunEvent;
    handlers.onProgress(event, event.data);
    expect(useExecutionStore.getState().progress?.status).toBe("running");

    await useExecutionStore.getState().loadRuns("session-1");

    expect(useExecutionStore.getState().progress?.status).toBe("running");
    expect(useExecutionStore.getState().progress?.source_rows_processed).toBe(3);
  });

  it("does not replace terminal progress with a non-terminal poll", async () => {
    const { fetchRuns } = await import("@/api/client");
    vi.mocked(fetchRuns).mockResolvedValue([makeRun({ status: "running" })]);
    useExecutionStore.setState({
      activeRunId: "run-1",
      activeRunSessionId: "session-1",
      progress: { ...inFlightProgress(), status: "completed" },
      lastRunOutcome: { runId: "run-1", status: "completed", sessionId: "session-1" },
    });

    await useExecutionStore.getState().loadRuns("session-1");

    expect(useExecutionStore.getState().progress?.status).toBe("completed");
    expect(useExecutionStore.getState().lastRunOutcome?.status).toBe("completed");
  });

  it("records the outcome and reconciles progress when the poll finds the active run terminal", async () => {
    const { fetchRuns } = await import("@/api/client");
    const terminalRow = makeRun({
      status: "completed_with_failures",
      accounting: makeAccounting(),
      finished_at: "2026-04-26T05:32:08.000Z",
    });
    (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue([terminalRow]);
    useExecutionStore.setState({
      activeRunId: "run-1",
      activeRunSessionId: "session-1",
      progress: inFlightProgress(),
    });

    const outcome = await useExecutionStore.getState().loadRuns("session-1");

    expect(outcome).toBe("loaded");
    const state = useExecutionStore.getState();
    // Verbatim backend status, stamped with the LAUNCH session — the same
    // contract the WS terminal branch writes.
    expect(state.lastRunOutcome).toEqual({
      runId: "run-1",
      status: "completed_with_failures",
      sessionId: "session-1",
    });
    // ProgressView must stop claiming a live run, and a cancel request that
    // can no longer be honoured must not survive the terminal transition.
    expect(state.progress?.status).toBe("completed_with_failures");
    expect(state.progress?.cancel_requested).toBe(false);
    expect(state.progress?.accounting).toEqual(terminalRow.accounting);
    expect(state.progress).toMatchObject({ source_rows_processed: 1, tokens_succeeded: 9323 });
  });

  it("stamps the launch session on the degraded outcome, not the currently active session", async () => {
    const { fetchRuns } = await import("@/api/client");
    (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue([
      makeRun({ status: "failed", finished_at: "2026-04-26T05:32:08.000Z" }),
    ]);
    useSessionStore.setState({ activeSessionId: "session-B" } as never);
    useExecutionStore.setState({
      activeRunId: "run-1",
      activeRunSessionId: "session-A",
      progress: inFlightProgress(),
    });

    await useExecutionStore.getState().loadRuns("session-B");

    expect(useExecutionStore.getState().lastRunOutcome?.sessionId).toBe(
      "session-A",
    );
  });

  it("does not reconcile a terminal row for a run this tab is not attached to", async () => {
    const { fetchRuns } = await import("@/api/client");
    (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue([
      makeRun({ id: "run-other", status: "failed" }),
      makeRun({ id: "run-1", status: "running" }),
    ]);
    useExecutionStore.setState({
      activeRunId: "run-1",
      activeRunSessionId: "session-1",
      progress: inFlightProgress(),
    });

    await useExecutionStore.getState().loadRuns("session-1");

    const state = useExecutionStore.getState();
    expect(state.lastRunOutcome).toBeNull();
    expect(state.progress?.status).toBe("running");
    expect(state.runs).toHaveLength(2);
  });

  it("does not re-record an outcome once progress already reads terminal", async () => {
    const { fetchRuns } = await import("@/api/client");
    (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue([
      makeRun({ status: "completed", finished_at: "2026-04-26T05:32:08.000Z" }),
    ]);
    useExecutionStore.setState({
      activeRunId: "run-1",
      activeRunSessionId: "session-1",
      progress: { ...inFlightProgress(), status: "completed", cancel_requested: false },
      // The WS branch already recorded and the operator already acknowledged.
      lastRunOutcome: null,
    });

    await useExecutionStore.getState().loadRuns("session-1");

    expect(useExecutionStore.getState().lastRunOutcome).toBeNull();
  });
});

describe("executionStore run publication ordering", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useExecutionStore.getState().reset();
    resetInterpretationStore();
    useSessionStore.setState({ activeSessionId: "session-1" } as never);
  });

  it("drops an older same-session list read after a newer terminal read", async () => {
    const { fetchRuns } = await import("@/api/client");
    const oldRead = deferred<Run[]>();
    const newRead = deferred<Run[]>();
    vi.mocked(fetchRuns).mockReturnValueOnce(oldRead.promise).mockReturnValueOnce(newRead.promise);

    const oldResult = useExecutionStore.getState().loadRuns("session-1");
    const newResult = useExecutionStore.getState().loadRuns("session-1");
    newRead.resolve([makeRun({ status: "completed", finished_at: "2026-04-26T05:32:08.000Z" })]);
    expect(await newResult).toBe("loaded");
    oldRead.resolve([makeRun({ status: "running" })]);
    expect(await oldResult).toBe("stale");
    expect(useExecutionStore.getState().runs[0].status).toBe("completed");
  });

  it("applies an older completed read while a newer overlapping poll is still pending", async () => {
    const { fetchRuns } = await import("@/api/client");
    const oldRead = deferred<Run[]>();
    const newRead = deferred<Run[]>();
    vi.mocked(fetchRuns).mockReturnValueOnce(oldRead.promise).mockReturnValueOnce(newRead.promise);

    const oldResult = useExecutionStore.getState().loadRuns("session-1");
    const newResult = useExecutionStore.getState().loadRuns("session-1");
    oldRead.resolve([makeRun({ status: "running" })]);
    expect(await oldResult).toBe("loaded");
    expect(useExecutionStore.getState().runs[0].status).toBe("running");
    newRead.reject(new Error("temporary read failure"));
    expect(await newResult).toBe("unavailable");
    expect(useExecutionStore.getState().runs[0].status).toBe("running");
  });

  it("drops a rehydration read when a newer list read already settled the run", async () => {
    const { fetchRuns } = await import("@/api/client");
    const oldRead = deferred<Run[]>();
    vi.mocked(fetchRuns)
      .mockReturnValueOnce(oldRead.promise)
      .mockResolvedValueOnce([makeRun({ status: "completed" })]);

    const oldResult = useExecutionStore.getState().rehydrateActiveRun("session-1");
    await useExecutionStore.getState().loadRuns("session-1");
    oldRead.resolve([makeRun({ status: "running" })]);
    await oldResult;
    expect(useExecutionStore.getState().runs[0].status).toBe("completed");
    expect(useExecutionStore.getState().activeRunId).toBeNull();
    expect(connectToRun).not.toHaveBeenCalled();
  });

  it("drops a pre-navigation A read after A to B to A with a fresh A read", async () => {
    const { fetchRuns } = await import("@/api/client");
    const oldRead = deferred<Run[]>();
    vi.mocked(fetchRuns)
      .mockReturnValueOnce(oldRead.promise)
      .mockResolvedValueOnce([makeRun({ status: "completed" })]);

    const oldResult = useExecutionStore.getState().loadRuns("session-1");
    useSessionStore.setState({ activeSessionId: "session-2" } as never);
    useExecutionStore.getState().reset();
    useSessionStore.setState({ activeSessionId: "session-1" } as never);
    useExecutionStore.getState().reset();
    await useExecutionStore.getState().loadRuns("session-1");
    oldRead.resolve([makeRun({ status: "running" })]);
    expect(await oldResult).toBe("stale");
    expect(useExecutionStore.getState().runs[0].status).toBe("completed");
  });

  it("keeps a terminal status while a later REST row enriches its accounting", async () => {
    const { fetchRuns } = await import("@/api/client");
    useExecutionStore.setState({
      runs: [makeRun({ status: "completed", accounting: null })],
      activeRunId: "run-1",
      activeRunSessionId: "session-1",
      progress: { status: "completed", accounting: null } as RunProgress,
    });
    vi.mocked(fetchRuns).mockResolvedValue([makeRun({ status: "completed", accounting: makeAccounting() })]);

    await useExecutionStore.getState().loadRuns("session-1");
    expect(useExecutionStore.getState().runs[0].accounting).toEqual(makeAccounting());
    expect(useExecutionStore.getState().progress?.status).toBe("completed");
    expect(useExecutionStore.getState().progress?.accounting).toEqual(makeAccounting());
  });

  it("replaces a prior accounting-corruption projection when final accounting arrives", async () => {
    const { fetchRuns } = await import("@/api/client");
    useExecutionStore.setState({ runs: [makeRun({
      status: "completed",
      accounting: null,
      accounting_corruption: { landscape_run_id: "landscape-run-1", violations: ["incomplete"] },
    })] });
    vi.mocked(fetchRuns).mockResolvedValue([makeRun({
      status: "completed",
      accounting: makeAccounting(),
      accounting_corruption: null,
    })]);

    await useExecutionStore.getState().loadRuns("session-1");
    expect(useExecutionStore.getState().runs[0].accounting).toEqual(makeAccounting());
    expect(useExecutionStore.getState().runs[0].accounting_corruption).toBeNull();
  });

  it("clears stale progress accounting when the terminal REST row reports corruption", async () => {
    const { fetchRuns } = await import("@/api/client");
    useExecutionStore.setState({
      runs: [makeRun({ status: "completed", accounting: makeAccounting() })],
      activeRunId: "run-1", activeRunSessionId: "session-1",
      progress: { status: "completed", accounting: makeAccounting() } as RunProgress,
    });
    vi.mocked(fetchRuns).mockResolvedValue([makeRun({
      status: "completed", accounting: null,
      accounting_corruption: { landscape_run_id: "landscape-run-1", violations: ["closure"] },
    })]);

    await useExecutionStore.getState().loadRuns("session-1");
    expect(useExecutionStore.getState().runs[0].accounting).toBeNull();
    expect(useExecutionStore.getState().runs[0].accounting_corruption?.violations).toEqual(["closure"]);
    expect(useExecutionStore.getState().progress?.accounting).toBeNull();
    expect(useExecutionStore.getState().progress?.source_rows_processed).toBeNull();
  });

  it("keeps a terminal run when an older cancellation acknowledgement arrives", async () => {
    const { cancelRun } = await import("@/api/client");
    const pending = deferred<{ status: "running"; cancel_requested: true }>();
    vi.mocked(cancelRun).mockReturnValue(pending.promise);
    useExecutionStore.setState({
      runs: [makeRun()],
      activeRunId: "run-1",
      activeRunSessionId: "session-1",
      progress: { status: "running" } as RunProgress,
    });

    const cancel = useExecutionStore.getState().cancel("run-1");
    useExecutionStore.setState({
      runs: [makeRun({ status: "cancelled", cancel_requested: false })],
      progress: { status: "cancelled", cancel_requested: false } as RunProgress,
      lastRunOutcome: { runId: "run-1", status: "cancelled", sessionId: "session-1" },
    });
    pending.resolve({ status: "running", cancel_requested: true });
    await cancel;
    expect(useExecutionStore.getState().runs[0].status).toBe("cancelled");
    expect(useExecutionStore.getState().progress).toMatchObject({ status: "cancelled", cancel_requested: false });
    expect(useExecutionStore.getState().lastRunOutcome?.status).toBe("cancelled");
  });

  it("drops an old cancellation error after A to B to A reactivation", async () => {
    const { cancelRun } = await import("@/api/client");
    const pending = deferred<{ status: "running"; cancel_requested: true }>();
    vi.mocked(cancelRun).mockReturnValue(pending.promise);
    useExecutionStore.setState({ runs: [makeRun()], activeRunId: "run-1" });

    const cancel = useExecutionStore.getState().cancel("run-1");
    useSessionStore.setState({ activeSessionId: "session-2" } as never);
    useExecutionStore.getState().reset();
    useSessionStore.setState({ activeSessionId: "session-1" } as never);
    useExecutionStore.getState().reset();
    pending.reject({ detail: "old request failed" });
    await cancel;

    expect(useExecutionStore.getState().error).toBeNull();
  });

  it("ignores late socket progress after a terminal REST result", async () => {
    const { cancelRun } = await import("@/api/client");
    vi.mocked(cancelRun).mockResolvedValue({ status: "cancelled", cancel_requested: false });
    vi.mocked(connectToRun).mockReturnValue({ close: vi.fn() });
    useExecutionStore.setState({
      runs: [makeRun()],
      activeRunId: "run-1",
      activeRunSessionId: "session-1",
      progress: { status: "running", source_rows_processed: 0 } as RunProgress,
    });
    useExecutionStore.getState().connectWebSocket("run-1");
    const handlers = vi.mocked(connectToRun).mock.calls[0][2];
    await useExecutionStore.getState().cancel("run-1");
    const progressData = {
      source_rows_processed: 10,
      tokens_succeeded: 8,
      tokens_failed: 0,
      tokens_quarantined: 0,
      tokens_routed_success: 0,
      tokens_routed_failure: 0,
    };
    const event: RunEvent = {
      run_id: "run-1",
      timestamp: "2026-04-26T05:32:00.000Z",
      event_type: "progress",
      data: progressData,
    };
    handlers.onProgress(event, progressData);
    handlers.onDisconnected?.();
    expect(useExecutionStore.getState().runs[0].status).toBe("cancelled");
    expect(useExecutionStore.getState().progress?.status).toBe("cancelled");
    expect(useExecutionStore.getState().wsDisconnected).toBe(false);
    expect(useExecutionStore.getState().lastRunOutcome?.status).toBe("cancelled");
  });

  it("keeps terminal socket evidence when an earlier recovery read returns live", async () => {
    const { fetchRuns } = await import("@/api/client");
    const oldRead = deferred<Run[]>();
    vi.mocked(fetchRuns).mockReturnValueOnce(oldRead.promise).mockResolvedValue([
      makeRun({ status: "completed", accounting: makeAccounting() }),
    ]);
    vi.mocked(connectToRun).mockReturnValue({ close: vi.fn() });
    useExecutionStore.setState({
      runs: [makeRun()],
      activeRunId: "run-1",
      activeRunSessionId: "session-1",
      progress: { status: "running", accounting: null } as RunProgress,
    });
    const read = useExecutionStore.getState().loadRuns("session-1");
    useExecutionStore.getState().connectWebSocket("run-1");
    const handlers = vi.mocked(connectToRun).mock.calls[0][2];
    const completionData = {
      status: "completed" as const,
      accounting: makeAccounting(),
      landscape_run_id: "landscape-run-1",
    };
    const terminal: RunEvent = {
      run_id: "run-1",
      timestamp: "2026-04-26T05:32:08.000Z",
      event_type: "completed",
      data: completionData,
    };
    handlers.onComplete(terminal, completionData);
    oldRead.resolve([makeRun({ status: "running" })]);
    await read;
    expect(useExecutionStore.getState().runs[0].status).toBe("completed");
    expect(useExecutionStore.getState().progress?.status).toBe("completed");
  });

  it("reconciles conflicting terminal socket evidence with one fresh REST read", async () => {
    const { fetchRuns } = await import("@/api/client");
    vi.mocked(fetchRuns).mockResolvedValue([makeRun({ status: "completed", accounting: makeAccounting() })]);
    vi.mocked(connectToRun).mockReturnValue({ close: vi.fn() });
    useExecutionStore.setState({
      runs: [makeRun({ status: "cancelled" })],
      activeRunId: "run-1",
      activeRunSessionId: "session-1",
      progress: { status: "cancelled", accounting: null } as RunProgress,
      lastRunOutcome: { runId: "run-1", status: "cancelled", sessionId: "session-1" },
    });
    useExecutionStore.getState().connectWebSocket("run-1");
    const handlers = vi.mocked(connectToRun).mock.calls[0][2];
    const completionData = {
      status: "completed" as const,
      accounting: makeAccounting(),
      landscape_run_id: "landscape-run-1",
    };
    const terminal: RunEvent = {
      run_id: "run-1",
      timestamp: "2026-04-26T05:32:08.000Z",
      event_type: "completed",
      data: completionData,
    };
    handlers.onComplete(terminal, completionData);
    handlers.onComplete(terminal, completionData);
    expect(useExecutionStore.getState().progress?.status).toBe("cancelled");
    await Promise.resolve();
    await Promise.resolve();
    expect(fetchRuns).toHaveBeenCalledTimes(1);
    expect(useExecutionStore.getState().runs[0].status).toBe("completed");
    expect(useExecutionStore.getState().progress?.status).toBe("completed");
  });

  it("does not overwrite a terminal outcome from one conflicting REST snapshot", async () => {
    const { fetchRuns } = await import("@/api/client");
    const authoritativeRead = deferred<Run[]>();
    vi.mocked(fetchRuns)
      .mockResolvedValueOnce([makeRun({ status: "failed" })])
      .mockReturnValueOnce(authoritativeRead.promise);
    useExecutionStore.setState({
      runs: [makeRun({ status: "completed" })],
      activeRunId: "run-1",
      activeRunSessionId: "session-1",
      progress: { status: "completed", accounting: null } as RunProgress,
      lastRunOutcome: null,
    });

    await useExecutionStore.getState().loadRuns("session-1");
    expect(fetchRuns).toHaveBeenCalledTimes(2);
    expect(useExecutionStore.getState().runs[0].status).toBe("completed");
    expect(useExecutionStore.getState().progress?.status).toBe("completed");
    expect(useExecutionStore.getState().lastRunOutcome).toBeNull();

    authoritativeRead.resolve([makeRun({ status: "failed" })]);
    await Promise.resolve();
    await Promise.resolve();
    expect(useExecutionStore.getState().runs[0].status).toBe("failed");
    expect(useExecutionStore.getState().progress?.status).toBe("failed");
    expect(useExecutionStore.getState().lastRunOutcome).toBeNull();
    expect(fetchRuns).toHaveBeenCalledTimes(2);
  });

  it("retries a failed terminal reconciliation without another socket event", async () => {
    vi.useFakeTimers();
    try {
      const { fetchRuns } = await import("@/api/client");
      vi.mocked(fetchRuns)
        .mockRejectedValueOnce(new Error("database unavailable"))
        .mockResolvedValueOnce([makeRun({ status: "failed" })]);
      vi.mocked(connectToRun).mockReturnValue({ close: vi.fn() });
      useExecutionStore.setState({
        runs: [makeRun({ status: "completed" })],
        activeRunId: "run-1", activeRunSessionId: "session-1",
        progress: { status: "completed", accounting: null } as RunProgress,
      });
      useExecutionStore.getState().connectWebSocket("run-1");
      const handlers = vi.mocked(connectToRun).mock.calls[0][2];
      const failureData = { status: "failed" as const, detail: "run failed", node_id: null };
      const event: RunEvent = {
        run_id: "run-1", timestamp: "2026-04-26T05:32:08.000Z",
        event_type: "failed", data: failureData,
      };

      handlers.onFailed(event, failureData);
      await Promise.resolve();
      await Promise.resolve();
      expect(fetchRuns).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(1000);
      expect(fetchRuns).toHaveBeenCalledTimes(2);
      expect(useExecutionStore.getState().progress?.status).toBe("failed");
    } finally {
      useExecutionStore.getState().reset();
      vi.useRealTimers();
    }
  });

  it("times out a hung reconciliation read and fences its late response", async () => {
    vi.useFakeTimers();
    try {
      const { fetchRuns } = await import("@/api/client");
      const hungRead = deferred<Run[]>();
      vi.mocked(fetchRuns)
        .mockReturnValueOnce(hungRead.promise)
        .mockRejectedValueOnce(new Error("still unavailable"))
        .mockResolvedValueOnce([makeRun({ status: "failed" })]);
      vi.mocked(connectToRun).mockReturnValue({ close: vi.fn() });
      useExecutionStore.setState({
        runs: [makeRun({ status: "completed" })],
        activeRunId: "run-1", activeRunSessionId: "session-1",
        progress: { status: "completed", accounting: null } as RunProgress,
      });
      useExecutionStore.getState().connectWebSocket("run-1");
      const handlers = vi.mocked(connectToRun).mock.calls[0][2];
      const failureData = { status: "failed" as const, detail: "run failed", node_id: null };
      const event: RunEvent = {
        run_id: "run-1", timestamp: "2026-04-26T05:32:08.000Z",
        event_type: "failed", data: failureData,
      };

      handlers.onFailed(event, failureData);
      expect(fetchRuns).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(5000);
      expect(vi.mocked(fetchRuns).mock.calls[0][1]?.aborted).toBe(true);
      await Promise.resolve();
      await Promise.resolve();
      await vi.advanceTimersByTimeAsync(1000);
      expect(fetchRuns).toHaveBeenCalledTimes(2);
      hungRead.resolve([makeRun({ status: "completed" })]);
      await Promise.resolve();
      await Promise.resolve();
      await vi.advanceTimersByTimeAsync(2000);
      expect(fetchRuns).toHaveBeenCalledTimes(3);
      expect(useExecutionStore.getState().progress?.status).toBe("failed");
    } finally {
      useExecutionStore.getState().reset();
      vi.useRealTimers();
    }
  });

  it("surfaces a final-status warning after every reconciliation read hangs", async () => {
    vi.useFakeTimers();
    try {
      const { fetchRuns } = await import("@/api/client");
      vi.mocked(fetchRuns).mockImplementation(() => new Promise<Run[]>(() => {}));
      vi.mocked(connectToRun).mockReturnValue({ close: vi.fn() });
      useExecutionStore.setState({
        runs: [makeRun({ status: "completed" })],
        activeRunId: "run-1", activeRunSessionId: "session-1",
        progress: { status: "completed", accounting: null } as RunProgress,
      });
      useExecutionStore.getState().connectWebSocket("run-1");
      const handlers = vi.mocked(connectToRun).mock.calls[0][2];
      const failureData = { status: "failed" as const, detail: "run failed", node_id: null };
      const event: RunEvent = {
        run_id: "run-1", timestamp: "2026-04-26T05:32:08.000Z",
        event_type: "failed", data: failureData,
      };

      handlers.onFailed(event, failureData);
      await vi.advanceTimersByTimeAsync(40_000);
      expect(fetchRuns).toHaveBeenCalledTimes(5);
      expect(useExecutionStore.getState().error).toContain("Could not confirm this run's final status");
      await vi.advanceTimersByTimeAsync(30_000);
      expect(fetchRuns).toHaveBeenCalledTimes(5);
    } finally {
      useExecutionStore.getState().reset();
      vi.useRealTimers();
    }
  });

  it("aborts a pending reconciliation when the execution store resets", async () => {
    vi.useFakeTimers();
    try {
      const { fetchRuns } = await import("@/api/client");
      vi.mocked(fetchRuns).mockImplementation(() => new Promise<Run[]>(() => {}));
      vi.mocked(connectToRun).mockReturnValue({ close: vi.fn() });
      useExecutionStore.setState({
        runs: [makeRun({ status: "completed" })],
        activeRunId: "run-1", activeRunSessionId: "session-1",
        progress: { status: "completed", accounting: null } as RunProgress,
      });
      useExecutionStore.getState().connectWebSocket("run-1");
      const handlers = vi.mocked(connectToRun).mock.calls[0][2];
      const failureData = { status: "failed" as const, detail: "run failed", node_id: null };
      const event: RunEvent = {
        run_id: "run-1", timestamp: "2026-04-26T05:32:08.000Z",
        event_type: "failed", data: failureData,
      };

      handlers.onFailed(event, failureData);
      const signal = vi.mocked(fetchRuns).mock.calls[0][1];
      expect(signal?.aborted).toBe(false);
      useExecutionStore.getState().reset();
      expect(signal?.aborted).toBe(true);
      await vi.advanceTimersByTimeAsync(60_000);
      expect(fetchRuns).toHaveBeenCalledTimes(1);
      expect(useExecutionStore.getState().error).toBeNull();
    } finally {
      useExecutionStore.getState().reset();
      vi.useRealTimers();
    }
  });

  it("surfaces a safe final-status warning after bounded reconciliation failures", async () => {
    vi.useFakeTimers();
    try {
      const { fetchRuns } = await import("@/api/client");
      vi.mocked(fetchRuns).mockRejectedValue(new Error("private backend trace"));
      vi.mocked(connectToRun).mockReturnValue({ close: vi.fn() });
      useExecutionStore.setState({
        runs: [makeRun({ status: "completed" })],
        activeRunId: "run-1", activeRunSessionId: "session-1",
        progress: { status: "completed", accounting: null } as RunProgress,
      });
      useExecutionStore.getState().connectWebSocket("run-1");
      const handlers = vi.mocked(connectToRun).mock.calls[0][2];
      const failureData = { status: "failed" as const, detail: "run failed", node_id: null };
      const event: RunEvent = {
        run_id: "run-1", timestamp: "2026-04-26T05:32:08.000Z",
        event_type: "failed", data: failureData,
      };

      handlers.onFailed(event, failureData);
      await vi.advanceTimersByTimeAsync(15_000);
      expect(fetchRuns).toHaveBeenCalledTimes(5);
      expect(useExecutionStore.getState().error).toContain("Could not confirm this run's final status");
      expect(useExecutionStore.getState().error).not.toContain("private backend trace");
      await vi.advanceTimersByTimeAsync(30_000);
      expect(fetchRuns).toHaveBeenCalledTimes(5);
      vi.mocked(fetchRuns).mockResolvedValue([makeRun({ status: "completed" })]);
      await useExecutionStore.getState().loadRuns("session-1");
      expect(useExecutionStore.getState().error).toBeNull();
    } finally {
      useExecutionStore.getState().reset();
      vi.useRealTimers();
    }
  });

  it("stops a queued retry when an ordinary history read confirms the terminal status", async () => {
    vi.useFakeTimers();
    try {
      const { fetchRuns } = await import("@/api/client");
      vi.mocked(fetchRuns)
        .mockRejectedValueOnce(new Error("database unavailable"))
        .mockResolvedValue([makeRun({ status: "completed" })]);
      vi.mocked(connectToRun).mockReturnValue({ close: vi.fn() });
      useExecutionStore.setState({
        runs: [makeRun({ status: "completed" })],
        activeRunId: "run-1", activeRunSessionId: "session-1",
        progress: { status: "completed", accounting: null } as RunProgress,
      });
      useExecutionStore.getState().connectWebSocket("run-1");
      const handlers = vi.mocked(connectToRun).mock.calls[0][2];
      const failureData = { status: "failed" as const, detail: "run failed", node_id: null };
      const event: RunEvent = {
        run_id: "run-1", timestamp: "2026-04-26T05:32:08.000Z",
        event_type: "failed", data: failureData,
      };

      handlers.onFailed(event, failureData);
      await Promise.resolve();
      await Promise.resolve();
      await useExecutionStore.getState().loadRuns("session-1");
      await vi.advanceTimersByTimeAsync(30_000);
      expect(fetchRuns).toHaveBeenCalledTimes(2);
      expect(useExecutionStore.getState().error).toBeNull();
    } finally {
      useExecutionStore.getState().reset();
      vi.useRealTimers();
    }
  });

  it("does not let a pre-conflict REST snapshot confirm a later socket conflict", async () => {
    vi.useFakeTimers();
    try {
      const { fetchRuns } = await import("@/api/client");
      const preConflictRead = deferred<Run[]>();
      vi.mocked(fetchRuns)
        .mockReturnValueOnce(preConflictRead.promise)
        .mockRejectedValueOnce(new Error("database unavailable"))
        .mockResolvedValueOnce([makeRun({ status: "failed" })]);
      vi.mocked(connectToRun).mockReturnValue({ close: vi.fn() });
      useExecutionStore.setState({
        runs: [makeRun({ status: "completed" })],
        activeRunId: "run-1", activeRunSessionId: "session-1",
        progress: { status: "completed", accounting: null } as RunProgress,
      });
      const oldRead = useExecutionStore.getState().loadRuns("session-1");
      useExecutionStore.getState().connectWebSocket("run-1");
      const handlers = vi.mocked(connectToRun).mock.calls[0][2];
      const failureData = { status: "failed" as const, detail: "run failed", node_id: null };
      const event: RunEvent = {
        run_id: "run-1", timestamp: "2026-04-26T05:32:08.000Z",
        event_type: "failed", data: failureData,
      };

      handlers.onFailed(event, failureData);
      await Promise.resolve();
      preConflictRead.resolve([makeRun({ status: "completed" })]);
      await oldRead;
      await vi.advanceTimersByTimeAsync(1000);
      expect(fetchRuns).toHaveBeenCalledTimes(3);
      expect(useExecutionStore.getState().progress?.status).toBe("failed");
    } finally {
      useExecutionStore.getState().reset();
      vi.useRealTimers();
    }
  });

  it("retries a stale reconciliation read after a newer read supersedes it", async () => {
    vi.useFakeTimers();
    try {
      const { fetchRuns } = await import("@/api/client");
      const staleRead = deferred<Run[]>();
      vi.mocked(fetchRuns)
        .mockReturnValueOnce(staleRead.promise)
        .mockResolvedValueOnce([])
        .mockResolvedValueOnce([makeRun({ status: "failed" })]);
      vi.mocked(connectToRun).mockReturnValue({ close: vi.fn() });
      useExecutionStore.setState({
        runs: [makeRun({ status: "completed" })],
        activeRunId: "run-1", activeRunSessionId: "session-1",
        progress: { status: "completed", accounting: null } as RunProgress,
      });
      useExecutionStore.getState().connectWebSocket("run-1");
      const handlers = vi.mocked(connectToRun).mock.calls[0][2];
      const failureData = { status: "failed" as const, detail: "run failed", node_id: null };
      const event: RunEvent = {
        run_id: "run-1", timestamp: "2026-04-26T05:32:08.000Z",
        event_type: "failed", data: failureData,
      };

      handlers.onFailed(event, failureData);
      await useExecutionStore.getState().loadRuns("session-1");
      staleRead.resolve([makeRun({ status: "failed" })]);
      await Promise.resolve();
      await Promise.resolve();
      await vi.advanceTimersByTimeAsync(1000);
      expect(fetchRuns).toHaveBeenCalledTimes(3);
      expect(useExecutionStore.getState().progress?.status).toBe("failed");
    } finally {
      useExecutionStore.getState().reset();
      vi.useRealTimers();
    }
  });

  it("does not let an old A reconciliation release a new A claim after A to B to A", async () => {
    const { fetchRuns } = await import("@/api/client");
    const oldRead = deferred<Run[]>();
    const newRead = deferred<Run[]>();
    vi.mocked(fetchRuns)
      .mockReturnValueOnce(oldRead.promise)
      .mockReturnValueOnce(newRead.promise)
      .mockResolvedValue([makeRun({ status: "failed" })]);
    vi.mocked(connectToRun).mockReturnValue({ close: vi.fn() });
    const armTerminalRun = () => useExecutionStore.setState({
      runs: [makeRun({ status: "completed" })],
      activeRunId: "run-1", activeRunSessionId: "session-1",
      progress: { status: "completed", accounting: null } as RunProgress,
    });
    const failureData = { status: "failed" as const, detail: "run failed", node_id: null };
    const event: RunEvent = {
      run_id: "run-1", timestamp: "2026-04-26T05:32:08.000Z",
      event_type: "failed", data: failureData,
    };

    armTerminalRun();
    useExecutionStore.getState().connectWebSocket("run-1");
    vi.mocked(connectToRun).mock.calls[0][2].onFailed(event, failureData);
    useSessionStore.setState({ activeSessionId: "session-2" } as never);
    useExecutionStore.getState().reset();
    useSessionStore.setState({ activeSessionId: "session-1" } as never);
    useExecutionStore.getState().reset();
    armTerminalRun();
    useExecutionStore.getState().connectWebSocket("run-1");
    const newHandlers = vi.mocked(connectToRun).mock.calls[1][2];
    newHandlers.onFailed(event, failureData);
    expect(fetchRuns).toHaveBeenCalledTimes(2);

    oldRead.resolve([makeRun({ status: "failed" })]);
    await Promise.resolve();
    await Promise.resolve();
    expect(useExecutionStore.getState().progress?.status).toBe("completed");
    newHandlers.onFailed(event, failureData);
    expect(fetchRuns).toHaveBeenCalledTimes(2);
    newRead.resolve([makeRun({ status: "failed" })]);
    await Promise.resolve();
    await Promise.resolve();
  });

  it("enriches duplicate terminal socket evidence without recreating an acknowledged notice", () => {
    vi.mocked(connectToRun).mockReturnValue({ close: vi.fn() });
    useExecutionStore.setState({
      runs: [makeRun({
        status: "completed", accounting: null,
        finished_at: "2026-04-26T05:32:10.000Z",
        accounting_corruption: { landscape_run_id: "landscape-run-1", violations: ["incomplete"] },
      })],
      activeRunId: "run-1", activeRunSessionId: "session-1",
      progress: { status: "completed", accounting: null } as RunProgress,
      lastRunOutcome: null,
    });
    useExecutionStore.getState().connectWebSocket("run-1");
    const handlers = vi.mocked(connectToRun).mock.calls[0][2];
    const completionData = {
      status: "completed" as const, accounting: makeAccounting(),
      landscape_run_id: "landscape-run-1",
    };
    const event: RunEvent = {
      run_id: "run-1", timestamp: "2026-04-26T05:32:08.000Z",
      event_type: "completed", data: completionData,
    };
    handlers.onComplete(event, completionData);

    expect(useExecutionStore.getState().runs[0].accounting).toEqual(completionData.accounting);
    expect(useExecutionStore.getState().runs[0].accounting_corruption).toBeNull();
    expect(useExecutionStore.getState().runs[0].finished_at).toBe("2026-04-26T05:32:10.000Z");
    expect(useExecutionStore.getState().progress?.accounting).toEqual(completionData.accounting);
    expect(useExecutionStore.getState().lastRunOutcome).toBeNull();
  });
});

describe("executionStore progress events advance live accounting", () => {
  // The API run record no longer carries best-known live counters. Progress
  // events update state.progress, while completed events attach closed
  // accounting to the matching run record.
  beforeEach(() => {
    vi.clearAllMocks();
    useExecutionStore.getState().reset();
    resetInterpretationStore();
  });

  it("advances live source/token counters without reintroducing legacy run rows", () => {
    const close = vi.fn();
    (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close });
    useExecutionStore.setState({
      runs: [makeRun()],
      activeRunId: "run-1",
      progress: {
        source_rows_processed: 0,
        tokens_succeeded: 0,
        tokens_failed: 0,
        tokens_quarantined: 0,
        tokens_routed_success: 0,
        tokens_routed_failure: 0,
        accounting: null,
        recent_errors: [],
        status: "running",
      },
    });

    useExecutionStore.getState().connectWebSocket("run-1");
    const handlers = (connectToRun as ReturnType<typeof vi.fn>).mock.calls[0][2];

    const firstProgress: RunEvent = {
      run_id: "run-1",
      timestamp: "2026-04-26T05:32:00.000Z",
      event_type: "progress",
      data: {
        source_rows_processed: 50,
        tokens_succeeded: 40,
        tokens_failed: 1,
        tokens_quarantined: 0,
        tokens_routed_success: 7,
        tokens_routed_failure: 2,
      },
    };
    handlers.onProgress(firstProgress, firstProgress.data);

    let state = useExecutionStore.getState();
    expect(state.runs[0]).not.toHaveProperty("rows_processed");
    expect(state.runs[0]).toMatchObject({
      id: "run-1",
      status: "running",
      accounting: null,
      finished_at: null,
    });
    expect(state.progress).toMatchObject({
      source_rows_processed: 50,
      tokens_succeeded: 40,
      tokens_failed: 1,
      tokens_routed_success: 7,
      tokens_routed_failure: 2,
    });

    const secondProgress: RunEvent = {
      run_id: "run-1",
      timestamp: "2026-04-26T05:32:05.000Z",
      event_type: "progress",
      data: {
        source_rows_processed: 120,
        tokens_succeeded: 95,
        tokens_failed: 3,
        tokens_quarantined: 0,
        tokens_routed_success: 18,
        tokens_routed_failure: 4,
      },
    };
    handlers.onProgress(secondProgress, secondProgress.data);

    state = useExecutionStore.getState();
    expect(state.progress).toMatchObject({
      source_rows_processed: 120,
      tokens_succeeded: 95,
      tokens_failed: 3,
      tokens_routed_success: 18,
      tokens_routed_failure: 4,
    });
  });

  it("leaves state.runs unchanged when progress arrives for an unknown run_id", () => {
    const close = vi.fn();
    (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close });
    const otherRun = makeRun({
      id: "run-other",
    });
    useExecutionStore.setState({
      runs: [otherRun],
      activeRunId: "run-1",
      progress: {
        source_rows_processed: 0,
        tokens_succeeded: 0,
        tokens_failed: 0,
        tokens_quarantined: 0,
        tokens_routed_success: 0,
        tokens_routed_failure: 0,
        accounting: null,
        recent_errors: [],
        status: "running",
      },
    });

    useExecutionStore.getState().connectWebSocket("run-1");
    const handlers = (connectToRun as ReturnType<typeof vi.fn>).mock.calls[0][2];

    const event: RunEvent = {
      run_id: "run-1",
      timestamp: "2026-04-26T05:32:00.000Z",
      event_type: "progress",
      data: {
        source_rows_processed: 99,
        tokens_succeeded: 72,
        tokens_failed: 9,
        tokens_quarantined: 0,
        tokens_routed_success: 9,
        tokens_routed_failure: 9,
      },
    };
    handlers.onProgress(event, event.data);

    const state = useExecutionStore.getState();
    expect(state.runs).toHaveLength(1);
    expect(state.runs[0]).toEqual(otherRun);
  });

  it("ignores progress events whose run_id does not match the active run", () => {
    const close = vi.fn();
    (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close });
    useExecutionStore.setState({
      runs: [makeRun()],
      activeRunId: "run-1",
      progress: {
        source_rows_processed: 5,
        tokens_succeeded: 4,
        tokens_failed: 0,
        tokens_quarantined: 0,
        tokens_routed_success: 2,
        tokens_routed_failure: 0,
        accounting: null,
        recent_errors: [],
        status: "running",
      },
    });

    useExecutionStore.getState().connectWebSocket("run-1");
    const handlers = (connectToRun as ReturnType<typeof vi.fn>).mock.calls[0][2];

    const staleEvent: RunEvent = {
      run_id: "run-old",
      timestamp: "2026-04-26T05:32:00.000Z",
      event_type: "progress",
      data: {
        source_rows_processed: 99,
        tokens_succeeded: 72,
        tokens_failed: 9,
        tokens_quarantined: 1,
        tokens_routed_success: 9,
        tokens_routed_failure: 9,
      },
    };
    handlers.onProgress(staleEvent, staleEvent.data);

    expect(useExecutionStore.getState().progress).toMatchObject({
      source_rows_processed: 5,
      tokens_succeeded: 4,
      tokens_failed: 0,
      tokens_quarantined: 0,
      tokens_routed_success: 2,
      tokens_routed_failure: 0,
    });
  });

  it("does not zero state.runs[i] counters on error events with null progress", () => {
    // RunEventError carries no accounting. The store must preserve the REST
    // snapshot instead of fabricating zeros during reconnect-before-progress.
    const close = vi.fn();
    (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close });
    const restSnapshot = makeRun({ accounting: makeAccounting() });
    useExecutionStore.setState({
      runs: [restSnapshot],
      activeRunId: "run-1",
      progress: null,
    });

    useExecutionStore.getState().connectWebSocket("run-1");
    const handlers = (connectToRun as ReturnType<typeof vi.fn>).mock.calls[0][2];

    const errorEvent: RunEvent = {
      run_id: "run-1",
      timestamp: "2026-04-26T05:32:00.000Z",
      event_type: "error",
      data: {
        message: "Row-level transform exception",
        node_id: "extract",
        row_id: "row-7",
      },
    };
    handlers.onError(errorEvent, errorEvent.data);

    const state = useExecutionStore.getState();
    expect(state.progress?.source_rows_processed).toBeNull();
    expect(state.runs[0]).toMatchObject({
      accounting: makeAccounting(),
    });
  });

  it("stores completed event accounting on progress and matching run", () => {
    const close = vi.fn();
    const accounting = makeAccounting();
    (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close });
    useExecutionStore.setState({
      runs: [makeRun()],
      activeRunId: "run-1",
      progress: {
        source_rows_processed: 1,
        tokens_succeeded: 9_000,
        tokens_failed: 0,
        tokens_quarantined: 0,
        tokens_routed_success: 0,
        tokens_routed_failure: 0,
        accounting: null,
        recent_errors: [],
        status: "running",
      },
    });

    useExecutionStore.getState().connectWebSocket("run-1");
    const handlers = (connectToRun as ReturnType<typeof vi.fn>).mock.calls[0][2];

    const completedEvent: RunEvent = {
      run_id: "run-1",
      timestamp: "2026-04-26T05:32:08.000Z",
      event_type: "completed",
      data: {
        status: "completed",
        accounting,
        landscape_run_id: "landscape-run-1",
      },
    };
    handlers.onComplete(completedEvent, completedEvent.data);

    const state = useExecutionStore.getState();
    expect(state.progress).toMatchObject({
      source_rows_processed: 1,
      tokens_succeeded: 9_323,
      tokens_failed: 0,
      accounting,
      status: "completed",
    });
    expect(state.runs[0]).toMatchObject({
      status: "completed",
      accounting,
      finished_at: "2026-04-26T05:32:08.000Z",
    });
  });

  it("refreshes the run list after terminal completion so discard summaries reach the UI", async () => {
    const close = vi.fn();
    const accounting = makeAccounting({
      // Reconciles with the discard_summary below (validation_errors: 2) —
      // the backend rejects the contradictory shape.
      source: { rows_processed: 0, rows_rejected: 2, rows_read: 2 },
      tokens: {
        emitted: 0,
        terminal: 0,
        succeeded: 0,
        failed: 0,
        structural: 0,
        pending: 0,
        abandoned: 0,
      },
    });
    (connectToRun as ReturnType<typeof vi.fn>).mockReturnValue({ close });
    const { fetchRuns } = await import("@/api/client");
    (fetchRuns as ReturnType<typeof vi.fn>).mockResolvedValue([
      makeRun({
        id: "run-1",
        status: "empty",
        accounting,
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
      }),
    ]);
    useSessionStore.setState({ activeSessionId: "session-1" } as never);
    useExecutionStore.setState({
      runs: [makeRun()],
      activeRunId: "run-1",
      progress: {
        source_rows_processed: 0,
        tokens_succeeded: 0,
        tokens_failed: 0,
        tokens_quarantined: 0,
        tokens_routed_success: 0,
        tokens_routed_failure: 0,
        accounting: null,
        recent_errors: [],
        status: "running",
      },
    });

    useExecutionStore.getState().connectWebSocket("run-1");
    const handlers = (connectToRun as ReturnType<typeof vi.fn>).mock.calls[0][2];
    const completedEvent: RunEvent = {
      run_id: "run-1",
      timestamp: "2026-04-26T05:32:08.000Z",
      event_type: "completed",
      data: {
        status: "empty",
        accounting,
        landscape_run_id: "landscape-run-1",
      },
    };
    handlers.onComplete(completedEvent, completedEvent.data);

    expect(fetchRuns).toHaveBeenCalledWith("session-1");
  });
});

describe("executionStore run diagnostics", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useExecutionStore.getState().reset();
  });

  it("stores diagnostics snapshots by run id", async () => {
    const diagnostics = makeDiagnostics();
    const { fetchRunDiagnostics } = await import("@/api/client");
    (fetchRunDiagnostics as ReturnType<typeof vi.fn>).mockResolvedValue(diagnostics);

    await useExecutionStore.getState().loadRunDiagnostics("run-1");

    const state = useExecutionStore.getState();
    expect(state.diagnosticsByRunId["run-1"]).toEqual(diagnostics);
    expect(state.diagnosticsLoadingByRunId["run-1"]).toBe(false);
    expect(state.diagnosticsErrorByRunId["run-1"]).toBeNull();
  });

  it.each(["load", "evaluate"] as const)(
    "discards only the refused run's cached diagnostics on %s integrity failure",
    async (action) => {
      const { fetchRunDiagnostics, evaluateRunDiagnostics } = await import("@/api/client");
      const previous = makeDiagnostics();
      const other = makeDiagnostics({ run_id: "run-2" });
      const view = { headline: "Previous", evidence: [], meaning: "Old", next_steps: [] };
      useExecutionStore.setState({
        diagnosticsByRunId: { "run-1": previous, "run-2": other },
        diagnosticsExplanationByRunId: { "run-1": "Old", "run-2": "Keep" },
        diagnosticsWorkingViewByRunId: { "run-1": view, "run-2": view },
      });
      const api = action === "load" ? fetchRunDiagnostics : evaluateRunDiagnostics;
      vi.mocked(api).mockRejectedValueOnce({
        status: 500,
        error_type: "audit_integrity_error",
        detail: "Audit integrity error",
      });

      const store = useExecutionStore.getState();
      if (action === "load") await store.loadRunDiagnostics("run-1");
      else await store.evaluateRunDiagnostics("run-1");

      const state = useExecutionStore.getState();
      expect(state.diagnosticsErrorByRunId["run-1"]).toBe("Audit integrity error");
      expect(state.diagnosticsByRunId).toEqual({ "run-2": other });
      expect(state.diagnosticsExplanationByRunId).toEqual({ "run-2": "Keep" });
      expect(state.diagnosticsWorkingViewByRunId).toEqual({ "run-2": view });
    },
  );

  it("discards only the refused run's in-flight explanation on refresh integrity failure", async () => {
    const { fetchRunDiagnostics, evaluateRunDiagnostics } = await import("@/api/client");
    const pending = deferred<RunDiagnosticsEvaluation>();
    vi.mocked(evaluateRunDiagnostics).mockReturnValueOnce(pending.promise);
    vi.mocked(fetchRunDiagnostics).mockRejectedValueOnce({
      status: 500,
      error_type: "audit_integrity_error",
      detail: "Audit integrity error",
    });
    useExecutionStore.setState({ diagnosticsByRunId: { "run-1": makeDiagnostics() } });

    const evaluation = useExecutionStore.getState().evaluateRunDiagnostics("run-1");
    await useExecutionStore.getState().loadRunDiagnostics("run-1");
    pending.resolve({
      run_id: "run-1",
      generated_at: "2026-04-26T05:32:00.000Z",
      explanation: "Stale",
      working_view: { headline: "Stale", evidence: [], meaning: "Old", next_steps: [] },
    });
    await evaluation;

    const state = useExecutionStore.getState();
    expect(state.diagnosticsErrorByRunId["run-1"]).toBe("Audit integrity error");
    expect(state.diagnosticsExplanationByRunId["run-1"]).toBeUndefined();
    expect(state.diagnosticsWorkingViewByRunId["run-1"]).toBeUndefined();
    expect(state.diagnosticsEvaluatingByRunId["run-1"]).toBe(false);
  });

  it("keeps the last verified snapshot on transient refresh failure", async () => {
    const { fetchRunDiagnostics } = await import("@/api/client");
    const previous = makeDiagnostics();
    useExecutionStore.setState({ diagnosticsByRunId: { "run-1": previous } });
    vi.mocked(fetchRunDiagnostics).mockRejectedValueOnce({ status: 503, detail: "Unavailable" });

    await useExecutionStore.getState().loadRunDiagnostics("run-1");

    const state = useExecutionStore.getState();
    expect(state.diagnosticsErrorByRunId["run-1"]).toBe("Unavailable");
    expect(state.diagnosticsByRunId["run-1"]).toEqual(previous);
  });

  it("stores LLM diagnostics explanations by run id", async () => {
    const { evaluateRunDiagnostics } = await import("@/api/client");
    (evaluateRunDiagnostics as ReturnType<typeof vi.fn>).mockResolvedValue({
      run_id: "run-1",
      generated_at: "2026-04-26T05:32:00.000Z",
      explanation: "The run is still working and has loaded one token.",
      working_view: {
        headline: "The run is processing data",
        evidence: ["1 token is visible in the runtime trace."],
        meaning: "The run is still working and has loaded one token.",
        next_steps: ["Refresh diagnostics if this does not change soon."],
      },
    });

    await useExecutionStore.getState().evaluateRunDiagnostics("run-1");

    const state = useExecutionStore.getState();
    expect(state.diagnosticsExplanationByRunId["run-1"]).toContain("still working");
    expect(state.diagnosticsWorkingViewByRunId["run-1"]).toEqual({
      headline: "The run is processing data",
      evidence: ["1 token is visible in the runtime trace."],
      meaning: "The run is still working and has loaded one token.",
      next_steps: ["Refresh diagnostics if this does not change soon."],
    });
    expect(state.diagnosticsEvaluatingByRunId["run-1"]).toBe(false);
  });
});
