import { makeSessionBlobs } from "@/test/blobListRouteDouble";
import { resetStore } from "@/test/store-helpers";
import { useAuthStore } from "@/stores/authStore";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useBlobStore } from "@/stores/blobStore";
import { useSessionStore } from "@/stores/sessionStore";
import { authenticateComposerCustody, purgeComposerCustody } from "@/stores/composerOperationCustody";
import { signThisPageIn } from "@/test/signedInPage";
import { makeComposition } from "@/test/composerFixtures";
import { ChatPanel } from "@/components/chat/ChatPanel";
import { ChatInput } from "@/components/chat/ChatInput";
import { BlobManager } from "@/components/blobs/BlobManager";
import { ImportYamlPromptBindings } from "@/components/sidebar/ImportYamlPromptBindings";
import { blobLabel, blobTime } from "@/lib/blobIdentity";
import type { BlobMetadata } from "@/types/api";

const files: BlobMetadata[] = makeSessionBlobs(crypto.randomUUID(), 2).map(file => ({
  ...file, filename: "data.csv", mime_type: "text/csv", created_by: "user",
  created_at: "2026-11-01T00:00:00Z",
}));
const [first, second] = files;
const sid = second.session_id;
beforeEach(() => {
  Element.prototype.scrollIntoView = vi.fn();
  useSessionStore.getState().reset();
  useBlobStore.getState().reset();
  vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
  useSessionStore.setState({activeSessionId: sid, compositionStateLoaded: true,
    compositionState: {...makeComposition(1), id: crypto.randomUUID(), session_id: sid},
    sessions: [{id: sid, title: "Files", created_at: first.created_at, updated_at: first.created_at}]});
  useBlobStore.setState({blobs: files, activeSessionId: sid, listCurrent: true,
    fileManagerOpen: true, loadBlobs: vi.fn().mockResolvedValue(undefined)});
});
afterEach(() => {
  cleanup();
  purgeComposerCustody();
  localStorage.removeItem("auth_token");
  resetStore(useAuthStore);
  resetStore(useSessionStore);
  resetStore(useBlobStore);
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function row(file: BlobMetadata) {
  const element = document.querySelector<HTMLElement>(`[role="group"][data-blob-id="${file.id}"]`);
  expect(element).toBeVisible();
  return element!;
}
function useSecond() {
  fireEvent.click(within(row(second)).getByRole("button", {name: /Use .*as input/i}));
}
it("control: hands the chosen object to the caller", () => {
  const use = vi.fn();
  render(<BlobManager onUseAsInput={use} />);
  useSecond();
  expect(use).toHaveBeenCalledWith(second);
});
it("posts the selected UUID in this session's message", async () => {
  authenticateComposerCustody({principalId:"p",authProvider:"local"});
  signThisPageIn("t");
  const bodies: string[] = [];
  vi.stubGlobal("fetch", vi.fn((url: string | Request, options?: RequestInit) => {
    const path = new URL(url instanceof Request ? url.url : url, location.href).pathname;
    if (path === `/api/sessions/${sid}/messages` && options?.method === "POST" && typeof options.body === "string")
      bodies.push(options.body);
    return new Promise(() => {});
  }));
  render(<ChatPanel />);
  useSecond();
  await waitFor(() => expect(bodies).toHaveLength(1));

  const { content } = JSON.parse(bodies[0]);
  expect(content).toContain(second.filename);
  expect(content).not.toContain(first.id);
  expect(content).toContain(second.id);
  expect(content).toContain(second.created_at);
});
it("distinguishes tied files in the visible and accessible row labels", () => {
  render(<BlobManager onUseAsInput={vi.fn()} />);
  for (const file of files) {
    expect(row(file)).toHaveTextContent(file.id);
    expect(row(file)).toHaveTextContent(blobTime(file));
    expect(row(file)).toHaveAccessibleName(new RegExp(file.id));
    for (const button of within(row(file)).getAllByRole("button")) {
      expect(button).toHaveAccessibleName(new RegExp(file.id));
    }
  }
  expect(row(second)).not.toHaveAccessibleName(row(first).getAttribute("aria-label")!);
});
it("says no more than is needed to tell the files apart", () => {
  const later = {...first, id: crypto.randomUUID(), created_at: "2026-11-02T00:00:00Z"};
  const tied = {...second, id: crypto.randomUUID()};
  expect(blobLabel(second, [second])).toBe(second.filename);
  expect(blobLabel(second, [second, later])).toBe(`${second.filename} · ${blobTime(second)}`);
  expect(blobLabel(second, [second, tied])).toBe(`${second.filename} · ${blobTime(second)} · ${second.id.slice(0, 8)}`);
  expect(blobLabel(second, [first, second])).toContain(second.id);
  // A file that the list doesn't hold never takes the name of one it does.
  expect(blobLabel(second, [later])).not.toBe(second.filename);
});

it("distinguishes the delete confirmations", async () => {
  const texts = [];
  for (const file of files) {
    const view = render(<BlobManager onUseAsInput={vi.fn()} />);
    fireEvent.click(within(row(file)).getByRole("button", {name:/Delete .*data\.csv/i}));
    const dialog = await waitFor(() => screen.queryByRole("alertdialog") ?? screen.getByRole("dialog"));
    texts.push(dialog.textContent);
    view.unmount();
  }
  expect(texts[0]).not.toEqual(texts[1]);
});
it("keeps the id next to the upload in the draft", async () => {
  useBlobStore.setState({uploadBlob: vi.fn().mockResolvedValue(second)});
  render(<ChatInput onSend={vi.fn()} disabled={false} inputRef={{current:document.createElement("textarea")}} />);
  fireEvent.change(document.querySelector('input[type="file"]')!, {target:{files:[new File(["id\n0001\n"], "data.csv", {type:"text/csv"})]}});
  const input = screen.getByLabelText(/message input/i) as HTMLTextAreaElement;
  await waitFor(() => expect(input.value).toContain(second.filename));
  expect(input.value).not.toContain(first.id);
  expect(input.value).toContain(second.id);
  expect(input.value).toContain(second.created_at);
});
it("keeps import choices distinct while preserving id selection", () => {
  const onAnswer = vi.fn();
  render(<ImportYamlPromptBindings files={files} steps={[{step:"step",prompts:[{step:"step",role:"system",field_path:"prompt",name:"prompt",has_common_prompt:false,needed:true}]}]}
    answers={{}} disabled={false} uploadStatus={null} uploadError={null}
    onAnswer={onAnswer} onUseCommonForRest={vi.fn()} onAddFiles={vi.fn()} onMatchByName={vi.fn()}/>);
  const choices = screen.getAllByRole("option", {name:/data\.csv/});
  fireEvent.change(screen.getByRole("combobox"), {target:{value:second.id}});
  expect(onAnswer).toHaveBeenCalledWith("prompt", second.id);
  expect(choices).toHaveLength(2);
  expect(choices[0].textContent).not.toEqual(choices[1].textContent);
});

it("keeps a late upload in its original draft after switching sessions", async () => {
  let finish!: (b: BlobMetadata) => void;
  const pending = new Promise<BlobMetadata>(resolve => { finish = resolve; });
  const upload = vi.fn(() => pending);
  useBlobStore.setState({uploadBlob: upload, fileManagerOpen: false});
  render(<ChatPanel />);
  const draft = () => (screen.getByLabelText(/message input/i) as HTMLTextAreaElement).value;
  const input = document.querySelector<HTMLInputElement>('input[type="file"]')!;
  fireEvent.change(input, {target:{files:[new File(["id\n0001\n"], "data.csv", {type:"text/csv"})]}});
  expect(upload).toHaveBeenCalledTimes(1);
  act(() => useSessionStore.setState({activeSessionId:crypto.randomUUID()}));
  await act(async () => { finish(second); await pending; });
  expect(draft()).not.toContain(second.filename);
  act(() => useSessionStore.setState({activeSessionId:sid}));
  await waitFor(() => expect(draft()).toContain(second.filename));
  expect(draft()).toContain(second.id);
  expect(draft()).toContain(second.created_at);
  expect(draft()).not.toContain(first.id);
});
it("keeps the file list usable when one file has an unreadable date", () => {
  const damaged = {...second, created_at: "not a date"};
  useBlobStore.setState({blobs: [first, damaged]});
  render(<BlobManager onUseAsInput={vi.fn()} />);
  expect(row(first)).toHaveAccessibleName(`data.csv · ${blobTime(first)}`);
  expect(row(damaged)).toHaveAccessibleName("data.csv · not a date");
});
