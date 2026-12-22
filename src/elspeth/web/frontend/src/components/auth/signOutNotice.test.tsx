import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthGuard } from "../common/AuthGuard";
import * as api from "../../api/client";
import { SESSION_EXPIRED_MESSAGE, useAuthStore } from "../../stores/authStore";
import { resetStore } from "../../test/store-helpers";

// The guard is mounted in every case: the sign-in page it shows after a
// sign-out starts its own check while the server is still being asked to end
// the session, and that check once hid the notice.
vi.mock("../../api/client", () => ({
  fetchAuthConfig: vi.fn(),
  login: vi.fn(),
  register: vi.fn(),
  verifyEmail: vi.fn(),
  completeSsoLogin: vi.fn(),
  logoutSession: vi.fn(),
  fetchCurrentUser: vi.fn(),
  fetchUserComposerPreferences: vi.fn(),
  updateUserComposerPreferences: vi.fn(),
}));

const PROFILE = { user_id: "alice", username: "alice", display_name: null, email: null, groups: [], dev_admin: false };
const OUTAGE = new TypeError("Failed to fetch");
const NOTICE = /could not be confirmed/;

/** The server's answer to the sign-out, held until the test gives it. */
function holdRevocation() {
  let resolve!: () => void;
  let reject!: (reason: unknown) => void;
  vi.mocked(api.logoutSession).mockReturnValueOnce(
    new Promise<void>((onResolve, onReject) => { resolve = onResolve; reject = onReject; }),
  );
  return { confirm: () => resolve(), fail: (reason: unknown) => reject(reason) };
}

/** Everything the store ever offered the sign-in page as its message. */
function recordMessages() {
  const seen: Array<string | null> = [];
  useAuthStore.subscribe((state) => { seen.push(state.loginError); });
  return seen;
}

async function renderSignedIn() {
  localStorage.setItem("auth_token", "tok-1");
  vi.mocked(api.fetchCurrentUser).mockResolvedValueOnce(PROFILE);
  render(<AuthGuard><div data-testid="app-shell" /></AuthGuard>);
  await screen.findByTestId("app-shell");
}

/** Sign out and wait for the sign-in page, whose start-up check is then under way. */
async function signOutToSignInPage(options?: { expired?: boolean }) {
  const signedOut = useAuthStore.getState().logout(options);
  await screen.findByLabelText("Username");
  return { signedOut };
}

describe("notice of a sign-out that the server did not confirm", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    window.history.replaceState(null, "", "/");
    sessionStorage.clear();
    localStorage.clear();
    resetStore(useAuthStore);
    vi.mocked(api.fetchAuthConfig).mockResolvedValue({ provider: "local", registration_mode: "closed", sso_start_url: null });
  });

  it("shows on the sign-in page and outlasts that page's own check", async () => {
    await renderSignedIn();
    const revocation = holdRevocation();
    const { signedOut } = await signOutToSignInPage();
    revocation.fail(OUTAGE);
    await act(() => signedOut);
    expect(await screen.findByRole("alert")).toHaveTextContent(NOTICE);
    // A further start-up check, as another mount of the page makes.
    await act(() => useAuthStore.getState().loadFromStorage());
    expect(screen.getByRole("alert")).toHaveTextContent(NOTICE);
    expect(localStorage.getItem("auth_token")).toBeNull();
    expect(useAuthStore.getState()).toMatchObject({ token: null, user: null });
  });

  it("shows after Sign out in the view for an unreachable server", async () => {
    localStorage.setItem("auth_token", "tok-1");
    vi.mocked(api.fetchCurrentUser).mockRejectedValue(OUTAGE);
    vi.mocked(api.fetchAuthConfig).mockRejectedValue(OUTAGE);
    const revocation = holdRevocation();
    const user = userEvent.setup();
    render(<AuthGuard><div data-testid="app-shell" /></AuthGuard>);
    await user.click(await screen.findByRole("button", { name: "Sign out" }));
    await screen.findByLabelText("Username");
    revocation.fail(OUTAGE);
    expect(await screen.findByText(NOTICE)).toBeInTheDocument();
    expect(localStorage.getItem("auth_token")).toBeNull();
  });

  it("goes at the next sign-in attempt and does not return when that fails", async () => {
    await renderSignedIn();
    vi.mocked(api.logoutSession).mockRejectedValueOnce(OUTAGE);
    await signOutToSignInPage();
    expect(await screen.findByRole("alert")).toHaveTextContent(NOTICE);

    let refuse!: (reason: unknown) => void;
    vi.mocked(api.login).mockReturnValueOnce(new Promise((_resolve, reject) => { refuse = reject; }));
    const user = userEvent.setup();
    await user.type(screen.getByLabelText("Username"), "alice");
    await user.type(screen.getByLabelText("Password"), "wrong");
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
    refuse({ status: 401, detail: "Invalid credentials" });
    expect(await screen.findByRole("alert")).toHaveTextContent("Invalid username or password.");
  });

  it.each([
    ["a password sign-in", () => useAuthStore.getState().login("bob", "pw")],
    ["a sign-in with a new token", () => useAuthStore.getState().loginWithToken("tok-2")],
  ])("never appears once %s has started", async (_name, signIn) => {
    await renderSignedIn();
    const revocation = holdRevocation();
    const { signedOut } = await signOutToSignInPage();
    const seen = recordMessages();
    vi.mocked(api.login).mockResolvedValue({ access_token: "tok-2" });
    vi.mocked(api.fetchCurrentUser).mockResolvedValue(PROFILE);
    const signedIn = signIn();
    revocation.fail(OUTAGE);
    await act(async () => { await signedOut; await signedIn; });
    expect(seen.filter((message) => message !== null)).toEqual([]);
    expect(screen.getByTestId("app-shell")).toBeInTheDocument();
    expect(useAuthStore.getState()).toMatchObject({ token: "tok-2", loginError: null });
  });

  it("leaves the expiry message alone after an expired credential", async () => {
    await renderSignedIn();
    const revocation = holdRevocation();
    const { signedOut } = await signOutToSignInPage({ expired: true });
    revocation.fail(OUTAGE);
    await act(() => signedOut);
    expect(screen.getByRole("alert")).toHaveTextContent(SESSION_EXPIRED_MESSAGE);
  });

  it.each([
    ["confirms the sign-out", (held: ReturnType<typeof holdRevocation>) => held.confirm()],
    ["says that the credential was no longer valid", (held: ReturnType<typeof holdRevocation>) => held.fail({ status: 401, detail: "Invalid token" })],
  ])("does not show when the server %s", async (_name, answer) => {
    await renderSignedIn();
    const held = holdRevocation();
    const seen = recordMessages();
    const { signedOut } = await signOutToSignInPage();
    answer(held);
    await act(() => signedOut);
    expect(seen.filter((message) => message !== null)).toEqual([]);
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
