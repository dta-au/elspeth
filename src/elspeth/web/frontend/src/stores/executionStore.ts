// ============================================================================
// ELSPETH Execution Store
//
// Zustand store managing validation results, execution runs, live progress,
// and the WebSocket connection lifecycle.
//
// Key behaviour: auto-clear. When the session store's compositionState.version
// changes, the validation result is cleared and the Execute button becomes
// disabled. This is implemented via a cross-store subscription initialised
// in stores/subscriptions.ts (called once from App.tsx at startup).
// ============================================================================

import { create } from "zustand";
import type {
  ModelWait,
  Run,
  RunAccounting,
  RunCounters,
  RunDiagnostics,
  RunDiagnosticsWorkingView,
  RunProgress,
  RunEvent,
  RunEventProgress,
  RunEventError,
  RunEventCompleted,
  RunEventCancelled,
  RunEventFailed,
  RunStatus,
  ValidationResult,
  ApiError,
  ExecutionFanoutAck,
  ExecutionFanoutGuard,
  ExecutionSecretAck,
  ExecutionSecretGuard,
} from "@/types/index";
import type { InterpretationEvent } from "@/types/interpretation";
import { damagedRunMessage, isLiveRunStatus, isTerminalRunStatus } from "@/types/index";
import * as api from "@/api/client";
import { currentAuthGeneration, isCurrentAuthGeneration } from "@/api/authSession";
import { connectToRun, type WebSocketConnection } from "@/api/websocket";
import { dispatchArtifactViewIntent } from "@/lib/composer-events";
import { useAuthStore } from "./authStore";
import { useBlobStore } from "./blobStore";
import { useInterpretationEventsStore } from "./interpretationEventsStore";
import { useSessionStore } from "./sessionStore";
import { runHoldMessage } from "@/utils/runHold";
import { composerCustodyScope } from "./composerOperationCustody";
import { executionStorageKey, keyedRunId, reconcileExecutionKeys, retainExecutionKey, retireExecutionKey } from "@/utils/executionKeys";

const MAX_RECENT_ERRORS = 50;
const STALE_FANOUT_READINESS_ERROR =
  "This pipeline is no longer ready to run. Validate it again before executing.";

export type RunHistoryLoadOutcome = "loaded" | "stale" | "unavailable";

/**
 * Terminal-outcome record for the most recent run this tab was attached to
 * (elspeth-3a7b7c7b37). Every consumer that lives OUTSIDE the Run artifact
 * panel (the always-mounted RunOutcomeNotice toast, the Run-tab badge) reads
 * this instead of progress/runs, which only Run-panel components consume.
 * `status` is the backend's verbatim terminal status — never re-derived.
 */
export interface RunOutcome {
  runId: string;
  status: RunStatus;
  sessionId: string | null;
}

interface ExecutionState {
  runs: Run[];
  activeRunId: string | null;
  /**
   * Session the active run was LAUNCHED under (elspeth-3a7b7c7b37). Stamped
   * alongside activeRunId by execute() and rehydrateActiveRun(), cleared by
   * reset().
   *
   * Every outcome record copies THIS field rather than reading the session
   * store's activeSessionId at terminal-event time, because the session is
   * the outcome's ROUTING KEY, not a decoration: RunOutcomeNotice passes it
   * to dispatchArtifactViewIntent, and ArtifactWorkspace ADMITS the intent
   * only when it matches the committed controller's session. A routing key
   * must therefore be fixed at launch and never re-derived from mutable
   * store state — independently of whether any particular ordering of
   * session-switch commit and reset() could produce a mismatch. (It is not
   * the case that a WS terminal event landing before reset() would
   * mis-attribute the outcome: activeRunId still identifies the launch
   * session's run there, and reset() clears lastRunOutcome outright. The
   * stamp is cheaper than depending on that reasoning staying true.)
   */
  activeRunSessionId: string | null;
  progress: RunProgress | null;
  diagnosticsByRunId: Record<string, RunDiagnostics>;
  diagnosticsLoadingByRunId: Record<string, boolean>;
  diagnosticsEvaluatingByRunId: Record<string, boolean>;
  diagnosticsErrorByRunId: Record<string, string | null>;
  diagnosticsExplanationByRunId: Record<string, string>;
  diagnosticsWorkingViewByRunId: Record<string, RunDiagnosticsWorkingView>;
  validationResult: ValidationResult | null;
  pendingGuardLaunch: { stateId: string | undefined; authGeneration: number } | null;
  pendingFanoutGuard: ExecutionFanoutGuard | null;
  pendingFanoutSessionId: string | null;
  /**
   * Secret ack already acquired for this launch attempt, held alongside
   * pendingFanoutGuard so the acknowledged fanout re-send carries BOTH
   * tokens — the secret guard fires first, so its approved token must
   * survive a subsequent fanout 428.
   */
  pendingFanoutSecretAck: ExecutionSecretAck | null;
  pendingSecretGuard: ExecutionSecretGuard | null;
  pendingSecretSessionId: string | null;
  /**
   * Fanout ack already acquired for this launch attempt, held alongside
   * pendingSecretGuard so the acknowledged secret re-send carries BOTH
   * tokens (a rotated secret token re-arms this guard after the fanout
   * guard was already approved).
   */
  pendingSecretFanoutAck: ExecutionFanoutAck | null;
  isValidating: boolean;
  validationError: string | null;
  isExecuting: boolean;
  wsDisconnected: boolean;
  /** Since when the active run waits for the audit database, as far as its stream says. */
  auditWaitSince: string | null;
  modelWait: ModelWait | null;
  /**
   * The progress stream ended for good and will not reconnect, while the run
   * was still live (polling audit 2026-09-22, finding 1). Distinguishes the
   * two ways `wsDisconnected` becomes true: a transient drop the socket is
   * retrying, versus a terminal close (1000/1011) after which this store's
   * own REST recovery poll — not the socket — is what retires the run. The
   * only consumer is the progress banner's copy, which must not promise a
   * reconnect that is never coming.
   */
  wsStreamEnded: boolean;
  error: string | null;
  uncertainLaunch: { runId: string; sessionId: string; message: string } | null;
  /** The active run's reply until this tab can read its history. */
  holdConflict: { sessionId: string; message: string } | null;
  /** Last exact-state approval refusal from execute; also shown beside readiness. */
  pendingApproval: string | null;
  /**
   * Unacknowledged terminal outcome of the active run (elspeth-3a7b7c7b37).
   * Set inside applyRunEvent's terminal branch (WS, the primary source),
   * cleared by acknowledgeRunOutcome(), by reset() (session switch), and by
   * a new launch superseding it. The REST-poll fallback (InlineRunResults'
   * 3s loadRuns loop) also records it when the poll observes the active run
   * terminal while progress still says in-flight — the WS-drop degraded
   * path must not silently reinstate the off-Run-tab silence this state
   * exists to fix. With the Run tab closed, the store-owned recovery poll
   * armed on a stream that ends for good (1000/1011) records it instead.
   */
  lastRunOutcome: RunOutcome | null;
  /**
   * Sessions whose user ticked "don't ask again" on the pre-run egress
   * disclosure (elspeth-c18ad229cc). In-memory only (a page reload re-arms
   * the disclosure) and deliberately preserved across reset() so switching
   * sessions does not re-arm a session the user already opted out of.
   * Cleared on auth identity change via stores/subscriptions.ts.
   */
  runDisclosureAckBySession: Record<string, boolean>;

  validate: (sessionId: string, options?: ValidateOptions) => Promise<boolean>;
  setValidationResult: (result: ValidationResult | null) => void;
  execute: (
    sessionId: string,
    fanoutAck?: ExecutionFanoutAck,
    secretAck?: ExecutionSecretAck,
  ) => Promise<string | null>;
  confirmFanoutExecution: () => Promise<string | null>;
  dismissFanoutGuard: () => void;
  confirmSecretExecution: () => Promise<string | null>;
  dismissSecretGuard: () => void;
  acknowledgeRunDisclosure: (sessionId: string) => void;
  clearRunDisclosureAcks: () => void;
  acknowledgeRunOutcome: () => void;
  /** Clear `error` after the user dismisses the failure line beside Run
   *  (ExecuteButton). One field, one acknowledgement: the Checks-tab copy
   *  reads the same field and clears with it. */
  dismissError: () => void;
  cancel: (runId: string) => Promise<void>;
  loadRuns: (
    sessionId: string,
    reconciliationRunId?: string,
    signal?: AbortSignal,
  ) => Promise<RunHistoryLoadOutcome>;
  rehydrateActiveRun: (sessionId: string) => Promise<void>;
  loadRunDiagnostics: (runId: string) => Promise<void>;
  evaluateRunDiagnostics: (runId: string) => Promise<void>;
  connectWebSocket: (runId: string) => void;
  attachLiveRunIfUnattached: (sessionId: string, runs: Run[]) => void;
  clearValidation: () => void;
  reset: () => void;
}

interface ValidateOptions {
  expectedVersion?: number;
}

// The WebSocket connection handle is held outside Zustand state
// because it's not serialisable and components don't need to read it.
let wsConnection: WebSocketConnection | null = null;
let validationRequestSeq = 0;
let executionRequestSeq = 0;
let runListReadSeq = 0;
let runListAppliedSeq = 0;
let runTerminalRevision = 0;
let runActivationSeq = 0;
let wsConnectionSeq = 0;
interface TerminalReconciliationClaim {
  activationSeq: number;
  readSeqAtConflict: number;
  confirmed: boolean;
  retryTimer: ReturnType<typeof setTimeout> | null;
  wake: (() => void) | null;
  endAttempt: (() => void) | null;
}
const terminalConflictReconciliationClaims = new Map<string, TerminalReconciliationClaim>();
const TERMINAL_RECONCILIATION_MAX_ATTEMPTS = 5;
const TERMINAL_RECONCILIATION_INITIAL_DELAY_MS = 1000;
const TERMINAL_RECONCILIATION_READ_TIMEOUT_MS = 5000;
const TERMINAL_RECONCILIATION_ERROR =
  "Could not confirm this run's final status. Refresh run history and try again.";
let terminalReconciliationWarningRunId: string | null = null;
let terminalReconciliationWarningReadSeq = 0;

/**
 * Store-owned REST recovery for a run whose progress stream ended for good
 * (polling audit 2026-09-22, finding 1).
 *
 * The socket does not reconnect after close codes 1000 and 1011, and the only
 * other REST fallback — InlineRunResults' 3s loadRuns loop — unmounts with the
 * Run tab. A server-side failure therefore left an off-tab run looking live
 * until the next Run-tab visit. This timer lives beside wsConnection, in the
 * store, precisely so it outlives any component: it retires itself as soon as
 * loadRuns' degraded-path reconciliation observes the run terminal, when the
 * tab stops following the run, when a new connection supersedes it, or on
 * reset().
 *
 * It is deliberately NOT armed for the closes that reconnect — 1006, and 4503
 * where the server reports a backend failure a later read may not hit — since
 * the socket owns recovery there and a poll would only duplicate it. Nor for
 * the terminal refusals (4001/4004), where polling could only repeat the
 * refusal. 1011 is the remaining case: the server could read nothing, and
 * retrying the same read would fail the same way, so REST is the only route
 * left.
 */
const RUN_RECOVERY_POLL_INTERVAL_MS = 3000;
let runRecoveryPollTimer: ReturnType<typeof setInterval> | null = null;
// The read a recovery tick is still waiting on. A tick never starts a second
// read while one is pending: this poll exists for a degraded server, where a
// read can outlast the interval, and overlapping reads answer in whatever
// order the network returns them — the same fault the composer pollers'
// read tickets fix. Deliberately NOT cleared by stopRunRecoveryPoll, so a
// read left over from a superseded poll still holds off the next one, and
// only the read that set it may release it.
//
// Bounded by age because authFetch sets no timeout: a read that never
// settles would otherwise stop recovery for good, which is worse than the
// overlap it prevents. Past the bound a tick starts a fresh read anyway; the
// late reply is fenced by the newest applied read and by terminal precedence.
const RUN_RECOVERY_READ_STALE_MS = 30_000;
let runRecoveryPollInFlight: { read: Promise<unknown>; startedAt: number } | null = null;

function stopRunRecoveryPoll(): void {
  if (runRecoveryPollTimer !== null) {
    clearInterval(runRecoveryPollTimer);
    runRecoveryPollTimer = null;
  }
}

function shouldApplyValidationResult(
  sessionId: string,
  expectedVersion: number | null,
): boolean {
  const sessionState = useSessionStore.getState();
  if (sessionState.activeSessionId !== sessionId) {
    return false;
  }
  if (
    expectedVersion !== null &&
    sessionState.compositionState?.version !== expectedVersion
  ) {
    return false;
  }
  return true;
}

function shouldApplyExecutionResult(
  sessionId: string,
  requestSeq: number,
  authGeneration: number,
): boolean {
  return (
    isCurrentAuthGeneration(authGeneration) &&
    requestSeq === executionRequestSeq &&
    useSessionStore.getState().activeSessionId === sessionId
  );
}

function canConfirmExecution(state: ExecutionState, sessionId: string): boolean {
  const session = useSessionStore.getState();
  const launch = state.pendingGuardLaunch;
  return launch !== null && isCurrentAuthGeneration(launch.authGeneration) &&
    session.activeSessionId === sessionId && session.compositionState?.id === launch.stateId &&
    state.validationResult?.readiness?.execution_ready === true;
}

function shouldApplyRunListResult(sessionId: string, requestSeq: number, authGeneration: number): boolean {
  return (
    isCurrentAuthGeneration(authGeneration) &&
    requestSeq > runListAppliedSeq &&
    useSessionStore.getState().activeSessionId === sessionId
  );
}

function assertNever(value: never): never {
  throw new Error(`Unhandled interpretation kind: ${String(value)}`);
}

function describePendingInterpretation(event: InterpretationEvent): string {
  const nodeLabel = event.affected_node_id ?? "this transform";
  switch (event.kind) {
    case "invented_source":
      return `Resolve invented source data for ${nodeLabel} before running.`;
    case "llm_prompt_template":
      return `Resolve the LLM prompt template for ${nodeLabel} before running.`;
    case "pipeline_decision":
      return `Resolve the pipeline decision for ${nodeLabel} before running.`;
    case "llm_model_choice":
      return `Set the LLM model choice for ${nodeLabel} before running.`;
    case "source_data_contract":
      return `Acknowledge the data contract for ${nodeLabel} before running.`;
    case "vague_term":
    case null:
      return `Resolve the pending interpretation for ${nodeLabel} before running.`;
    default: {
      return assertNever(event.kind);
    }
  }
}

function getRunBlockError(sessionId: string): string | null {
  const interpretationState = useInterpretationEventsStore.getState();
  const pending = interpretationState.pendingBySession[sessionId];
  if (!pending || Object.keys(pending).length === 0) {
    return null;
  }
  const firstPending = Object.values(pending)[0];
  return describePendingInterpretation(firstPending);
}

/**
 * Derive the run status from a RunEvent.
 *
 * Phase 2.2 (elspeth-0de989c56d): for terminal events the backend now
 * supplies an explicit `data.status` discriminator on each terminal payload.
 * The frontend MUST consume it verbatim — re-deriving from accounting counts would
 * duplicate the L0 `failure_indicator` predicate
 * (`web/execution/schemas.py:_check_status_accounting_invariant`) and create
 * dual-source-of-truth drift between backend and frontend classification.
 *
 * The exhaustiveness `assertNever` guard makes a future Phase 2.3 widening
 * (a new RunEvent.event_type) a compile error here rather than a silent
 * fall-through to "running".
 */
function deriveStatus(event: RunEvent): RunStatus {
  switch (event.event_type) {
    case "progress":
    case "error":
      // Non-terminal events: pipeline is still in flight.
      return "running";
    case "completed":
      return (event.data as RunEventCompleted).status;
    case "cancelled":
      return (event.data as RunEventCancelled).status;
    case "failed":
      return (event.data as RunEventFailed).status;
    default: {
      const _exhaustive: never = event.event_type;
      throw new Error(`Unhandled RunEvent.event_type: ${String(_exhaustive)}`);
    }
  }
}

const unknownCounters = {
  source_rows_processed: null,
  tokens_succeeded: null,
  tokens_failed: null,
  tokens_quarantined: null,
  tokens_routed_success: null,
  tokens_routed_failure: null,
};

function accountingCounters(accounting: RunAccounting | null): RunCounters {
  if (!accounting) return unknownCounters;
  return {
    source_rows_processed: accounting.source.rows_processed,
    tokens_succeeded: accounting.tokens.succeeded,
    tokens_failed: accounting.tokens.failed,
    tokens_quarantined: accounting.routing.quarantined,
    tokens_routed_success: accounting.routing.routed_success,
    tokens_routed_failure: accounting.routing.routed_failure,
  };
}

/**
 * Apply a RunEvent to the current progress state.
 * Accumulates exceptions (keeping the most recent N) and updates
 * explicit source/token counters. Terminal events update run status; completed
 * events also attach the backend's closed Landscape accounting projection.
 */
function applyRunEvent(
  state: ExecutionState,
  event: RunEvent,
): Partial<ExecutionState> {
  const data = event.data;

  // Accumulate recoverable row errors and terminal failure detail, keeping
  // the most recent N. Terminal failure detail arrives as RunEventFailed.detail
  // rather than a RunEventError payload, but it is the user-facing reason.
  // New errors come first (newest-first display).
  const terminalFailure: RunEventError | null =
    event.event_type === "failed"
      ? {
          message: (data as RunEventFailed).detail,
          node_id: (data as RunEventFailed).node_id,
          row_id: null,
        }
      : null;
  const newErrors =
    event.event_type === "error"
      ? [data as RunEventError, ...(state.progress?.recent_errors ?? [])]
      : terminalFailure
        ? [terminalFailure, ...(state.progress?.recent_errors ?? [])]
      : [...(state.progress?.recent_errors ?? [])];
  const recentErrors = newErrors.slice(0, MAX_RECENT_ERRORS);

  const status = deriveStatus(event);
  const isTerminal = isTerminalRunStatus(status);
  const cancelRequested = isTerminal ? false : (state.progress?.cancel_requested ?? false);

  // Cancellation carries only best-known progress. For either cancellation
  // or failure, wait for the final run record. A repeat can arrive after it.
  const accounting = event.event_type === "completed"
    ? (data as RunEventCompleted).accounting
    : isTerminal && state.progress?.status !== status
      ? null
      : state.progress?.accounting ?? null;
  const counters = isTerminal
    ? accountingCounters(accounting)
    : event.event_type === "progress"
      ? data as RunEventProgress
      : state.progress ?? unknownCounters;

  const newProgress: RunProgress = {
    ...counters,
    cancel_requested: cancelRequested,
    accounting,
    recent_errors: recentErrors,
    status,
  };
  if (status === "cancelled") {
    const row = state.runs.find((run) => run.id === event.run_id);
    newProgress.cancellation = state.progress?.cancellation ?? {
      status, error: null, awaitingSettlement: !state.progress?.cancel_requested && !row?.cancel_requested,
    };
  }

  // The collapsed summary and run history must retire live counts together.
  let updatedRuns = state.runs;
  if (isTerminal) {
    updatedRuns = state.runs.map((r) =>
      r.id === event.run_id
        ? {
            ...r,
            status: newProgress.status,
            awaitingSettlement: r.status === status ? r.awaitingSettlement : newProgress.cancellation?.awaitingSettlement,
            hold: null,
            cancel_requested: false,
            accounting,
            accounting_corruption: accounting ? null : r.accounting_corruption,
            discard_summary: r.status === status ? r.discard_summary : null,
            error:
              event.event_type === "failed"
                ? (data as RunEventFailed).detail
                : r.error,
            finished_at: r.finished_at ?? event.timestamp,
          }
        : r,
    );
  }

  // Terminal transition for the run this tab owns → record the outcome for
  // the always-mounted surfaces (RunOutcomeNotice, Run-tab badge). The
  // run_id guard pins the RUN (a stale event for a superseded run can never
  // masquerade as the active run's outcome) but NOT the session — so the
  // session is copied from activeRunSessionId, captured at launch, because
  // the outcome's routing key must be fixed at launch rather than re-derived
  // from mutable store state (see the activeRunSessionId doc comment).
  const lastRunOutcome =
    isTerminal && event.run_id === state.activeRunId
      ? {
          runId: event.run_id,
          status: newProgress.status,
          sessionId: state.activeRunSessionId,
        }
      : state.lastRunOutcome;

  return {
    progress: newProgress,
    modelWait: isTerminal ? null : state.modelWait,
    runs: updatedRuns,
    lastRunOutcome,
    wsDisconnected: false,
    wsStreamEnded: false,
  };
}

function mergeRunListRows(
  state: ExecutionState,
  incoming: Run[],
  terminalRevisionAtRead: number,
  reconciliationRunId: string | undefined,
  conflicts: Set<string>,
): Run[] {
  const currentById = new Map(state.runs.map((run) => [run.id, run]));
  return incoming.map((run) => {
    const current = currentById.get(run.id);
    const activeTerminalStatus =
      state.activeRunId === run.id && state.progress && isTerminalRunStatus(state.progress.status)
        ? state.progress.status
        : null;
    if (!isTerminalRunStatus(run.status)) {
      if (current && isTerminalRunStatus(current.status)) return current;
      if (activeTerminalStatus) {
        return {
          ...run, status: activeTerminalStatus, cancel_requested: false, hold: null,
          ...state.progress?.cancellation,
          accounting: state.progress?.accounting ?? null, discard_summary: null,
        };
      }
      return run;
    }
    const knownTerminalStatus = activeTerminalStatus ??
      (current && isTerminalRunStatus(current.status) ? current.status : null);
    if (knownTerminalStatus !== null && knownTerminalStatus !== run.status) {
      // One conflicting response is evidence of disagreement, not proof of
      // which terminal result is current. A fresh read started after that
      // conflict may adjudicate it, provided no terminal event arrived later.
      if (reconciliationRunId !== run.id || terminalRevisionAtRead !== runTerminalRevision) {
        conflicts.add(run.id);
        return current ?? {
          ...run, status: knownTerminalStatus, accounting: state.progress?.accounting ?? null, discard_summary: null,
          ...state.progress?.cancellation,
        };
      }
    }
    if (!current || current.status !== run.status) return run;
    return {
      ...current,
      ...run,
      awaitingSettlement: false,
      accounting: run.accounting ??
        (run.accounting_corruption ? null : current.accounting),
      accounting_corruption: run.accounting_corruption ??
        (run.accounting ? null : current.accounting_corruption),
      discard_summary: run.discard_summary ?? current.discard_summary,
      error: run.error ?? current.error,
      finished_at: run.finished_at ?? current.finished_at,
    };
  });
}

function projectRunList(
  state: ExecutionState,
  incoming: Run[],
  terminalRevisionAtRead: number,
  reconciliationRunId: string | undefined,
  conflicts: Set<string>,
): Partial<ExecutionState> {
  const runs = mergeRunListRows(
    state, incoming, terminalRevisionAtRead, reconciliationRunId, conflicts,
  );
  const pending = state.uncertainLaunch;
  const history: Partial<ExecutionState> = { runs };
  const conflict = state.holdConflict;
  if (conflict) {
    history.holdConflict = null;
    if (state.error === conflict.message) history.error = null;
  }
  if (pending && incoming.some(run => run.id === pending.runId && run.session_id === pending.sessionId)) {
    history.uncertainLaunch = null;
    if (state.error === pending.message) history.error = null;
  }
  const activeRow = state.activeRunId !== null
    ? runs.find((run) => run.id === state.activeRunId)
    : undefined;
  if (activeRow && damagedRunMessage(activeRow) !== null) {
    // Nothing works on this run until its stored record is repaired, so its
    // last progress is not live. The next poll attaches it again once it is.
    wsConnectionSeq += 1;
    wsConnection?.close();
    wsConnection = null;
    return {
      ...history,
      activeRunId: null,
      activeRunSessionId: null,
      progress: null,
      wsDisconnected: false,
      auditWaitSince: null,
      modelWait: null,
      wsStreamEnded: false,
    };
  }
  if (activeRow?.status === "running" && state.progress?.status === "pending") {
    return { ...history, progress: { ...state.progress, status: "running" } };
  }
  if (!activeRow || !isTerminalRunStatus(activeRow.status) || state.progress === null) {
    return history;
  }
  const wasTerminal = isTerminalRunStatus(state.progress.status);
  if (!wasTerminal || state.progress.status !== activeRow.status) {
    runTerminalRevision += 1;
  }
  const accounting = activeRow.accounting_corruption
    ? null
    : activeRow.accounting ?? (state.progress.status === activeRow.status ? state.progress.accounting : null);
  return {
    ...history,
    modelWait: null,
    progress: {
      ...state.progress,
      ...accountingCounters(accounting),
      status: activeRow.status,
      cancellation: activeRow.status === "cancelled" ? {
        status: activeRow.status, settlement: activeRow.settlement, error: activeRow.error, awaitingSettlement: activeRow.awaitingSettlement,
      } : undefined,
      cancel_requested: false,
      accounting,
    },
    lastRunOutcome: !wasTerminal
      ? {
          runId: activeRow.id,
          status: activeRow.status,
          sessionId: state.activeRunSessionId,
        }
      : state.lastRunOutcome?.runId === activeRow.id
        ? { ...state.lastRunOutcome, status: activeRow.status }
        : state.lastRunOutcome,
  };
}

function requestTerminalReconciliation(runId: string, awaitingSettlement = false): void {
  if (terminalConflictReconciliationClaims.has(runId)) return;
  const state = useExecutionStore.getState();
  const sessionId = state.activeRunId === runId
    ? state.activeRunSessionId
    : state.runs.find((run) => run.id === runId)?.session_id;
  if (!sessionId || useSessionStore.getState().activeSessionId !== sessionId) return;
  const claim: TerminalReconciliationClaim = {
    activationSeq: runActivationSeq,
    readSeqAtConflict: runListReadSeq,
    confirmed: false,
    retryTimer: null,
    wake: null,
    endAttempt: null,
  };
  terminalConflictReconciliationClaims.set(runId, claim);
  void (async () => {
    try {
      for (let attempt = 0; awaitingSettlement || attempt < TERMINAL_RECONCILIATION_MAX_ATTEMPTS; attempt += 1) {
        if (terminalConflictReconciliationClaims.get(runId) !== claim || claim.confirmed) return;
        const current = useExecutionStore.getState();
        if (awaitingSettlement && (current.activeRunId !== runId || !current.progress?.cancellation?.awaitingSettlement ||
          useSessionStore.getState().activeSessionId !== sessionId)) return;
        await readTerminalWithDeadline(sessionId, awaitingSettlement && attempt === 0 ? undefined : runId, claim);
        if (terminalConflictReconciliationClaims.get(runId) !== claim || claim.confirmed) return;
        if (awaitingSettlement || attempt + 1 < TERMINAL_RECONCILIATION_MAX_ATTEMPTS) {
          const delay = TERMINAL_RECONCILIATION_INITIAL_DELAY_MS * 2 ** Math.min(attempt, 4);
          await new Promise<void>((resolve) => {
            claim.wake = resolve;
            claim.retryTimer = setTimeout(() => {
              claim.retryTimer = null;
              claim.wake = null;
              resolve();
            }, delay);
          });
        }
      }
      if (
        terminalConflictReconciliationClaims.get(runId) === claim &&
        useSessionStore.getState().activeSessionId === sessionId &&
        runActivationSeq === claim.activationSeq
      ) {
        terminalReconciliationWarningRunId = runId;
        terminalReconciliationWarningReadSeq = runListReadSeq;
        useExecutionStore.setState({ error: TERMINAL_RECONCILIATION_ERROR });
      }
    } finally {
      if (terminalConflictReconciliationClaims.get(runId) === claim) {
        terminalConflictReconciliationClaims.delete(runId);
      }
    }
  })();
}

async function readTerminalWithDeadline(
  sessionId: string,
  runId: string | undefined,
  claim: TerminalReconciliationClaim,
): Promise<void> {
  const controller = new AbortController();
  let deadlineTimer: ReturnType<typeof setTimeout> | null = null;
  const deadline = new Promise<void>((resolve) => {
    claim.endAttempt = () => {
      controller.abort();
      resolve();
    };
    deadlineTimer = setTimeout(claim.endAttempt, TERMINAL_RECONCILIATION_READ_TIMEOUT_MS);
  });
  try {
    // Abort the transport when possible. The race still bounds this attempt
    // if a mock, browser transport, or response parser ignores that abort.
    await Promise.race([
      useExecutionStore.getState().loadRuns(sessionId, runId, controller.signal),
      deadline,
    ]);
  } finally {
    if (deadlineTimer !== null) clearTimeout(deadlineTimer);
    claim.endAttempt = null;
  }
}

function confirmTerminalReconciliation(
  rows: Run[], conflicts: Set<string>, requestSeq: number,
): void {
  for (const row of rows) {
    if (isTerminalRunStatus(row.status) && !conflicts.has(row.id)) {
      const claim = terminalConflictReconciliationClaims.get(row.id);
      if (claim && requestSeq > claim.readSeqAtConflict) {
        claim.confirmed = true;
        claim.endAttempt?.();
        if (claim.retryTimer !== null) clearTimeout(claim.retryTimer);
        claim.retryTimer = null;
        claim.wake?.();
        claim.wake = null;
      }
      if (
        terminalReconciliationWarningRunId === row.id &&
        requestSeq > terminalReconciliationWarningReadSeq
      ) {
        terminalReconciliationWarningRunId = null;
        terminalReconciliationWarningReadSeq = 0;
        if (useExecutionStore.getState().error === TERMINAL_RECONCILIATION_ERROR) {
          useExecutionStore.setState({ error: null });
        }
      }
    }
  }
}

// Refresh and explanation can overlap. An integrity refusal invalidates both
// results, including any response still in flight for the same run.
const diagnosticsGenerations = new Map<string, symbol>();

function diagnosticsGeneration(runId: string): symbol {
  const current = diagnosticsGenerations.get(runId);
  if (current) return current;
  const next = Symbol();
  diagnosticsGenerations.set(runId, next);
  return next;
}

function diagnosticsFailure(
  state: ExecutionState,
  runId: string,
  error: ApiError,
  action: "load" | "explain",
): Partial<ExecutionState> {
  const refused = error.error_type === "audit_integrity_error";
  const changes: Partial<ExecutionState> = {
    diagnosticsErrorByRunId: {
      ...state.diagnosticsErrorByRunId,
      [runId]: error.detail ?? `Failed to ${action} run diagnostics.`,
    },
  };
  if (refused || action === "load") {
    changes.diagnosticsLoadingByRunId = { ...state.diagnosticsLoadingByRunId, [runId]: false };
  }
  if (refused || action === "explain") {
    changes.diagnosticsEvaluatingByRunId = { ...state.diagnosticsEvaluatingByRunId, [runId]: false };
  }
  if (refused) {
    diagnosticsGenerations.delete(runId);
    changes.diagnosticsByRunId = { ...state.diagnosticsByRunId };
    changes.diagnosticsExplanationByRunId = { ...state.diagnosticsExplanationByRunId };
    changes.diagnosticsWorkingViewByRunId = { ...state.diagnosticsWorkingViewByRunId };
    delete changes.diagnosticsByRunId[runId];
    delete changes.diagnosticsExplanationByRunId[runId];
    delete changes.diagnosticsWorkingViewByRunId[runId];
  }
  return changes;
}

const initialExecutionState = {
  pendingGuardLaunch: null,
  runs: [] as Run[],
  activeRunId: null as string | null,
  activeRunSessionId: null as string | null,
  progress: null as RunProgress | null,
  diagnosticsByRunId: {} as Record<string, RunDiagnostics>,
  diagnosticsLoadingByRunId: {} as Record<string, boolean>,
  diagnosticsEvaluatingByRunId: {} as Record<string, boolean>,
  diagnosticsErrorByRunId: {} as Record<string, string | null>,
  diagnosticsExplanationByRunId: {} as Record<string, string>,
  diagnosticsWorkingViewByRunId: {} as Record<string, RunDiagnosticsWorkingView>,
  validationResult: null as ValidationResult | null,
  pendingFanoutGuard: null as ExecutionFanoutGuard | null,
  pendingFanoutSessionId: null as string | null,
  pendingFanoutSecretAck: null as ExecutionSecretAck | null,
  pendingSecretGuard: null as ExecutionSecretGuard | null,
  pendingSecretSessionId: null as string | null,
  pendingSecretFanoutAck: null as ExecutionFanoutAck | null,
  isValidating: false,
  validationError: null as string | null,
  isExecuting: false,
  wsDisconnected: false,
  auditWaitSince: null,
  modelWait: null,
  wsStreamEnded: false,
  error: null as string | null,
  uncertainLaunch: null,
  holdConflict: null,
  pendingApproval: null as string | null,
  lastRunOutcome: null as RunOutcome | null,
  runDisclosureAckBySession: {} as Record<string, boolean>,
};

export const useExecutionStore = create<ExecutionState>((set, get) => ({
  ...initialExecutionState,

  async validate(sessionId: string, options: ValidateOptions = {}) {
    const requestSeq = ++validationRequestSeq;
    const compositionState = useSessionStore.getState().compositionState;
    const expectedVersion = options.expectedVersion ?? compositionState?.version ?? null;
    const stateId = compositionState?.id;
    set({
      isValidating: true,
      validationResult: null,
      validationError: null,
      error: null,
      pendingApproval: null,
    });
    try {
      const result =
        stateId === undefined
          ? await api.validatePipeline(sessionId)
          : await api.validatePipeline(sessionId, stateId);
      if (requestSeq !== validationRequestSeq) return false;
      if (!shouldApplyValidationResult(sessionId, expectedVersion)) {
        set({ isValidating: false });
        return false;
      }
      set({
        validationResult: result,
        isValidating: false,
        validationError: null,
      });
      // Validation is also the backend repair seam for review-event debt.
      // Refresh the independent projection so a repaired card is visible
      // without requiring a full session reload.
      useInterpretationEventsStore.getState().refreshInBackground(sessionId);
      return true;
    } catch (err) {
      if (requestSeq !== validationRequestSeq) return false;
      if (!shouldApplyValidationResult(sessionId, expectedVersion)) {
        set({ isValidating: false });
        return false;
      }
      const apiErr = err as ApiError;
      const message =
        apiErr.status === 500
          ? "Validation encountered an internal error. Please try again."
          : apiErr.detail ?? "Validation failed. Please try again.";
      set({
        isValidating: false,
        validationError: message,
        error: message,
      });
      // false = caller must not record this version as validated.
      return false;
    }
  },

  setValidationResult(result: ValidationResult | null) {
    set({ validationResult: result, validationError: null });
  },

  async execute(
    sessionId: string,
    fanoutAck?: ExecutionFanoutAck,
    secretAck?: ExecutionSecretAck,
  ) {
    const blockedByInterpretation = getRunBlockError(sessionId);
    if (blockedByInterpretation !== null) {
      set({ isExecuting: false, error: blockedByInterpretation });
      return null;
    }
    const requestSeq = ++executionRequestSeq;
    const stateId = useSessionStore.getState().compositionState?.id;
    const authGeneration = currentAuthGeneration();
    const scope = composerCustodyScope();
    if (stateId && !scope) {
      set({ isExecuting: false, error: "Sign in before running this revision." });
      return null;
    }
    // Save only the key before dispatch. A replay after a lost response or
    // reload can request fresh acknowledgements for the same pinned revision.
    const storageKey = stateId && scope
      ? executionStorageKey(scope, sessionId, stateId)
      : null;
    let executionKey: string | undefined;
    if (storageKey) {
      try {
        executionKey = retainExecutionKey(storageKey);
      } catch {
        set({ isExecuting: false, error: "Could not save the execution key in this tab. Enable browser session storage and try again." });
        return null;
      }
    }
    set({ isExecuting: true, error: null, uncertainLaunch: null, holdConflict: null, pendingApproval: null });
    try {
      const { run_id } =
        fanoutAck === undefined && secretAck === undefined && stateId === undefined
          ? await api.executePipeline(sessionId)
          : await api.executePipeline(sessionId, fanoutAck, secretAck, stateId, executionKey);
      let cleanupError: string | null = null;
      if (storageKey && executionKey && !retireExecutionKey(storageKey, executionKey)) {
        cleanupError = "Run confirmed. Browser storage could not clear its execution key; another attempt in this tab may reopen this run.";
      }
      if (!shouldApplyExecutionResult(sessionId, requestSeq, authGeneration)) {
        if (requestSeq === executionRequestSeq) {
          set({ isExecuting: false });
        }
        return null;
      }
      const confirmed = {
        error: cleanupError,
        pendingGuardLaunch: null,
        isExecuting: false,
        pendingFanoutGuard: null,
        pendingFanoutSessionId: null,
        pendingFanoutSecretAck: null,
        pendingSecretGuard: null,
        pendingSecretSessionId: null,
        pendingSecretFanoutAck: null,
      };
      if (get().activeRunId === run_id) {
        // History already owns this run's progress, socket, and completion notification.
        set(confirmed);
        return run_id;
      }
      set({
        ...confirmed,
        activeRunId: run_id,
        activeRunSessionId: sessionId,
        // A fresh launch supersedes any unacknowledged prior outcome: the
        // Run-tab badge switches to the live pulse and the toast retires.
        lastRunOutcome: null,
        progress: {
          ...unknownCounters,
          cancel_requested: false,
          accounting: null,
          recent_errors: [],
          status: "pending",
        },
      });

      // Refresh runs list so the new run appears in InlineRunResults immediately
      get().loadRuns(sessionId);

      // Connect WebSocket for live progress
      get().connectWebSocket(run_id);
      return run_id;
    } catch (err) {
      const apiErr = err as ApiError;
      if (apiErr.status === 409 && apiErr.error_type === "execution_key_conflict" && storageKey && executionKey) {
        // The server bound this key to another revision. Retrying it here cannot recover a run.
        retireExecutionKey(storageKey, executionKey);
      }
      if (!shouldApplyExecutionResult(sessionId, requestSeq, authGeneration)) {
        if (requestSeq === executionRequestSeq) {
          set({ isExecuting: false });
        }
        return null;
      }
      if (
        apiErr.status === 428 &&
        apiErr.error_type === "execution_secret_approval_required" &&
        apiErr.secret_guard
      ) {
        set({
          isExecuting: false,
          pendingSecretGuard: apiErr.secret_guard,
          pendingGuardLaunch: { stateId, authGeneration },
          pendingSecretSessionId: sessionId,
          // A fanout token already acquired on this attempt rides along so
          // the approved re-send carries both tokens.
          pendingSecretFanoutAck: fanoutAck ?? null,
          error: null,
        });
        return null;
      }
      if (apiErr.status === 409 && (apiErr.error_type === "approval_required" || apiErr.error_type === "approval_binding_mismatch")) {
        const message = apiErr.error_type === "approval_required"
          ? "Approval is required before this pipeline can run."
          : "The approval no longer matches this pipeline. Request a new approval.";
        set({ isExecuting: false, error: message, pendingApproval: message });
        return null;
      }
      if (
        apiErr.status === 428 &&
        apiErr.error_type === "execution_fanout_ack_required" &&
        apiErr.fanout_guard
      ) {
        set({
          isExecuting: false,
          pendingFanoutGuard: apiErr.fanout_guard,
          pendingGuardLaunch: { stateId, authGeneration },
          pendingFanoutSessionId: sessionId,
          // The secret guard fires first, so a secret token approved on
          // this attempt must survive into the fanout confirm re-send.
          pendingFanoutSecretAck: secretAck ?? null,
          error: null,
        });
        return null;
      }
      // A conflict can mean operation contention or review drift without a
      // run existing. Only the active-run discriminator establishes that fact.
      const unknownOutcome = executionKey
        ? "Could not confirm whether the run started. Retry this revision in this tab to recover the run."
        : "Could not confirm whether the run started. Check Run history before you run it again.";
      const alreadyActive = apiErr.status === 409 && apiErr.error_type === "run_already_active";
      const active = alreadyActive ? apiErr.active_run : undefined;
      const hold = runHoldMessage(active?.hold, active?.cancel_requested);
      const message =
        alreadyActive
          ? hold ?? get().runs.flatMap((run) => run.session_id === sessionId ? damagedRunMessage(run) ?? [] : [])[0]
            ?? "A run is already in progress for this pipeline."
          : apiErr.status >= 500 || apiErr.status === 408
            ? [apiErr.detail, unknownOutcome].filter(Boolean).join(" ")
            : apiErr.detail ?? unknownOutcome;
      const ambiguous = apiErr.status === undefined || apiErr.status >= 500 || apiErr.status === 408 ||
        (apiErr.status === 409 && apiErr.error_type === "execution_admission_busy");
      const runId = ambiguous && executionKey ? keyedRunId(sessionId, executionKey) : null;
      if (runId && get().runs.some(run => run.id === runId && run.session_id === sessionId)) {
        // History already confirmed admission while the POST was outstanding.
        set({ isExecuting: false, error: null });
        return runId;
      }
      if (active) {
        // A refusal never confirms a launch. Follow the existing run through
        // the Run tab's normal history, socket attachment and refresh cycle.
        // A list started before this reply may still predate the run.
        runListAppliedSeq = runListReadSeq;
        const pending = get().activeRunId !== active.run_id;
        set({
          isExecuting: false,
          error: pending ? message : null,
          holdConflict: pending ? { sessionId, message } : null,
        });
        dispatchArtifactViewIntent({ tab: "run", focusMode: false, sessionId });
        void get().loadRuns(sessionId);
        return null;
      }
      set({
        isExecuting: false,
        error: message,
        uncertainLaunch: runId ? { runId, sessionId, message } : null,
      });
      if (apiErr.error_type === "interpretation_placeholder_unresolved") {
        // The refusal names open cards this page may not hold yet.
        useInterpretationEventsStore.getState().refreshInBackground(sessionId);
      }
      return null;
    }
  },

  async confirmFanoutExecution() {
    const pendingGuard = get().pendingFanoutGuard;
    const pendingSessionId = get().pendingFanoutSessionId;
    if (!pendingGuard || !pendingSessionId) {
      return null;
    }
    if (!canConfirmExecution(get(), pendingSessionId)) {
      set({
        isExecuting: false,
        pendingFanoutGuard: null,
        pendingFanoutSessionId: null,
        pendingFanoutSecretAck: null,
        error: STALE_FANOUT_READINESS_ERROR,
      });
      return null;
    }
    const heldSecretAck = get().pendingFanoutSecretAck;
    // Settle the confirmation SYNCHRONOUSLY, before dispatch
    // (elspeth-8363555f05). The ConfirmDialog is mounted solely off
    // pendingFanoutGuard, so clearing it here closes the dialog atomically
    // with the decision to run: a second Execute activation finds no guard
    // and is a no-op instead of a duplicate dispatch, and no Cancel/Escape/
    // backdrop affordance survives to read as a successful cancellation
    // while the request is in flight. Waiting for execute() to clear the
    // guard after its await left the dialog live for the whole network
    // round-trip. If the acknowledged dispatch itself returns a fresh 428
    // (rotated token), execute()'s catch re-arms the guard for a new
    // explicit confirmation, so atomic settlement cannot dead-end a run.
    set({
      pendingFanoutGuard: null,
      pendingFanoutSessionId: null,
      pendingFanoutSecretAck: null,
    });
    return get().execute(
      pendingSessionId,
      {
        accepted: true,
        token: pendingGuard.ack_token,
      },
      heldSecretAck ?? undefined,
    );
  },

  dismissFanoutGuard() {
    set({
      isExecuting: false,
      pendingFanoutGuard: null,
      pendingFanoutSessionId: null,
      pendingFanoutSecretAck: null,
    });
  },

  async confirmSecretExecution() {
    const pendingGuard = get().pendingSecretGuard;
    const pendingSessionId = get().pendingSecretSessionId;
    if (!pendingGuard || !pendingSessionId) {
      return null;
    }
    if (!canConfirmExecution(get(), pendingSessionId)) {
      set({
        isExecuting: false,
        pendingSecretGuard: null,
        pendingSecretSessionId: null,
        pendingSecretFanoutAck: null,
        error: STALE_FANOUT_READINESS_ERROR,
      });
      return null;
    }
    const heldFanoutAck = get().pendingSecretFanoutAck;
    // Settle synchronously before dispatch, for the same reasons as
    // confirmFanoutExecution above (elspeth-8363555f05): the dialog closes
    // atomically with the decision, and a re-keyed 428 re-arms the guard.
    set({
      pendingSecretGuard: null,
      pendingSecretSessionId: null,
      pendingSecretFanoutAck: null,
    });
    return get().execute(pendingSessionId, heldFanoutAck ?? undefined, {
      accepted: true,
      token: pendingGuard.ack_token,
    });
  },

  dismissSecretGuard() {
    set({
      isExecuting: false,
      pendingSecretGuard: null,
      pendingSecretSessionId: null,
      pendingSecretFanoutAck: null,
    });
  },

  acknowledgeRunDisclosure(sessionId: string) {
    set((state) => ({
      runDisclosureAckBySession: {
        ...state.runDisclosureAckBySession,
        [sessionId]: true,
      },
    }));
  },

  clearRunDisclosureAcks() {
    set({ runDisclosureAckBySession: {} });
  },

  acknowledgeRunOutcome() {
    set({ lastRunOutcome: null });
  },

  dismissError() {
    set({ error: null });
  },

  connectWebSocket(runId: string) {
    const connectionSeq = ++wsConnectionSeq;
    // Close any existing WebSocket connection
    wsConnection?.close();
    // A live stream supersedes the previous stream's REST recovery.
    stopRunRecoveryPoll();
    set({ wsDisconnected: false, auditWaitSince: null, modelWait: null, wsStreamEnded: false });

    const getTicket = async (): Promise<string> => {
      const response = await api.createRunWebSocketTicket(runId);
      return response.ticket;
    };
    const ownsConnection = (): boolean =>
      connectionSeq === wsConnectionSeq && get().activeRunId === runId;
    function applyActiveRunEvent(event: RunEvent): boolean {
      let applied = false;
      let terminalConflict = false;
      set((state) => {
        if (event.run_id !== runId || !ownsConnection()) {
          return {};
        }
        const currentTerminalStatus =
          state.progress && isTerminalRunStatus(state.progress.status)
            ? state.progress.status
            : state.runs.find((run) => run.id === runId)?.status;
        if (currentTerminalStatus && isTerminalRunStatus(currentTerminalStatus)) {
          const incomingStatus = deriveStatus(event);
          if (!isTerminalRunStatus(incomingStatus)) return {};
          if (incomingStatus !== currentTerminalStatus) {
            terminalConflict = true;
            return {};
          }
          // A duplicate terminal event can enrich accounting, but must not
          // recreate a terminal notice the user already acknowledged.
          applied = true;
          return { ...applyRunEvent(state, event), lastRunOutcome: state.lastRunOutcome };
        }
        if (isTerminalRunStatus(deriveStatus(event))) runTerminalRevision += 1;
        applied = true;
        return applyRunEvent(state, event);
      });
      if (terminalConflict) requestTerminalReconciliation(runId);
      return applied;
    }

    function refreshTerminalProjections(): void {
      const sessionId = useSessionStore.getState().activeSessionId;
      if (sessionId) {
        if (get().progress?.cancellation?.awaitingSettlement) requestTerminalReconciliation(runId, true);
        else void get().loadRuns(sessionId);
        void useBlobStore.getState().loadBlobs(sessionId);
      }
    }

    function runStillLive(): boolean {
      const { activeRunId, progress } = get();
      return (
        ownsConnection() &&
        activeRunId === runId &&
        progress !== null &&
        !isTerminalRunStatus(progress.status)
      );
    }

    wsConnection = connectToRun(runId, getTicket, {
      onConnected() {
        if (!ownsConnection() || !runStillLive()) return;
        stopRunRecoveryPoll();
        set({ wsDisconnected: false, auditWaitSince: null, modelWait: null, wsStreamEnded: false });
      },
      onModelWait(modelWait) {
        if (runStillLive() && !get().progress?.cancel_requested) set({ modelWait });
      },
      onWaiting(since) {
        if (!runStillLive()) return;
        set({ auditWaitSince: since });
      },
      onDisconnected() {
        if (!ownsConnection() || !runStillLive()) return;
        set({ wsDisconnected: true, auditWaitSince: null, modelWait: null, wsStreamEnded: false });
      },
      onStreamEnded() {
        // Nothing will reconnect. A stream that ended on a run already known
        // terminal owes nothing: the outcome is recorded and the banner is
        // hidden, so leave the connection state clean rather than reporting a
        // loss that did not happen.
        if (!runStillLive()) return;
        set({ wsDisconnected: true, auditWaitSince: null, modelWait: null, wsStreamEnded: true });
        stopRunRecoveryPoll();
        runRecoveryPollTimer = setInterval(() => {
          if (!runStillLive()) {
            stopRunRecoveryPoll();
            return;
          }
          if (
            runRecoveryPollInFlight !== null &&
            Date.now() - runRecoveryPollInFlight.startedAt < RUN_RECOVERY_READ_STALE_MS
          ) {
            return;
          }
          const sessionId = useSessionStore.getState().activeSessionId;
          if (sessionId === null) return;
          // loadRuns carries the degraded-path reconciliation that records
          // the outcome and retires progress; the next tick then sees the
          // terminal status and stops this poll. It never rejects (it maps
          // every failure to "unavailable"), so the release always runs.
          const read = get().loadRuns(sessionId);
          const claim = { read, startedAt: Date.now() };
          runRecoveryPollInFlight = claim;
          void read.finally(() => {
            if (runRecoveryPollInFlight === claim) runRecoveryPollInFlight = null;
          });
        }, RUN_RECOVERY_POLL_INTERVAL_MS);
      },
      onProgress(event: RunEvent, _data: RunEventProgress) {
        applyActiveRunEvent(event);
      },
      onError(event: RunEvent, _data: RunEventError) {
        // Non-terminal: per-row exception. Accumulate into progress.
        applyActiveRunEvent(event);
      },
      onComplete(event: RunEvent, _data: RunEventCompleted) {
        const applied = applyActiveRunEvent(event);
        // Refresh terminal route projections: run rows carry discard summaries,
        // and blob rows carry finalized output inventory.
        if (applied) {
          refreshTerminalProjections();
        }
      },
      onCancelled(event: RunEvent, _data: RunEventCancelled) {
        const applied = applyActiveRunEvent(event);
        // Refresh terminal route projections: run rows carry discard summaries,
        // and blob rows may carry partial outputs after cancellation.
        if (applied) {
          refreshTerminalProjections();
        }
      },
      onFailed(event: RunEvent, _data: RunEventFailed) {
        const applied = applyActiveRunEvent(event);
        // Refresh terminal route projections: run rows carry discard summaries,
        // and blob rows may carry partial outputs after failure.
        if (applied) {
          refreshTerminalProjections();
        }
      },
      onAuthFailure() {
        if (!ownsConnection()) return;
        // Close code 4001 -- do not reconnect, trigger logout
        useAuthStore.getState().logout({ expired: true });
      },
      onRunUnavailable() {
        if (!ownsConnection()) return;
        // Close code 4004 -- run not found or not owned. A definitive
        // refusal: polling REST could only repeat it.
        stopRunRecoveryPoll();
        set({
          wsDisconnected: false,
          auditWaitSince: null,
          modelWait: null,
          wsStreamEnded: false,
          error: "Run is unavailable or you do not have access.",
        });
      },
    });
  },

  async cancel(runId: string) {
    const activationSeq = runActivationSeq;
    const sessionIdAtStart = useSessionStore.getState().activeSessionId;
    try {
      const result = await api.cancelRun(runId);
      if (activationSeq !== runActivationSeq) return;
      let terminalConflict = false;
      let refreshAccounting = false;
      set((state) => {
        // Cancelling a run that had not started yet takes the backend's
        // non-Event branch: ExecutionService.cancel writes status="cancelled"
        // straight to the DB with NO run-event broadcast, and the response
        // carries that terminal status. Writing it into progress without
        // also recording the outcome would strand the run twice over — the
        // toast would wait on the WebSocket's 60s idle recheck, and the
        // loadRuns degraded-path reconciliation (gated on progress NOT being
        // terminal) would be disarmed by the very write that needs it. So
        // cancel() records the outcome itself, symmetric with the WS
        // terminal branch and the loadRuns fallback; the later WS delivery
        // becomes a redundant confirmation of the same runId/status rather
        // than the only source. Stamped with the LAUNCH session for the same
        // routing-key reason as every other outcome write.
        const ownsRun = state.activeRunId === runId;
        const currentRun = state.runs.find((run) => run.id === runId);
        const isTerminal = isTerminalRunStatus(result.status);
        const runSessionId = ownsRun ? state.activeRunSessionId : currentRun?.session_id;
        refreshAccounting = isTerminal && runSessionId === sessionIdAtStart;
        const currentTerminalStatus =
          ownsRun && state.progress && isTerminalRunStatus(state.progress.status)
            ? state.progress.status
            : currentRun && isTerminalRunStatus(currentRun.status)
              ? currentRun.status
              : null;
        const waiting = currentTerminalStatus === "cancelled" && (currentRun ?? state.progress?.cancellation)?.awaitingSettlement;
        const cancellation: RunProgress["cancellation"] = result.status === "cancelled" || (waiting && result.cancel_requested)
          ? { status: "cancelled", error: result.error ?? null, settlement: result.settlement, awaitingSettlement: false }
          : undefined;
        if (currentTerminalStatus !== null) {
          terminalConflict =
            isTerminal && result.status !== currentTerminalStatus;
          if (waiting && cancellation) return {
            runs: state.runs.map((run) => run.id === runId ? { ...run, ...cancellation } : run),
            progress: ownsRun && state.progress ? { ...state.progress, cancellation } : state.progress,
          };
          return {};
        }
        if (isTerminal) runTerminalRevision += 1;
        return {
          modelWait: ownsRun && (isTerminal || result.cancel_requested) ? null : state.modelWait,
          runs: state.runs.map((run) =>
            run.id === runId
              ? {
                  ...run,
                  ...(isTerminal ? { accounting: null, discard_summary: null, hold: null } : {}),
                  status: result.status,
                  ...cancellation,
                  cancel_requested: result.cancel_requested,
                }
              : run,
          ),
          progress:
            ownsRun && state.progress
              ? {
                  ...(isTerminal
                    ? { ...unknownCounters, accounting: null, recent_errors: state.progress.recent_errors }
                    : state.progress),
                  status: result.status,
                  cancellation,
                  cancel_requested: result.cancel_requested,
                }
              : state.progress,
          lastRunOutcome:
            ownsRun && isTerminal
              ? {
                  runId,
                  status: result.status,
                  sessionId: state.activeRunSessionId,
                }
              : state.lastRunOutcome,
          error: null,
        };
      });
      // Conflict reconciliation already reads the list for final accounting.
      if (terminalConflict) {
        requestTerminalReconciliation(runId);
      } else if (refreshAccounting && sessionIdAtStart && useSessionStore.getState().activeSessionId === sessionIdAtStart) {
        void get().loadRuns(sessionIdAtStart);
      }
    } catch (err) {
      if (
        activationSeq !== runActivationSeq ||
        useSessionStore.getState().activeSessionId !== sessionIdAtStart
      ) return;
      const apiErr = err as ApiError;
      set({ error: apiErr.detail ?? "Failed to cancel run." });
    }
  },

  async loadRuns(sessionId: string, reconciliationRunId?: string, signal?: AbortSignal) {
    const authGeneration = currentAuthGeneration();
    const requestSeq = ++runListReadSeq;
    const terminalRevisionAtRead = runTerminalRevision;
    const conflicts = new Set<string>();
    try {
      const runs = signal
        ? await api.fetchRuns(sessionId, signal)
        : await api.fetchRuns(sessionId);
      if (signal?.aborted) return "stale";
      if (!shouldApplyRunListResult(sessionId, requestSeq, authGeneration)) return "stale";
      reconcileExecutionKeys(composerCustodyScope(), sessionId, runs);
      runListAppliedSeq = requestSeq;
      // This projection also performs degraded-path reconciliation when REST
      // finds a terminal run whose WebSocket terminal event was lost.
      set((state) => projectRunList(
        state, runs, terminalRevisionAtRead, reconciliationRunId, conflicts,
      ));
      confirmTerminalReconciliation(runs, conflicts, requestSeq);
      get().attachLiveRunIfUnattached(sessionId, get().runs);
      if (reconciliationRunId === undefined) {
        for (const runId of conflicts) requestTerminalReconciliation(runId);
      }
      return "loaded";
    } catch {
      // Non-critical -- runs list can be stale temporarily
      return "unavailable";
    }
  },

  /**
   * Reload-resilience (elspeth-90db33baac). A page reload or session switch
   * during a running pipeline loses the in-memory activeRunId and the
   * WebSocket, which made the run uncancellable from the UI (ProgressView's
   * Cancel is gated on both). Called from stores/subscriptions.ts whenever
   * the active session changes: if the backend reports a live (pending or
   * running) run for the session, restore activeRunId, seed a progress
   * snapshot, and re-open the WebSocket so ProgressView reattaches.
   */
  async rehydrateActiveRun(sessionId: string) {
    const authGeneration = currentAuthGeneration();
    const requestSeq = ++runListReadSeq;
    const terminalRevisionAtRead = runTerminalRevision;
    const conflicts = new Set<string>();
    let runs: Run[];
    try {
      runs = await api.fetchRuns(sessionId);
    } catch {
      // Non-critical — same posture as loadRuns; InlineRunResults' polling
      // and the next session activation retry.
      return;
    }
    if (!shouldApplyRunListResult(sessionId, requestSeq, authGeneration)) return;
    reconcileExecutionKeys(composerCustodyScope(), sessionId, runs);
    runListAppliedSeq = requestSeq;
    set((state) => projectRunList(state, runs, terminalRevisionAtRead, undefined, conflicts));
    confirmTerminalReconciliation(runs, conflicts, requestSeq);
    get().attachLiveRunIfUnattached(sessionId, get().runs);
    for (const runId of conflicts) requestTerminalReconciliation(runId);
  },

  /**
   * Attach this tab to the session's live (pending or running) run when it is
   * not following one. Two callers: rehydrateActiveRun (reload, session
   * switch) and loadRuns (the Run tab's poll). The second is what covers a
   * run this tab did NOT start — another browser tab, an agent, the API: with
   * no attachment the Run tab rendered a bare toolbar whose only content was
   * the "Runs (n)" history drawer, and no live progress until a hard refresh.
   */
  attachLiveRunIfUnattached(sessionId: string, runs: Run[]) {
    const liveRun = runs.find(
      (run) => isLiveRunStatus(run.status) && damagedRunMessage(run) === null,
    );
    if (!liveRun) return;
    const { activeRunId, progress } = get();
    if (activeRunId === liveRun.id) return;
    // A run this tab is still following in flight keeps its connection:
    // execute() owns it (it set activeRunId and opened the WebSocket itself).
    // A FINISHED one does not — its terminal progress would otherwise pin the
    // Run tab to the old result while a newer run is live.
    if (activeRunId !== null && (progress === null || !isTerminalRunStatus(progress.status))) return;
    set({
      activeRunId: liveRun.id,
      activeRunSessionId: sessionId,
      progress: {
        ...accountingCounters(liveRun.accounting),
        cancel_requested: liveRun.cancel_requested === true,
        accounting: liveRun.accounting,
        recent_errors: [],
        status: liveRun.status,
      },
    });
    get().connectWebSocket(liveRun.id);
  },

  async loadRunDiagnostics(runId: string) {
    const generation = diagnosticsGeneration(runId);
    set((state) => ({
      diagnosticsLoadingByRunId: {
        ...state.diagnosticsLoadingByRunId,
        [runId]: true,
      },
      diagnosticsErrorByRunId: {
        ...state.diagnosticsErrorByRunId,
        [runId]: null,
      },
    }));
    try {
      const diagnostics = await api.fetchRunDiagnostics(runId);
      if (diagnosticsGenerations.get(runId) !== generation) return;
      set((state) => ({
        diagnosticsByRunId: {
          ...state.diagnosticsByRunId,
          [runId]: diagnostics,
        },
        diagnosticsLoadingByRunId: {
          ...state.diagnosticsLoadingByRunId,
          [runId]: false,
        },
        diagnosticsErrorByRunId: {
          ...state.diagnosticsErrorByRunId,
          [runId]: null,
        },
      }));
    } catch (err) {
      if (diagnosticsGenerations.get(runId) !== generation) return;
      set((state) => diagnosticsFailure(state, runId, err as ApiError, "load"));
    }
  },

  async evaluateRunDiagnostics(runId: string) {
    const generation = diagnosticsGeneration(runId);
    set((state) => ({
      diagnosticsEvaluatingByRunId: {
        ...state.diagnosticsEvaluatingByRunId,
        [runId]: true,
      },
      diagnosticsErrorByRunId: {
        ...state.diagnosticsErrorByRunId,
        [runId]: null,
      },
    }));
    try {
      const result = await api.evaluateRunDiagnostics(runId);
      if (diagnosticsGenerations.get(runId) !== generation) return;
      set((state) => ({
        diagnosticsExplanationByRunId: {
          ...state.diagnosticsExplanationByRunId,
          [runId]: result.explanation,
        },
        diagnosticsWorkingViewByRunId: {
          ...state.diagnosticsWorkingViewByRunId,
          [runId]: result.working_view,
        },
        diagnosticsEvaluatingByRunId: {
          ...state.diagnosticsEvaluatingByRunId,
          [runId]: false,
        },
        diagnosticsErrorByRunId: {
          ...state.diagnosticsErrorByRunId,
          [runId]: null,
        },
      }));
    } catch (err) {
      if (diagnosticsGenerations.get(runId) !== generation) return;
      set((state) => diagnosticsFailure(state, runId, err as ApiError, "explain"));
    }
  },

  clearValidation() {
    set({ validationResult: null, validationError: null, pendingApproval: null });
  },

  reset() {
    diagnosticsGenerations.clear();
    validationRequestSeq += 1;
    executionRequestSeq += 1;
    runListReadSeq += 1;
    runListAppliedSeq = runListReadSeq;
    runTerminalRevision += 1;
    runActivationSeq += 1;
    wsConnectionSeq += 1;
    for (const claim of terminalConflictReconciliationClaims.values()) {
      claim.endAttempt?.();
      if (claim.retryTimer !== null) clearTimeout(claim.retryTimer);
      claim.wake?.();
    }
    terminalConflictReconciliationClaims.clear();
    terminalReconciliationWarningRunId = null;
    terminalReconciliationWarningReadSeq = 0;
    wsConnection?.close();
    wsConnection = null;
    stopRunRecoveryPoll();
    // runDisclosureAckBySession survives reset(): reset fires on every
    // session switch (hooks/useSession.ts), and the pre-run disclosure
    // opt-out is per composer session, not per activation. It is cleared
    // on auth identity change (stores/subscriptions.ts).
    set({
      ...initialExecutionState,
      runDisclosureAckBySession: get().runDisclosureAckBySession,
    });
  },
}));
