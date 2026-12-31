import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthGuard } from "../common/AuthGuard";
import { createSecret, createSession, executePipeline, fetchCurrentUser, resolveInterpretation, uploadBlob, validatePipeline } from "@/api/client";
import { activateIdentity } from "@/api/identityAdmin";
import { purgeComposerCustody } from "@/stores/composerOperationCustody";
import { SESSION_EXPIRED_MESSAGE, useAuthStore } from "@/stores/authStore";
// Loaded before the first sign-in. The auth store imports it on demand, and the
// test runner can hand over a module that another import is still evaluating.
import "@/stores/sessionStore";
import { resetStore } from "@/test/store-helpers";

/** The accounts of one deployment, by the token that signs each of them in. */
const ACCOUNTS: Record<string, string> = { "tok-alice": "alice", "tok-alice-2": "alice", "tok-bob": "bob" };
const refused = new Set<string>();
let sent: Array<{ request: string; token: string | null }> = [];

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

/** A server that knows every token above until it is revoked. */
async function serve(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const path = String(input);
  const token = new Headers(init?.headers).get("Authorization")?.slice("Bearer ".length) ?? null;
  sent.push({ request: `${init?.method ?? "GET"} ${path}`, token });
  if (path === "/api/auth/config") return json(200, { provider: "local", registration_mode: "closed", sso_start_url: null });
  if (path === "/api/auth/login") return json(401, { detail: "Invalid credentials" });
  if (token === null || refused.has(token)) return json(401, { detail: "Unauthorized" });
  if (path === "/api/auth/logout") { refused.add(token); return new Response(null, { status: 204 }); }
  const username = ACCOUNTS[token];
  if (path === "/api/auth/me") return json(200, { user_id: username, username, display_name: null, email: null, groups: [], dev_admin: false });
  return json(200, {});
}

function renderPage() {
  return render(<AuthGuard><AccountName /></AuthGuard>);
}
function AccountName() {
  return <p>Signed in as {useAuthStore((state) => state.user?.username)}</p>;
}

/** This page shows alice; another page of the browser then signs in as bob. */
async function showAliceBesideBob() {
  localStorage.setItem("auth_token", "tok-alice");
  renderPage();
  await screen.findByText("Signed in as alice");
  localStorage.setItem("auth_token", "tok-bob");
  sent = [];
}

beforeEach(() => {
  refused.clear();
  sent = [];
  window.history.replaceState(null, "", "/");
  localStorage.clear();
  sessionStorage.clear();
  resetStore(useAuthStore);
  purgeComposerCustody();
  vi.stubGlobal("fetch", vi.fn(serve));
});
afterEach(() => { vi.unstubAllGlobals(); });

describe("a page acts with the account it shows", () => {
  it.each<[string, string, () => Promise<unknown>]>([
    ["creates a session", "POST /api/sessions", () => createSession()],
    ["uploads a file", "POST /api/sessions/s-1/blobs", () => uploadBlob("s-1", new File(["id\n1\n"], "rows.csv"))],
    ["starts a run", "POST /api/sessions/s-1/execute", () => executePipeline("s-1").catch(() => undefined)],
    ["saves a secret", "POST /api/secrets", () => createSecret("NAME", "placeholder")],
    ["validates", "POST /api/sessions/s-1/validate", () => validatePipeline("s-1").catch(() => undefined)],
    ["records a review decision", "POST /api/sessions/s-1/interpretations/e-1/resolve",
      () => resolveInterpretation("s-1", "e-1", { choice: "accepted_as_drafted" }).catch(() => undefined)],
    ["admits a person", "POST /api/auth/admin/identities/p-1/activate", () => activateIdentity("p-1", "none", "note")],
  ])("%s as that account after another page signed in", async (_name, request, action) => {
    await showAliceBesideBob();
    await act(async () => { await action(); });
    expect(sent.filter((entry) => entry.request === request)).toEqual([{ request, token: "tok-alice" }]);
    expect(sent.every((entry) => entry.token === "tok-alice")).toBe(true);
    expect(screen.getByText("Signed in as alice")).toBeInTheDocument();
    expect(localStorage.getItem("auth_token")).toBe("tok-bob");
  });

  it("signs out that account only, and stays on the sign-in page", async () => {
    await showAliceBesideBob();
    await act(() => useAuthStore.getState().logout());
    expect(await screen.findByLabelText("Username")).toBeInTheDocument();
    expect([...refused]).toEqual(["tok-alice"]);
    expect(localStorage.getItem("auth_token")).toBe("tok-bob");
    expect(sent.filter((entry) => entry.request === "GET /api/auth/me")).toEqual([]);
    expect(useAuthStore.getState()).toMatchObject({ token: null, user: null });
  });

  it("returns to the sign-in page when its own sign-in is refused, and leaves the other page's in place", async () => {
    await showAliceBesideBob();
    refused.add("tok-alice");
    await act(async () => { await createSession().catch(() => undefined); });
    expect(await screen.findByLabelText("Username")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(SESSION_EXPIRED_MESSAGE);
    expect(localStorage.getItem("auth_token")).toBe("tok-bob");
  });

  it("returns to the sign-in page at its next request after another page signed the same account out", async () => {
    localStorage.setItem("auth_token", "tok-alice");
    renderPage();
    await screen.findByText("Signed in as alice");
    localStorage.removeItem("auth_token");
    refused.add("tok-alice");
    await act(async () => { await createSession().catch(() => undefined); });
    expect(await screen.findByLabelText("Username")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(SESSION_EXPIRED_MESSAGE);
  });

  it("stays signed in while another page signs in to the same account", async () => {
    localStorage.setItem("auth_token", "tok-alice");
    renderPage();
    await screen.findByText("Signed in as alice");
    localStorage.setItem("auth_token", "tok-alice-2");
    await act(async () => { await createSession(); });
    expect(screen.getByText("Signed in as alice")).toBeInTheDocument();
    expect(sent[sent.length - 1]).toEqual({ request: "POST /api/sessions", token: "tok-alice" });
  });

  it("does not disturb another page's sign-in when a password sign-in fails here", async () => {
    renderPage();
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("Username"), "alice");
    localStorage.setItem("auth_token", "tok-bob");
    await user.type(screen.getByLabelText("Password"), "wrong");
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Invalid username or password.");
    expect(localStorage.getItem("auth_token")).toBe("tok-bob");
  });

  it.each<[string, () => Promise<unknown>]>([
    ["page load", () => { localStorage.setItem("auth_token", "tok-alice"); return useAuthStore.getState().loadFromStorage(); }],
    ["a sign-in with a new token", () => useAuthStore.getState().loginWithToken("tok-alice")],
  ])("does not disturb another page's sign-in when %s is refused here", async (_name, enter) => {
    refused.add("tok-alice");
    const entering = enter();
    await vi.waitFor(() => expect(sent).toContainEqual({ request: "GET /api/auth/me", token: "tok-alice" }));
    localStorage.setItem("auth_token", "tok-bob");
    await act(async () => { await entering; });
    expect(useAuthStore.getState()).toMatchObject({ token: null, user: null });
    expect(localStorage.getItem("auth_token")).toBe("tok-bob");
  });

  it("opens with the latest sign-in of the browser", async () => {
    localStorage.setItem("auth_token", "tok-bob");
    renderPage();
    expect(await screen.findByText("Signed in as bob")).toBeInTheDocument();
    await act(async () => { await fetchCurrentUser(); });
    expect(sent[sent.length - 1]).toEqual({ request: "GET /api/auth/me", token: "tok-bob" });
  });
});
