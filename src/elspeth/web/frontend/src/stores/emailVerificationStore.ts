import { create } from "zustand";
import * as api from "../api/client";
import type { ApiError } from "../types/index";

/**
 * The emailed verification link, `?verify_token=…`.
 *
 * The link verifies an address and nothing else: it signs nobody in and
 * nobody out. So the page that opens it is handled the same way whether or
 * not somebody is signed in, and whoever is signed in stays so. The sign-in
 * page or the app then says what became of the link.
 */

/** `refused`: the server does not accept the link. `unanswered`: it did not say. */
export type EmailVerificationOutcome = "verified" | "refused" | "unanswered";

export const EMAIL_VERIFICATION_RESULT: Record<EmailVerificationOutcome, string> = {
  verified: "The email address is verified.",
  refused: "This link could not verify an email address. It may have expired or already been used.",
  unanswered: "The email address could not be checked. Open the link in the email again in a few minutes.",
};
/** What a person who is not signed in can do next. */
export const EMAIL_VERIFICATION_NEXT_STEP: Record<EmailVerificationOutcome, string> = {
  verified: " Sign in to continue.",
  refused: " Try to sign in. If your address still needs verification, create the account again with the same details to get a new link.",
  unanswered: "",
};

const VERIFY_TOKEN_MAX_BYTES = 16 * 1024;

/** The link of this page load, until it is sent. `null` as a token: malformed. */
let captured: { token: string | null } | null = null;

/** Take the link out of the address bar. Runs during the first render, before
 *  any effect can start network IO. */
export function captureVerificationLink(): void {
  const params = new URLSearchParams(window.location.search);
  if (!params.has("verify_token")) return;
  const tokens = params.getAll("verify_token");
  const usable =
    tokens.length === 1 && tokens[0].length > 0 && new TextEncoder().encode(tokens[0]).byteLength <= VERIFY_TOKEN_MAX_BYTES;
  captured = { token: usable ? tokens[0] : null };
  window.history.replaceState(null, "", window.location.pathname + window.location.hash);
}

interface EmailVerificationState {
  outcome: EmailVerificationOutcome | null;
  /** Send the captured link, once. */
  send: () => Promise<void>;
  dismiss: () => void;
}

export const useEmailVerificationStore = create<EmailVerificationState>((set) => ({
  outcome: null,

  async send() {
    if (captured === null) return;
    const { token } = captured;
    captured = null;
    if (token === null) {
      set({ outcome: "refused" });
      return;
    }
    try {
      await api.verifyEmail(token);
      set({ outcome: "verified" });
    } catch (err) {
      set({ outcome: (err as Partial<ApiError> | null)?.status === 401 ? "refused" : "unanswered" });
    }
  },

  dismiss() {
    set({ outcome: null });
  },
}));
