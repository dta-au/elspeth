import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { fetchCurrentUser } from "@/api/client";
import { ChatPanel } from "@/components/chat/ChatPanel";
import { FileWiringPad } from "@/components/blobs/FileWiringPad";
import { ImportYamlModalHost } from "@/components/sidebar/ImportYamlModal";
import { OPEN_IMPORT_YAML_MODAL_EVENT } from "@/lib/composer-events";
import { makeSessionBlobs } from "@/test/blobListRouteDouble";
import { signThisPageIn } from "@/test/signedInPage";
import { useAuthStore } from "@/stores/authStore";
import { findComposerOperationCustody, composerCustodyScope, composerStopRequested } from "@/stores/composerOperationCustody";
import { composerBoundDraftKey, COMPOSER_DRAFT_KEY, COMPOSER_DRAFT_STORAGE_WARNING, setComposerBoundDraft, setComposerYamlDraft, useComposerDraftStore } from "@/stores/composerDraftStore";
import { promptDraftKey, usePromptDraftStore } from "@/stores/promptDraftStore";
import { useSessionStore } from "@/stores/sessionStore";
import { AuthGuard } from "./AuthGuard";

const one = "11111111-1111-4111-8111-111111111111";
const two = "22222222-2222-4222-8222-222222222222";
const sent = "  original A\n  exact  ";
const typed = "  TYPED half B\n  keep spaces  ";
const now = "2026-12-31T00:00:00Z";
const auth = useAuthStore.getState;
const sessions = useSessionStore.getState;
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), {
  status,
  headers: { "Content-Type": "application/json" },
});
const refusal = () => json({ detail: "expired" }, 401);
const box = () => screen.getByRole("textbox", { name: "Message input" });
const change = (node: HTMLElement, value: string) => fireEvent.change(node, { target: { value } });

function persistedDraftTexts(): string[] {
  const raw = sessionStorage.getItem(COMPOSER_DRAFT_KEY);
  if (raw === null) return [];
  const record = JSON.parse(raw) as { entries: Array<{ draft: { text: string } }> };
  return record.entries.map((entry) => entry.draft.text);
}

function gate() {
  let release!: (response: Response) => void;
  const response = new Promise<Response>((resolve) => { release = resolve; });
  return { response, release };
}

function server() {
  const calls: string[] = [];
  const posts: string[] = [];
  const config = {
    user: "alice",
    provider: "local",
    rejectProfile: false,
    unavailable: false,
    loginStatus: 200,
    sessionStatus: 200,
    showOriginal: false,
    hold: null as ReturnType<typeof gate> | null,
    loseFirst: false,
    accepted: false,
    calls,
    posts,
    submit: gate(),
    poll: gate(),
  };
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
    const path = new URL(url, "http://localhost").pathname;
    const method = init?.method ?? "GET";
    calls.push(`${method} ${path}`);
    if (path === "/api/auth/config") return json({ provider: config.provider, registration_mode: "closed", sso_start_url: null });
    if (path === "/api/auth/login") return config.loginStatus === 200 ? json({ access_token: crypto.randomUUID() }) : refusal();
    if (path === "/api/auth/logout") return new Response(null, { status: 204 });
    if (path === "/api/auth/me") {
      if (config.rejectProfile) { config.rejectProfile = false; return refusal(); }
      if (config.unavailable) return json({ detail: "unavailable" }, 503);
      return json({ user_id: config.user, username: config.user, display_name: null, email: null, groups: [], dev_admin: false });
    }
    const list = [one, two].map((id) => ({ id, title: id, created_at: now, updated_at: now, archived: false }));
    if (path === "/api/sessions") return json(list);
    const [, , , id, route, operation, suffix] = path.split("/");
    if (id !== one && id !== two) throw new Error(`Unexpected request ${path}`);
    if (route === undefined && method === "DELETE") return new Response(null, { status: 204 });
    if (route === "fork" && method === "POST") return config.submit.response;
    if (route === "messages" && method === "POST") {
      posts.push(String(init?.body));
      if (config.loseFirst && posts.length === 1) throw new TypeError("lost response");
      if (config.accepted) return json({ operation_id: JSON.parse(posts[0]).operation_id, kind: "compose_message", status: "running", poll_after_ms: 100 }, 202);
      return config.submit.response;
    }
    if (route === "operations" && operation) {
      if (suffix === "stream") return new Response(null, { status: 503 });
      if (suffix === "cancel" || (config.loseFirst && posts.length === 1)) return json({ detail: "Operation not found" }, 404);
      return config.poll.response;
    }
    if (method !== "GET") throw new Error(`Unexpected mutation ${path}`);
    if (route === "operations") return json({ session_id: id, items: [], next_cursor: null });
    if (route === "state") return json({ detail: "No composition" }, 404);
    if (route === "blobs") return json(makeSessionBlobs(id, 1));
    if (route === "interpretations") return json({ events: [], omitted_ids: [] });
    if (route === "composer") return json({ session_id: id, trust_mode: "auto_commit", density_default: "high", interpretation_review_disabled: false, updated_at: now });
    if (route === "proposals") return json([]);
    if (route === "messages" || route === undefined) {
      if (config.sessionStatus === 403) return json({ detail: { error_type: "user_role_required", detail: "User role required" } }, 403);
      if (config.sessionStatus === 401) return refusal();
      if (config.sessionStatus === 404) return json({ detail: "Session not found" }, 404);
      if (config.sessionStatus !== 200) return json({ detail: "Service unavailable" }, config.sessionStatus);
      if (config.hold) await config.hold.response;
      if (config.showOriginal && route === "messages" && id === one) {
        return json([{ id: two, session_id: one, role: "user", content: "original", tool_calls: null, created_at: now }]);
      }
      return route === "messages" ? json([]) : json(list.find((row) => row.id === id));
    }
    throw new Error(`Unexpected request ${path}`);
  });
  return config;
}

let api: ReturnType<typeof server>;

async function password() {
  change(await screen.findByLabelText("Username"), api.user);
  change(screen.getByLabelText("Password"), "fixture");
  fireEvent.click(screen.getByRole("button", { name: /^sign in$/i }));
}

async function signIn(way: "password" | "token" | "storage" = "password") {
  if (way === "password") await password();
  else if (way === "token") await act(async () => { await auth().loginWithToken(crypto.randomUUID()); });
  else {
    act(() => { signThisPageIn(crypto.randomUUID()); });
    await act(async () => { await auth().loadFromStorage(); });
  }
  await waitFor(() => expect(auth().user?.user_id).toBe(api.user));
  await act(async () => { await sessions().loadSessions(); });
}

async function select(id = one) {
  const before = api.calls.length;
  await act(async () => { await sessions().selectSession(id); });
  expect(api.calls.slice(before)).toContain(`GET /api/sessions/${id}/messages`);
  expect(sessions().compositionStateLoaded).toBe(true);
}

async function expire() {
  api.rejectProfile = true;
  await act(async () => { await expect(fetchCurrentUser()).rejects.toMatchObject({ status: 401 }); });
  await waitFor(() => expect(auth().user).toBeNull());
  expect(screen.queryByLabelText("Message input")).toBeNull();
}

async function send() {
  change(box(), sent);
  fireEvent.click(screen.getByRole("button", { name: "Send message" }));
  await waitFor(() => expect(api.posts).toHaveLength(1));
  const body = JSON.parse(api.posts[0]);
  expect(box()).toHaveValue("");
  return body;
}

beforeEach(async () => {
  localStorage.clear();
  sessionStorage.clear();
  api = server();
  Element.prototype.scrollIntoView = vi.fn();
  render(<AuthGuard><ChatPanel /><ImportYamlModalHost /></AuthGuard>);
  await signIn();
  await select();
});

afterEach(async () => {
  cleanup();
  await auth().logout({ revoke: false });
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("keeps separate same-tab drafts hidden until the same principal freshly reads each session", async () => {
  change(box(), typed);
  await select(two);
  change(box(), sent);
  expect(sessionStorage.getItem(COMPOSER_DRAFT_KEY)).toBeNull();
  expect(localStorage.getItem(COMPOSER_DRAFT_KEY)).toBeNull();
  await expire();
  expect(persistedDraftTexts()).toEqual([typed, sent]);
  await signIn("storage");
  expect(screen.queryByLabelText("Message input")).toBeNull();
  await select();
  expect(box()).toHaveValue(typed);
  await select(two);
  expect(box()).toHaveValue(sent);
  expect(api.posts).toHaveLength(0);
  expect(sessionStorage.getItem(COMPOSER_DRAFT_KEY)).toBeNull();
});

it.each(["other identity", "other provider", "explicit", "overlap", "deadline"] as const)(
  "does not return a draft after %s",
  async (reason) => {
    change(box(), typed);
    if (reason === "explicit") await act(async () => { await auth().logout(); });
    else if (reason === "overlap") await act(async () => {
      const cleanupExpired = auth().logout({ expired: true, revoke: false });
      await auth().logout();
      await cleanupExpired;
    });
    else {
      const started = Date.now();
      if (reason === "deadline") vi.spyOn(Date, "now").mockReturnValue(started);
      await expire();
      if (reason === "deadline") {
        vi.mocked(Date.now).mockReturnValue(started + 30 * 60_000);
        fireEvent(window, new Event("pageshow"));
      }
    }
    if (reason === "other identity") api.user = "bob";
    if (reason === "other provider") api.provider = "entra";
    await signIn("token");
    await select();
    expect(box()).toHaveValue("");
    expect(api.posts).toHaveLength(0);
    api.user = "alice";
    api.provider = "local";
    await signIn("token");
    await select();
    expect(box()).toHaveValue("");
  },
);

it.each(["archive", "missing"])("removes only the affected session's text on %s", async (reason) => {
  change(box(), typed);
  await select(two);
  change(box(), sent);
  await expire();
  await signIn();
  await select();
  expect(box()).toHaveValue(typed);
  if (reason === "archive") await act(async () => { await sessions().archiveSession(one); });
  else act(() => { sessions().unbindMissingSession(one); });
  expect(sessions().activeSessionId).toBeNull();
  expect([...useComposerDraftStore.getState().drafts.values()]).toEqual([]);
  expect(persistedDraftTexts()).toEqual([sent]);
  await select(two);
  expect(box()).toHaveValue(sent);
});

it.each([403, 404, 503])("uses the fresh session response to discard denial %i but retain an outage", async (status) => {
  change(box(), typed);
  await expire();
  await signIn();
  api.sessionStatus = status;
  await act(async () => { await sessions().selectSession(one); });
  expect(screen.queryByDisplayValue(typed)).toBeNull();
  api.sessionStatus = 200;
  await select();
  expect(box()).toHaveValue(status === 503 ? typed : "");
});

const promptSlot = { sessionId: one, nodeId: "score", fieldPath: "prompt_template" };
const promptBase = { blobId: "33333333-3333-4333-8333-333333333333", baseSha256: "a".repeat(64), baseText: "initial" };
const yaml = "# exact draft\nsources: {}\n";
function authorN2Draft(kind: "prompt" | "yaml"): void {
  if (kind === "prompt") usePromptDraftStore.getState().edit(promptSlot, promptBase, typed);
  else {
    fireEvent(window, new CustomEvent(OPEN_IMPORT_YAML_MODAL_EVENT));
    change(screen.getByLabelText("Pipeline YAML"), yaml);
  }
}
function expectN2Draft(kind: "prompt" | "yaml", present: boolean): void {
  if (kind === "prompt") expect(usePromptDraftStore.getState().drafts[promptDraftKey(promptSlot)]?.text).toBe(present ? typed : undefined);
  else if (present) expect(screen.getByLabelText("Pipeline YAML")).toHaveValue(yaml);
  else expect(screen.queryByLabelText("Pipeline YAML")).toBeNull();
}

it.each(["prompt", "yaml"] as const)("returns an unsaved %s draft after the session's fresh read without submitting it", async (kind) => {
  authorN2Draft(kind);
  await expire();
  await signIn();
  expectN2Draft(kind, false);
  await select();
  expectN2Draft(kind, true);
  expect(api.posts).toHaveLength(0);
  expect(api.calls).not.toContain(`POST /api/sessions/${one}/state/yaml`);
});

it.each((["prompt", "yaml"] as const).flatMap((kind) =>
  (["other identity", "other provider", "explicit", "overlap", "deadline"] as const).map((reason) => [kind, reason] as const),
))(
  "drops an unsaved %s draft after %s",
  async (kind, reason) => {
    authorN2Draft(kind);
    if (reason === "explicit") await act(async () => { await auth().logout(); });
    else if (reason === "overlap") await act(async () => {
      const expiredCleanup = auth().logout({ expired: true, revoke: false });
      await auth().logout();
      await expiredCleanup;
    });
    else {
      const started = Date.now();
      if (reason === "deadline") vi.spyOn(Date, "now").mockReturnValue(started);
      await expire();
      if (reason === "deadline") {
        vi.mocked(Date.now).mockReturnValue(started + 30 * 60_000);
        fireEvent(window, new Event("pageshow"));
      }
    }
    if (reason === "other identity") api.user = "bob";
    if (reason === "other provider") api.provider = "entra";
    await signIn("token");
    await select();
    expectN2Draft(kind, false);
    expect(api.posts).toHaveLength(0);
    expect(api.calls).not.toContain(`POST /api/sessions/${one}/state/yaml`);
  },
);

const boundIds = { message_edit: two, card_answer: "33333333-3333-4333-8333-333333333333" } as const;
function authorN3Draft(kind: keyof typeof boundIds): void {
  setComposerBoundDraft(kind, one, boundIds[kind], typed);
}
function expectN3Draft(kind: keyof typeof boundIds, present: boolean): void {
  expect(useComposerDraftStore.getState().drafts.get(composerBoundDraftKey(kind, one, boundIds[kind]))?.text)
    .toBe(present ? typed : undefined);
}

it.each(["message_edit", "card_answer"] as const)("releases a bound %s only after the session's fresh read", async (kind) => {
  authorN3Draft(kind);
  await expire();
  await signIn();
  expectN3Draft(kind, false);
  await select();
  expectN3Draft(kind, true);
  expect(api.posts).toHaveLength(0);
});

it.each((["message_edit", "card_answer"] as const).flatMap((kind) =>
  (["other identity", "other provider", "explicit", "overlap", "deadline"] as const).map((reason) => [kind, reason] as const),
))(
  "drops a bound %s after %s",
  async (kind, reason) => {
    authorN3Draft(kind);
    if (reason === "explicit") await act(async () => { await auth().logout(); });
    else if (reason === "overlap") await act(async () => {
      const expiredCleanup = auth().logout({ expired: true, revoke: false });
      await auth().logout();
      await expiredCleanup;
    });
    else {
      const started = Date.now();
      if (reason === "deadline") vi.spyOn(Date, "now").mockReturnValue(started);
      await expire();
      if (reason === "deadline") {
        vi.mocked(Date.now).mockReturnValue(started + 30 * 60_000);
        fireEvent(window, new Event("pageshow"));
      }
    }
    if (reason === "other identity") api.user = "bob";
    if (reason === "other provider") api.provider = "entra";
    await signIn("token");
    await select();
    expectN3Draft(kind, false);
    expect(api.posts).toHaveLength(0);
  },
);

function returnedText(value: string) {
  return screen.getByText((_, element) => element?.textContent === value, { selector: "p" });
}

it.each([401, 200])("keeps a fork edit until the server answers with %i", async (status) => {
  api.showOriginal = true;
  await select();
  fireEvent.click(await screen.findByLabelText("Edit and fork from this message"));
  change(screen.getByLabelText("Edit message"), typed);
  fireEvent.click(screen.getByRole("button", { name: "Fork" }));
  await waitFor(() => expect(api.calls).toContain(`POST /api/sessions/${one}/fork`));
  expectN3Draft("message_edit", true);
  await act(async () => { api.submit.release(status === 401 ? refusal() : json({ session_id: two })); });
  if (status === 401) {
    await waitFor(() => expect(auth().user).toBeNull());
    expect(persistedDraftTexts()).toEqual([typed]);
    await signIn();
    await select();
    expect(await screen.findByLabelText("Edit message")).toHaveValue(typed);
  } else {
    await waitFor(() => expect(sessions().activeSessionId).toBe(two));
    expectN3Draft("message_edit", false);
  }
  expect(api.calls.filter((call) => call === `POST /api/sessions/${one}/fork`)).toHaveLength(1);
});

it("keeps new text while the session loads and returns the earlier drafts separately", async () => {
  change(box(), sent);
  act(() => {
    authorN2Draft("prompt");
    setComposerYamlDraft(one, yaml);
    authorN3Draft("message_edit");
    setComposerBoundDraft("card_answer", one, boundIds.card_answer, "old answer");
  });
  await expire();
  await signIn();
  const read = gate();
  api.hold = read;
  let done!: Promise<void>;
  await act(async () => { done = sessions().selectSession(one); });
  change(box(), typed);
  act(() => {
    usePromptDraftStore.getState().edit(promptSlot, promptBase, "new prompt");
    setComposerYamlDraft(one, "new yaml");
    setComposerBoundDraft("message_edit", one, two, "new edit");
    setComposerBoundDraft("card_answer", one, boundIds.card_answer, "new answer");
  });
  await act(async () => { read.release(json({})); await done; });
  expect(box()).toHaveValue(typed);
  expect(usePromptDraftStore.getState().drafts[promptDraftKey(promptSlot)]?.text).toBe("new prompt");
  const drafts = useComposerDraftStore.getState().drafts;
  expect(drafts.get(JSON.stringify(["yaml", one]))?.text).toBe("new yaml");
  expect(drafts.get(composerBoundDraftKey("message_edit", one, two))?.text).toBe("new edit");
  expect(drafts.get(composerBoundDraftKey("card_answer", one, boundIds.card_answer))?.text).toBe("new answer");
  expect(returnedText(sent)).toBeVisible();
  expect(returnedText(yaml)).toBeVisible();
  expect(returnedText("old answer")).toBeVisible();
  expect(screen.getAllByText((_, element) => element?.textContent === typed, { selector: "p" })).toHaveLength(2);
  expect(api.posts).toHaveLength(0);
});

it("keeps both messages if sign-in expires again during the fresh read", async () => {
  change(box(), sent);
  await expire();
  await signIn();
  const read = gate();
  api.hold = read;
  let done!: Promise<void>;
  await act(async () => { done = sessions().selectSession(one); });
  change(box(), typed);
  await expire();
  api.hold = null;
  await act(async () => { read.release(json({})); await done; });
  await signIn();
  await select();
  expect(box()).toHaveValue(typed);
  expect(returnedText(sent)).toBeVisible();
  expect(api.posts).toHaveLength(0);
});

it("returns wiring instructions only for the same file after a fresh read", async () => {
  const blobs = makeSessionBlobs(one, 2);
  const open = (index: number) => render(<FileWiringPad blob={blobs[index]} blobs={blobs} state={null}
    listComplete disabledReason={null} onConnect={vi.fn()} onClose={vi.fn()} />);
  const first = open(0);
  fireEvent.click(screen.getByLabelText("Ask Composer"));
  change(screen.getByLabelText("What should Composer connect?"), typed);
  await expire();
  first.unmount();
  expect(persistedDraftTexts()).toEqual([typed]);
  await signIn();
  await select();
  const other = open(1);
  fireEvent.click(screen.getByLabelText("Ask Composer"));
  expect(screen.getByLabelText("What should Composer connect?")).toHaveValue("");
  other.unmount();
  open(0);
  expect(screen.getByLabelText("What should Composer connect?")).toHaveValue(typed);
  expect(api.posts).toHaveLength(0);
});

it.each([false, true])("returns a certainly refused send without sending it again; newer draft = %s", async (newer) => {
  await send();
  if (newer) change(box(), typed);
  await act(async () => { api.submit.release(refusal()); });
  await waitFor(() => expect(auth().user).toBeNull());
  expect(api.posts).toHaveLength(1);
  await signIn();
  await select();
  expect(box()).toHaveValue(newer ? typed : sent);
  if (newer) {
    expect(returnedText(sent)).toBeVisible();
    expect(screen.getByText("This text was not sent.")).toBeVisible();
    const copy = screen.getByRole("button", { name: "Copy unsent message" });
    vi.stubGlobal("navigator", { clipboard: undefined });
    fireEvent.click(copy);
    await waitFor(() => expect(copy).toHaveTextContent("Copy failed"));
    fireEvent.click(screen.getByRole("button", { name: "Discard" }));
    expect(screen.queryByText("This text was not sent.")).toBeNull();
    expect(box()).toHaveValue(typed);
  }
  expect(api.posts).toHaveLength(1);
});

it.each(["uncertain replay", "accepted poll", "accepted with Stop", "other GET first"] as const)(
  "keeps one operation identity and observes rather than resending: %s",
  async (kind) => {
    api.loseFirst = kind === "uncertain replay";
    api.accepted = kind === "accepted poll" || kind === "accepted with Stop";
    const body = await send();
    const read = `GET /api/sessions/${one}/operations/${body.operation_id}`;
    const cancel = `${read.replace("GET ", "POST ")}/cancel`;
    if (api.loseFirst) {
      await waitFor(() => expect(api.posts).toHaveLength(2), { timeout: 4500 });
      expect(api.posts[1]).toBe(api.posts[0]);
      await act(async () => { api.submit.release(refusal()); });
    } else if (api.accepted) {
      await waitFor(() => expect(api.calls).toContain(read));
      if (kind === "accepted with Stop") {
        fireEvent.click(screen.getByRole("button", { name: "Stop composing" }));
        await waitFor(() => expect(api.calls).toContain(cancel));
      }
      const poll = api.poll;
      api.poll = gate();
      await act(async () => { poll.release(refusal()); });
    } else {
      await expire();
      await act(async () => { api.submit.release(refusal()); });
    }
    await waitFor(() => expect(auth().user).toBeNull());
    const mark = api.calls.length;
    await signIn();
    await select();
    const saved = findComposerOperationCustody(composerCustodyScope()!, one).foreground;
    expect(saved).toMatchObject({ operationId: body.operation_id, body });
    expect(composerStopRequested(saved!)).toBe(kind === "accepted with Stop");
    await waitFor(() => expect(api.calls.slice(mark)).toContain(read));
    expect(api.posts).toHaveLength(api.loseFirst ? 2 : 1);
  },
);

it("does not let a delayed refusal end a replacement sign-in", async () => {
  await send();
  api.user = "bob";
  await signIn("token");
  await select();
  await act(async () => { api.submit.release(refusal()); });
  expect(auth().user?.user_id).toBe("bob");
  expect(box()).toHaveValue("");
  expect(sessionStorage.getItem(COMPOSER_DRAFT_KEY)).toBeNull();
  expect(api.posts).toHaveLength(1);
});

it.each(["SecurityError", "QuotaExceededError"])("warns before leaving on %s and retains memory without evicting custody", async (name) => {
  const operation = await send();
  change(box(), typed);
  const original = Storage.prototype.setItem;
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(function (this: Storage, key, value) {
    if (this === sessionStorage) throw new DOMException("storage unavailable", name);
    original.call(this, key, value);
  });
  await expire();
  expect(findComposerOperationCustody({ principalId: "alice", authProvider: "local" }, one).foreground?.operationId)
    .toBe(operation.operation_id);
  const warning = screen.getByText(COMPOSER_DRAFT_STORAGE_WARNING);
  expect(warning).toBeVisible();
  expect(warning).toHaveAttribute("role", "alert");
  await signIn();
  await select();
  expect(box()).toHaveValue(typed);
  expect(api.posts).toHaveLength(1);
});
