import { useEffect, useRef, useState } from "react";
import { useAuthStore } from "../../stores/authStore";
import { AlertBanner, Button, WordMark } from "../ui";

/**
 * Shown in place of the sign-in page while a stored sign-in is kept but the
 * server could neither confirm nor reject it. The sign-in form would tell the
 * user that they were signed out, which is not so.
 *
 * Reads the store directly: `useAuth` starts a check on mount, and this view
 * is mounted because a check has just failed.
 */
export function SignInUnconfirmed() {
  const loadFromStorage = useAuthStore((s) => s.loadFromStorage);
  const logout = useAuthStore((s) => s.logout);
  const [isRetrying, setIsRetrying] = useState(false);
  const [failedRetries, setFailedRetries] = useState(0);
  const retryRef = useRef<HTMLButtonElement>(null);

  // The control that had focus, if any, went away with the previous view.
  useEffect(() => {
    retryRef.current?.focus();
  }, []);

  async function handleRetry() {
    if (isRetrying) return;
    setIsRetrying(true);
    await loadFromStorage();
    // Still mounted means still unconfirmed; otherwise these do nothing.
    setIsRetrying(false);
    setFailedRetries((count) => count + 1);
  }

  return (
    <div
      style={{
        display: "flex",
        // Same bounded, scrollable frame as LoginPage: a card taller than a
        // short viewport stays reachable from its top edge.
        alignItems: "flex-start",
        justifyContent: "center",
        height: "100dvh",
        overflowY: "auto",
        padding: "var(--space-lg)",
        backgroundColor: "var(--color-bg)",
      }}
    >
      <div
        style={{
          display: "flex",
          flexDirection: "column",
          gap: "var(--space-md)",
          width: "360px",
          maxWidth: "100%",
          margin: "auto",
          padding: "var(--space-2xl)",
          backgroundColor: "var(--color-surface)",
          border: "1px solid var(--color-border)",
          borderRadius: "var(--radius-lg)",
          boxShadow: "var(--shadow-modal)",
        }}
      >
        <WordMark as="h1" size={22} style={{ margin: 0, textAlign: "center" }} />
        {/* Keyed so that a repeated failure mounts a new alert: an unchanged
            one is not announced again. */}
        <AlertBanner key={failedRetries} tone="error">
          The server cannot be reached or is not working properly, so your
          sign-in could not be checked. You have not been signed out.
        </AlertBanner>
        {/* Not disabled while retrying: that would drop keyboard focus. */}
        <Button
          ref={retryRef}
          variant="primary"
          aria-busy={isRetrying}
          aria-label={isRetrying ? "Trying again" : "Try again"}
          onClick={() => void handleRetry()}
        >
          {isRetrying ? (
            <>
              <span className="spinner" aria-hidden="true" />
              Trying again…
            </>
          ) : (
            "Try again"
          )}
        </Button>
        <Button onClick={() => void logout()}>Sign out</Button>
      </div>
    </div>
  );
}
