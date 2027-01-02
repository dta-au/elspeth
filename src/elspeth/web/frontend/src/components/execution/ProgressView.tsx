// ============================================================================
// ProgressView
//
// Live progress display for an active execution run. Shows:
// - Indeterminate progress bar (using .progress-bar CSS classes from styles/animations.css)
// - Explicit source/token counters
// - Recent errors list (scrolling, newest first, capped at 50)
// - Cancel button (disabled once run reaches terminal state)
// - "Pipeline execution was cancelled" message on cancelled event
// - WebSocket disconnect banner with reconnect status
// ============================================================================

import { useMemo, useState } from "react";
import { useExecutionStore } from "@/stores/executionStore";
import { useSessionStore } from "@/stores/sessionStore";
import { useShowAdvanced } from "@/stores/preferencesStore";
import { useWebSocket } from "@/hooks/useWebSocket";
import { ConfirmDialog } from "@/components/common/ConfirmDialog";
import { Button, StatusBadge } from "@/components/ui";
import { makePhraseFor } from "@/lib/validationHumaniser";
import { plural } from "@/utils/plural";
import { runEnding, runHoldMessage } from "@/utils/runHold";
import {
  RUN_ACCOUNTING_CLOSURE_PHRASES,
  RUN_ACCOUNTING_GLOSSES,
  RUN_ACCOUNTING_LABELS,
  RUN_COUNTER_LABELS,
  terminalRunAnnouncement,
  terminalRunPhrase,
} from "./runTerminalPhrases";
import { isTerminalRunStatus, type ModelWait, type RunAccounting, type RunProgress } from "@/types/index";

const WAIT_TIME_FORMATTER = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" });
const WAIT_DATE_TIME_FORMATTER = new Intl.DateTimeFormat(undefined, {
  month: "short",
  day: "numeric",
  hour: "2-digit",
  minute: "2-digit",
});

function waitTime(since: string): string {
  const start = new Date(since);
  const today = start.toDateString() === new Date().toDateString();
  return (today ? WAIT_TIME_FORMATTER : WAIT_DATE_TIME_FORMATTER).format(start);
}

function modelWaitNotice(wait: ModelWait): string {
  const limit = wait.until === null ? "" : ` The retry limit for this row is ${waitTime(wait.until)}.`;
  if (wait.kind === "key_refused" || wait.kind === "no_credit") {
    const since = new Date(wait.since).toTimeString().slice(0, 5);
    const deadline = limit ? `${limit} If the problem persists until then, the run gives up on this row and continues.` : "";
    if (wait.kind === "no_credit") {
      return `The model service reports no credit since ${since}. The run waits and goes on by itself once there is credit again.${deadline}`;
    }
    const key = wait.key_entry ? `key ${wait.key_entry}` : "key";
    const step = wait.step ? ` for step ${wait.step}` : "";
    return `The model service has refused the ${key}${step} since ${since}. The run resumes automatically only if the service accepts that same key again. To stop the run, select Cancel, then Cancel pipeline. Start it again with the new key.${deadline}`;
  }
  const since = waitTime(wait.since);
  const away = `The model service is not answering or is busy since ${since}.`;
  if (wait.kind === "startup") {
    return `${away} The run repeats its start-up check automatically until the service answers. You can stop the run at any time.`;
  }
  const reason = wait.kind === "service_away"
    ? `${away} The run goes on by itself.`
    : `The model service has failed on one row since ${since}. If it goes on failing, the row goes to the error output and the run goes on.`;
  return reason + limit;
}

function auditWaitNotice(since: string, cancelRequested: boolean): string {
  const time = waitTime(since);
  return cancelRequested
    ? `The cancel takes effect when the audit database is free. The run has been waiting for it since ${time}, because another program or run is using it.`
    : `Waiting for the audit database since ${time}. Another program or run is using it. The pipeline goes on by itself when it is free.`;
}

function formattedCount(value: number): string {
  return value.toLocaleString();
}

// M07 (WCAG 4.1.3): phase-driven announcement for the polite live region.
// Derived from ``progress.status`` (the phase) rather than the counters, so the
// string is stable across counter ticks while running. Final totals can
// arrive with the terminal event or in the subsequent run list.
//
// The terminal phrasing is NOT owned here: it comes from runTerminalPhrases,
// shared with the App-level RunOutcomeNotice so the two announcement surfaces
// for one event cannot drift into separate vocabularies. Only the in-flight
// phases (cancelling / pending / running), which that surface never speaks,
// are local literals.
function buildStatusAnnouncement(progress: RunProgress, cancelRequested: boolean): string {
  if (cancelRequested) return "Cancelling pipeline.";
  if (isTerminalRunStatus(progress.status)) {
    if (progress.source_rows_processed === null) return terminalRunPhrase(progress.status);
    const totals =
      `${formattedCount(progress.source_rows_processed)} ${progress.source_rows_processed === 1 ? "row" : "rows"}, ` +
      `${formattedCount(progress.tokens_succeeded)} succeeded, ` +
      `${formattedCount(progress.tokens_failed)} failed`;
    return terminalRunAnnouncement(progress.status, totals);
  }
  switch (progress.status) {
    case "pending":
      // Distinct from "running" so the polite live region announces the
      // pending→running transition (a queued run has not started yet).
      return "Pipeline queued.";
    case "running":
      return "Pipeline running.";
  }
}

// Capture what was known at the transition. The visible counters can update
// later without speaking the same outcome again. Only this text is keyed,
// so the containing live region exists before its content changes.
function PhaseMessage({ message }: { message: string }) {
  const [initialMessage] = useState(message);
  return initialMessage;
}

function ProgressAccountingDetails({
  accounting,
  showAdvanced,
}: {
  accounting: RunAccounting;
  showAdvanced: boolean;
}) {
  // Labels come from the shared run-panel vocabulary (runTerminalPhrases),
  // not inline literals — one owner holds the sentence-case register
  // (elspeth-406b503a82).
  const accountingCounters = [
    [RUN_ACCOUNTING_LABELS.tokensEmitted, accounting.tokens.emitted],
    [RUN_ACCOUNTING_LABELS.tokensTerminal, accounting.tokens.terminal],
    [RUN_ACCOUNTING_LABELS.tokensStructural, accounting.tokens.structural],
    [RUN_ACCOUNTING_LABELS.tokensPending, accounting.tokens.pending],
    [RUN_ACCOUNTING_LABELS.tokensAbandoned, accounting.tokens.abandoned],
    [RUN_ACCOUNTING_LABELS.tokensDiscarded, accounting.routing.discarded],
    [RUN_ACCOUNTING_LABELS.collectorGroupsFailed, accounting.collector_groups_failed],
  ] as const;
  const integrityWarnings = [
    [
      RUN_ACCOUNTING_LABELS.missingTerminal,
      accounting.integrity.missing_terminal_outcomes,
    ],
    [
      RUN_ACCOUNTING_LABELS.duplicateTerminal,
      accounting.integrity.duplicate_terminal_outcomes,
    ],
  ] as const;

  return (
    <div role="group" aria-label="Run accounting" className="progress-accounting">
      <p className="progress-accounting-closure">
        {RUN_ACCOUNTING_LABELS.auditClosure}: {RUN_ACCOUNTING_CLOSURE_PHRASES[accounting.integrity.closure]}
      </p>
      <div className="progress-accounting-integrity">
        {integrityWarnings.map(([label, value]) =>
          value > 0 ? (
            <span key={label} className="progress-accounting-integrity-item progress-accounting-integrity-item--warning">
              <span className="progress-accounting-integrity-label">{label}</span>
              <strong>{formattedCount(value)}</strong>
            </span>
          ) : null,
        )}
      </div>
      <details className="progress-accounting-detail" open={showAdvanced}>
        <summary title={RUN_ACCOUNTING_GLOSSES.token}>Accounting detail</summary>
        <dl className="progress-accounting-grid">
          {accountingCounters.map(([label, value]) => (
            <div key={label} className="progress-accounting-item">
              <dt>{label}</dt>
              <dd>{formattedCount(value)}</dd>
            </div>
          ))}
        </dl>
      </details>
    </div>
  );
}

export function ProgressView({ collapsed = false, announcementInAlert = false } = {}) {
  const { progress, wsDisconnected, activeRunId } = useWebSocket();
  const wsStreamEnded = useExecutionStore((s) => s.wsStreamEnded);
  const auditWaitSince = useExecutionStore((s) => s.auditWaitSince);
  const modelWait = useExecutionStore((s) => s.modelWait);
  const cancel = useExecutionStore((s) => s.cancel);
  const runs = useExecutionStore((s) => s.runs);
  const [showCancelConfirm, setShowCancelConfirm] = useState(false);
  const showAdvanced = useShowAdvanced();
  const compositionState = useSessionStore((s) => s.compositionState);
  const phraseFor = useMemo(() => makePhraseFor(compositionState), [compositionState]);

  if (!progress || !activeRunId) return null;
  const settledRun = runs.find((run) => run.id === activeRunId) ?? progress.cancellation;

  const isTerminal = isTerminalRunStatus(progress.status);
  const cancelRequested = !isTerminal && (progress.cancel_requested === true || settledRun?.cancel_requested === true);
  const hold = isTerminal ? null : runHoldMessage(settledRun?.hold, cancelRequested);
  const isPending = progress.status === "pending";
  const ending = runEnding(progress.status, settledRun);
  const settlementMessage = ending?.message ?? (progress.status === "cancelled" && settledRun?.status === "cancelled"
    ? settledRun.error
    : null);
  // A settlement explains the cancellation and can arrive in a later list
  // read. The discard alert can own the headline, never this explanation.
  const statusAnnouncement = hold ?? settlementMessage ??
    (announcementInAlert ? "" : buildStatusAnnouncement(progress, cancelRequested));
  const displayStatus = cancelRequested ? ("cancelling" as const) : progress.status;
  const progressBarLabel = isPending ? "Pipeline execution queued" : "Pipeline execution in progress";
  const announcement = (
    <div role="status" aria-live="polite" className={hold && !collapsed ? "progress-ws-banner" : "sr-only"}>
      <PhaseMessage key={`${activeRunId}:${hold ?? ending?.label ?? displayStatus}:${settlementMessage != null}`} message={statusAnnouncement} />
    </div>
  );
  // Keep the same live region when the visible controls are collapsed.
  if (collapsed) return <div>{announcement}</div>;

  return (
    <div className="progress-container">
      {announcement}

      {/* WebSocket disconnect banner. Two causes, two truthful messages: a
          transient drop the socket is retrying, versus a stream the server
          ended for good (1000/1011) after which the store's own status poll —
          not a reconnect — is what retires the run. */}
      {wsDisconnected && !isTerminal && (
        <div
          role="status"
          className="progress-ws-banner"
        >
          {wsStreamEnded
            ? "Live progress connection ended. Checking run status..."
            : "Live progress connection lost. Reconnecting..."}
        </div>
      )}

      {/* Why nothing moves. While the connection is lost nobody knows, so only the banner above speaks. */}
      {auditWaitSince !== null && !wsDisconnected && !isTerminal && (
        <div role="status" className="progress-ws-banner">
          {auditWaitNotice(auditWaitSince, cancelRequested)}
        </div>
      )}
      {modelWait !== null && !wsDisconnected && !isTerminal && !cancelRequested && (
        <div role="status" className="progress-ws-banner">
          {modelWaitNotice(modelWait)}
        </div>
      )}

      {/* Status header with cancel button. StatusBadge carries the a11y glyph
          map (⚠ completed_with_failures / ∅ empty) so the distinction is not
          colour-only (elspeth-e1c5ad0b53); the underscored identifier is
          rendered space-separated for human reading and the badge CSS handles
          uppercasing. */}
      <div className="progress-status-header">
        <StatusBadge status={displayStatus}>
          {ending?.label ?? displayStatus.replace(/_/g, " ")}
        </StatusBadge>
        {!isTerminal && !cancelRequested && (
          <Button
            variant="danger"
            onClick={() => setShowCancelConfirm(true)}
            aria-label="Cancel pipeline execution"
            className="progress-cancel-btn"
          >
            Cancel
          </Button>
        )}
      </div>

      {showCancelConfirm && (
        <ConfirmDialog
          title="Cancel pipeline"
          message={
            isPending
              ? "Cancel the queued pipeline? This cannot be undone."
              : "Cancel the running pipeline? This cannot be undone."
          }
          confirmLabel="Cancel pipeline"
          variant="danger"
          onConfirm={() => {
            cancel(activeRunId);
            setShowCancelConfirm(false);
          }}
          onCancel={() => setShowCancelConfirm(false)}
        />
      )}

      {/* Progress bar -- indeterminate mode (no percentage, animated stripe).
          R2-F5 (elspeth-139a345050): role="progressbar" and the "in
          progress" label previously stayed on this element in EVERY state,
          including terminal ones, so a finished run still claimed (visually
          and to assistive tech) to be in progress. The colored strip below
          stays for terminal states (intentional per the colour mapping
          comment) but the progressbar semantics only apply while the run is
          actually running. */}
      <div
        className="progress-bar progress-bar-outer"
        role={isTerminal ? undefined : "progressbar"}
        aria-label={isTerminal ? undefined : progressBarLabel}
      >
        <div
          className={isTerminal ? "progress-bar-complete" : "progress-bar-stripe"}
          style={
            isTerminal
              ? {
                  // Phase 2.2 colour mapping:
                  //   completed                  → success (green)
                  //   completed_with_failures    → warning (the run produced
                  //                                output but had failures)
                  //   empty                      → muted text (clean run that
                  //                                consumed no rows)
                  //   failed                     → error (red)
                  //   cancelled                  → warning (orange)
                  backgroundColor:
                    progress.status === "completed"
                      ? "var(--color-success)"
                      : progress.status === "failed"
                        ? "var(--color-error)"
                        : progress.status === "empty"
                          ? "var(--color-text-muted)"
                          : "var(--color-warning)",
                }
              : {}
          }
        />
      </div>

      {/* R2-F5: mid-run counters read as a settled final tally without an
          in-progress affordance — this caption makes clear the numbers
          below are a running total, not a finished result. */}
      {!isTerminal && (
        <div className="progress-counters-caption">
          {isPending ? "Queued — waiting to start" : "Running — counts so far"}
        </div>
      )}

      <ProgressCounters progress={progress} />

      {progress.accounting && (
        <ProgressAccountingDetails accounting={progress.accounting} showAdvanced={showAdvanced} />
      )}

      {/* Cancellation message — visual-only; the announcement is carried by
          the polite live region at the top of the container. */}
      {progress.status === "cancelled" && (
        <div className="progress-cancelled-msg">
          {settlementMessage ?? "Pipeline execution was cancelled."}
        </div>
      )}

      {/* Failure message — visual-only; announced via the live region above. */}
      {progress.status === "failed" && progress.recent_errors.length === 0 && (
        <div className="progress-failed-msg">
          Pipeline execution failed.
        </div>
      )}

      {/* Recent errors */}
      {progress.recent_errors.length > 0 && (
        <details className="progress-errors" open={showAdvanced}>
          <summary className="progress-errors-title">
            {plural(progress.recent_errors.length, "recent error")} — view details
          </summary>
          <div className="progress-errors-container">
            {progress.recent_errors.map((err, i) => (
              <div
                key={`${err.node_id}-${i}`}
                className="progress-error-item"
                style={{
                  borderBottom:
                    i < progress.recent_errors.length - 1
                      ? "1px solid var(--color-error-border)"
                      : "none",
                }}
              >
                {err.node_id && <strong>{phraseFor(err.node_id)}</strong>}
                {err.node_id && ": "}
                {err.message}
                {err.row_id && (
                  <span className="progress-error-row-id">
                    {" "}
                    (row: {err.row_id})
                  </span>
                )}
              </div>
            ))}
          </div>
        </details>
      )}
    </div>
  );
}

function ProgressCounters({ progress }: { progress: RunProgress }) {
  if (progress.source_rows_processed === null) return null;
  return (
    <>
      <div className="progress-counters">
        <div>
          <div className="progress-counter-label">{RUN_COUNTER_LABELS.sourceRows}</div>
          <div className="progress-counter-value">{formattedCount(progress.source_rows_processed)}</div>
        </div>
        <div>
          <div className="progress-counter-label">{RUN_COUNTER_LABELS.tokensSucceeded}</div>
          <div className="progress-counter-value">{formattedCount(progress.tokens_succeeded)}</div>
        </div>
        <div>
          <div className="progress-counter-label">{RUN_COUNTER_LABELS.tokensFailed}</div>
          <div
            className="progress-counter-value"
            style={{ color: progress.tokens_failed > 0 ? "var(--color-error)" : "var(--color-text)" }}
          >
            {formattedCount(progress.tokens_failed)}
          </div>
        </div>
      </div>
      {(progress.tokens_quarantined > 0 ||
        progress.tokens_routed_success > 0 ||
        progress.tokens_routed_failure > 0) && (
        <div className="progress-routing-summary">
          {progress.tokens_routed_success > 0 && (
            <span>{formattedCount(progress.tokens_routed_success)} routed success</span>
          )}
          {progress.tokens_routed_failure > 0 && (
            <span>{formattedCount(progress.tokens_routed_failure)} routed failure</span>
          )}
          {progress.tokens_quarantined > 0 && (
            <span title={RUN_ACCOUNTING_GLOSSES.quarantined}>
              {formattedCount(progress.tokens_quarantined)} {progress.tokens_quarantined === 1 ? "token" : "tokens"}{" "}
              quarantined at the source or discarded during processing
            </span>
          )}
        </div>
      )}
    </>
  );
}
