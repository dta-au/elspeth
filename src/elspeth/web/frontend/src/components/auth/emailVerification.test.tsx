import { StrictMode } from "react";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthGuard } from "../common/AuthGuard";
import { purgeComposerCustody } from "@/stores/composerOperationCustody";
import { useAuthStore } from "@/stores/authStore";
import { useEmailVerificationStore } from "@/stores/emailVerificationStore";
// Loaded before the first sign-in; see pageAccount.test.tsx.
import "@/stores/sessionStore";
import { axe } from "@/test/a11y/axe-config";
import { resetStore } from "@/test/store-helpers";

const LINK = "/?verify_token=emailed-to-alice";
const ACCOUNTS: Record<string, string> = { "tok-alice": "alice", "tok-bob": "bob" };
let verifyAnswer: () => Response;
let loginAnswer: () => Response;
let sent: Array<{ request: string; body: unknown; token: string | null; search: string }> = [];

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

async function serve(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const path = String(input);
  const token = new Headers(init?.headers).get("Authorization")?.slice("Bearer ".length) ?? null;
  sent.push({
    request: `${init?.method ?? "GET"} ${path}`,
    body: typeof init?.body === "string" ? JSON.parse(init.body) : null,
    token,
    search: window.location.search,
  });
  if (path === "/api/auth/config") return json(200, { provider: "local", registration_mode: "email_verified", sso_start_url: null });
  if (path === "/api/auth/verify-email") return verifyAnswer();
  if (path === "/api/auth/login") return loginAnswer();
  if (token === null) return json(401, { detail: "Unauthorized" });
  const username = ACCOUNTS[token];
  if (path === "/api/auth/me") return json(200, { user_id: username, username, display_name: null, email: null, groups: [], dev_admin: false });
  return json(200, {});
}

const verifications = () => sent.filter((entry) => entry.request === "POST /api/auth/verify-email");

function renderPage() {
  return render(<StrictMode><AuthGuard><AccountName /></AuthGuard></StrictMode>);
}
function AccountName() {
  return <p>Signed in as {useAuthStore((state) => state.user?.username)}</p>;
}

async function signIn() {
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Username"), "alice");
  await user.type(screen.getByLabelText("Password"), "pw-placeholder");
  await user.click(screen.getByRole("button", { name: "Sign in" }));
}

beforeEach(() => {
  sent = [];
  verifyAnswer = () => json(200, { status: "verified" });
  loginAnswer = () => json(200, { access_token: "tok-alice" });
  localStorage.clear();
  sessionStorage.clear();
  resetStore(useAuthStore);
  useEmailVerificationStore.getState().dismiss();
  purgeComposerCustody();
  window.history.replaceState(null, "", LINK);
  vi.stubGlobal("fetch", vi.fn(serve));
});
afterEach(() => { vi.unstubAllGlobals(); });

describe("an emailed link verifies an address", () => {
  it("sends the link once, out of the address bar, and then asks for the password", async () => {
    const { container } = renderPage();

    expect(await screen.findByText(/The email address is verified\. Sign in to continue\./)).toBeInTheDocument();
    expect(verifications()).toEqual([
      { request: "POST /api/auth/verify-email", body: { token: "emailed-to-alice" }, token: null, search: "" },
    ]);
    // No request of the page went out while the link was in the address bar.
    expect(sent.every((entry) => entry.search === "")).toBe(true);
    expect(localStorage.getItem("auth_token")).toBeNull();
    expect(useAuthStore.getState()).toMatchObject({ token: null, user: null });
    expect(await axe(container)).toHaveNoViolations();

    await signIn();
    expect(await screen.findByText("Signed in as alice")).toBeInTheDocument();
    expect(useEmailVerificationStore.getState().outcome).toBeNull();
  });

  it("takes no sign-in from the answer", async () => {
    verifyAnswer = () => json(200, { status: "verified", access_token: "tok-alice", token_type: "bearer" });
    renderPage();

    expect(await screen.findByText(/The email address is verified\./)).toBeInTheDocument();
    expect(screen.getByLabelText("Password")).toBeInTheDocument();
    expect(localStorage.getItem("auth_token")).toBeNull();
    expect(useAuthStore.getState()).toMatchObject({ token: null, user: null });
  });

  it.each<[string, () => Response, string]>([
    ["verified", () => json(200, { status: "verified" }), "verified"],
    ["refused", () => json(401, { detail: "Email verification token already used" }), "refused"],
  ])("leaves the person who is signed in here signed in when the link is %s", async (_name, answer, outcome) => {
    localStorage.setItem("auth_token", "tok-bob");
    verifyAnswer = answer;
    renderPage();

    expect(await screen.findByText("Signed in as bob")).toBeInTheDocument();
    await waitFor(() => expect(useEmailVerificationStore.getState().outcome).toBe(outcome));
    expect(verifications()).toHaveLength(1);
    expect(window.location.search).toBe("");
    expect(localStorage.getItem("auth_token")).toBe("tok-bob");
    expect(useAuthStore.getState().token).toBe("tok-bob");
    expect(screen.getByText("Signed in as bob")).toBeInTheDocument();
  });

  it.each<[string, () => Response, RegExp]>([
    ["does not accept it", () => json(401, { detail: "Email verification token expired" }),
      /may have expired or already been used\. Try to sign in\. .* create the account again/],
    ["is busy", () => json(503, { detail: "Service Unavailable" }), /could not be checked\. Open the link in the email again/],
    ["limits the rate", () => json(429, { detail: "Too many requests" }), /could not be checked\. Open the link in the email again/],
    ["cannot be reached", () => { throw new TypeError("Failed to fetch"); }, /could not be checked\. Open the link in the email again/],
  ])("says what to do when the server %s", async (_name, answer, message) => {
    verifyAnswer = answer;
    renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    expect(screen.getByLabelText("Username")).toBeInTheDocument();
    expect(localStorage.getItem("auth_token")).toBeNull();
  });

  it.each([
    ["empty", "/?verify_token="],
    ["doubled", "/?verify_token=one&verify_token=two"],
    ["oversized", `/?verify_token=${"a".repeat(16 * 1024 + 1)}`],
  ])("refuses an %s link without asking the server", async (_name, address) => {
    window.history.replaceState(null, "", address);
    renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent(/could not verify an email address/);
    expect(window.location.search).toBe("");
    expect(verifications()).toEqual([]);
  });

  it("does nothing without a link", async () => {
    window.history.replaceState(null, "", "/");
    renderPage();
    await screen.findByLabelText("Username");
    expect(verifications()).toEqual([]);
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

describe("a sign-in refused although the password was right", () => {
  it.each([
    ["access_pending", "Your account is awaiting approval by an administrator."],
    ["identity_disabled", "This account has been disabled. Contact an administrator."],
    ["email_unverified", "Verify your email address first"],
    ["invalid_credentials", "Invalid username or password."],
  ])("says so for %s", async (error_type, message) => {
    window.history.replaceState(null, "", "/");
    loginAnswer = () => json(401, { detail: "for reading only", error_type });
    renderPage();
    await screen.findByLabelText("Username");
    await signIn();
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    expect(screen.getByLabelText("Username")).toHaveValue("alice");
    expect(localStorage.getItem("auth_token")).toBeNull();
  });
});
