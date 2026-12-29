import type { ApiError, ChatMessage, CompositionState } from "./index";

export interface FailedTurn {
  assistant_message_id: string | null;
  tool_calls_attempted: number;
  tool_responses_persisted: number;
  transcript_url: string | null;
}

export interface ComposerRecoveryErrorFields {
  partial_state?: CompositionState | null;
  failed_turn?: FailedTurn | null;
  partial_state_save_failed?: boolean;
  partial_state_save_error?: string | null;
}

export type ComposerRecoveryError = ApiError & {
  partial_state: CompositionState;
};

export function isComposerRecoveryError(
  error: ApiError,
): error is ComposerRecoveryError {
  return error.partial_state != null;
}

export function unfinishedVersionMessage(version: number): string {
  return `Your pipeline is unchanged. Unfinished version ${version} is in the version history.`;
}

export type RecoveryTranscriptRow = ChatMessage & {
  role: "assistant" | "tool";
};
