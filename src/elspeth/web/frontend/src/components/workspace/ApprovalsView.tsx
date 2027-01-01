import { type JSX, useEffect, useMemo, useRef } from "react";
import { ErrorBoundary } from "@/components/common/ErrorBoundary";
import { approvalRows } from "@/components/inspector/approvalRows";
import { ApprovalsTable } from "@/components/inspector/GraphApprovals";
import { AutomaticDefinitions } from "@/components/audit/AutomaticDefinitions";
import { Button } from "@/components/ui";
import { interpretationHistory, useInterpretationEventsStore } from "@/stores/interpretationEventsStore";
import { useSessionStore } from "@/stores/sessionStore";
import type { CompositionState } from "@/types";
import type { InterpretationEvent } from "@/types/interpretation";

/** Approval history uses the whole panel inside the shared audit-panel card. */
function ApprovalsList({
  events,
  state,
}: {
  events: ReadonlyArray<InterpretationEvent>;
  state: CompositionState | null;
}): JSX.Element {
  return (
    <div className="graph-detail-table approvals-view-table">
      <ApprovalsTable rows={approvalRows(events, state)} />
    </div>
  );
}

export function ApprovalsView(): JSX.Element {
  const compositionState = useSessionStore((s) => s.compositionState);
  const id = useSessionStore((s) => s.activeSessionId);
  const history = useInterpretationEventsStore(s => id ? s.resolvedBySession[id] : undefined);
  const result = useInterpretationEventsStore(s => id ? s.refreshOrderBySession[id]?.history?.result : undefined);
  const lastOmitted = useInterpretationEventsStore(s => id ? s.refreshOrderBySession[id]?.lastOmitted : undefined);
  const retry = useInterpretationEventsStore(s => s.refreshInBackground);
  const status = useRef<HTMLParagraphElement>(null);
  useEffect(() => {
    // A newly created session can reach this tab before its first history request.
    if (id && history === undefined && result === undefined &&
        !useInterpretationEventsStore.getState().refreshOrderBySession[id]?.history) retry(id);
  }, [id, history, result, retry]);
  const { approved, automatic, damaged } = useMemo(() => interpretationHistory(history ?? []), [history]);
  const omitted = damaged + (typeof result === "number" ? result : lastOmitted ?? 0);
  const omissionNotice = omitted ? ` Omitted ${omitted} unreadable ${omitted === 1 ? "record" : "records"}.` : "";
  const loading = id !== null && history === undefined;

  return (
    <div className="checks-view">
      <section aria-label="Approvals" className="audit-readiness">
        <header className="audit-readiness-header">
          <div>
            <h2 className="audit-readiness-title">Approvals</h2>
            <p ref={status} tabIndex={-1} role={result === "failed" ? "alert" : "status"} className="audit-readiness-freshness">
              {result === "failed" ? "Could not load approval history. Any entries shown may be out of date." + omissionNotice
                : loading ? "Loading approval history…"
                : omitted ? "Incomplete history." + omissionNotice
                : !approved.length && !automatic.length ? "Nothing has been approved for this pipeline yet."
                : `${approved.length} approved, ${automatic.length} automatic.` + (approved.length && compositionState ? " “Now” shows the current configuration." : "")}
            </p>
            {id && result === "failed" && (
              <Button onClick={() => { retry(id); status.current?.focus(); }}>Retry loading approvals</Button>
            )}
          </div>
        </header>
        {approved.length > 0 && (
          <ErrorBoundary label="Approvals">
            <ApprovalsList events={approved} state={compositionState} />
          </ErrorBoundary>
        )}
        {automatic.length > 0 && <><h3>Automatic decisions</h3><AutomaticDefinitions events={automatic} /></>}
      </section>
    </div>
  );
}
