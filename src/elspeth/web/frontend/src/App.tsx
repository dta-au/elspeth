import {
  useEffect,
  useState,
  useCallback,
  useMemo,
  useRef,
  type MouseEvent as ReactMouseEvent,
} from "react";
import "./styles/index.css";
import * as api from "./api/client";
import {
  STALE_BUILD_POLLS_REQUIRED,
  nextStaleBuildStreak,
  ownFrontendBuild,
} from "./utils/deployBeacon";
import { AlertBanner, Button } from "./components/ui";
import { AuthGuard } from "./components/common/AuthGuard";
import { AppHeader } from "./components/common/AppHeader";
import { GraphModal } from "./components/sidebar/GraphModal";
import { ImportYamlModalHost } from "./components/sidebar/ImportYamlModal";
import { CommandPalette } from "./components/common/CommandPalette";
import { ConfirmDialog } from "./components/common/ConfirmDialog";
import {
  AppNoticeCenter,
  type AppNotice,
} from "./components/common/AppNoticeCenter";
import { ShortcutsHelp } from "./components/common/ShortcutsHelp";
import { ClassificationBanner } from "./components/common/ClassificationBanner";
import { ChatPanel } from "./components/chat/ChatPanel";
import { CatalogDrawer } from "./components/catalog/CatalogDrawer";
import { RecoveryPanel } from "./components/recovery/RecoveryPanel";
import { RunOutcomeNotice } from "./components/execution/RunOutcomeNotice";
import { SecretsPanel } from "./components/settings/SecretsPanel";
import { ComposerPreferencesPanel } from "./components/settings/ComposerPreferencesPanel";
import { PeopleAccessDialog } from "./components/admin/PeopleAccessDialog";
import { fetchPeopleCapabilities } from "./api/people";
import { MailboxDialog } from "./components/workflow/MailboxDialog";
import { LibraryDialog } from "./components/library/LibraryDialog";
import { HelloWorldTutorial } from "./components/tutorial";
import {
  REQUEST_RUN_EVENT,
  dispatchAuthoringFocusIntent,
  dispatchAuthoringToggleIntent,
  dispatchArtifactViewIntent,
} from "./lib/composer-events";
import { useAuthStore } from "./stores/authStore";
import { EMAIL_VERIFICATION_RESULT, useEmailVerificationStore } from "./stores/emailVerificationStore";
import { useMailboxStore } from "./stores/mailboxStore";
import { initStoreSubscriptions, requestValidate } from "./stores/subscriptions";
import { useSessionStore } from "./stores/sessionStore";
import { useExecutionStore } from "./stores/executionStore";
import {
  selectTutorialCompleted,
  usePreferencesStore,
} from "./stores/preferencesStore";
import { useHashRouter } from "./hooks/useHashRouter";
import { useSharedRoute } from "./hooks/useSharedRoute";
import { useAuth } from "./hooks/useAuth";
import { useAutoResumeSession } from "./hooks/useAutoResumeSession";
import {
  formatDocumentTitle,
  useDocumentTitle,
} from "./hooks/useDocumentTitle";
import { hasCompositionContent } from "./utils/compositionState";
import { SharedInspectView } from "./components/shared/SharedInspectView";
import { SaveForReviewDialog } from "./components/composer/SaveForReviewDialog";
import { ComposerWorkspace } from "./components/workspace/ComposerWorkspace";
import { ArtifactWorkspace } from "./components/workspace/ArtifactWorkspace";
import { WorkspaceActionBar } from "./components/workspace/WorkspaceActionBar";
import { useSessionLifecycle } from "./hooks/useSession";
import {
  OPEN_CATALOG_EVENT,
} from "./lib/composer-events";
import type { SystemStatus } from "./types/index";

// Health check interval in milliseconds (30 seconds)
const HEALTH_CHECK_INTERVAL = 30_000;
// Wire up cross-store subscriptions once at module load time.
// This must run before any component renders so that version-change
// auto-clear is active from the first render.
initStoreSubscriptions();

/**
 * Who shared the graph this session was imported from, or null.
 *
 * `composer_meta` is persisted JSON the composer treats as opaque, so it is
 * read as untrusted: the notice is shown only for a `shared_import` object
 * carrying a non-empty string `shared_by_username`.
 */
function sharedImportSharer(meta: Record<string, unknown> | null | undefined): string | null {
  if (meta === null || meta === undefined) return null;
  const imported = meta["shared_import"];
  if (typeof imported !== "object" || imported === null) return null;
  const sharer = (imported as Record<string, unknown>)["shared_by_username"];
  return typeof sharer === "string" && sharer !== "" ? sharer : null;
}

/**
 * Top-level application component.
 *
 * Single composition root: AuthGuard gates the entire app behind authentication,
 * then AppHeader and ComposerWorkspace render the authoring and artifact
 * surfaces. No router in v1 -- the entire application is a single page.
 */
function App() {
  const [systemStatus, setSystemStatus] = useState<SystemStatus | null>(null);
  // Deploy-cache coherence beacon: this tab's own bundle identity (null in
  // dev disarms the feature) plus the stable-mismatch latch. Latched once
  // the polled frontend_build differs across STALE_BUILD_POLLS_REQUIRED
  // consecutive health checks; only a refresh clears it — never auto-reload
  // (an in-flight compose operation must not be yanked).
  const ownBuild = useMemo(() => ownFrontendBuild(), []);
  const staleBuildStreakRef = useRef(0);
  const [staleBuildDetected, setStaleBuildDetected] = useState(false);
  const [backendAvailable, setBackendAvailable] = useState<boolean | null>(null);
  const [showSecrets, setShowSecrets] = useState(false);
  const [showPalette, setShowPalette] = useState(false);
  const [showShortcuts, setShowShortcuts] = useState(false);
  const [showComposerSettings, setShowComposerSettings] = useState(false);
  const [tutorialResetEpoch, setTutorialResetEpoch] = useState(0);
  const [catalogOpen, setCatalogOpen] = useState(false);
  const logout = useAuthStore((s) => s.logout);
  const authUser = useAuthStore((s) => s.user);
  const signedInAs = authUser?.username;
  const emailVerification = useEmailVerificationStore((s) => s.outcome);
  const dismissEmailVerification = useEmailVerificationStore((s) => s.dismiss);
  const [showPeopleAccess, setShowPeopleAccess] = useState(false);
  // Whether the account menu offers People & access. Asked of the server's
  // capability projection, once per signed-in identity: the entry must not
  // depend on the mailbox having loaded, and it is advice only, since the
  // panel re-reads capabilities when it opens and every route re-checks.
  const [canAdministerPeople, setCanAdministerPeople] = useState(false);
  const [showMailbox, setShowMailbox] = useState(false);
  const [showLibrary, setShowLibrary] = useState(false);
  const openPeopleAccess = useCallback(() => setShowPeopleAccess(true), []);
  const closePeopleAccess = useCallback(() => setShowPeopleAccess(false), []);
  const peopleAccessUnavailable = useCallback(() => {
    setShowPeopleAccess(false);
    setCanAdministerPeople(false);
  }, []);
  const authIdentityId = authUser?.user_id ?? null;
  useEffect(() => {
    setCanAdministerPeople(false);
    if (authIdentityId === null) return;
    const controller = new AbortController();
    void fetchPeopleCapabilities(controller.signal).then(
      (capabilities) => setCanAdministerPeople(capabilities.identity_admin || capabilities.local_accounts),
      // Unknown is not "yes": with no answer the entry stays hidden.
      () => undefined,
    );
    return () => controller.abort();
  }, [authIdentityId]);
  const openMailbox = useCallback(() => setShowMailbox(true), []);
  const closeMailbox = useCallback(() => setShowMailbox(false), []);
  const openLibrary = useCallback(() => setShowLibrary(true), []);
  const closeLibrary = useCallback(() => setShowLibrary(false), []);
  const openComposerSettings = useCallback(
    () => setShowComposerSettings(true),
    [],
  );
  const closeComposerSettings = useCallback(
    () => setShowComposerSettings(false),
    [],
  );
  const handleResetTutorialComplete = useCallback(() => {
    setShowComposerSettings(false);
    setTutorialResetEpoch((epoch) => epoch + 1);
  }, []);
  const healthCheckRef = useRef<number | null>(null);

  // Phase 6B Task 8: shared-inspect route detection. When the URL hash is
  // `#/shared/{token}`, render the read-only inspect view and short-circuit
  // the regular composer UI. The session router's URL-writes are dormant
  // in this mode (see useHashRouter's shared-route guard), so the hash is
  // preserved across the entire shared-view lifecycle.
  const sharedRoute = useSharedRoute();
  const isSharedRoute = sharedRoute.kind !== "none";
  const { isAuthenticated } = useAuth();

  useEffect(() => {
    if (!isAuthenticated || isSharedRoute) return;
    return useMailboxStore.getState().startPolling();
  }, [isAuthenticated, isSharedRoute]);

  useEffect(() => {
    if (isAuthenticated) return;
    setShowMailbox(false);
    // Unmounting the panel is what clears its selection, its cached
    // administrative data and any password still on screen.
    setShowPeopleAccess(false);
    setShowLibrary(false);
  }, [isAuthenticated]);

  // Sync URL hash ↔ session/tab state for deep linking & back/forward
  const { redirectToast } = useHashRouter({
    enabled: isAuthenticated && !isSharedRoute,
  });
  useSessionLifecycle();

  const createSession = useSessionStore((s) => s.createSession);
  const activeSessionId = useSessionStore((s) => s.activeSessionId);
  const sessionError = useSessionStore((s) => s.error);
  const inconsistentConversation = useSessionStore((s) => s.inconsistentConversation);
  const clearSessionError = useSessionStore((s) => s.clearError);
  const compositionState = useSessionStore((s) => s.compositionState);
  const sessionsLoaded = useSessionStore((s) => s.sessionsLoaded);
  const hasLiveSessions = useSessionStore((s) =>
    s.sessions.some((session) => !session.archived),
  );
  const activeSessionTitle = useSessionStore((s) => {
    const active = s.sessions.find((session) => session.id === s.activeSessionId);
    return active?.title ?? null;
  });
  const recoveryError = useSessionStore((s) => s.recoveryError);
  const recoveryBaseline = useSessionStore((s) => s.recoveryBaseline);
  const applyRecoveredState = useSessionStore((s) => s.applyRecoveredState);
  const discardRecovery = useSessionStore((s) => s.discardRecovery);
  const pendingFanoutGuard = useExecutionStore((s) => s.pendingFanoutGuard);
  const pendingSecretGuard = useExecutionStore((s) => s.pendingSecretGuard);
  const bootstrapPrefs = usePreferencesStore((s) => s.bootstrap);
  const preferencesLoaded = usePreferencesStore((s) => s.loaded);
  const preferencesUnavailableForRole = usePreferencesStore((s) => s.unavailableForRole);
  useEffect(() => {
    if (!isAuthenticated || preferencesUnavailableForRole) setShowComposerSettings(false);
  }, [isAuthenticated, preferencesUnavailableForRole]);
  const tutorialCompleted = usePreferencesStore(selectTutorialCompleted);
  const preferencesError = usePreferencesStore((s) => s.bootstrapError ?? s.writeError);
  const preferencesBootstrapError = usePreferencesStore((s) => s.bootstrapError);
  // When bootstrap failed, tutorialCompleted is at
  // its initial-state default of false — but that's "we don't know," not
  // "definitively not completed." Showing the tutorial on the failure
  // branch would re-prompt a returning user who has already completed it
  // (and who is already seeing a corrupt-preferences alert). Treat the
  // unknown state as "don't surface tutorial," consistent with the
  // no-fabrication contract in the store.
  const showTutorial =
    preferencesLoaded && !tutorialCompleted && preferencesBootstrapError === null;

  // Returning-user auto-resume (elspeth-e69642fede): once sessions have
  // loaded, select the most recently active one instead of landing on an
  // empty shell. Gated so it never fights the flows that own their own
  // session choice: the first-run tutorial (tutorial resume wins — wait for
  // preferences to settle before deciding), the shared-inspect route, and
  // hash deep links (checked inside the hook).
  const preferencesSettled =
    preferencesLoaded || preferencesUnavailableForRole || preferencesError !== null;
  useAutoResumeSession(
    isAuthenticated &&
      !isSharedRoute &&
      preferencesSettled &&
      !showTutorial,
  );

  // Browser-tab title tracks the active session (elspeth-42f63fa312).
  // Session rename and the first-message auto-title both update the
  // sessions list, so the tab follows without extra plumbing.
  useDocumentTitle(
    formatDocumentTitle(isSharedRoute ? null : activeSessionTitle),
  );

  // Real empty state (elspeth-e69642fede): the account has no live sessions,
  // so there is nothing to auto-resume — the main area carries the primary
  // actions directly rather than pointing at a header menu.
  const showEmptyLanding =
    sessionsLoaded && !hasLiveSessions && activeSessionId === null;

  // REQUEST_RUN_EVENT has exactly one policy owner: ExecuteButton inside
  // CompletionBar. Keep every emitter aligned with the same availability
  // fact used to mount that owner, so shortcuts and the command palette can
  // never dispatch into a zero-listener surface.
  const runAdmissionAvailable =
    !isSharedRoute &&
    !showTutorial &&
    !showEmptyLanding;
  const catalogAvailable = true;
  const workspaceActionCapabilities = useMemo(
    () => ({
      // completion also admits the CompletionBar's Import YAML trigger; in
      // this mount (shared/tutorial/empty all excluded above) it is available.
      // catalogAvailable is passed to ArtifactWorkspace directly — the
      // Plugin-catalog trigger lives in the artifact toolbar since the
      // More-actions popover was retired (2026-08-15 UX review).
      completion: runAdmissionAvailable,
    }),
    [runAdmissionAvailable],
  );

  useEffect(() => {
    if (!catalogAvailable) {
      setCatalogOpen(false);
      return;
    }

    function handleOpenCatalog() {
      setCatalogOpen(true);
    }

    window.addEventListener(OPEN_CATALOG_EVENT, handleOpenCatalog);
    return () => window.removeEventListener(OPEN_CATALOG_EVENT, handleOpenCatalog);
  }, [catalogAvailable]);

  // Phase 1B + I5: load account-level composer preferences once authenticated.
  // bootstrapPrefs() is contracted to NEVER reject — it catches failures
  // internally and surfaces the failure
  // via the store's writeError (rendered by the role="alert" region wired
  // by Phase 1B-round-2). The earlier .catch(console.error) was silently
  // swallowing CorruptPreferencesError, the named backend integrity
  // exception, with no user-visible signal at all.
  useEffect(() => {
    if (!isAuthenticated) return;
    void bootstrapPrefs();
  }, [isAuthenticated, bootstrapPrefs]);

  const openSecrets = useCallback(() => setShowSecrets(true), []);
  const closeSecrets = useCallback(() => setShowSecrets(false), []);
  const closePalette = useCallback(() => setShowPalette(false), []);
  const focusMainContent = useCallback(
    (event: ReactMouseEvent<HTMLAnchorElement>) => {
      event.preventDefault();
      document.getElementById("composer-main")?.focus({ preventScroll: true });
    },
    [],
  );
  const confirmFanoutExecution = useCallback(async () => {
    const runId = await useExecutionStore.getState().confirmFanoutExecution();
    // Third run-launch path (the fanout-guard ConfirmDialog below):
    // ExecuteButton's own post-execute switch never sees this dispatch, so
    // the Run-artifact switch is hooked here too (elspeth-3a7b7c7b37).
    // Keyed on a real run_id — stale-readiness settles and re-armed 428
    // guards return null and must not switch tabs.
    if (typeof runId === "string") {
      dispatchArtifactViewIntent({
        tab: "run",
        focusMode: false,
        sessionId: useSessionStore.getState().activeSessionId,
      });
    }
  }, []);
  const dismissFanoutGuard = useCallback(() => {
    useExecutionStore.getState().dismissFanoutGuard();
  }, []);
  const confirmSecretExecution = useCallback(async () => {
    const runId = await useExecutionStore.getState().confirmSecretExecution();
    // Same Run-artifact switch as the fanout confirm above: keyed on a real
    // run_id — a follow-on fanout 428, stale-readiness settle, or re-keyed
    // secret guard all return null and must not switch tabs.
    if (typeof runId === "string") {
      dispatchArtifactViewIntent({
        tab: "run",
        focusMode: false,
        sessionId: useSessionStore.getState().activeSessionId,
      });
    }
  }, []);
  const dismissSecretGuard = useCallback(() => {
    useExecutionStore.getState().dismissSecretGuard();
  }, []);

  // Check backend health. healthChecking/lastHealthCheckAt exist because a
  // Retry that changes NOTHING visible on failure reads as a dead button
  // (operator-observed during a network drop): the button now shows a
  // checking state while in flight, and a failed attempt stamps the banner
  // with the attempt time — the role=alert content change doubles as the
  // "still unreachable" announcement for AT.
  const [healthChecking, setHealthChecking] = useState(false);
  const [lastHealthCheckAt, setLastHealthCheckAt] = useState<string | null>(
    null,
  );
  const checkHealth = useCallback(async () => {
    setHealthChecking(true);
    try {
      const status = await api.fetchSystemStatus();
      setSystemStatus(status);
      // Publish the deployment's composer-model identity for the AppHeader
      // chip. One derivation per surface: this poll is the app's single
      // /api/system/status consumer — the chip must never fetch on its own
      // (a second consumer raced sequenced test doubles and double-fetched
      // in production). Set on success only; a later failed poll keeps the
      // last known value (the backend banner owns unreachability).
      if (
        typeof status.composer_model === "string" &&
        status.composer_model.length > 0
      ) {
        useSessionStore.getState().setComposerModel(status.composer_model);
      }
      // Same publication for the advisor model that gates completion. The
      // field is required on the wire (the server always sends the
      // configured advisor model), so every successful poll publishes it.
      useSessionStore
        .getState()
        .setComposerAdvisorModel(status.composer_advisor_model);
      // Deploy beacon: debounce across consecutive polls so a mid-deploy
      // status flap never flashes the banner; latch once stable.
      staleBuildStreakRef.current = nextStaleBuildStreak(
        staleBuildStreakRef.current,
        ownBuild,
        status.frontend_build,
      );
      if (staleBuildStreakRef.current >= STALE_BUILD_POLLS_REQUIRED) {
        setStaleBuildDetected(true);
      }
      setBackendAvailable(true);
      setLastHealthCheckAt(null);
    } catch (err) {
      // Preserve diagnostic detail (network vs CORS vs auth vs 5xx) for
      // operators inspecting DevTools when Retry keeps failing.  The
      // user-visible signal is the role=alert banner; this is the only
      // channel that exposes the underlying cause.
      console.error("[health-check] fetchSystemStatus failed:", err);
      setSystemStatus(null);
      setBackendAvailable(false);
      // Backend unreachable: the "Backend unavailable" banner is the signal
      // now, not the composer-specific diagnostic. Clear it so a later
      // recovery does not surface a stale "composer unavailable".
      setLastHealthCheckAt(new Date().toLocaleTimeString());
    } finally {
      setHealthChecking(false);
    }
  }, [ownBuild]);

  // Global keyboard shortcuts
  useEffect(() => {
    if (isSharedRoute) return;
    function handleKeyDown(e: KeyboardEvent) {
      // Ctrl+K / Cmd+K: Open command palette
      if (e.key === "k" && (e.ctrlKey || e.metaKey)) {
        e.preventDefault();
        setShowPalette(true);
        return;
      }

      // Ctrl+Shift+P / Cmd+Shift+P: Open plugin catalog
      if (
        e.key.toLowerCase() === "p" &&
        e.shiftKey &&
        (e.ctrlKey || e.metaKey)
      ) {
        e.preventDefault();
        if (catalogAvailable) {
          window.dispatchEvent(new CustomEvent(OPEN_CATALOG_EVENT));
        }
        return;
      }

      // Ctrl+Shift+G / Cmd+Shift+G: Select the persistent Graph artifact.
      if (
        e.key.toLowerCase() === "g" &&
        e.shiftKey &&
        (e.ctrlKey || e.metaKey)
      ) {
        e.preventDefault();
        dispatchArtifactViewIntent({
          tab: "graph",
          focusMode: false,
          sessionId: activeSessionId,
        });
        return;
      }

      // Ctrl+Shift+Y / Cmd+Shift+Y: Select the persistent YAML artifact.
      // Gated on composition content — the same hasCompositionContent
      // predicate the palette's Export YAML command uses — so the shortcut
      // can't open the near-empty modal on a pipeline with nothing to
      // export (elspeth-bff8043d33 residual).
      if (
        e.key.toLowerCase() === "y" &&
        e.shiftKey &&
        (e.ctrlKey || e.metaKey)
      ) {
        e.preventDefault();
        if (activeSessionId && hasCompositionContent(compositionState)) {
          dispatchArtifactViewIntent({
            tab: "yaml",
            focusMode: false,
            sessionId: activeSessionId,
          });
        }
        return;
      }

      // Ctrl+N / Cmd+N: New session
      if (e.key === "n" && (e.ctrlKey || e.metaKey)) {
        e.preventDefault();
        createSession();
        return;
      }

      // Ctrl+/ / Cmd+/: Focus chat input
      if (e.key === "/" && (e.ctrlKey || e.metaKey)) {
        e.preventDefault();
        dispatchAuthoringFocusIntent();
        return;
      }

      // Ctrl+\ / Cmd+\: Hide or show the conversation. Alt excluded: on
      // layouts that type "\" with AltGr (German, Nordic), Windows reports
      // AltGr as Ctrl+Alt, so the bare check would fire on every typed
      // backslash in the chat input.
      if (e.key === "\\" && (e.ctrlKey || e.metaKey) && !e.altKey) {
        e.preventDefault();
        dispatchAuthoringToggleIntent();
        return;
      }

      // Ctrl+Shift+V / Cmd+Shift+V: Validate pipeline
      if (
        e.key === "V" &&
        e.shiftKey &&
        (e.ctrlKey || e.metaKey) &&
        activeSessionId &&
        compositionState
      ) {
        e.preventDefault();
        requestValidate(activeSessionId, compositionState.version);
        return;
      }

      // Ctrl+E / Cmd+E: Execute pipeline
      if (
        e.key === "e" &&
        (e.ctrlKey || e.metaKey) &&
        activeSessionId &&
        runAdmissionAvailable
      ) {
        e.preventDefault();
        const executionReady =
          useExecutionStore.getState().validationResult?.readiness
            ?.execution_ready === true;
        if (executionReady) {
          window.dispatchEvent(new CustomEvent(REQUEST_RUN_EVENT));
        }
        return;
      }

      // ?: Show keyboard shortcuts (only when not typing in an input)
      if (e.key === "?" && !e.ctrlKey && !e.metaKey) {
        const tag = (e.target as HTMLElement)?.tagName;
        if (tag === "INPUT" || tag === "TEXTAREA") return;
        e.preventDefault();
        setShowShortcuts(true);
        return;
      }
    }
    document.addEventListener("keydown", handleKeyDown);
    return () => document.removeEventListener("keydown", handleKeyDown);
  }, [
    activeSessionId,
    catalogAvailable,
    compositionState,
    createSession,
    isSharedRoute,
    runAdmissionAvailable,
  ]);

  // Initial health check and periodic polling
  useEffect(() => {
    checkHealth();

    // Set up periodic health checks
    healthCheckRef.current = window.setInterval(checkHealth, HEALTH_CHECK_INTERVAL);

    return () => {
      if (healthCheckRef.current !== null) {
        window.clearInterval(healthCheckRef.current);
      }
    };
  }, [checkHealth]);

  // Refresh deployment health on a new authenticated session.
  const wasAuthenticatedRef = useRef(isAuthenticated);
  useEffect(() => {
    if (isAuthenticated && !wasAuthenticatedRef.current) {
      void checkHealth();
    }
    wasAuthenticatedRef.current = isAuthenticated;
  }, [isAuthenticated, checkHealth]);

  const sharedImportedBy = sharedImportSharer(compositionState?.composer_meta);

  const appNotices = useMemo<AppNotice[]>(() => {
    const notices: AppNotice[] = [];
    if (backendAvailable === false) {
      notices.push({
        kind: "backend-unavailable",
        role: "alert",
        content: (
          // One prefix treatment across the notice array
          // (elspeth-e5c446fab0): a bold label plus a colon. This site used a
          // bold label, an em dash and a capitalised continuation, so the
          // three labelled notices introduced themselves three different ways
          // and the prefix could not be skimmed for category.
          <>
            <strong>Backend unavailable:</strong> Cannot connect to the
            ELSPETH server. Check that the backend is running.
            {lastHealthCheckAt !== null ? (
              <> Last attempt: {lastHealthCheckAt}.</>
            ) : null}
          </>
        ),
        action: (
          <Button
            variant="bare"
            type="button"
            onClick={checkHealth}
            disabled={healthChecking}
            aria-busy={healthChecking}
            aria-label="Retry connection"
            title="Retry connection"
            className="alert-banner-action"
          >
            {healthChecking ? "Checking…" : "Retry"}
          </Button>
        ),
      });
    }
    if (preferencesError !== null) {
      notices.push({
        kind: "preferences",
        role: "alert",
        content: (
          <>
            <strong>Preferences:</strong> {preferencesError}
          </>
        ),
      });
    }
    if (redirectToast !== null) {
      notices.push({
        kind: "redirect",
        role: "alert",
        tone: "info",
        content: redirectToast.message,
        action: (
          <Button
            variant="bare"
            type="button"
            className="alert-banner-action"
            onClick={redirectToast.dismiss}
            aria-label="Dismiss"
          >
            Dismiss
          </Button>
        ),
      });
    }
    if (emailVerification !== null && signedInAs !== undefined) {
      notices.push({
        kind: "email-verification",
        role: emailVerification === "verified" ? "status" : "alert",
        tone: emailVerification === "verified" ? "success" : "error",
        content: `${EMAIL_VERIFICATION_RESULT[emailVerification]} You are still signed in as ${signedInAs}.`,
        action: (
          <Button
            variant="bare"
            type="button"
            className="alert-banner-action"
            onClick={dismissEmailVerification}
            aria-label="Dismiss"
          >
            Dismiss
          </Button>
        ),
      });
    }
    if (staleBuildDetected) {
      notices.push({
        kind: "stale-build",
        role: "status",
        content: "A new version of ELSPETH is available — refresh to load it.",
        action: (
          <Button
            variant="bare"
            type="button"
            onClick={() => window.location.reload()}
            className="alert-banner-action"
          >
            Refresh
          </Button>
        ),
      });
    }
    if (
      backendAvailable &&
      systemStatus !== null &&
      !systemStatus.composer_available
    ) {
      notices.push({
        kind: "composer-unavailable",
        role: "status",
        content: (
          // Same bold-label-plus-colon prefix as the other labelled notices
          // (elspeth-e5c446fab0); the label was previously unemphasised.
          // The two UNLABELLED notices in this array — the redirect toast
          // (arbitrary server-supplied text) and the stale-build sentence —
          // are deliberately left plain: inventing a label for a whole
          // sentence would be a copy fabrication, not a prefix convention.
          <>
            <strong>Service unavailable:</strong>{" "}
            {systemStatus.composer_reason ??
              "The composer cannot reach a usable LLM right now."}
          </>
        ),
        action: (
          // One name for one destination (elspeth-bafd220871). This control
          // carried four: visible "⚙ API Keys", title "Configure API keys",
          // aria-label "Open secrets settings", destination "API Keys &
          // Secrets" — so no two users could describe it the same way. The
          // redundant `title` is dropped rather than left to carry a third
          // wording, and the aria-label with it, so the visible text IS the
          // accessible name. The typed ⚙ is dropped too: components/ui/Icon
          // has no gear in its IconName union, and a freelanced glyph is the
          // pattern this pass is removing, not adding to.
          <Button
            variant="bare"
            type="button"
            onClick={openSecrets}
            className="alert-banner-action"
          >
            API keys & secrets
          </Button>
        ),
      });
    }
    if (sharedImportedBy !== null) {
      notices.push({
        kind: "shared-import",
        role: "status",
        tone: "info",
        content: `Imported from a link shared by ${sharedImportedBy}.`,
      });
    }
    return notices;
  }, [
    sharedImportedBy,
    backendAvailable,
    checkHealth,
    dismissEmailVerification,
    emailVerification,
    healthChecking,
    lastHealthCheckAt,
    openSecrets,
    preferencesError,
    redirectToast,
    signedInAs,
    staleBuildDetected,
    systemStatus,
  ]);

  // Phase 6B Task 8 short-circuit: if the URL hash is `#/shared/{token}`,
  // render the read-only inspect view inside AuthGuard. The token is a
  // CAPABILITY, not an authenticator — the recipient must still be logged
  // in. AuthGuard preserves the hash through the login redirect, so the
  // reviewer lands back here after authenticating.
  if (sharedRoute.kind !== "none") {
    return (
      <AuthGuard>
        <div className="app-root app-root--shared-inspect">
          <SharedInspectView
            key={sharedRoute.kind === "valid" ? `valid:${sharedRoute.token}` : "invalid"}
            token={sharedRoute.kind === "valid" ? sharedRoute.token : null}
          />
        </div>
      </AuthGuard>
    );
  }

  const classificationBanner = systemStatus?.classification_banner ?? null;

  return (
    <AuthGuard>
      <div className="app-root">
        <a
          href="#composer-main"
          className="skip-to-content"
          onClick={focusMainContent}
        >
          Skip to main content
        </a>
        <h1 className="sr-only">ELSPETH Pipeline Composer</h1>

        {/* Rendered BEFORE the notice strips so they (fixed, --z-overlay,
            opaque) paint over the marking while mounted — the reserved band
            has one urgent tenant at a time and the marking always yields. */}
        {classificationBanner !== null ? (
          <ClassificationBanner level={classificationBanner} />
        ) : null}
        <AppNoticeCenter notices={appNotices} />
        {/* Terminal-run toast (elspeth-3a7b7c7b37). Deliberately NOT a new
            AppNoticeKind: the notice center's priority queue collapses to
            one primary banner, and a run outcome must not displace (or be
            displaced by) an outage banner. Pure executionStore reader. */}
        <RunOutcomeNotice />
        <AppHeader
          onOpenSettings={openComposerSettings}
          onSignOut={logout}
          onOpenMailbox={openMailbox}
          onOpenLibrary={openLibrary}
          onOpenPeopleAccess={canAdministerPeople ? openPeopleAccess : undefined}
        />
        {/* Keep the way out visible even with the authoring pane collapsed. */}
        {activeSessionId !== null && inconsistentConversation !== null && (
          <AlertBanner
            action={
              <>
                <Button
                  variant="bare"
                  type="button"
                  className="alert-banner-action"
                  onClick={() => void createSession()}
                >
                  Start a new session
                </Button>
                <Button
                  variant="bare"
                  type="button"
                  className="alert-banner-action"
                  onClick={() => dispatchArtifactViewIntent({
                    tab: "yaml",
                    focusMode: false,
                    sessionId: activeSessionId,
                  })}
                >
                  Export pipeline (YAML)
                </Button>
              </>
            }
          >
            {inconsistentConversation}
          </AlertBanner>
        )}
        {/* Chat owns errors while a session is active. The landing, tutorial
            and empty workspace must also surface failures before one exists. */}
        {activeSessionId === null && sessionError && (
          <AlertBanner
            action={
              <Button
                variant="bare"
                type="button"
                className="alert-banner-action"
                aria-label="Dismiss error"
                onClick={clearSessionError}
              >
                Dismiss
              </Button>
            }
          >
            {sessionError}
          </AlertBanner>
        )}
        {showTutorial ? (
          <div id="composer-main" className="app-main" tabIndex={-1}>
            <HelloWorldTutorial
              key={tutorialResetEpoch}
              composerAvailable={systemStatus?.composer_available ?? false}
              composerUnavailableReason={systemStatus?.composer_reason ?? null}
              tutorialReady={systemStatus?.tutorial_ready ?? false}
              tutorialUnavailableReason={systemStatus?.tutorial_reason ?? null}
            />
          </div>
        ) : showEmptyLanding ? (
          <div
            id="composer-main"
            className="app-main"
            role="main"
            tabIndex={-1}
          >
            <section
              className="empty-landing"
              aria-labelledby="empty-landing-title"
            >
              <h2 id="empty-landing-title">No sessions yet</h2>
              <p>
                Create a session to start composing a pipeline, or browse the
                plugin catalog to see what ELSPETH can work with.
              </p>
              <div className="empty-landing-actions">
                <Button
                  variant="primary"
                  type="button"
                  onClick={() => void createSession()}
                >
                  + New session
                </Button>
                <Button
                  type="button"
                  onClick={() => setCatalogOpen(true)}
                >
                  Browse the catalog
                </Button>
              </div>
            </section>
          </div>
        ) : (
          <div
            id="composer-main"
            className="app-main"
            role="main"
            tabIndex={-1}
          >
            <ComposerWorkspace
              authoring={<ChatPanel onOpenSecrets={openSecrets} />}
              artifact={
                // Same availability fact that mounts the REQUEST_RUN_EVENT
                // owner (ExecuteButton via capabilities.completion), so the
                // Run-tab empty-state affordance can never dispatch into a
                // zero-listener surface (App.tsx REQUEST_RUN_EVENT doctrine).
                <ArtifactWorkspace
                  runAvailable={workspaceActionCapabilities.completion}
                  catalogAvailable={catalogAvailable}
                />
              }
              actionBar={
                <WorkspaceActionBar
                  capabilities={workspaceActionCapabilities}
                />
              }
            />
          </div>
        )}

        {showSecrets && (
          <SecretsPanel
            onClose={closeSecrets}
            userSecretsEnabled={systemStatus?.user_secrets_enabled !== false}
          />
        )}
        <GraphModal />
        <ImportYamlModalHost />
        {/* Phase 6B Task 4: mount the SaveForReviewDialog at app-root level so
         *  CompletionBar's Save-for-review verb can open it regardless of
         *  which view is currently focused. The dialog reads its state from
         *  useShareableReviewStore; it renders null when dialogOpen=false. */}
        <SaveForReviewDialog />
        <CatalogDrawer
          isOpen={catalogOpen}
          onClose={() => setCatalogOpen(false)}
        />
        {showComposerSettings && !preferencesUnavailableForRole && (
          <ComposerPreferencesPanel
            onClose={closeComposerSettings}
            onResetTutorialComplete={handleResetTutorialComplete}
          />
        )}
        {showMailbox && <MailboxDialog onClose={closeMailbox} />}
        {showLibrary && <LibraryDialog onClose={closeLibrary} />}
        {showPeopleAccess && authUser !== null && (
          <PeopleAccessDialog onClose={closePeopleAccess} onUnavailable={peopleAccessUnavailable} />
        )}
        <CommandPalette
          isOpen={showPalette}
          onClose={closePalette}
          runAdmissionAvailable={runAdmissionAvailable}
        />
        {showShortcuts && (
          <ShortcutsHelp onClose={() => setShowShortcuts(false)} />
        )}
        <RecoveryPanel
          activeSessionId={activeSessionId}
          currentState={recoveryBaseline}
          recoveryError={recoveryError}
          onApply={applyRecoveredState}
          onDiscard={discardRecovery}
        />
        {pendingSecretGuard && (
          <ConfirmDialog
            title="Approve secret use"
            message={pendingSecretGuard.summary}
            confirmLabel="Approve and execute"
            cancelLabel="Cancel"
            variant="danger"
            onConfirm={confirmSecretExecution}
            onCancel={dismissSecretGuard}
          >
            <ul className="run-disclosure-summary">
              {pendingSecretGuard.wirings.map((wiring) => (
                <li
                  key={`${wiring.component_id}:${wiring.option_key}:${wiring.secret_name}`}
                >
                  {`${wiring.secret_name} → ${wiring.component_id} (${wiring.plugin}) ${wiring.option_key}${wiring.address === null ? "" : ` → ${wiring.address}`}`}
                </li>
              ))}
            </ul>
            <p className="confirm-dialog-message">
              Approving allows this exact pipeline to use the named secrets.
            </p>
          </ConfirmDialog>
        )}
        {pendingFanoutGuard && (
          <ConfirmDialog
            title="Review LLM provider calls"
            message={pendingFanoutGuard.summary}
            confirmLabel="Execute"
            cancelLabel="Cancel"
            variant="danger"
            onConfirm={confirmFanoutExecution}
            onCancel={dismissFanoutGuard}
          />
        )}
      </div>
    </AuthGuard>
  );
}

export default App;
