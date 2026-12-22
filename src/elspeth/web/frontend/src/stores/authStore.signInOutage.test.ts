import { beforeEach, describe, expect, it, vi } from "vitest";
import { selectIsAuthenticated, SESSION_EXPIRED_MESSAGE, useAuthStore } from "./authStore";
import { composerCustodyScope, purgeComposerCustody } from "./composerOperationCustody";
import { usePreferencesStore } from "./preferencesStore";
import { useSessionStore } from "./sessionStore";
import * as apiClient from "@/api/client";
import { resetStore } from "@/test/store-helpers";

vi.mock("@/api/client", () => ({
  fetchCurrentUser: vi.fn(),
  fetchAuthConfig: vi.fn(),
  login: vi.fn(),
  logoutSession: vi.fn(),
  fetchUserComposerPreferences: vi.fn(),
  updateUserComposerPreferences: vi.fn(),
  fetchPluginPolicy: vi.fn(),
  listSources: vi.fn(),
  listTransforms: vi.fn(),
  listSinks: vi.fn(),
  getPluginSchema: vi.fn(),
}));

type Profile = Awaited<ReturnType<typeof apiClient.fetchCurrentUser>>;

function profile(name: string): Profile {
  return { user_id: name, username: name, display_name: null, email: null, groups: [], dev_admin: false };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((onResolve, onReject) => { resolve = onResolve; reject = onReject; });
  return { promise, resolve, reject };
}

const LOCAL_CONFIG = { provider: "local", registration_mode: "closed", sso_start_url: null } as const;

/** Every way a token is adopted, with the profile check still to come. */
const ENTRIES = [
  ["page load", async () => { localStorage.setItem("auth_token", "tok-1"); await useAuthStore.getState().loadFromStorage(); }],
  ["loginWithToken", async () => { await useAuthStore.getState().loginWithToken("tok-1"); }],
  ["password sign-in", async () => { await useAuthStore.getState().login("alice", "pw"); }],
] as const;

/** Answers that say nothing about the credential. */
const OUTAGES: ReadonlyArray<readonly [string, unknown]> = [
  ["a network error", new TypeError("Failed to fetch")],
  ["502", { status: 502, detail: "Bad Gateway" }],
  ["503", { status: 503, detail: "Authentication provider unavailable" }],
  ["429", { status: 429, detail: "Too many requests" }],
  ["403", { status: 403, detail: "Forbidden" }],
  ["a page that is not JSON", new SyntaxError("Unexpected token '<'")],
];

beforeEach(() => {
  vi.resetAllMocks();
  resetStore(useAuthStore);
  purgeComposerCustody();
  localStorage.clear();
  sessionStorage.clear();
  vi.mocked(apiClient.fetchAuthConfig).mockResolvedValue(LOCAL_CONFIG);
  vi.mocked(apiClient.login).mockResolvedValue({ access_token: "tok-1" });
  vi.mocked(apiClient.logoutSession).mockResolvedValue(undefined);
});

function expectUnconfirmed(token: string) {
  expect(localStorage.getItem("auth_token")).toBe(token);
  const state = useAuthStore.getState();
  expect(state).toMatchObject({ token, user: null, loginError: null, isLoading: false, signInUnconfirmed: true });
  expect(selectIsAuthenticated(state)).toBe(false);
}

describe.each(ENTRIES)("%s while the server is away", (_entry, enter) => {
  it.each(OUTAGES)("keeps the token without a signed-in user after %s from the profile", async (_name, failure) => {
    vi.mocked(apiClient.fetchCurrentUser).mockRejectedValue(failure);
    await enter();
    expectUnconfirmed("tok-1");
  });

  it.each(OUTAGES)("keeps the token without a signed-in user after %s from the configuration", async (_name, failure) => {
    vi.mocked(apiClient.fetchCurrentUser).mockResolvedValue(profile("alice"));
    vi.mocked(apiClient.fetchAuthConfig).mockRejectedValue(failure);
    await enter();
    expectUnconfirmed("tok-1");
    expect(composerCustodyScope()).toBeNull();
  });

  it("signs the user in with the same token when a retry succeeds", async () => {
    vi.mocked(apiClient.fetchCurrentUser).mockRejectedValueOnce(new TypeError("Failed to fetch"));
    await enter();
    vi.mocked(apiClient.fetchCurrentUser).mockResolvedValue(profile("alice"));
    await useAuthStore.getState().loadFromStorage();
    expect(localStorage.getItem("auth_token")).toBe("tok-1");
    expect(useAuthStore.getState()).toMatchObject({
      token: "tok-1", user: profile("alice"), loginError: null, isLoading: false, signInUnconfirmed: false,
    });
  });

  it("removes the token and says the sign-in expired when a retry is answered 401", async () => {
    vi.mocked(apiClient.fetchCurrentUser).mockRejectedValueOnce(new TypeError("Failed to fetch"));
    await enter();
    vi.mocked(apiClient.fetchCurrentUser).mockRejectedValue({ status: 401, detail: "Invalid token" });
    await useAuthStore.getState().loadFromStorage();
    expect(localStorage.getItem("auth_token")).toBeNull();
    expect(useAuthStore.getState()).toMatchObject({
      token: null, user: null, loginError: SESSION_EXPIRED_MESSAGE, isLoading: false, signInUnconfirmed: false,
    });
  });

  it("removes the token on logout and revokes it", async () => {
    vi.mocked(apiClient.fetchCurrentUser).mockRejectedValue(new TypeError("Failed to fetch"));
    await enter();
    await useAuthStore.getState().logout();
    expect(localStorage.getItem("auth_token")).toBeNull();
    expect(useAuthStore.getState()).toMatchObject({ token: null, user: null, isLoading: false, signInUnconfirmed: false });
    expect(apiClient.logoutSession).toHaveBeenCalledExactlyOnceWith("tok-1");
  });
});

describe("a rejected credential", () => {
  it.each([
    ["page load", ENTRIES[0][1], SESSION_EXPIRED_MESSAGE],
    ["loginWithToken", ENTRIES[1][1], "Authentication failed. Please try signing in again."],
    ["password sign-in", ENTRIES[2][1], "Invalid username or password."],
  ])("is removed on a 401 at %s", async (_name, enter, message) => {
    vi.mocked(apiClient.fetchCurrentUser).mockRejectedValue({ status: 401, detail: "Invalid token" });
    await enter();
    expect(localStorage.getItem("auth_token")).toBeNull();
    expect(useAuthStore.getState()).toMatchObject({
      token: null, user: null, loginError: message, isLoading: false,
    });
    expect(useAuthStore.getState().signInUnconfirmed).not.toBe(true);
  });

  it("is not kept when the password sign-in itself fails before a token is issued", async () => {
    vi.mocked(apiClient.login).mockRejectedValue(new TypeError("Failed to fetch"));
    expect(await useAuthStore.getState().login("alice", "pw")).toBe(false);
    expect(localStorage.getItem("auth_token")).toBeNull();
    expect(useAuthStore.getState()).toMatchObject({
      token: null, user: null, loginError: "Login failed. Please try again.", isLoading: false,
    });
    expect(useAuthStore.getState().signInUnconfirmed).not.toBe(true);
  });
});

describe("a retry beside other sign-in changes", () => {
  async function outageThenHeldRetry() {
    vi.mocked(apiClient.fetchCurrentUser).mockRejectedValueOnce(new TypeError("Failed to fetch"));
    localStorage.setItem("auth_token", "tok-1");
    await useAuthStore.getState().loadFromStorage();
    const held = deferred<Profile>();
    vi.mocked(apiClient.fetchCurrentUser).mockReturnValueOnce(held.promise);
    const retry = useAuthStore.getState().loadFromStorage();
    await vi.waitFor(() => expect(apiClient.fetchCurrentUser).toHaveBeenCalledTimes(2));
    return { held, retry };
  }

  it.each([
    ["succeeds", (held: ReturnType<typeof deferred<Profile>>) => held.resolve(profile("alice"))],
    ["meets the outage again", (held: ReturnType<typeof deferred<Profile>>) => held.reject(new TypeError("Failed to fetch"))],
    ["is answered 401", (held: ReturnType<typeof deferred<Profile>>) => held.reject({ status: 401, detail: "Invalid token" })],
  ])("changes nothing when it %s after a logout", async (_name, settle) => {
    const { held, retry } = await outageThenHeldRetry();
    await useAuthStore.getState().logout();
    settle(held);
    await retry;
    expect(localStorage.getItem("auth_token")).toBeNull();
    expect(useAuthStore.getState()).toMatchObject({ token: null, user: null, loginError: null, signInUnconfirmed: false });
  });

  it.each([
    ["meets the outage again", new TypeError("Failed to fetch")],
    ["is answered 401", { status: 401, detail: "Invalid token" }],
  ])("changes nothing when it %s after a newer sign-in", async (_name, failure) => {
    const { held, retry } = await outageThenHeldRetry();
    vi.mocked(apiClient.fetchCurrentUser).mockResolvedValue(profile("bob"));
    await useAuthStore.getState().loginWithToken("tok-bob");
    held.reject(failure);
    await retry;
    expect(localStorage.getItem("auth_token")).toBe("tok-bob");
    expect(useAuthStore.getState()).toMatchObject({ token: "tok-bob", user: profile("bob"), signInUnconfirmed: false });
  });

  it("waits for a pending logout and then finds no token to check", async () => {
    vi.mocked(apiClient.fetchCurrentUser).mockRejectedValue(new TypeError("Failed to fetch"));
    localStorage.setItem("auth_token", "tok-1");
    await useAuthStore.getState().loadFromStorage();
    const revocation = deferred<void>();
    vi.mocked(apiClient.logoutSession).mockReturnValueOnce(revocation.promise);
    const logout = useAuthStore.getState().logout();
    const retry = useAuthStore.getState().loadFromStorage();
    revocation.resolve();
    await Promise.all([logout, retry]);
    expect(apiClient.fetchCurrentUser).toHaveBeenCalledTimes(1);
    expect(useAuthStore.getState()).toMatchObject({ token: null, user: null, signInUnconfirmed: false });
  });

  it("returns to the sign-in page when another tab removed the token", async () => {
    vi.mocked(apiClient.fetchCurrentUser).mockRejectedValue(new TypeError("Failed to fetch"));
    localStorage.setItem("auth_token", "tok-1");
    await useAuthStore.getState().loadFromStorage();
    localStorage.removeItem("auth_token");
    await useAuthStore.getState().loadFromStorage();
    expect(apiClient.fetchCurrentUser).toHaveBeenCalledTimes(1);
    expect(useAuthStore.getState()).toMatchObject({ token: null, user: null, isLoading: false, signInUnconfirmed: false });
  });

  it("still clears the previous user's session when the retry confirms a different user", async () => {
    vi.mocked(apiClient.fetchCurrentUser).mockResolvedValue(profile("alice"));
    await useAuthStore.getState().loginWithToken("tok-alice");
    expect(composerCustodyScope()).toEqual({ principalId: "alice", authProvider: "local" });

    vi.mocked(apiClient.fetchCurrentUser).mockRejectedValueOnce(new TypeError("Failed to fetch"));
    await useAuthStore.getState().loginWithToken("tok-bob");
    expectUnconfirmed("tok-bob");

    const resetSession = vi.spyOn(useSessionStore.getState(), "reset");
    vi.mocked(apiClient.fetchCurrentUser).mockResolvedValue(profile("bob"));
    await useAuthStore.getState().loadFromStorage();
    expect(resetSession).toHaveBeenCalled();
    expect(composerCustodyScope()).toEqual({ principalId: "bob", authProvider: "local" });
    expect(useAuthStore.getState().user).toEqual(profile("bob"));
  });

  it("signs nobody in when the sign-in fails after the profile arrived", async () => {
    vi.mocked(apiClient.fetchCurrentUser).mockResolvedValue(profile("alice"));
    const reconcile = vi.spyOn(useSessionStore.getState(), "reconcileInactiveComposerCustody")
      .mockImplementation(() => { throw new Error("local failure"); });
    localStorage.setItem("auth_token", "tok-1");
    await useAuthStore.getState().loadFromStorage();
    expect(reconcile).toHaveBeenCalled();
    reconcile.mockRestore();
    expectUnconfirmed("tok-1");
  });

  it("leaves no bound preferences behind an unconfirmed sign-in", async () => {
    usePreferencesStore.setState({ loaded: true, showAdvanced: true });
    vi.mocked(apiClient.fetchCurrentUser).mockRejectedValue(new TypeError("Failed to fetch"));
    localStorage.setItem("auth_token", "tok-1");
    await useAuthStore.getState().loadFromStorage();
    expect(usePreferencesStore.getState()).toMatchObject({ loaded: false, showAdvanced: false });
  });
});
