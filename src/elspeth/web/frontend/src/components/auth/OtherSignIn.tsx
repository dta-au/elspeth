import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import { readStoredToken, useAuthStore } from "../../stores/authStore";
import { AlertBanner, Button } from "../ui";

function subscribeToStorage(onChange: () => void) {
  window.addEventListener("storage", onChange);
  return () => window.removeEventListener("storage", onChange);
}

/** The name in a session token, for display only: nothing here checks it. */
function accountName(token: string): string | null {
  try {
    const payload = atob(token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/"));
    const { username } = JSON.parse(new TextDecoder().decode(Uint8Array.from(payload, (c) => c.charCodeAt(0)))) as { username?: unknown };
    return typeof username === "string" && username.trim() !== "" ? username : null;
  } catch {
    return null;
  }
}

/**
 * One line on the sign-in page for a browser that still holds a sign-in, with
 * a button that ends it. Signing out of a page ends that page's sign-in and no
 * other, and the next page to load opens with whatever the browser still holds.
 */
export function OtherSignIn() {
  const pageToken = useAuthStore((s) => s.token);
  const endStoredSignIn = useAuthStore((s) => s.endStoredSignIn);
  const stored = useSyncExternalStore(subscribeToStorage, readStoredToken);
  const [result, setResult] = useState<string | null>(null);
  const line = useRef<HTMLDivElement>(null);

  // The button that had the focus is gone.
  useEffect(() => {
    if (result !== null) line.current?.focus();
  }, [result]);

  const held = stored !== null && stored !== pageToken ? stored : null;
  if (held === null && result === null) return null;
  const name = held === null ? null : accountName(held);

  async function end() {
    const confirmed = await endStoredSignIn();
    setResult(confirmed ? "Signed out." : "Signed out in this browser. The server did not confirm it.");
  }

  return (
    <div ref={line} tabIndex={-1} style={{ marginBottom: "var(--space-md)", overflowWrap: "anywhere" }}>
      <AlertBanner
        tone="info"
        action={held !== null && (
          <Button variant="bare" className="alert-banner-action" aria-label={`Sign out ${name ?? "that account"}`} onClick={() => void end()}>
            Sign out
          </Button>
        )}
      >
        {held !== null ? `This browser is still signed in ${name === null ? "to another account" : `as ${name}`}.` : result}
      </AlertBanner>
    </div>
  );
}
