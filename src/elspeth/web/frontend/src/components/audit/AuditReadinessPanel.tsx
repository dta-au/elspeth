/**
 * AuditReadinessPanel (Phase 2)
 *
 * Inspector Audit-tab panel showing six rows of audit-readiness state.
 * Auto-fetches on compositionState.version change; collapses to a single
 * "Audit ready" summary when nothing actionable is present.
 *
 * Design spec: docs/composer/ux-redesign-2026-05/07-audit-readiness-panel.md
 *
 * The renderer is intentionally exhaustive on ReadinessRowId — the `never`
 * default arm fails the build if a new row is added to the wire schema
 * without a UI case.
 */
import { useMemo, useState } from "react";

import { useSessionStore } from "../../stores/sessionStore";
import { useAuditReadinessStore } from "../../stores/auditReadinessStore";
import { useExecutionStore } from "../../stores/executionStore";
import { useInlineSourceStore } from "../../stores/inlineSourceStore";
import { useInterpretationEventsStore } from "../../stores/interpretationEventsStore";
import { useShowAdvanced } from "@/stores/preferencesStore";
import { hasCompositionContent, sortedSourceEntries } from "../../utils/compositionState";
import { relativeTime } from "../../utils/time";
import type {
  CompositionState,
  ReadinessRow,
  ReadinessRowId,
  ReadinessStatus,
} from "../../types/api";
import { Button, Icon, type IconName } from "@/components/ui";
import { ReadinessRowDetail } from "./ReadinessRowDetail";
import { AutomaticSummary } from "./AutomaticDefinitions";
import { ExplainDialog } from "./ExplainDialog";
import { AuditReadinessRow, type RowPresentation } from "./AuditReadinessRow";
import { isRunGatingReadinessRow } from "../sidebar/ExecuteButton";
import { matchingAuditReadinessSnapshot } from "@/lib/auditReadinessFreshness";
import {
  projectMatchingSnapshotToExecution,
  useAuditReadinessSync,
} from "./useAuditReadinessSync";

/** Icon and accessible label for each row status. */
function statusIcon(status: ReadinessStatus): { icon: IconName | null; aria: string } {
  switch (status) {
    case "ok":
      return { icon: "status-ready", aria: "OK" };
    case "warning":
      return { icon: "status-warning", aria: "Warning" };
    case "error":
      return { icon: "status-error", aria: "Error" };
    case "not_applicable":
      return { icon: null, aria: "Not applicable" };
    default: {
      const _exhaustive: never = status;
      throw new Error(`unknown readiness status: ${String(_exhaustive)}`);
    }
  }
}

/** Linda-vocabulary heading for each row id. The wire schema's `label` is
 *  authoritative; this map is the fallback when the backend label is empty,
 *  which Phase 2A's `Field(min_length=1)` rules out — but the renderer must
 *  be exhaustive on the id type regardless. */
function rowHeading(id: ReadinessRowId): string {
  switch (id) {
    case "validation":
      return "Validation";
    case "plugin_trust":
      return "Plugin trust";
    case "provenance":
      return "Provenance";
    case "retention":
      return "Retention";
    case "llm_interpretations":
      return "LLM interpretations";
    case "secrets":
      return "Secrets";
    default: {
      const _exhaustive: never = id;
      throw new Error(`unknown readiness row id: ${String(_exhaustive)}`);
    }
  }
}

function isActionable(status: ReadinessStatus): boolean {
  return status === "warning" || status === "error";
}

/** Session counts come from the history store. An opt-out changes future
 *  reviews and can coexist with both earlier approvals and pending cards. */
interface LlmInterpretationsRenderInputs {
  status: ReadinessStatus;
  decisionsFailed: boolean;
  pendingCount: number;
  resolvedCount: number;
  automaticCount: number;
  optedOut: boolean;
  hasLlmTransform: boolean;
  hasLlmSource: boolean;
  backendSummaryText: string;
}

interface LlmInterpretationsRenderOutput {
  /** Visible summary text (replaces backend row.summary). */
  summaryText: string;
  /** Visible icon after interpretation-specific overrides. */
  icon: IconName | null;
  /** Accessible status label (read by SRs before the heading). */
  ariaStatusLabel: string;
}

function formatLlmInterpretationsRow(
  inputs: LlmInterpretationsRenderInputs,
): LlmInterpretationsRenderOutput | null {
  const {
    status,
    decisionsFailed,
    pendingCount,
    resolvedCount,
    automaticCount,
    optedOut,
    hasLlmTransform,
    hasLlmSource,
    backendSummaryText,
  } = inputs;
  const total = pendingCount + resolvedCount + automaticCount;

  if (decisionsFailed) {
    const stale = total > 0 ? " The list may be out of date." : "";
    return {
      summaryText: `We couldn't load your open decisions.${stale} Retry loading decisions in chat.`,
      icon: "status-warning",
      ariaStatusLabel: "Warning",
    };
  }

  if (status === "warning" && pendingCount === 0) {
    return {
      summaryText: backendSummaryText,
      icon: "status-warning",
      ariaStatusLabel: "Warning",
    };
  }

  if (optedOut || automaticCount) {
    const preference = optedOut ? "Opted out for this session. " : "";
    const pending = pendingCount ? `, ${pendingCount} pending review` : "";
    return {
      summaryText: `${preference}${resolvedCount} approved, ${automaticCount} automatic${pending}`,
      icon: pendingCount ? "status-warning" : optedOut ? "status-opted-out" : "status-ready",
      ariaStatusLabel: pendingCount ? "Warning" : optedOut ? "Opted out" : "OK",
    };
  }

  // A source-native LLM issues an authored prompt without consuming rows, so
  // it has no interpretation-event lifecycle. Keep the backend's narrative
  // authoritative: unlike transform event counts, there is nothing for the
  // frontend to derive or re-word here. Source options are deliberately never
  // inspected by this presentation path. The unconditional session opt-out
  // override above remains authoritative when both contexts are present.
  if (status === "not_applicable" && hasLlmSource && !hasLlmTransform) {
    return {
      summaryText: backendSummaryText,
      icon: null,
      ariaStatusLabel: "Not applicable",
    };
  }

  switch (status) {
    case "warning":
      return {
        summaryText: `${pendingCount} pending review (${resolvedCount} resolved)`,
        icon: "status-warning",
        ariaStatusLabel: "Warning",
      };
    case "ok":
      return {
        summaryText: `all ${total} resolved`,
        icon: "status-ready",
        ariaStatusLabel: "OK",
      };
    case "not_applicable":
      // F-14 frontend-derived state: an LLM transform is present but no
      // events have been surfaced yet. The backend returns
      // `not_applicable` in this case (its summary string says
      // "No interpretation events yet for this composition"); the
      // frontend re-words to match the spec table.
      if (hasLlmTransform && total === 0) {
        return {
          summaryText: "Not yet surfaced",
          icon: null,
          ariaStatusLabel: "Not yet surfaced",
        };
      }
      // No LLM transform or source AND no events: hide the row entirely
      // (return null). The caller skips rendering.
      return null;
    case "error":
      // The backend never emits `error` for this row today. Render with a
      // generic error frame so a future backend extension that adds it
      // produces visible output rather than silent emptiness.
      return {
        summaryText: "Interpretation review error",
        icon: "status-error",
        ariaStatusLabel: "Error",
      };
    default: {
      const _exhaustive: never = status;
      throw new Error(
        `unknown readiness status for llm_interpretations: ${String(_exhaustive)}`,
      );
    }
  }
}

/** True when the composition contains at least one `llm`-plugin transform. */
function compositionHasLlmTransform(state: CompositionState | null): boolean {
  if (state === null) return false;
  return state.nodes.some(
    (n) => n.node_type === "transform" && n.plugin === "llm",
  );
}

/** True when the composition contains at least one source-native `llm`. */
function compositionHasLlmSource(state: CompositionState | null): boolean {
  if (state === null) return false;
  return Object.values(state.sources).some((source) => source.plugin === "llm");
}

interface AuditReadinessPanelProps {
  onSelectComponent?: (componentId: string) => void;
}

export function AuditReadinessPanel({
  onSelectComponent,
}: AuditReadinessPanelProps = {}) {
  const activeSessionId = useSessionStore((s) => s.activeSessionId);
  const compositionState = useSessionStore((s) => s.compositionState);

  const currentCompositionVersion = compositionState?.version ?? null;
  const snapshot = useAuditReadinessStore((s) => {
    const cached = activeSessionId
      ? s.snapshotsBySession[activeSessionId]
      : undefined;
    return matchingAuditReadinessSnapshot(
      cached,
      activeSessionId,
      currentCompositionVersion,
    );
  });
  const isLoading = useAuditReadinessStore((s) =>
    activeSessionId ? !!s.isLoadingBySession[activeSessionId] : false,
  );
  const error = useAuditReadinessStore((s) =>
    activeSessionId ? s.errorBySession[activeSessionId] ?? null : null,
  );
  const loadSnapshot = useAuditReadinessStore((s) => s.loadSnapshot);
  const setValidationResult = useExecutionStore((s) => s.setValidationResult);
  const showAdvanced = useShowAdvanced();

  // Phase 5a Task 7: when an inline_blob source is bound to the active
  // composition, the Provenance row's summary text is replaced with an
  // "Inline content hashed (SHA-256: <prefix>…)" line. The `provenance`
  // discriminant is a PROJECTION of the server-recorded `creation_modality`
  // (Task 2.5), not a frontend computation — the override here only
  // changes the displayed text. Status/heading/clickability still come
  // from the backend-supplied row.
  const inlineSummariesBySession = useInlineSourceStore((s) => s.summariesBySession);
  const currentBlobIds = compositionState === null ? [] : [...new Set(
    sortedSourceEntries(compositionState).map(([, source]) => source.options["blob_ref"]),
  )];
  const inlineSummaries = activeSessionId
    ? currentBlobIds.flatMap((blobId) =>
      (inlineSummariesBySession[activeSessionId] ?? []).filter((summary) => summary.blobId === blobId),
    )
    : [];

  // Phase 5b.18b.7 — interpretation-event counts feed the `llm_interpretations`
  // row's frontend-stylised summary. We subscribe to the per-session
  // sub-maps (rather than reading via store.getState()) so a resolve / opt-out
  // mutation triggers a re-render of this panel. The selector returns the
  // whole Record so the equality check fires on identity change; the
  // derived counts are computed inside the render below.
  const pendingInterpretationsBySession = useInterpretationEventsStore(
    (s) => s.pendingBySession,
  );
  const resolvedInterpretationCountsBySession = useInterpretationEventsStore(
    (s) => s.resolvedCountBySession,
  );
  const optedOutInterpretationsBySession = useInterpretationEventsStore(
    (s) => s.optedOutBySession,
  );
  const refreshFailed = useInterpretationEventsStore(
    (s) => activeSessionId !== null && s.refreshFailedBySession[activeSessionId] === true,
  );
  const optedOut = activeSessionId !== null && optedOutInterpretationsBySession[activeSessionId] === true;
  const historyResult = useInterpretationEventsStore(
    s => activeSessionId ? s.refreshOrderBySession[activeSessionId]?.history?.result : undefined,
  );
  const automaticCount = activeSessionId ? resolvedInterpretationCountsBySession[activeSessionId]?.opted_out ?? 0 : 0;
  const hasHistory = useInterpretationEventsStore(
    s => activeSessionId !== null && s.resolvedBySession[activeSessionId] !== undefined,
  );
  const usesHistory = snapshot?.rows.some(
    (row) => row.id === "llm_interpretations" && (
      optedOut || row.status === "ok" || row.status === "warning" ||
      (row.status === "not_applicable" && compositionHasLlmTransform(compositionState))
    ),
  ) === true;
  const lastOmitted = useInterpretationEventsStore((s) => activeSessionId ? s.refreshOrderBySession[activeSessionId]?.lastOmitted : undefined);
  const omittedRecords = typeof historyResult === "number" ? historyResult : lastOmitted ?? 0;
  const decisionsFailed = usesHistory && (refreshFailed || historyResult === "failed");
  const loadingHistory = usesHistory && !hasHistory && historyResult === "loading";

  const compositionHasContent = hasCompositionContent(compositionState);

  // Ambient snapshot sync (shared with ArtifactWorkspaceSurface, which runs
  // it while this panel is unmounted; see useAuditReadinessSync).
  useAuditReadinessSync();

  const snapshotActionable = useMemo(
    () => snapshot?.rows.some((r) => isActionable(r.status)) ?? false,
    [snapshot],
  );
  const anyActionable = decisionsFailed || snapshotActionable;

  // Tracks the user's explicit expand/collapse intent. Auto-expansion on
  // actionable snapshots is computed atomically as `anyActionable ||
  // userExpanded` rather than synced through a useEffect — this avoids the
  // extra render cycle a derived-state effect would cause, and makes the
  // panel auto-collapse when a later snapshot returns all-green (unless the
  // user explicitly clicked Expand).
  //
  // Stored per-session in auditReadinessStore so the preference survives
  // Inspector remounts. Component-local useState would reset on remount.
  const userExpanded = useAuditReadinessStore((s) =>
    activeSessionId ? (s.userExpandedBySession[activeSessionId] ?? false) : false,
  );
  const setUserExpandedInStore = useAuditReadinessStore((s) => s.setUserExpanded);
  const [selectedRowId, setSelectedRowId] = useState<ReadinessRowId | null>(null);
  const [explainOpen, setExplainOpen] = useState(false);

  const showExpanded = anyActionable || userExpanded;

  if (!activeSessionId || !compositionHasContent) {
    return null;
  }
  if (!compositionState) {
    throw new Error("compositionState missing after audit-readiness content guard");
  }

  // Visible panel name for non-ready standalone states. The collapsed ready
  // card uses its "Audit ready" status as the compact visible label; the
  // expanded panel renders its own heading below.
  const panelHeading = <h2 className="audit-readiness-title audit-readiness-title--standalone">Audit</h2>;

  if (isLoading && !snapshot) {
    return (
      <section
        aria-label="Audit readiness"
        className="audit-readiness audit-readiness--loading"
        aria-busy="true"
      >
        {panelHeading}
        <div
          className="audit-readiness-live-region"
          aria-live="polite"
          aria-atomic="false"
        >
          <span className="audit-readiness-loading">
            Checking audit readiness…
          </span>
        </div>
      </section>
    );
  }

  if (error) {
    return (
      <section
        aria-label="Audit readiness"
        className="audit-readiness audit-readiness--error"
        aria-busy={isLoading ? "true" : undefined}
      >
        {panelHeading}
        <div role="alert" className="audit-readiness-error">
          {error}
        </div>
        <Button
          type="button"
          className="audit-readiness-action-btn audit-readiness-action-btn--ghost"
          onClick={() =>
            void loadSnapshot(
              activeSessionId,
              compositionState.version,
              { force: true },
            ).then(() =>
              projectMatchingSnapshotToExecution(
                activeSessionId,
                compositionState.version,
                setValidationResult,
              ),
            )
          }
          disabled={isLoading}
          aria-label="Retry audit readiness check"
        >
          Retry
        </Button>
      </section>
    );
  }

  if (!snapshot) {
    return null;
  }

  const checkedText = relativeTime(snapshot.checked_at);

  // Collapsed view — single summary line when nothing is actionable.
  if (!showExpanded) {
    return (
      <>
      <section
        aria-label="Audit readiness"
        className="audit-readiness audit-readiness--collapsed"
        aria-busy={isLoading ? "true" : undefined}
      >
        <Button
          variant="bare"
          type="button"
          className="audit-readiness-summary"
          onClick={() => setUserExpandedInStore(activeSessionId, true)}
          aria-expanded={false}
          aria-label="Audit ready. Show details."
        >
          <span className="audit-readiness-summary-status">
            <Icon name="status-ready" width="1em" height="1em" />
            Audit ready
          </span>
          {/* No aria-label here: on a role-less span it is never exposed
              (elspeth-37293a3b7c), and the parent button's aria-label wins
              the name computation anyway. The freshness detail is the
              visible text. */}
          <span className="audit-readiness-summary-meta">
            Checked {checkedText} · as of v{snapshot.composition_version}
          </span>
        </Button>
      </section>
      </>
    );
  }

  return (
    <>
      <section
        aria-label="Audit readiness"
        className="audit-readiness"
        aria-busy={isLoading ? "true" : undefined}
      >
        <header className="audit-readiness-header">
          <div>
            {/* "Audit" (not "Audit readiness"): the destination name the
                graduation copy points at (elspeth-4f69b267dd). The freshness
                line and the row content carry the readiness meaning. */}
            <h2 className="audit-readiness-title">Audit</h2>
            {/* No aria-label: naming is not exposed (and is prohibited) on
                a paragraph role (elspeth-37293a3b7c); the visible text IS
                the freshness statement. */}
            <p className="audit-readiness-freshness">
              Checked {checkedText} · as of v{snapshot.composition_version}
            </p>
            {/* Gate legibility (elspeth-088bf83922 T-2, option (a)): a
                one-line explanation of the per-row "Blocks run" / "Advisory"
                badges below — legibility only, no gating change. Reuses the
                freshness paragraph's existing muted-text style rather than
                introducing a new one.
                The quoted label must match AuditReadinessRow's literal
                verbatim, case included (elspeth-1fbb371ac3) — a reader
                matches this sentence against the badges directly beneath
                it. */}
            <p className="audit-readiness-freshness">
              Rows marked "Blocks run" must be clear before you can run this
              pipeline; the rest are advisory and do not stop a run.
            </p>
          </div>
          <div className="audit-readiness-actions">
            {/* The panel refetches on every composition version (useEffect
                above); a manual Refresh is a debugging affordance
                (elspeth-f1394307e3). Explain and Collapse stay. */}
            {showAdvanced && (
              <Button
                type="button"
                className="audit-readiness-action-btn audit-readiness-action-btn--ghost"
                onClick={() =>
                  void loadSnapshot(
                    activeSessionId,
                    compositionState.version,
                    {
                      force: true,
                    },
                  ).then(() =>
                    projectMatchingSnapshotToExecution(
                      activeSessionId,
                      compositionState.version,
                      setValidationResult,
                    ),
                  )
                }
                aria-label="Refresh audit check now"
              >
                Refresh
              </Button>
            )}
            <Button
              variant="primary"
              type="button"
              className="audit-readiness-action-btn"
              onClick={() => setExplainOpen(true)}
              aria-label="Explain what this pipeline will record"
            >
              {/* No trailing arrow (elspeth-cc56449892): this button opens a
                  dialog exactly like its two cluster siblings (Refresh,
                  Collapse), so a forward glyph on this one alone promised a
                  navigation the others do not make. If a forward affordance
                  is ever wanted it belongs on all three and comes from the
                  SVG Icon primitive, not a text arrow. */}
              Explain
            </Button>
            {!anyActionable && (
              <Button
                type="button"
                className="audit-readiness-action-btn audit-readiness-action-btn--ghost"
                onClick={() => setUserExpandedInStore(activeSessionId, false)}
                aria-label="Collapse audit readiness"
              >
                Collapse
              </Button>
            )}
          </div>
        </header>

        <ul
          id="audit-readiness-rows"
          className="audit-readiness-rows"
          aria-live="polite"
          aria-atomic="false"
        >
          {snapshot.rows.map((row: ReadinessRow) => {
            // Phase 5b.18b.7 — llm_interpretations row uses a
            // frontend-stylised renderer driven by interpretationEventsStore
            // counts (pending / resolved) and the opt-out flag. The
            // formatter returns null when the row should be HIDDEN (no LLM
            // transform or source + no events); we skip rendering entirely in
            // that case so the row is removed from the list (parallel to the
            // backend's "not_applicable" semantics but with source parity and
            // the frontend-derived F-14 "not yet surfaced" override layered on).
            if (row.id === "llm_interpretations") {
              const pendingCount = activeSessionId
                ? Object.keys(
                    pendingInterpretationsBySession[activeSessionId] ?? {},
                  ).length
                : 0;
              const counts = activeSessionId
                ? resolvedInterpretationCountsBySession[activeSessionId]
                : undefined;
              const resolvedCount = counts ? counts.accepted_as_drafted + counts.amended : 0;
              const status = pendingCount && row.status === "ok" ? "warning" : row.status;
              const formatted = formatLlmInterpretationsRow({
                status,
                decisionsFailed,
                pendingCount,
                resolvedCount,
                automaticCount,
                optedOut,
                hasLlmTransform: compositionHasLlmTransform(compositionState),
                hasLlmSource: compositionHasLlmSource(compositionState),
                backendSummaryText: row.summary,
              });
              if (formatted === null) {
                // Row hidden — no LLM transform or source AND no events AND
                // not opted out. Skip rendering so the row does not appear.
                return null;
              }
              const heading = row.label || rowHeading(row.id);
              const presentation: RowPresentation = {
                id: row.id,
                status: decisionsFailed ? "warning" : status,
                heading,
                summaryText: loadingHistory && status !== "warning" ? "Loading decision history…"
                  : decisionsFailed && historyResult === "failed"
                  ? (pendingCount && !refreshFailed ? `${pendingCount} pending review. ` : "") + "Could not load decision history. Retry in Approvals."
                  : status === "ok" && !decisionsFailed && !optedOut && row.detail
                  ? `In this session, ${formatted.summaryText}. For this composition, ${row.summary}. ${row.detail}`
                  : formatted.summaryText,
                icon: formatted.icon,
                ariaStatusLabel: formatted.ariaStatusLabel,
                blocksRun: isRunGatingReadinessRow(
                  row.id,
                  snapshot.validation_result.readiness.execution_ready,
                ),
                extraClassName: "audit-readiness-row--llm-interpretations",
                testId: "audit-readiness-row-llm-interpretations",
              };
              // The load warning points to chat. The detail drawer describes
              // the backend snapshot, which is independent of the card load.
              return (
                <AuditReadinessRow
                  key={row.id}
                  row={presentation}
                  onSelect={decisionsFailed ? undefined : setSelectedRowId}
                />
              );
            }
            const { icon, aria } = statusIcon(row.status);
            const heading = row.label || rowHeading(row.id);
            // Phase 5a Task 7: inline-source provenance override. The
            // backend `summary` is replaced (not appended to) with a
            // hash-prefix line when an inline_blob source is bound. The
            // 12-char prefix is a display convenience; the full hash
            // stays in the Tier-1 audit trail (Landscape) — this row is
            // a UI affordance, not the legal record.
            const summaryText =
              row.id === "provenance" && inlineSummaries.length > 0
                ? `Inline content hashed (SHA-256: ${inlineSummaries.map((summary) => `${inlineSummaries.length > 1 ? `${summary.filename}: ` : ""}${summary.contentHash.slice(0, 12)}…`).join(", ")})`
                : row.summary;
            const presentation: RowPresentation = {
              id: row.id,
              status: row.status,
              heading,
              summaryText,
              icon,
              ariaStatusLabel: aria,
              blocksRun: isRunGatingReadinessRow(
                row.id,
                snapshot.validation_result.readiness.execution_ready,
              ),
            };
            return (
              <AuditReadinessRow
                key={row.id}
                row={presentation}
                onSelect={setSelectedRowId}
              />
            );
          })}
        </ul>
        {omittedRecords > 0 && (
          <p role="status">Incomplete history. Unreadable records omitted: {omittedRecords}.</p>
        )}
        {activeSessionId && (optedOut || automaticCount > 0) && (
          <AutomaticSummary key={activeSessionId} sessionId={activeSessionId} />
        )}
      </section>

      {selectedRowId && (
        <ReadinessRowDetail
          row={snapshot.rows.find((r) => r.id === selectedRowId)!}
          // The validation row's findings are re-humanised in the detail
          // drawer (engine dumps must not render raw here either); other rows
          // carry display-ready backend prose (elspeth-901a404926).
          validationErrors={
            selectedRowId === "validation" ? snapshot.validation_result.errors : undefined
          }
          onSelectComponent={onSelectComponent}
          onClose={() => setSelectedRowId(null)}
        />
      )}

      {explainOpen && (
        <ExplainDialog
          sessionId={activeSessionId}
          compositionVersion={snapshot.composition_version}
          onClose={() => setExplainOpen(false)}
        />
      )}
    </>
  );
}
