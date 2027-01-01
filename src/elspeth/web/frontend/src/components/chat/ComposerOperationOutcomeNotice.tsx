import { COMPOSE_CONTEXT_BUDGET_EXCEEDED, COMPOSE_CONTEXT_BUDGET_EXCEEDED_DETAIL, contextBudgetRecovery } from "@/config/composer";
import type { ComposerOperationFailureNotice } from "@/types/composerOperations";
import { unfinishedVersionMessage } from "@/types/recovery";
import { useSessionStore } from "@/stores/sessionStore";
import { Button } from "@/components/ui";
import { useState } from "react";

const OUTCOME_LABELS = {
  request_cancelled: "Composition stopped",
  deadline_expired: "Composition timed out",
  worker_lost: "Server stopped while composing",
  operation_failed: "Composition failed",
  http_error: "Composition could not finish",
} as const;

/** A retained operation fact, distinct from an assistant reply or audit chat row. */
export function ComposerOperationOutcomeNotice({ outcome }: { outcome: ComposerOperationFailureNotice }) {
  const saved = outcome.saved_revisions;
  const [restoring, setRestoring] = useState(false);
  const canRestore = useSessionStore((s) => s.activeSessionId === outcome.session_id && s.compositionStateLoaded &&
    !s.isComposing && s.unavailableCompositionHead === null && s.inconsistentConversation === null);
  const current = useSessionStore((s) => s.compositionState);
  const offeredInDialog = useSessionStore((s) => s.recoveryError?.partial_state.id === saved.latest_state_id);
  async function restore() {
    const store = useSessionStore.getState();
    if (restoring || !canRestore || store.activeSessionId !== outcome.session_id || !saved.latest_state_id) return;
    setRestoring(true);
    try {
      await store.revertToVersion(saved.latest_state_id, current?.id ?? null);
    } finally {
      setRestoring(false);
    }
  }
  const reference = outcome.diagnostic_id ?? outcome.request_id ?? outcome.operation_id;
  return (
    <aside className="trusted-system-notice" role="note" aria-label="Composer operation outcome" data-operation-id={outcome.operation_id}>
      <strong>{OUTCOME_LABELS[outcome.failure_code]}</strong>
      {outcome.error_type === COMPOSE_CONTEXT_BUDGET_EXCEEDED && <p>{COMPOSE_CONTEXT_BUDGET_EXCEEDED_DETAIL} {contextBudgetRecovery(saved)}</p>}
      {outcome.settled_at !== null && <p><time dateTime={outcome.settled_at}>{new Date(outcome.settled_at).toLocaleString()}</time></p>}
      {saved.attribution === "fenced" && saved.latest_state_id && saved.latest_version !== null ? (
        <>
          <p>{unfinishedVersionMessage(saved.latest_version)}</p>
          <p>This operation saved {saved.count} draft {saved.count === 1 ? "revision" : "revisions"}. Later changes may be newer.</p>
          {!offeredInDialog && (!current || current.version < saved.latest_version) && (
            <Button disabled={!canRestore || restoring} onClick={() => void restore()}>Restore version {saved.latest_version}</Button>
          )}
        </>
      ) : outcome.error_type === COMPOSE_CONTEXT_BUDGET_EXCEEDED ? null : (
        <p>Your pipeline is unchanged.{saved.attribution === "unavailable" && " Saved progress has not been confirmed."}</p>
      )}
      <p>Support reference: <code>{reference}</code></p>
    </aside>
  );
}
