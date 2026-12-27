// "Edit the list" writes a chat message for the model. The model then writes
// the whole file anew, so the message must say when it carries only a part.
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ChatPanel } from "./ChatPanel";
import { useSessionStore } from "@/stores/sessionStore";
import { useInlineSourceStore } from "@/stores/inlineSourceStore";
import { makeComposition } from "@/test/composerFixtures";
import { resetStore } from "@/test/store-helpers";
import * as api from "@/api/client";
import { createHash } from "node:crypto";

const sendMessage = vi.hoisted(() => vi.fn());
vi.mock("@/hooks/useComposer", () => ({
  useComposer: () => ({ sendMessage, retryMessage: vi.fn(), isComposing: false, error: null }),
}));
vi.mock("@/api/client", async (original) => ({
  ...await original<typeof api>(),
  getBlobMetadata: vi.fn(), downloadBlobContent: vi.fn(), fetchSystemStatus: vi.fn(),
}));

beforeEach(() => {
  vi.resetAllMocks();
  Element.prototype.scrollIntoView = vi.fn();
  resetStore(useSessionStore);
  resetStore(useInlineSourceStore);
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

/** Open the card of a generated file with this text, press "Edit the list" and return the message. */
async function messageForEditing(text: string, sourceNames = ["people"]): Promise<string> {
  const bytes = new TextEncoder().encode(text);
  vi.mocked(api.getBlobMetadata).mockResolvedValue({
    id: "blob-1", session_id: "s", filename: "list.csv", mime_type: "text/csv", size_bytes: bytes.length,
    content_hash: createHash("sha256").update(bytes).digest("hex"),
    created_at: "2026-12-26T00:00:00Z", created_by: "assistant", source_description: null, status: "ready",
    creation_modality: "llm_generated", created_from_message_id: "m", creating_model_identifier: null,
    creating_model_version: null, creating_provider: null, creating_composer_skill_hash: null, creating_arguments_hash: null,
  });
  vi.mocked(api.downloadBlobContent).mockResolvedValue({ data: await new Response(bytes).blob(), filename: "list.csv" });
  useSessionStore.setState({
    activeSessionId: "s", messages: [],
    sessions: [{ id: "s", title: "Test", created_at: "2026-12-26T00:00:00Z", updated_at: "2026-12-26T00:00:00Z" }],
    compositionState: makeComposition(1, {
      sources: Object.fromEntries(sourceNames.map((name) => [name, { plugin: "csv", options: { blob_ref: "blob-1" } }])),
    }),
  });
  render(<ChatPanel />);
  fireEvent.click(await screen.findByRole("button", { name: "Edit the list" }));
  expect(sendMessage).toHaveBeenCalledTimes(1);
  return sendMessage.mock.calls[0][0] as string;
}

const cutMessage = (shown: string, total: string, names = "people") =>
  'I\'d like to edit the inline source "list.csv". ' +
  `Pipeline source names: ${names}. Blob ID: blob-1. ` +
  `Current contents, only the first 1,024 of ${total} characters:\n\n${shown}\n\n` +
  "The rest of the file is not in this message. Read the whole file first: call read_attachment for this blob. " +
  "If it refuses because the answer would be too large, call get_blob_content from the start and go on with " +
  "next_offset_chars until truncated is false. " +
  "Then make the changes I describe in my next message, save the result as a new file and connect it to " +
  "each source named above in place of the old file. Leave the old file as it is. " +
  "Keep everything that I do not ask you to change. " +
  "If neither tool gives you the whole file, tell me so and change nothing.";

it("sends a file of 1,024 characters whole, with the text as before", async () => {
  const text = `name\n${"x".repeat(1019)}`;
  expect(await messageForEditing(text)).toBe(
    'I\'d like to edit the inline source "list.csv". ' +
    "Pipeline source names: people. Blob ID: blob-1. " +
    `Current contents:\n\n${text}\n\n` +
    "Please update it per the changes I describe in my next message.",
  );
});

it("says that a file of 1,025 characters is cut, and how to read all of it", async () => {
  const text = `name\n${"x".repeat(1020)}`;
  expect(await messageForEditing(text)).toBe(cutMessage(text.slice(0, 1024), "1,025"));
});

it("names every source that reads a cut file", async () => {
  const text = `name\n${"x".repeat(1020)}`;
  expect(await messageForEditing(text, ["people", "staff"])).toBe(cutMessage(text.slice(0, 1024), "1,025", "people, staff"));
});

it("counts whole characters, and never sends half of one", async () => {
  const shown = `name\n${"x".repeat(1018)}\u{1F600}`;
  expect(await messageForEditing(`${shown}\u{1F600}\u{1F600}`)).toBe(cutMessage(shown, "1,026"));
});

it("does not call a file cut whose 1,024 characters take more than 1,024 units", async () => {
  const text = `name\n${"\u{1F600}".repeat(1019)}`;
  const message = await messageForEditing(text);
  expect(message).toContain(`Current contents:\n\n${text}\n\n`);
  expect(message).not.toContain("read_attachment");
});
