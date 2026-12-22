import { authenticateComposerCustody, composerCustodyScope, purgeComposerCustody, samePrincipal } from "./composerOperationCustody";
import { detachComposerObservers } from "@/api/composerOperationObserver";
import { create } from "zustand";
import type { UserProfile, ApiError } from "../types/index";
import * as api from "../api/client";
import { advanceAuthGeneration, isCurrentAuthGeneration, setPageToken } from "../api/authSession";
import { usePreferencesStore } from "./preferencesStore";
import { purgeExecutionKeys } from "@/utils/executionKeys";
import { usePluginCatalogStore } from "./pluginCatalogStore";

const TOKEN_KEY = "auth_token";
/** Shown on the sign-in page when the server rejected the credential in use.
 *  A message only: no draft or prompt text is kept for after sign-in. */
export const SESSION_EXPIRED_MESSAGE = "Your sign-in has expired. Sign in again to continue.";
/** The password was right, but the account cannot sign in yet or any more.
 *  Keyed by the `error_type` of the server's 401; any other 401 is a wrong
 *  username or password. */
const ACCOUNT_NOT_ADMITTED = new Map([
  ["access_pending", "Your account is awaiting approval by an administrator."],
  ["identity_disabled", "This account has been disabled. Contact an administrator."],
  ["email_unverified", "Verify your email address first: open the link in the email. If the link has expired, create the account again with the same details to get a new one."],
]);
let pendingLogoutCleanup: Promise<void> | null = null;
/** Counts sign-in attempts. A sign-out's notice compares it, not the auth
 *  generation: a check of the stored sign-in advances that. */
let signInAttempts = 0;

/** Only a 401 says that the server rejected the credential. A network error, a
 *  restarting server or a proxy's own refusal says nothing about it. */
function isCredentialRejected(err: unknown): boolean {
  return (err as Partial<ApiError> | null)?.status === 401;
}

interface AuthState {
  token: string | null;
  user: UserProfile | null;
  loginError: string | null;
  isLoading: boolean;
  /** True when `token` is kept but the server could neither confirm nor reject
   *  it. Nobody is signed in (`user` is null); `loadFromStorage` tries again. */
  signInUnconfirmed: boolean;

  login: (username: string, password: string) => Promise<boolean>;
  loginWithToken: (token: string) => Promise<void>;
  /** `expired`: the server rejected the credential; the sign-in page says so. */
  logout: (options?: { revoke?: boolean; expired?: boolean }) => Promise<void>;
  /** Take over the browser's latest sign-in: at page load, and when the user
   *  tries again. A page that shows an account does not read the storage. */
  loadFromStorage: () => Promise<void>;
  /** End the sign-in the browser holds, when it is not this page's. Resolves
   *  to false when the server did not confirm it. */
  endStoredSignIn: () => Promise<boolean>;
}

/** The sign-in the browser holds for the next page that loads. */
export function readStoredToken(): string | null {
  return localStorage.getItem(TOKEN_KEY);
}

/** End the custody of this page's token, just before the state drops it. All
 *  pages share the storage: a sign-in that another page put there stays. */
function forgetStoredToken(): void {
  const { token } = useAuthStore.getState();
  if (token !== null && localStorage.getItem(TOKEN_KEY) === token) localStorage.removeItem(TOKEN_KEY);
}

/** Keep the stored token after a check that the server did not answer. The
 *  caller has established that its generation is still current. */
function keepUnconfirmedSignIn(): void {
  usePreferencesStore.getState().reset();
  usePluginCatalogStore.getState().clear();
  useAuthStore.setState({ user: null, loginError: null, isLoading: false, signInUnconfirmed: true });
}

export const useAuthStore = create<AuthState>((set, get) => ({
  token: null,
  user: null,
  loginError: null,
  isLoading: true, // starts true; loadFromStorage resolves it
  signInUnconfirmed: false,

  async login(username: string, password: string) {
    const generation = advanceAuthGeneration();
    signInAttempts += 1;
    usePreferencesStore.getState().reset();
    if (pendingLogoutCleanup) await pendingLogoutCleanup;
    if (!isCurrentAuthGeneration(generation)) return false;
    // Deliberately does NOT touch isLoading: that flag drives AuthGuard's
    // "Checking authentication" spinner, which REPLACES the LoginPage in
    // the tree. Flipping it during an interactive attempt unmounted the
    // form, so a failed login remounted a blank LoginPage and wiped the
    // username the user had just typed (WCAG 3.3.7 Redundant Entry,
    // elspeth-d49f8ad511). In-flight progress is the form's own concern
    // (its submit button shows "Signing in…").
    //
    // Returns true on success so the form can clear only the password
    // (never the username) after a failed attempt.
    set({ loginError: null });
    let tokenIssued = false;
    try {
      const { access_token } = await api.login(username, password);
      if (!isCurrentAuthGeneration(generation)) return false;
      localStorage.setItem(TOKEN_KEY, access_token);
      tokenIssued = true;
      set({ token: access_token, user: null });

      const user = await api.fetchCurrentUser({ logoutOnUnauthorized: false });
      if (!isCurrentAuthGeneration(generation)) return false;
      const config = await api.fetchAuthConfig();
      if (!isCurrentAuthGeneration(generation)) return false;
      const nextScope = { principalId: user.user_id, authProvider: config.provider };
      const previousScope = composerCustodyScope();
      if (previousScope !== null && !samePrincipal(previousScope, nextScope)) {
        detachComposerObservers();
        const { useSessionStore } = await import("./sessionStore");
        useSessionStore.getState().reset();
      }
      authenticateComposerCustody(nextScope);
      if (!isCurrentAuthGeneration(generation)) return false;
      usePluginCatalogStore.getState().clear();
      usePreferencesStore.getState().bindPrincipal(user.user_id, config.provider);
      set({ user, isLoading: false, signInUnconfirmed: false });
      const { useSessionStore } = await import("./sessionStore");
      if (!isCurrentAuthGeneration(generation)) return false;
      const activeSessionId = useSessionStore.getState().activeSessionId;
      if (activeSessionId !== null) void useSessionStore.getState().resumeComposerOperation(activeSessionId);
      void useSessionStore.getState().reconcileInactiveComposerCustody();
      return true;
    } catch (err) {
      if (!isCurrentAuthGeneration(generation)) return false;
      if (tokenIssued && !isCredentialRejected(err)) {
        keepUnconfirmedSignIn();
        return false;
      }
      const apiErr = err as ApiError;
      const message =
        apiErr.status === 401
          ? ACCOUNT_NOT_ADMITTED.get(apiErr.error_type ?? "") ?? "Invalid username or password."
          : apiErr.detail ?? "Login failed. Please try again.";
      forgetStoredToken();
      set({ token: null, user: null, loginError: message, isLoading: false, signInUnconfirmed: false });
      usePluginCatalogStore.getState().clear();
      return false;
    }
  },

  async loginWithToken(token: string) {
    const generation = advanceAuthGeneration();
    signInAttempts += 1;
    usePreferencesStore.getState().reset();
    if (pendingLogoutCleanup) await pendingLogoutCleanup;
    if (!isCurrentAuthGeneration(generation)) return;
    usePluginCatalogStore.getState().clear();
    localStorage.setItem(TOKEN_KEY, token);
    set({ token, user: null, loginError: null, isLoading: true, signInUnconfirmed: false });
    try {
      const user = await api.fetchCurrentUser({ logoutOnUnauthorized: false });
      if (!isCurrentAuthGeneration(generation)) return;
      const config = await api.fetchAuthConfig();
      if (!isCurrentAuthGeneration(generation)) return;
      const nextScope = { principalId: user.user_id, authProvider: config.provider };
      const previousScope = composerCustodyScope();
      if (previousScope !== null && !samePrincipal(previousScope, nextScope)) {
        detachComposerObservers();
        const { useSessionStore } = await import("./sessionStore");
        useSessionStore.getState().reset();
      }
      authenticateComposerCustody(nextScope);
      if (!isCurrentAuthGeneration(generation)) return;
      usePreferencesStore.getState().bindPrincipal(user.user_id, config.provider);
      set({ user, isLoading: false, signInUnconfirmed: false });
      const { useSessionStore } = await import("./sessionStore");
      if (!isCurrentAuthGeneration(generation)) return;
      const activeSessionId = useSessionStore.getState().activeSessionId;
      if (activeSessionId !== null) void useSessionStore.getState().resumeComposerOperation(activeSessionId);
      void useSessionStore.getState().reconcileInactiveComposerCustody();
    } catch (err) {
      if (!isCurrentAuthGeneration(generation)) return;
      if (!isCredentialRejected(err)) {
        keepUnconfirmedSignIn();
        return;
      }
      forgetStoredToken();
      set({
        token: null,
        user: null,
        loginError: "Authentication failed. Please try signing in again.",
        isLoading: false,
      });
    }
  },

  async logout(options) {
    if (!options?.expired) purgeExecutionKeys();
    if (pendingLogoutCleanup) return pendingLogoutCleanup;
    const { token } = get();
    advanceAuthGeneration();
    const attemptsAtLogout = signInAttempts;
    const revocation = options?.revoke !== false && token !== null
      ? Promise.resolve().then(() => api.logoutSession(token)).catch((err: unknown) => {
          // A rejected credential has nothing left to revoke; keep the expiry reason.
          if (options?.expired === true || isCredentialRejected(err)) return;
          // A sign-in attempt since then has its own message to show.
          if (signInAttempts === attemptsAtLogout) set({ loginError: "Signed out locally. Server session revocation could not be confirmed." });
        })
      : Promise.resolve();
    usePreferencesStore.getState().reset();
    detachComposerObservers();
    purgeComposerCustody();
    // New logins await this barrier before publishing their credentials. The
    // old principal's caches must be cleared, not abandoned on replacement.
    const storeCleanup = Promise.all([
      import("./sessionStore"),
      import("./executionStore"),
      import("./blobStore"),
      import("./secretsStore"),
      import("./shareableReviewStore"),
      import("./interpretationEventsStore"),
      import("./promptDraftStore"),
    ]).then(([
      { useSessionStore },
      { useExecutionStore },
      { useBlobStore },
      { useSecretsStore },
      { useShareableReviewStore },
      { useInterpretationEventsStore },
      { usePromptDraftStore },
    ]) => {
      useSessionStore.getState().reset?.();
      useExecutionStore.getState().reset?.();
      useBlobStore.getState().reset();
      useSecretsStore.getState().reset();
      useShareableReviewStore.getState().reset();
      useInterpretationEventsStore.setState(useInterpretationEventsStore.getInitialState(), true);
      // Unsaved prompt text belongs to the signed-out principal.
      usePromptDraftStore.getState().reset();
      usePreferencesStore.getState().reset();
    });
    const cleanup = Promise.all([storeCleanup, revocation]).then(() => undefined);
    pendingLogoutCleanup = cleanup;
    forgetStoredToken();
    usePluginCatalogStore.getState().clear();
    set({ token: null, user: null, loginError: options?.expired === true ? SESSION_EXPIRED_MESSAGE : null, isLoading: false, signInUnconfirmed: false });
    await cleanup;
    if (pendingLogoutCleanup === cleanup) pendingLogoutCleanup = null;
  },

  async loadFromStorage() {
    const generation = advanceAuthGeneration();
    usePreferencesStore.getState().reset();
    if (pendingLogoutCleanup) await pendingLogoutCleanup;
    if (!isCurrentAuthGeneration(generation)) return;
    const token = localStorage.getItem(TOKEN_KEY);
    if (!token) {
      usePluginCatalogStore.getState().clear();
      usePreferencesStore.getState().reset();
      // A retry can find that another tab signed out: drop the kept token too.
      set((state) => ({ isLoading: false, signInUnconfirmed: false, ...(state.signInUnconfirmed ? { token: null } : {}) }));
      return;
    }
    set({ token, user: null });
    usePluginCatalogStore.getState().clear();
    try {
      const user = await api.fetchCurrentUser({ logoutOnUnauthorized: false });
      if (!isCurrentAuthGeneration(generation)) return;
      const config = await api.fetchAuthConfig();
      if (!isCurrentAuthGeneration(generation)) return;
      const nextScope = { principalId: user.user_id, authProvider: config.provider };
      const previousScope = composerCustodyScope();
      if (previousScope !== null && !samePrincipal(previousScope, nextScope)) {
        detachComposerObservers();
        const { useSessionStore } = await import("./sessionStore");
        useSessionStore.getState().reset();
      }
      authenticateComposerCustody(nextScope);
      if (!isCurrentAuthGeneration(generation)) return;
      usePreferencesStore.getState().bindPrincipal(user.user_id, config.provider);
      set({ user, isLoading: false, signInUnconfirmed: false });
      const { useSessionStore } = await import("./sessionStore");
      if (!isCurrentAuthGeneration(generation)) return;
      const activeSessionId = useSessionStore.getState().activeSessionId;
      if (activeSessionId !== null) void useSessionStore.getState().resumeComposerOperation(activeSessionId);
      void useSessionStore.getState().reconcileInactiveComposerCustody();
    } catch (err) {
      if (!isCurrentAuthGeneration(generation)) return;
      if (!isCredentialRejected(err)) {
        keepUnconfirmedSignIn();
        return;
      }
      // Token invalid or expired -- clear it
      forgetStoredToken();
      usePreferencesStore.getState().reset();
      set({ token: null, user: null, isLoading: false, loginError: SESSION_EXPIRED_MESSAGE, signInUnconfirmed: false });
    }
  },

  async endStoredSignIn() {
    const token = readStoredToken();
    if (token === null || token === get().token) return true;
    localStorage.removeItem(TOKEN_KEY);
    try {
      await api.logoutSession(token);
      return true;
    } catch (err) {
      return isCredentialRejected(err);
    }
  },
}));

// Subscribed here, before any other listener, so that whatever reacts to a new
// sign-in already sends its requests with it.
useAuthStore.subscribe((state) => setPageToken(state.token));

/**
 * Selector: true when the user is authenticated.
 * Usage: const isAuthenticated = useAuthStore(selectIsAuthenticated);
 */
export const selectIsAuthenticated = (state: AuthState): boolean =>
  state.token !== null && state.user !== null;
