import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthGuard } from "../common/AuthGuard";
import * as api from "../../api/client";
import { SESSION_EXPIRED_MESSAGE, useAuthStore } from "../../stores/authStore";
import { axe } from "../../test/a11y/axe-config";
import { resetStore } from "../../test/store-helpers";
import type { AuthConfig } from "../../types/index";

// The real store, hook, guard and sign-in page drive these tests; only the
// HTTP layer is mocked.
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

function localConfig(mode: AuthConfig["registration_mode"] = "closed"): AuthConfig {
  return { provider: "local", registration_mode: mode, sso_start_url: null };
}

function renderApp() {
  return render(<AuthGuard><div data-testid="app-shell" /></AuthGuard>);
}

async function findOutageMessage() {
  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent(/server cannot be reached/i);
  expect(alert).toHaveTextContent(/not been signed out/i);
  // The sign-in form would tell the user they were signed out.
  expect(screen.queryByLabelText("Username")).toBeNull();
  expect(screen.queryByLabelText("Password")).toBeNull();
  expect(screen.queryByTestId("app-shell")).toBeNull();
  return alert;
}

describe("sign-in that the server has not confirmed", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    window.history.replaceState(null, "", "/");
    sessionStorage.clear();
    localStorage.clear();
    resetStore(useAuthStore);
    vi.mocked(api.fetchAuthConfig).mockResolvedValue(localConfig());
    vi.mocked(api.logoutSession).mockResolvedValue(undefined);
  });

  it.each([
    ["a network error", OUTAGE],
    ["503", { status: 503, detail: "Service Unavailable" }],
  ])("tells the user on page load after %s and offers a retry", async (_name, failure) => {
    localStorage.setItem("auth_token", "tok-1");
    vi.mocked(api.fetchCurrentUser).mockRejectedValue(failure);
    const { container } = renderApp();

    await findOutageMessage();
    expect(localStorage.getItem("auth_token")).toBe("tok-1");
    expect(screen.getByRole("button", { name: "Try again" })).toHaveFocus();
    expect(await axe(container)).toHaveNoViolations();
  });

  it("shows the sign-in page with the expiry message after a 401 on page load", async () => {
    localStorage.setItem("auth_token", "tok-1");
    vi.mocked(api.fetchCurrentUser).mockRejectedValue({ status: 401, detail: "Invalid token" });
    renderApp();
    expect(await screen.findByLabelText("Username")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(SESSION_EXPIRED_MESSAGE);
    expect(localStorage.getItem("auth_token")).toBeNull();
  });

  it("opens the app when the retry succeeds, keeping the address the user came for", async () => {
    window.history.replaceState(null, "", "#/shared/tk-abc");
    localStorage.setItem("auth_token", "tok-1");
    vi.mocked(api.fetchCurrentUser).mockRejectedValueOnce(OUTAGE).mockResolvedValue(PROFILE);
    const user = userEvent.setup();
    renderApp();
    await findOutageMessage();

    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByTestId("app-shell")).toBeInTheDocument();
    expect(localStorage.getItem("auth_token")).toBe("tok-1");
    expect(window.location.hash).toBe("#/shared/tk-abc");
  });

  it("sends one request per retry, keeps focus and announces a repeated failure", async () => {
    localStorage.setItem("auth_token", "tok-1");
    vi.mocked(api.fetchCurrentUser).mockRejectedValueOnce(OUTAGE);
    const user = userEvent.setup();
    renderApp();
    const firstMessage = await findOutageMessage();

    let failRetry!: (reason: unknown) => void;
    vi.mocked(api.fetchCurrentUser).mockReturnValueOnce(new Promise((_resolve, reject) => { failRetry = reject; }));
    await user.click(screen.getByRole("button", { name: "Try again" }));
    const busy = await screen.findByRole("button", { name: "Trying again" });
    expect(busy).toHaveAttribute("aria-busy", "true");
    await user.click(busy);
    expect(api.fetchCurrentUser).toHaveBeenCalledTimes(2);

    failRetry(OUTAGE);
    expect(await screen.findByRole("button", { name: "Try again" })).toHaveFocus();
    // A new alert node, because an unchanged one is not announced again.
    const secondMessage = await findOutageMessage();
    expect(secondMessage).not.toBe(firstMessage);
  });

  it("signs out to the sign-in page, even while a retry is under way", async () => {
    localStorage.setItem("auth_token", "tok-1");
    vi.mocked(api.fetchCurrentUser).mockRejectedValueOnce(OUTAGE);
    const user = userEvent.setup();
    renderApp();
    await findOutageMessage();

    let finishRetry!: (value: typeof PROFILE) => void;
    vi.mocked(api.fetchCurrentUser).mockReturnValueOnce(new Promise((resolve) => { finishRetry = resolve; }));
    await user.click(screen.getByRole("button", { name: "Try again" }));
    await user.click(screen.getByRole("button", { name: "Sign out" }));
    expect(localStorage.getItem("auth_token")).toBeNull();
    finishRetry(PROFILE);

    expect(await screen.findByLabelText("Username")).toBeInTheDocument();
    expect(screen.queryByTestId("app-shell")).toBeNull();
    expect(api.logoutSession).toHaveBeenCalledExactlyOnceWith("tok-1");
    expect(useAuthStore.getState()).toMatchObject({ token: null, user: null });
  });

  describe("keeps a newly issued token and retries with it", () => {
    async function retryIntoTheApp(user: ReturnType<typeof userEvent.setup>) {
      await findOutageMessage();
      expect(localStorage.getItem("auth_token")).toBe("tok-new");
      vi.mocked(api.fetchCurrentUser).mockResolvedValue(PROFILE);
      await user.click(screen.getByRole("button", { name: "Try again" }));
      expect(await screen.findByTestId("app-shell")).toBeInTheDocument();
      expect(useAuthStore.getState().token).toBe("tok-new");
    }

    it("after registration", async () => {
      vi.mocked(api.fetchAuthConfig).mockResolvedValue(localConfig("open"));
      vi.mocked(api.register).mockResolvedValue({ access_token: "tok-new" });
      vi.mocked(api.fetchCurrentUser).mockRejectedValue(OUTAGE);
      const user = userEvent.setup();
      renderApp();
      await user.click(await screen.findByRole("button", { name: "Create an account" }));
      await user.type(screen.getByLabelText("Username"), "alice");
      await user.type(screen.getByLabelText("Password"), "correct-horse");
      await user.type(screen.getByLabelText("Confirm password"), "correct-horse");
      await user.click(screen.getByRole("button", { name: "Create account" }));
      await retryIntoTheApp(user);
      expect(api.register).toHaveBeenCalledTimes(1);
    });

    it("after e-mail verification", async () => {
      window.history.replaceState(null, "", "/?verify_token=email-token");
      vi.mocked(api.verifyEmail).mockResolvedValue({ access_token: "tok-new" });
      vi.mocked(api.fetchCurrentUser).mockRejectedValue(OUTAGE);
      renderApp();
      await retryIntoTheApp(userEvent.setup());
      expect(api.verifyEmail).toHaveBeenCalledTimes(1);
    });

    it("after single sign-on", async () => {
      window.history.replaceState(null, "", `/#/auth/callback?code=${"H".repeat(43)}`);
      vi.mocked(api.completeSsoLogin).mockResolvedValue({ access_token: "tok-new" });
      vi.mocked(api.fetchCurrentUser).mockRejectedValue(OUTAGE);
      renderApp();
      await retryIntoTheApp(userEvent.setup());
      expect(api.completeSsoLogin).toHaveBeenCalledTimes(1);
    });

    it("after a password sign-in", async () => {
      vi.mocked(api.login).mockResolvedValue({ access_token: "tok-new" });
      vi.mocked(api.fetchCurrentUser).mockRejectedValue(OUTAGE);
      const user = userEvent.setup();
      renderApp();
      await user.type(await screen.findByLabelText("Username"), "alice");
      await user.type(screen.getByLabelText("Password"), "correct-horse");
      await user.click(screen.getByRole("button", { name: "Sign in" }));
      await retryIntoTheApp(user);
      expect(api.login).toHaveBeenCalledTimes(1);
    });
  });

  it("does not keep the outage message once the user is signed in", async () => {
    localStorage.setItem("auth_token", "tok-1");
    vi.mocked(api.fetchCurrentUser).mockRejectedValueOnce(OUTAGE).mockResolvedValue(PROFILE);
    renderApp();
    await findOutageMessage();
    await act(() => useAuthStore.getState().loginWithToken("tok-2"));
    expect(screen.getByTestId("app-shell")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
