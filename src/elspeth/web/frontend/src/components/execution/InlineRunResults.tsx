// ============================================================================
// InlineRunResults
//
// Mounts in the persistent Run artifact and renders the active or most-recent
// run's progress and outputs. Historical access lives in RunsHistoryDrawer.
// ============================================================================

import { type JSX, useEffect, useState } from "react";
import { Button, Icon } from "@/components/ui";
import {
  type RunHistoryLoadOutcome,
  useExecutionStore,
} from "@/stores/executionStore";
import { useSessionStore } from "@/stores/sessionStore";
import { ProgressView } from "@/components/execution/ProgressView";
import { RunOutputsPanel } from "@/components/inspector/RunOutputsPanel";
import { NarrativeResults } from "@/components/composer/NarrativeResults";
import { useNarrativeMode } from "@/hooks/useNarrativeMode";
import {
  damagedRunMessage,
  isTerminalRunStatus,
  isLiveRunStatus,
  type DiscardStageSummary,
  type DiscardSummary,
  type Run,
  type RunDiagnosticDiscard,
  type RunProgress,
  type RunStatus,
  type TransformDiscardStageSummary,
} from "@/types/index";
import { plural } from "@/utils/plural";
import { runEnding, runHoldMessage } from "@/utils/runHold";
import { REQUEST_RUN_EVENT } from "@/lib/composer-events";
import { RunsHistoryDrawer } from "./RunsHistoryDrawer";
import { terminalRunPhrase } from "./runTerminalPhrases";

function statusLabel(status: RunStatus | null): string {
  if (!status) return "No run";
  switch (status) {
    case "completed":
      return "Completed";
    case "completed_with_failures":
      return "Completed with failures";
    case "failed":
      return "Failed";
    case "empty":
      return "Empty";
    case "cancelled":
      return "Cancelled";
    case "running":
      return "Running";
    case "pending":
      return "Pending";
  }
}

function runSummaryParts(
  status: RunStatus | null,
  progress: RunProgress | null,
  run: Run | null,
): string[] {
  const ending = runEnding(status, run ?? progress?.cancellation);
  if (ending) return [ending.label];
  const accounting = progress?.accounting ?? run?.accounting ?? null;
  const rows =
    progress?.source_rows_processed ?? accounting?.source.rows_processed ?? null;
  const succeeded =
    progress?.tokens_succeeded ?? accounting?.tokens.succeeded ?? null;
  const failed = progress?.tokens_failed ?? accounting?.tokens.failed ?? null;
  const parts = [run !== null && damagedRunMessage(run) !== null ? "Record damaged" : statusLabel(status)];
  if (rows !== null) parts.push(plural(rows, "row"));
  if (succeeded !== null) parts.push(`${succeeded} succeeded`);
  if (failed !== null) parts.push(`${failed} failed`);
  const summary = run?.discard_summary;
  // Routing groups processing discards with source quarantines. Only the
  // discard summary can give a total across all stages.
  if (summary) {
    const rejected = summary.validation_errors;
    const later = summary.total - rejected;
    if (rejected > 0) parts.push(`${plural(rejected, "row")} discarded at the source`);
    if (later > 0) parts.push(`${later} discarded${rejected > 0 ? " later" : ""}`);
  }
  return parts;
}

function hasDiscardWarning(run: Run): boolean {
  if (run.discard_summary) {
    return run.discard_summary.total > 0 || run.discard_summary.transform_details_error != null;
  }
  return (run.accounting?.source.rows_rejected ?? 0) > 0 ||
    (run.accounting?.routing.discarded ?? 0) > 0;
}

function nonTransformStages(summary: DiscardSummary): DiscardStageSummary[] {
  if (summary.stages?.length) {
    return summary.stages.filter((stage): stage is DiscardStageSummary => stage.stage !== "transform_validation");
  }
  // The response can carry category totals without node attribution.
  const totals: DiscardStageSummary[] = [
    { stage: "source_validation", node_id: null, count: summary.validation_errors },
    { stage: "gate_evaluation", node_id: null, count: summary.gate_errors },
    { stage: "sink_discard", node_id: null, count: summary.sink_discards },
  ];
  return totals.filter(({ count }) => count > 0);
}

function discardStageLabel(stage: DiscardStageSummary): string {
  switch (stage.stage) {
    case "source_validation":
      return "source validation";
    case "gate_evaluation":
      return "a gate";
    case "sink_discard":
      return "an output";
  }
}

// A row discarded at source validation never becomes a token, so its reason
// lives ONLY in the diagnostics `discards` section (elspeth-43f52d69a4) —
// unlike every other stage, whose reason sits on a failed token node state.
const MAX_RECORDED_REASONS = 3;

function uniqueDiscardReasons(discards: RunDiagnosticDiscard[]): string[] {
  const seen = new Set<string>();
  const reasons: string[] = [];
  for (const entry of discards) {
    if (seen.has(entry.error)) continue;
    seen.add(entry.error);
    reasons.push(entry.error);
  }
  return reasons;
}

// Match Landscape's TRANSFORM_FAILURE_LIMIT across all nodes and categories.
const MAX_TRANSFORM_ROWS = 5;

function TransformDiscards({ summary }: { summary: DiscardSummary }): JSX.Element | null {
  if (summary.transform_details_error) {
    return (
      <>
        {summary.transform_errors > 0 && (
          <strong>{summary.transform_errors} discarded during processing.</strong>
        )}
        <span>Failure details could not be read. {summary.transform_details_error.message}</span>
      </>
    );
  }
  if (summary.transform_errors === 0) return null;
  const stages = (summary.stages ?? []).filter(
    (stage): stage is TransformDiscardStageSummary => stage.stage === "transform_validation",
  );
  const rows = stages
    .flatMap((stage) => stage.rows.map((row) => ({ ...row, stage })))
    .sort((a, b) =>
      a.source_row_index - b.source_row_index ||
      a.stage.node_id.localeCompare(b.stage.node_id) ||
      a.row_id.localeCompare(b.row_id) ||
      a.token_id.localeCompare(b.token_id),
    )
    .slice(0, MAX_TRANSFORM_ROWS);
  return (
    <>
      <strong>{summary.transform_errors} discarded during processing.</strong>
      {rows.length < summary.transform_errors && (
        <span>Showing {rows.length} of {summary.transform_errors} transform failures.</span>
      )}
      {rows.length > 0 && (
        <ul>
          {rows.map(({ source_row_index, row_id, token_id, stage }) => (
            <li key={token_id}>
              Source row index {source_row_index} ({row_id}) at {stage.node_id} — {stage.reason_text}
            </li>
          ))}
        </ul>
      )}
      {stages.filter((stage) => !rows.some((row) => row.stage === stage)).map((stage) => (
        <span key={`${stage.node_id}:${stage.reason}`}>
          {stage.count} at {stage.node_id} — {stage.reason_text}
        </span>
      ))}
    </>
  );
}

function DiscardSummaryWarning({ run, headlineAnnounced }: {
  run: Run | null;
  headlineAnnounced: boolean;
}): JSX.Element | null {
  const summary = run?.discard_summary ?? null;
  const wantRecordedReasons = (summary?.validation_errors ?? 0) > 0;
  const diagnostics = useExecutionStore((s) =>
    run ? (s.diagnosticsByRunId[run.id] ?? null) : null,
  );
  const loadingReasons = useExecutionStore((s) =>
    run !== null && s.diagnosticsLoadingByRunId[run.id] === true,
  );
  const loadRunDiagnostics = useExecutionStore((s) => s.loadRunDiagnostics);

  useEffect(() => {
    if (!wantRecordedReasons || !run || diagnostics) return;
    void loadRunDiagnostics(run.id);
  }, [wantRecordedReasons, run, diagnostics, loadRunDiagnostics]);

  if (!run || !hasDiscardWarning(run)) return null;
  const headline = isTerminalRunStatus(run.status) ? (
    <strong aria-hidden={headlineAnnounced || undefined}>{runEnding(run.status, run)?.message ?? terminalRunPhrase(run.status)}</strong>
  ) : null;
  if (!summary) {
    // Completion can precede the run list with its node-level breakdown.
    const rejected = run.accounting?.source.rows_rejected ?? 0;
    const discarded = run.accounting?.routing.discarded ?? 0;
    return (
      <div role="alert" aria-atomic="false" className="discard-summary-warning">
        {headline}
        {rejected > 0 && <span>{plural(rejected, "row")} rejected at the source.</span>}
        {discarded > 0 && <span>{discarded} discarded at a gate or an output.</span>}
      </div>
    );
  }
  const stages = nonTransformStages(summary);
  const allReasons = wantRecordedReasons ? uniqueDiscardReasons(diagnostics?.discards ?? []) : [];
  const shownReasons = allReasons.slice(0, MAX_RECORDED_REASONS);
  const hiddenReasonCount = allReasons.length - shownReasons.length;
  return (
    <div role="alert" aria-atomic="false" className="discard-summary-warning">
      {headline}
      {stages.map((stage) => (
        <span key={`${stage.stage}:${stage.node_id}`}>
          {stage.stage === "source_validation" ? plural(stage.count, "row") : stage.count} discarded at{" "}
          {discardStageLabel(stage)}{stage.node_id ? ` (${stage.node_id})` : ""}.
        </span>
      ))}
      {shownReasons.length > 0 ? (
        <span className="discard-summary-reasons">
          Recorded rejection {shownReasons.length === 1 ? "reason" : "reasons"}:{" "}
          {shownReasons.join(" · ")}
          {hiddenReasonCount > 0 ? ` (+${hiddenReasonCount} more in run diagnostics)` : ""}
        </span>
      ) : wantRecordedReasons ? (
        <span>
          {loadingReasons
            ? "Loading recorded rejection reasons…"
            : "See run diagnostics for the recorded rejection reasons."}
        </span>
      ) : null}
      {summary.gate_errors > 0 && (
        <span>A gate could not evaluate its condition for these. See the run diagnostics for the reason.</span>
      )}
      {summary.sink_discards > 0 && (
        <span>An output refused these. See the run diagnostics for the reason.</span>
      )}
      <TransformDiscards summary={summary} />
    </div>
  );
}

/** The rows after the stop are in no count, so the counts alone read as a whole run. */
function SourcesCutShortWarning({ run }: { run: Run | null }): JSX.Element | null {
  const sentences = run?.accounting?.sources_cut_short ?? [];
  if (sentences.length === 0) return null;
  return (
    <div role="alert" className="discard-summary-warning" data-testid="run-sources-cut-short">
      <strong>Not all of the input was read.</strong>
      {sentences.map((sentence) => (
        <span key={sentence}>{sentence.charAt(0).toUpperCase() + sentence.slice(1)}</span>
      ))}
    </div>
  );
}

export interface InlineRunResultsProps {
  showEmptyState?: boolean;
  /**
   * True only when the REQUEST_RUN_EVENT policy owner (ExecuteButton inside
   * CompletionBar) is mounted — App threads capabilities.completion through
   * ArtifactWorkspace; the tutorial shell (completion: false) leaves it
   * unset. Gates the empty-state Run affordance so it can never dispatch
   * into a zero-listener surface (App.tsx single-emitter doctrine,
   * elspeth-553a6fb81d).
   */
  runAvailable?: boolean;
}

interface InitialRunLoadState {
  sessionId: string | null;
  status: Exclude<RunHistoryLoadOutcome, "stale"> | "loading";
}

const RUN_POLL_MS = 3000;
const FINAL_COUNTS_WINDOW_MS = 5 * 60_000;

function runPollMode(
  state: ReturnType<typeof useExecutionStore.getState>,
  sessionId: string | null,
): "live" | "final" | null {
  if (!sessionId) return null;
  if (state.holdConflict?.sessionId === sessionId) return "live";
  const { activeRunId, activeRunSessionId, progress, runs } = state;
  if (progress && isLiveRunStatus(progress.status)) return "live";
  if (activeRunId && activeRunSessionId === sessionId && progress && !progress.accounting) {
    const row = runs.find((run) => run.id === activeRunId);
    if ((row ?? progress.cancellation)?.settlement !== "not_started" && !row?.accounting && !row?.accounting_corruption) return "final";
  }
  return runs.some((run) => (!run.session_id || run.session_id === sessionId) && isLiveRunStatus(run.status))
    ? "live"
    : null;
}

export function InlineRunResults({
  showEmptyState = false,
  runAvailable = false,
}: InlineRunResultsProps = {}): JSX.Element | null {
  const activeRunId = useExecutionStore((s) => s.activeRunId);
  const progress = useExecutionStore((s) => s.progress);
  const runs = useExecutionStore((s) => s.runs);
  const loadRuns = useExecutionStore((s) => s.loadRuns);
  // Run admission fact for the empty-state affordance: REQUEST_RUN_EVENT's
  // owner (ExecuteButton) drops the event when the run is inadmissible, so
  // an enabled button here would silently no-op. Mirror the same readiness
  // gate the owner enforces and fall back to directional copy instead.
  const executionReady = useExecutionStore(
    (s) => s.validationResult?.readiness?.execution_ready === true,
  );
  const activeSessionId = useSessionStore((s) => s.activeSessionId);
  const [showHistory, setShowHistory] = useState(false);
  const [isCollapsed, setIsCollapsed] = useState(false);
  const [historyRetrySequence, setHistoryRetrySequence] = useState(0);
  const [initialRunLoad, setInitialRunLoad] = useState<InitialRunLoadState>(
    () => ({
      sessionId: activeSessionId,
      status: activeSessionId === null ? "loaded" : "loading",
    }),
  );

  useEffect(() => {
    if (!activeSessionId) {
      setInitialRunLoad({ sessionId: null, status: "loaded" });
      return;
    }
    const sessionId = activeSessionId;
    let cancelled = false;
    setInitialRunLoad({ sessionId, status: "loading" });
    const settle = (outcome: RunHistoryLoadOutcome): void => {
      if (cancelled || outcome === "stale") return;
      setInitialRunLoad((current) =>
        current.sessionId === sessionId
          ? { sessionId, status: outcome }
          : current,
      );
    };
    void loadRuns(sessionId).then(settle, () => settle("unavailable"));
    return () => {
      cancelled = true;
    };
  }, [activeSessionId, historyRetrySequence, loadRuns]);

  const visibleRuns = activeSessionId
    ? runs.filter((run) => !run.session_id || run.session_id === activeSessionId)
    : runs;
  const pollMode = useExecutionStore((state) => runPollMode(state, activeSessionId));
  const [expiredRunId, setExpiredRunId] = useState<string | null>(null);

  useEffect(() => {
    if (!activeSessionId || !pollMode || progress?.cancellation?.awaitingSettlement) return;
    // A run can end before it reaches the audit store. Bound retries for
    // missing final counts, but keep checking live runs every three seconds.
    const deadline = pollMode === "final" ? performance.now() + FINAL_COUNTS_WINDOW_MS : Infinity;
    let delay = RUN_POLL_MS;
    const poll = () => {
      // A list response can update the store before React retires this timer.
      const current = useExecutionStore.getState();
      if (
        useSessionStore.getState().activeSessionId !== activeSessionId ||
        current.activeRunId !== activeRunId ||
        runPollMode(current, activeSessionId) !== pollMode
      ) return;
      const remaining = deadline - performance.now();
      if (remaining <= 0) {
        setExpiredRunId(activeRunId);
        return;
      }
      if (pollMode === "final") delay = Math.min(delay * 2, 60_000);
      timer = window.setTimeout(poll, Math.min(delay, remaining));
      void loadRuns(activeSessionId);
    };
    let timer = window.setTimeout(poll, delay);
    return () => window.clearTimeout(timer);
  }, [activeSessionId, activeRunId, pollMode, loadRuns, progress?.cancellation?.awaitingSettlement]);

  const activeRun = activeRunId
    ? (visibleRuns.find((run) => run.id === activeRunId) ?? null)
    : null;
  const mostRecentRun = !activeRunId ? (visibleRuns[0] ?? null) : null;
  const displayRun = activeRun ?? mostRecentRun;
  const damagedMessage = displayRun !== null ? damagedRunMessage(displayRun) : null;
  // Drawer contents: all terminal and held runs, including the one already displayed,
  // PLUS any live (pending/running) run this browser tab is NOT attached to.
  // An attached live run already exposes Cancel through ProgressView in the
  // persistent Run artifact; an unattached one (reload where rehydration
  // raced, run started from another browser tab) must reach history so its
  // REST-backed Cancel is the guaranteed fallback (elspeth-90db33baac).
  const drawerRuns = visibleRuns.filter((run) => {
    if (isTerminalRunStatus(run.status) || run.hold != null) {
      return true;
    }
    const attachedToThisTab =
      activeRunId !== null && progress !== null && run.id === activeRunId;
    return !attachedToThisTab;
  });
  const progressBelongsToActiveRun = activeRunId !== null && progress !== null;
  const displayStatus = progressBelongsToActiveRun ? progress.status : displayRun?.status ?? null;
  const ending = runEnding(displayStatus, displayRun ?? progress?.cancellation);
  const showProgress = progressBelongsToActiveRun;
  const hold = !showProgress && displayRun && isLiveRunStatus(displayRun.status)
    ? runHoldMessage(displayRun.hold, displayRun.cancel_requested) : null;
  // Only an alert present at the transition can own the headline. Later
  // discard details must not repeat an outcome already spoken by progress.
  const outcome = showProgress && isTerminalRunStatus(progress.status)
    ? `${activeRunId}:${progress.status}`
    : null;
  const [announcement, setAnnouncement] = useState<{ outcome: string | null; inAlert: boolean }>({
    outcome: null, inAlert: false,
  });
  if (announcement.outcome !== outcome) {
    setAnnouncement({
      outcome,
      inAlert: outcome !== null && !isCollapsed && displayRun !== null && hasDiscardWarning(displayRun),
    });
  }
  const outputRunId =
    activeRunId && progress && isTerminalRunStatus(progress.status)
      ? activeRunId
      : displayRun && displayStatus && isTerminalRunStatus(displayStatus)
        ? displayRun.id
        : null;
  const hasDrawerRuns = drawerRuns.length > 0;
  const summaryParts = runSummaryParts(
    displayStatus,
    progressBelongsToActiveRun ? progress : null,
    displayRun,
  );
  const currentSessionHistoryStatus =
    activeSessionId === null
      ? "loaded"
      : initialRunLoad.sessionId === activeSessionId
        ? initialRunLoad.status
        : "loading";

  // Empty and loading states render the designed `.empty-state` primitive
  // (styles/shared.css), the same one YamlView and GraphView use. They
  // previously carried `.artifact-empty`, which NO stylesheet defined, so the
  // first states a new user meets shipped as bare UA paragraphs one tab away
  // from the correct treatment (elspeth-0ee1973592). The primitive centres a
  // SINGLE flex child, so the two message-plus-action states below wrap their
  // children in one unclassed block — that keeps the action under the message
  // (inheriting the primitive's text-align) rather than beside it, without
  // inventing a class or freelancing an inline layout.
  if (!showProgress && !outputRunId && !hasDrawerRuns) {
    if (showEmptyState && currentSessionHistoryStatus === "loading") {
      return (
        <p className="empty-state" role="status" aria-live="polite">
          Loading runs…
        </p>
      );
    }
    if (showEmptyState && currentSessionHistoryStatus === "unavailable") {
      return (
        <div className="empty-state">
          <div>
            <p role="status" aria-live="polite">
              Run history unavailable.
            </p>
            <Button
              compact
              onClick={() => setHistoryRetrySequence((current) => current + 1)}
            >
              Retry
            </Button>
          </div>
        </div>
      );
    }
    if (!showEmptyState) return null;
    if (!runAvailable) {
      return <p className="empty-state">No runs yet.</p>;
    }
    // Inline run affordance (elspeth-553a6fb81d): route through the
    // REQUEST_RUN_EVENT single policy owner (ExecuteButton's gating
    // predicate + egress disclosure) — never a second ExecuteButton, never
    // a direct execute() call. Rendered only when that owner is mounted AND
    // the run is admissible (execution_ready): the owner's handler drops
    // inadmissible events, so the button would otherwise be a silent
    // dead control.
    return executionReady ? (
      <div className="empty-state">
        <div>
          <p>No runs yet. Run the pipeline to see its results here.</p>
          <Button
            compact
            onClick={() => window.dispatchEvent(new CustomEvent(REQUEST_RUN_EVENT))}
          >
            Run pipeline
          </Button>
        </div>
      </div>
    ) : (
      // Names the CONTROL, not a place. The run control lives in the sticky
      // action bar at the bottom of this same pane at every width, so the
      // earlier "run it from the sidebar" pointed at a surface that does not
      // exist — the same defect class ("prose naming a control the user
      // cannot find") the verb-vocabulary work exists to excise. Location
      // words rot when the layout moves; "Run pipeline" is the one name that
      // control carries on every surface.
      <p className="empty-state">
        No runs yet. Once validation passes, use Run pipeline to start one.
      </p>
    );
  }

  return (
    <section
      className={`inline-run-results${isCollapsed ? " inline-run-results--collapsed" : ""}`}
      aria-label="Pipeline run results"
    >
      <div className="inline-run-results-toolbar">
        <div className="inline-run-results-heading">
          <span className="inline-run-results-title">Run results</span>
          {isCollapsed && (
            <span className="inline-run-results-summary">
              {summaryParts.join(" · ")}
            </span>
          )}
          {!isCollapsed && !showProgress && displayRun && isTerminalRunStatus(displayRun.status) &&
            !hasDiscardWarning(displayRun) && (
              <span role="status" className="inline-run-results-summary">
                {ending?.message ?? terminalRunPhrase(displayRun.status)}
              </span>
            )}
        </div>
        <div className="inline-run-results-actions">
          <Button
            compact
            onClick={() => setIsCollapsed((value) => !value)}
            className="inline-run-results-collapse-btn"
            aria-label={isCollapsed ? "Show run results" : "Hide run results"}
            title={isCollapsed ? "Show run results" : "Hide run results"}
          >
            {/* Direction semantics preserved from the text-glyph era: the
                collapsed toolbar points up (expand reveals above-the-toolbar
                content), expanded points down. */}
            <Icon name={isCollapsed ? "chevron-up" : "chevron-down"} />
          </Button>
          {hasDrawerRuns && (
            <Button
              compact
              onClick={() => setShowHistory(true)}
              className="inline-run-results-history-btn"
            >
              Runs ({drawerRuns.length})
            </Button>
          )}
        </div>
      </div>

      {hold && <div role="status" className="progress-ws-banner">{hold}</div>}
      {displayRun?.resume_notice && (
        <div role="status" className="discard-summary-warning">{displayRun.resume_notice}</div>
      )}
      {!isCollapsed && <SourcesCutShortWarning run={displayRun} />}
      {pollMode === "final" && (
        <p>
          {expiredRunId === activeRunId
            ? "Final counts could not be loaded. Open the Run tab again to retry."
            : "Final counts are not loaded yet."}
        </p>
      )}
      {!isCollapsed && (
        <DiscardSummaryWarning run={displayRun} headlineAnnounced={outcome !== null && !announcement.inAlert} />
      )}
      {/* A run the server settled while this tab was not attached (reload,
          another tab) has no live progress, so ProgressView is not mounted.
          Show its settlement message here; keyed only on the typed settlement. */}
      {!isCollapsed &&
        !showProgress &&
        !ending &&
        displayRun?.status === "cancelled" &&
        displayRun.settlement != null &&
        displayRun.error && (
          <div className="progress-cancelled-msg" data-testid="run-settlement-message">
            {displayRun.error}
          </div>
        )}
      {!isCollapsed && damagedMessage !== null && (
        <div className="progress-cancelled-msg" role="alert" data-testid="run-damaged-message">
          {damagedMessage}
        </div>
      )}
      {showProgress && <ProgressView collapsed={isCollapsed} announcementInAlert={announcement.inAlert} />}
      {!isCollapsed && outputRunId && (displayRun ?? progress?.cancellation)?.settlement !== "not_started" && <NarrativeResultsBranch runId={outputRunId} />}

      {showHistory && (
        <RunsHistoryDrawer
          onClose={() => setShowHistory(false)}
          runsOverride={drawerRuns}
        />
      )}
    </section>
  );
}

/**
 * NarrativeResultsBranch — Phase 6B Task 7 dispatcher.
 *
 * XOR switch between the narrative-mode `NarrativeResults` panel and the
 * default tabular `RunOutputsPanel`, based on `useNarrativeMode`. Per
 * plan 19b:365 the literal pattern is
 * `return narrativeMode ? <NarrativeResults /> : <ExistingTablePreview />`
 * and per plan 19b:359 the rendered output is `<NarrativeResults />`
 * **rather than** the existing table preview — the two views are
 * mutually exclusive at the composition level, not stacked.
 *
 * Per plan §"Scope boundaries": narrative mode is binary at the
 * composition level. If any pipeline plugin carries the
 * `"narrative-summary"` capability tag (per Phase 6A Task 8), the
 * narrative panel renders; otherwise the existing tabular view renders.
 */
function NarrativeResultsBranch({ runId }: { runId: string }): JSX.Element {
  const { narrativeMode } = useNarrativeMode();
  return narrativeMode ? <NarrativeResults runId={runId} /> : <RunOutputsPanel runId={runId} />;
}
