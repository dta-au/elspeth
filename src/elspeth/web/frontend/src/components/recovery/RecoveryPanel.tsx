import { useRef, useState } from "react";
import { Button } from "@/components/ui";
import { useFocusTrap } from "@/hooks/useFocusTrap";
import { useShowAdvanced } from "@/stores/preferencesStore";
import { RecoveryDiff } from "./RecoveryDiff";
import { RecoveryTranscript } from "./RecoveryTranscript";
import type { CompositionState, ComposerRecoveryError } from "@/types/api";
import { unfinishedVersionMessage } from "@/types/recovery";

interface ApplyRecoveredStateOptions {
  confirmed?: boolean;
}

interface ApplyRecoveredStateResult {
  applied: boolean;
  needsConfirmation: boolean;
}

interface RecoveryPanelProps {
  activeSessionId: string | null;
  currentState: CompositionState | null;
  recoveryError: ComposerRecoveryError | null;
  onApply: (options?: ApplyRecoveredStateOptions) => ApplyRecoveredStateResult | Promise<ApplyRecoveredStateResult>;
  onDiscard: () => void;
}

function reasonLabel(errorType: string | undefined): string {
  if (!errorType) {
    return "Composer failed";
  }
  const normalized = errorType.replace(/^composer_/, "composer_").replace(/_/g, " ");
  return normalized.charAt(0).toUpperCase() + normalized.slice(1);
}

function countLabel(count: number, singular: string, plural: string): string {
  return `${count} ${count === 1 ? singular : plural}`;
}

export function RecoveryPanel({
  activeSessionId,
  currentState,
  recoveryError,
  onApply,
  onDiscard,
}: RecoveryPanelProps) {
  const dialogRef = useRef<HTMLDivElement>(null);
  const [needsConfirmation, setNeedsConfirmation] = useState(false);
  const [restoring, setRestoring] = useState(false);
  const [restoreFailed, setRestoreFailed] = useState(false);
  const [showTranscriptControls, setShowTranscriptControls] = useState(false);
  const showAdvanced = useShowAdvanced();
  const draftWasSaved = recoveryError !== null &&
    recoveryError.partial_state_save_failed !== true &&
    recoveryError.partial_state.id.trim() !== "";
  useFocusTrap(
    dialogRef,
    recoveryError !== null,
    draftWasSaved ? ".recovery-panel-apply" : ".recovery-panel-discard",
  );

  if (recoveryError === null || activeSessionId === null) {
    return null;
  }

  const reason = reasonLabel(recoveryError.error_type);
  const failedTurn = recoveryError.failed_turn;

  async function restore(confirmed = false) {
    if (restoring) return;
    setRestoring(true);
    setRestoreFailed(false);
    try {
      const result = confirmed ? await onApply({ confirmed: true }) : await onApply();
      setNeedsConfirmation(result.needsConfirmation);
      setRestoreFailed(!result.applied && !result.needsConfirmation);
    } finally {
      setRestoring(false);
    }
  }

  return (
    <>
      <div
        className="recovery-panel-backdrop"
        role="presentation"
      />
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby="recovery-panel-title"
        className="recovery-panel"
        tabIndex={-1}
        onKeyDown={(event) => {
          // Escape dismisses via Discard — the app-wide dismissal model
          // (every other dialog/drawer is focus-trapped + Escape); this
          // panel was the outlier (elspeth-83eb51334f). Discard is the
          // panel's safe exit: it drops the recovery OFFER, not composed
          // state. Focus is trapped inside the dialog, so a dialog-level
          // handler sees every Escape press.
          if (event.key === "Escape") {
            event.preventDefault();
            if (!restoring) onDiscard();
            return;
          }
          if (event.key === "Enter" && event.target === event.currentTarget) {
            event.preventDefault();
          }
        }}
      >
        <header className="recovery-panel-header">
          <div>
            <h2 id="recovery-panel-title">
              {draftWasSaved ? `Restore version ${recoveryError.partial_state.version}` : "No version to restore"}
            </h2>
            {draftWasSaved && <p>{unfinishedVersionMessage(recoveryError.partial_state.version)}</p>}
            <p>{recoveryError.detail}</p>
          </div>
          {/* The "Recovery reason:" context is a visually-hidden prefix —
              the previous aria-label sat on a role-less span, which AT
              ignores (WCAG 1.3.1, elspeth-37293a3b7c). */}
          <span className="recovery-panel-reason">
            <span className="sr-only">Recovery reason: </span>
            {reason}
          </span>
        </header>

        {failedTurn && <section className="recovery-panel-evidence" aria-label="Recovery evidence">
          <span>
            {countLabel(
              failedTurn.tool_calls_attempted,
              "tool call attempted",
              "tool calls attempted",
            )}
          </span>
          <span>
            {countLabel(
              failedTurn.tool_responses_persisted,
              "tool response persisted",
              "tool responses persisted",
            )}
          </span>
        </section>}
        {restoreFailed && <p role="alert">Restore could not be confirmed. Reload the session to check the current version.</p>}

        {!draftWasSaved && (
          <p role="alert">
            No version was saved. Close this dialog and retry the Composer step.
          </p>
        )}

        {needsConfirmation && draftWasSaved ? (
          <div className="recovery-panel-confirm" role="alert">
            <p>
              The current pipeline changed after this turn started.
              Restoring version {recoveryError.partial_state.version} will replace the current pipeline.
            </p>
            <div className="recovery-panel-confirm-actions">
              <Button
                type="button"
                onClick={() => setNeedsConfirmation(false)}
              >
                Cancel
              </Button>
              <Button
                variant="danger"
                type="button"
                disabled={restoring}
                onClick={() => void restore(true)}
              >
                Restore version {recoveryError.partial_state.version} anyway
              </Button>
            </div>
          </div>
        ) : null}

        <div className="recovery-panel-body">
          <RecoveryDiff
            currentState={currentState}
            recoveredState={recoveryError.partial_state}
          />
          {/* Raw tool transcript is engineer-register (tool names, call ids,
              raw responses); RecoveryDiff + the two actions above/below are
              the audit-required summary and stay (elspeth-f1394307e3). */}
          {showAdvanced && failedTurn && (
            <>
              <div className="recovery-panel-transcript-controls">
                <Button
                  type="button"
                  onClick={() =>
                    setShowTranscriptControls((currentlyShown) => !currentlyShown)
                  }
                >
                  View raw transcript controls
                </Button>
                {showTranscriptControls ? (
                  <p>
                    Transcript rows are loaded from the audit view with tool rows
                    only; raw provider payloads are not requested.
                  </p>
                ) : null}
              </div>
              <RecoveryTranscript
                sessionId={activeSessionId}
                failedTurn={failedTurn}
              />
            </>
          )}
        </div>

        <footer className="recovery-panel-actions">
          <Button
            variant="danger"
            className="recovery-panel-discard"
            disabled={restoring}
            type="button"
            onClick={onDiscard}
          >
            Discard recovery
          </Button>
          {draftWasSaved && (
            <Button
              variant="primary"
              className="recovery-panel-apply"
              type="button"
              disabled={restoring}
              onClick={() => void restore()}
            >
              Restore version {recoveryError.partial_state.version}
            </Button>
          )}
        </footer>
      </div>
    </>
  );
}
