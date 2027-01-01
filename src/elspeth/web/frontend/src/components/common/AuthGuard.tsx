import { useEffect, useState, type ReactNode } from "react";
import { useAuth } from "../../hooks/useAuth";
import { LoginPage } from "../auth/LoginPage";
import { SignInUnconfirmed } from "../auth/SignInUnconfirmed";
import { captureVerificationLink, useEmailVerificationStore } from "../../stores/emailVerificationStore";
import { isAuthCallbackHash, isNavigationDestination, POST_LOGIN_REDIRECT_KEY } from "../../utils/hashRoutes";
import { COMPOSER_DRAFT_STORAGE_WARNING, installComposerDraftExpiryCleanup, useComposerDraftStore } from "../../stores/composerDraftStore";

interface AuthGuardProps {
  children: ReactNode;
}

/**
 * Auth gate component. Renders at the top of the component tree.
 * - Shows a loading spinner while checking stored credentials.
 * - Says so, with a retry, if the server could not check a stored sign-in.
 * - Renders LoginPage if the user is not authenticated.
 * - Renders children if authenticated.
 * - Sends an emailed verification link, whoever is signed in; it changes no
 *   sign-in, and LoginPage or the app says what became of it.
 *
 * Navigation destinations survive authentication through sessionStorage.
 *
 *   When a reviewer follows a `#/shared/{token}` link without being
 *   logged in, the unauth→auth transition must preserve the hash so
 *   they land back on the shared view after login (plan lines 564-589
 *   of `docs/composer/ux-redesign-2026-05/19b-phase-6b-frontend.md`).
 *   The login flow today does not trigger a hard navigation in
 *   v1 — `LoginPage` flips `authStore` state in-place — so in the
 *   common case the hash is preserved automatically. The
 *   sessionStorage round-trip is the durable fallback for any future
 *   login flow that DOES navigate (OAuth, SSO redirect, full reload)
 *   and for browser-back behaviour where the hash might be lost.
 *
 *   The key `elspeth_post_login_redirect` is self-disarming — the
 *   restore effect removes it after restoring the hash, so a
 *   subsequent auth check on a fresh page load doesn't loop back to a
 *   stale destination. Ordinary session links use the same mechanism;
 *   their normal ownership checks still decide whether access is allowed.
 */
export function AuthGuard({ children }: AuthGuardProps) {
  useState(captureVerificationLink);
  const { isAuthenticated, isLoading, signInUnconfirmed } = useAuth();
  const draftStorageWarning = useComposerDraftStore((state) => state.storageWarning);

  useEffect(() => installComposerDraftExpiryCleanup(), []);

  useEffect(() => {
    void useEmailVerificationStore.getState().send();
  }, []);

  // Preserve shared and private session destinations through authentication.
  // Restoring a private destination still goes through the owner's normal
  // authorization check; a refused link must not become a root auto-resume.
  useEffect(() => {
    if (isLoading || isAuthenticated) return;
    function saveDestination(event?: Event) {
      const hash = window.location.hash;
      if (isNavigationDestination(hash)) {
        window.sessionStorage.setItem(POST_LOGIN_REDIRECT_KEY, hash);
      } else if (event && !isAuthCallbackHash(hash)) {
        // Explicit navigation away abandons the destination. Initial root
        // render may follow callback scrubbing, so only an event disarms it.
        window.sessionStorage.removeItem(POST_LOGIN_REDIRECT_KEY);
      }
    }
    saveDestination();
    window.addEventListener("hashchange", saveDestination, true);
    window.addEventListener("popstate", saveDestination, true);
    return () => {
      window.removeEventListener("hashchange", saveDestination, true);
      window.removeEventListener("popstate", saveDestination, true);
    };
  }, [isAuthenticated, isLoading]);

  // RESTORE: on transition to authenticated, if we saved a hash
  // earlier, restore it and clear the key. The dependency on
  // `isAuthenticated` only means this fires once per unauth→auth
  // transition — the `removeItem` is self-disarming so authenticated
  // re-renders don't re-fire the restore (the key is gone).
  useEffect(() => {
    if (!isAuthenticated) return;
    const saved = window.sessionStorage.getItem(POST_LOGIN_REDIRECT_KEY);
    if (saved === null) return;
    window.sessionStorage.removeItem(POST_LOGIN_REDIRECT_KEY);
    if (!isNavigationDestination(saved)) return;
    // An explicit current destination outranks a pending/stale one. A root
    // arrival after an SSO callback has no current destination to preserve.
    if (isNavigationDestination(window.location.hash)) return;
    // Only restore if the saved value differs from the current hash —
    // a hard-reload that preserved the hash naturally doesn't need
    // restoration, and re-writing the same hash would dispatch a
    // duplicate `hashchange` event.
    if (window.location.hash !== saved) {
      window.location.hash = saved;
    }
  }, [isAuthenticated]);

  if (isLoading) {
    return (
      <div
        role="status"
        aria-label="Checking authentication"
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          height: "100vh",
        }}
      >
        {/* Page-scale spinner (elspeth-b2a677d661): the same
            .spinner.spinner-page frame LoginPage's config-load state shows
            next, so the two consecutive boot frames match instead of the
            affordance shrinking 32px → 14px between them. */}
        <span className="spinner spinner-page" aria-hidden="true" />
      </div>
    );
  }

  if (signInUnconfirmed) {
    return <SignInUnconfirmed />;
  }

  if (!isAuthenticated) {
    return <>{draftStorageWarning && <div role="alert">{COMPOSER_DRAFT_STORAGE_WARNING}</div>}<LoginPage /></>;
  }

  return <>{children}</>;
}
