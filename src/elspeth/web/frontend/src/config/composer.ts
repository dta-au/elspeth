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

/** The request does not fit the composer's context budget: permanent for the session, so no Retry. */
export const COMPOSE_CONTEXT_BUDGET_EXCEEDED = "context_budget_exceeded";
/** The server's detail for that refusal, for surfaces that carry only its code. */
export const COMPOSE_CONTEXT_BUDGET_EXCEEDED_DETAIL =
  "This conversation is too large for the composer to continue. Start a new session, or shorten your request.";
/** The session's stored request is damaged: it never ends, so there is nothing to wait for or retry. */
export const COMPOSER_OPERATION_DAMAGED = "composer_operation_damaged";
export const EARLIER_RELEASE_CONVERSATION = "session_conversation_earlier_release";

export function isComposePermanentRefusal(code: string | undefined): boolean {
  return ["policy_blocked", "admission_refused", "token_accounting_unavailable", "composer_operation_conflict", "recompose_user_message_mismatch", COMPOSE_CONTEXT_BUDGET_EXCEEDED, COMPOSER_OPERATION_DAMAGED, EARLIER_RELEASE_CONVERSATION].includes(code ?? "");
}
