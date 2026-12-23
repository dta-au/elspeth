import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthGuard } from "../common/AuthGuard";
import { purgeComposerCustody } from "@/stores/composerOperationCustody";
import { SESSION_EXPIRED_MESSAGE, useAuthStore } from "@/stores/authStore";
// Loaded before the first sign-in; see pageAccount.test.tsx.
import "@/stores/sessionStore";
import { axe } from "@/test/a11y/axe-config";
import { resetStore } from "@/test/store-helpers";

/** A session token as the server writes it; only the middle part is read here. */
function tokenOf(username: unknown): string {
  const bytes = new TextEncoder().encode(JSON.stringify({ sub: "id-1", username }));
  const payload = btoa(String.fromCharCode(...bytes)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  return `header.${payload}.signature`;
}
const ALICE = tokenOf("alice");
const BOB = tokenOf("bob");

let provider: "local" | "oidc";
let logoutAnswer: () => Response;
let meAnswer: Promise<void>;
let sent: Array<{ request: string; token: string | null }> = [];

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}
async function serve(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const path = String(input);
  const token = new Headers(init?.headers).get("Authorization")?.slice("Bearer ".length) ?? null;
  sent.push({ request: `${init?.method ?? "GET"} ${path}`, token });
  if (path === "/api/auth/config") return json(200, { provider, registration_mode: "closed", sso_start_url: provider === "local" ? null : "/api/auth/sso/start" });
  if (path === "/api/auth/logout") return logoutAnswer();
  if (path === "/api/auth/login") return json(200, { access_token: ALICE });
  if (token === null) return json(401, { detail: "Unauthorized" });
  if (path === "/api/auth/me") await meAnswer;
  if (path === "/api/auth/me") return json(200, { user_id: "id-1", username: "alice", display_name: null, email: null, groups: [], dev_admin: false });
  return json(200, {});
}

/** This page shows alice, the browser then holds `other`, and alice signs out here. */
async function signOutBeside(other: string | null) {
  localStorage.setItem("auth_token", ALICE);
  const page = render(<AuthGuard><p>app</p></AuthGuard>);
  await screen.findByText("app");
  if (other !== null) localStorage.setItem("auth_token", other);
  sent = [];
  await act(() => useAuthStore.getState().logout());
  await screen.findByRole("button", { name: provider === "local" ? "Sign in" : /single sign-on/ });
  return page;
}

beforeEach(() => {
  provider = "local";
  logoutAnswer = () => new Response(null, { status: 204 });
  meAnswer = Promise.resolve();
  sent = [];
  localStorage.clear();
  sessionStorage.clear();
  resetStore(useAuthStore);
  purgeComposerCustody();
  window.history.replaceState(null, "", "/");
  vi.stubGlobal("fetch", vi.fn(serve));
});
afterEach(() => { vi.unstubAllGlobals(); });

describe("a browser that still holds a sign-in after a sign-out", () => {
  it.each(["local", "oidc"] as const)("says whose it is and ends it on request (%s)", async (deployment) => {
    provider = deployment;
    const { container } = await signOutBeside(BOB);
    expect(screen.getByRole("status")).toHaveTextContent("This browser is still signed in as bob.");
    expect(await axe(container)).toHaveNoViolations();
    // Showing the line asks the server nothing as that account.
    expect(sent.filter((entry) => entry.token !== null)).toEqual([{ request: "POST /api/auth/logout", token: ALICE }]);
    sent = [];

    await userEvent.setup().click(screen.getByRole("button", { name: "Sign out bob" }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(/^Signed out\.$/));
    expect(sent.filter((entry) => entry.token !== null)).toEqual([{ request: "POST /api/auth/logout", token: BOB }]);
    expect(localStorage.getItem("auth_token")).toBeNull();
    expect(screen.queryByRole("button", { name: /Sign out/ })).toBeNull();
    // The focus stays beside the answer, not at the top of the document.
    expect(screen.getByRole("status").parentElement).toHaveFocus();
    expect(await axe(container)).toHaveNoViolations();
  });

  it.each([
    ["not a token", "opaque"],
    ["a token without a name", tokenOf(undefined)],
    ["a token with a blank name", tokenOf("  ")],
  ])("says another account for %s", async (_name, other) => {
    await signOutBeside(other);
    expect(screen.getByRole("status")).toHaveTextContent("This browser is still signed in to another account.");
    await userEvent.setup().click(screen.getByRole("button", { name: "Sign out that account" }));
    await waitFor(() => expect(localStorage.getItem("auth_token")).toBeNull());
  });

  it("shows a name as text, in any script", async () => {
    await signOutBeside(tokenOf("<b>Zoë 山</b>"));
    expect(screen.getByRole("status")).toHaveTextContent("This browser is still signed in as <b>Zoë 山</b>.");
  });

  it.each<[string, () => Response, RegExp]>([
    ["is not reached", () => { throw new TypeError("Failed to fetch"); }, /The server did not confirm it/],
    ["fails", () => json(503, { detail: "Service Unavailable" }), /The server did not confirm it/],
    ["no longer knows it", () => json(401, { detail: "Invalid token" }), /^Signed out\.$/],
  ])("ends it in the browser when the server %s", async (_name, answer, message) => {
    await signOutBeside(BOB);
    logoutAnswer = answer;
    await userEvent.setup().click(screen.getByRole("button", { name: "Sign out bob" }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(message));
    expect(localStorage.getItem("auth_token")).toBeNull();
  });

  it("shows no line when nothing is left, and follows what other tabs do", async () => {
    await signOutBeside(null);
    expect(screen.queryByRole("status")).toBeNull();
    const elsewhere = (token: string | null) => act(() => {
      if (token === null) localStorage.removeItem("auth_token");
      else localStorage.setItem("auth_token", token);
      window.dispatchEvent(new StorageEvent("storage", { key: "auth_token" }));
    });
    await elsewhere(BOB);
    expect(screen.getByRole("status")).toHaveTextContent("still signed in as bob");
    await elsewhere(null);
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("shows no line for the sign-in this page is making", async () => {
    let confirm!: () => void;
    meAnswer = new Promise((resolve) => { confirm = resolve; });
    render(<AuthGuard><p>app</p></AuthGuard>);
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("Username"), "alice");
    await user.type(screen.getByLabelText("Password"), "pw");
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    await waitFor(() => expect(localStorage.getItem("auth_token")).toBe(ALICE));
    await act(async () => { window.dispatchEvent(new StorageEvent("storage", { key: "auth_token" })); });
    expect(screen.getByLabelText("Username")).toBeInTheDocument();
    expect(screen.queryByText(/still signed in/)).toBeNull();
    confirm();
    await screen.findByText("app");
  });

  it("also says so when this page's own sign-in has expired", async () => {
    localStorage.setItem("auth_token", ALICE);
    render(<AuthGuard><p>app</p></AuthGuard>);
    await screen.findByText("app");
    localStorage.setItem("auth_token", BOB);
    await act(() => useAuthStore.getState().logout({ revoke: false, expired: true }));
    expect(await screen.findByRole("alert")).toHaveTextContent(SESSION_EXPIRED_MESSAGE);
    expect(screen.getByRole("status")).toHaveTextContent("still signed in as bob");
    expect(localStorage.getItem("auth_token")).toBe(BOB);
  });
});
