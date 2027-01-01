export const COMPOSE_LOADING_SESSION_MESSAGE = "Loading this session…";
export const COMPOSE_RECOVERY_REQUIRED = "Select Recover draft in the header before sending a message.";
export const COMPOSE_CLIENT_GRACE_MS = 25_000;

/** The request may have taken effect; recovery must read before writing. */
export const COMPOSE_OUTCOME_UNCONFIRMED = "compose_outcome_unconfirmed";

export function isComposeRefreshOnlyFailureCode(code: string | undefined): boolean {
  return code === COMPOSE_OUTCOME_UNCONFIRMED ||
    code === "recompose_saved_proposal" ||
    code === "recompose_already_completed";
}

export const COMPOSE_TIMEOUT_ABORT_REASON = "compose_timeout";
export const COMPOSE_USER_CANCEL_ABORT_REASON = "compose_user_cancel";

/** Do not retry the same oversized request. */
export const COMPOSE_CONTEXT_BUDGET_EXCEEDED = "context_budget_exceeded";
/** The server's detail for that refusal, for surfaces that carry only its code. */
export const COMPOSE_CONTEXT_BUDGET_EXCEEDED_DETAIL =
  "A request in this turn was too large.";

const SEND_LESS_ADVICE = "Shorten your next message, upload long text as a file, or ask for less at once.";

export function contextBudgetRecovery(saved?: import("@/types/composerOperations").ComposerOperationSavedRevisions): string {
  if (saved?.attribution === "fenced") {
    if (saved.count === 0) return `Your pipeline is unchanged. ${SEND_LESS_ADVICE}`;
    if (saved.latest_state_id && saved.latest_version !== null)
      return `Restore version ${saved.latest_version} to continue from it, and ask for less at once.`;
  }
  return `Saved progress has not been confirmed. ${SEND_LESS_ADVICE}`;
}
/** The session's stored request is damaged: it never ends, so there is nothing to wait for or retry. */
export const COMPOSER_OPERATION_DAMAGED = "composer_operation_damaged";
export const INCONSISTENT_CONVERSATION = "session_conversation_inconsistent";

export function isComposePermanentRefusal(code: string | undefined): boolean {
  return ["policy_blocked", "admission_refused", "token_accounting_unavailable", "composer_operation_conflict", "recompose_user_message_mismatch", COMPOSE_CONTEXT_BUDGET_EXCEEDED, COMPOSER_OPERATION_DAMAGED, INCONSISTENT_CONVERSATION].includes(code ?? "");
}
