// ============================================================================
// ChatInput — listener-stabilisation regression coverage.
//
// Pins the contract that the PREFILL_CHAT_INPUT_EVENT listener must (a) be
// registered exactly once for the lifetime of the component (not re-registered
// on every parent re-render in controlled mode), and (b) always resolve to the
// latest setText / onChange handler — i.e. the ref-trampoline pattern at
// ChatInput.tsx:51-52 is load-bearing.  A behavioural test that only fired one
// event would still pass if a future refactor reverted to closing over setText
// directly; this test fires the event AFTER a parent re-render to catch that.
// ============================================================================

import { readFileSync } from "node:fs";

import { useRef, useState, type RefObject } from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, act, waitFor, fireEvent } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ChatInput } from "./ChatInput";
import { fetchSystemStatus } from "@/api/client";
import {
  ACKNOWLEDGEMENT_ACCEPT_LABEL,
  ACKNOWLEDGEMENT_AMEND_LABEL,
  ACKNOWLEDGEMENT_APPROVE_LABEL,
  ACKNOWLEDGEMENT_VIEW_PROMPT_LABEL,
} from "./acknowledgementLabels";
import { useSessionStore } from "@/stores/sessionStore";
import { useBlobStore } from "@/stores/blobStore";
import { useInterpretationEventsStore } from "@/stores/interpretationEventsStore";
import { MESSAGE_TOO_LONG } from "@/lib/messageLength";
import { resetStore } from "@/test/store-helpers";
import { PREFILL_CHAT_INPUT_EVENT } from "@/components/catalog/PluginCard";
import type { ChatMessage, CompositionState } from "@/types";
import type { BlobMetadata } from "@/types/api";
import type { InterpretationEvent } from "@/types/interpretation";
import { compositionStateAuthorityFields } from "@/test/composerFixtures";

describe("ChatInput — controlled-mode prefill listener", () => {
  beforeEach(() => {
    resetStore(useSessionStore);
    useSessionStore.setState({ compositionStateLoaded: true });
    resetStore(useBlobStore);
    resetStore(useInterpretationEventsStore);
  });

  function ControlledHarness() {
    const [value, setValue] = useState("");
    const [renderTick, setRenderTick] = useState(0);
    const inputRef = useRef<HTMLTextAreaElement>(
      null,
    ) as RefObject<HTMLTextAreaElement>;
    // CRITICAL: onChange closes over `renderTick`.  This is the discriminator
    // that turns the ref-trampoline test from a tautology into a real test.
    // - With the trampoline, setTextRef.current points at the LATEST onChange,
    //   which captures the LATEST renderTick.  After 3 rerenders, prefill
    //   writes "${detail}:3".
    // - Without the trampoline, the listener closes over the FIRST onChange,
    //   which captures renderTick=0.  Prefill writes "${detail}:0".
    // The suffix asymmetry is what proves the trampoline is load-bearing.
    return (
      <div>
        <button
          type="button"
          data-testid="force-rerender"
          onClick={() => setRenderTick((n) => n + 1)}
        >
          rerender {renderTick}
        </button>
        <ChatInput
          onSend={vi.fn()}
          disabled={false}
          inputRef={inputRef}
          value={value}
          onChange={(next) => setValue(`${next}:${renderTick}`)}
        />
      </div>
    );
  }

  it("populates the textarea when PREFILL_CHAT_INPUT_EVENT fires", async () => {
    render(<ControlledHarness />);

    const textarea = screen.getByLabelText(/message input/i) as HTMLTextAreaElement;
    expect(textarea.value).toBe("");

    act(() => {
      window.dispatchEvent(
        new CustomEvent(PREFILL_CHAT_INPUT_EVENT, {
          detail: "Add csv as the source",
        }),
      );
    });

    // renderTick=0 at this point — harness writes "${detail}:0".
    expect(textarea.value).toBe("Add csv as the source:0");
  });

  it("uses the LATEST setText after parent re-renders (ref-trampoline must be load-bearing)", async () => {
    // Regression: a previous bug closed over setText directly in the effect.
    // In controlled mode, setText identity changes on every parent render.
    // Without the ref trampoline (ChatInput.tsx:51-52), the listener would
    // hold a stale closure pointing to the FIRST onChange — which captures
    // renderTick=0.  After 3 rerenders, prefill should write "${detail}:3"
    // (latest tick) if the trampoline works.  If the listener has stale
    // closure, it writes "${detail}:0" and this test fails.
    const user = userEvent.setup();
    render(<ControlledHarness />);

    await user.click(screen.getByTestId("force-rerender"));
    await user.click(screen.getByTestId("force-rerender"));
    await user.click(screen.getByTestId("force-rerender"));

    act(() => {
      window.dispatchEvent(
        new CustomEvent(PREFILL_CHAT_INPUT_EVENT, { detail: "after rerenders" }),
      );
    });

    const textarea = screen.getByLabelText(/message input/i) as HTMLTextAreaElement;
    // With the trampoline: latest onChange ran, captured renderTick=3.
    // Without the trampoline: stale onChange ran, captured renderTick=0.
    expect(textarea.value).toBe("after rerenders:3");
  });

  it("registers the listener exactly once across re-renders", async () => {
    // Verify the [] dep array on the prefill effect: addEventListener must
    // not fire on every render.  We spy on window.addEventListener and count
    // PREFILL_CHAT_INPUT_EVENT registrations.
    const addSpy = vi.spyOn(window, "addEventListener");
    const user = userEvent.setup();
    render(<ControlledHarness />);

    const initial = addSpy.mock.calls.filter(
      ([type]) => type === PREFILL_CHAT_INPUT_EVENT,
    ).length;
    expect(initial).toBe(1);

    await user.click(screen.getByTestId("force-rerender"));
    await user.click(screen.getByTestId("force-rerender"));

    const after = addSpy.mock.calls.filter(
      ([type]) => type === PREFILL_CHAT_INPUT_EVENT,
    ).length;
    expect(after).toBe(1);

    addSpy.mockRestore();
  });

  it("throws TypeError on non-string event detail (three-tier trust model: internal contract violations crash)", () => {
    // WHATWG DOM spec: event listener errors do NOT propagate through
    // dispatchEvent — the caller continues; the error is reported via
    // window.onerror / 'error' event.  Capture that report to prove the
    // crash actually fires and is loud (DevTools-visible) rather than
    // silently caught.
    const errorEvents: ErrorEvent[] = [];
    const errorListener = (e: ErrorEvent) => {
      errorEvents.push(e);
      e.preventDefault(); // suppress jsdom's "unhandled error" stderr noise
    };
    window.addEventListener("error", errorListener);

    render(<ControlledHarness />);

    // Dispatch the malformed event — listener throws synchronously.
    window.dispatchEvent(
      new CustomEvent(PREFILL_CHAT_INPUT_EVENT, {
        detail: { not: "a string" } as unknown as string,
      }),
    );

    // The TypeError must have been reported as an unhandled error.
    expect(errorEvents).toHaveLength(1);
    expect(errorEvents[0].error).toBeInstanceOf(TypeError);
    expect(errorEvents[0].error.message).toContain("PREFILL_CHAT_INPUT_EVENT");

    const textarea = screen.getByLabelText(/message input/i) as HTMLTextAreaElement;
    // No silent state mutation: the bogus value must not have been written.
    expect(textarea.value).toBe("");

    window.removeEventListener("error", errorListener);
  });
});


describe("ChatInput empty-state placeholder", () => {
  const DATA_PRIMING =
    "Describe your pipeline, paste a URL, or type a few rows of data to start...";
  const STANDARD = "Describe the pipeline you want to build...";

  function StandaloneHarness(props: { placeholder?: string }) {
    const inputRef = useRef<HTMLTextAreaElement>(
      null,
    ) as RefObject<HTMLTextAreaElement>;
    return (
      <ChatInput
        onSend={vi.fn()}
        disabled={false}
        inputRef={inputRef}
        placeholder={props.placeholder}
      />
    );
  }

  function makeMessage(overrides: Partial<ChatMessage> = {}): ChatMessage {
    return {
      id: overrides.id ?? "m1",
      session_id: overrides.session_id ?? "s1",
      role: overrides.role ?? "user",
      content: overrides.content ?? "hello",
      tool_calls: overrides.tool_calls ?? null,
      created_at: overrides.created_at ?? "2026-05-18T00:00:00Z",
      ...overrides,
    };
  }

  function makeCompositionState(version: number): CompositionState {
    return {
      id: "comp-1",
      ...compositionStateAuthorityFields,
      version,
      sources: {},
      nodes: [],
      edges: [],
      outputs: [],
      metadata: {} as CompositionState["metadata"],
    };
  }

  beforeEach(() => {
    resetStore(useSessionStore);
    useSessionStore.setState({ compositionStateLoaded: true });
    resetStore(useBlobStore);
    resetStore(useInterpretationEventsStore);
  });

  it("shows the data-priming placeholder when the session has no messages and no composition state", () => {
    // arrange: fresh store — messages=[], compositionState=null (version=0)
    render(<StandaloneHarness />);

    const textarea = screen.getByLabelText(/message input/i) as HTMLTextAreaElement;
    expect(textarea.placeholder).toBe(DATA_PRIMING);
  });

  it("reverts to the standard placeholder once the user has sent a message", () => {
    useSessionStore.setState({ messages: [makeMessage({ role: "user" })] });

    render(<StandaloneHarness />);

    const textarea = screen.getByLabelText(/message input/i) as HTMLTextAreaElement;
    expect(textarea.placeholder).toBe(STANDARD);
  });

  it("reverts to the standard placeholder once a composition state exists", () => {
    useSessionStore.setState({ compositionState: makeCompositionState(1) });

    render(<StandaloneHarness />);

    const textarea = screen.getByLabelText(/message input/i) as HTMLTextAreaElement;
    expect(textarea.placeholder).toBe(STANDARD);
  });

  it("respects an explicit `placeholder` prop override even in empty state", () => {
    render(<StandaloneHarness placeholder="custom" />);

    const textarea = screen.getByLabelText(/message input/i) as HTMLTextAreaElement;
    expect(textarea.placeholder).toBe("custom");
  });
});

describe("ChatInput composing cancel", () => {
  beforeEach(() => {
    resetStore(useSessionStore);
    useSessionStore.setState({ compositionStateLoaded: true });
    resetStore(useBlobStore);
    resetStore(useInterpretationEventsStore);
  });

  it("shows a stop button while composing and calls onCancel", async () => {
    const user = userEvent.setup();
    const inputRef = { current: null } as RefObject<HTMLTextAreaElement>;
    const onCancel = vi.fn();

    render(
      <ChatInput
        onSend={vi.fn()}
        disabled={true}
        onCancel={onCancel}
        inputRef={inputRef}
      />,
    );

    await user.click(screen.getByRole("button", { name: "Stop composing" }));

    expect(onCancel).toHaveBeenCalledOnce();
  });
});

describe("ChatInput upload identity", () => {
  beforeEach(() => {
    resetStore(useSessionStore);
    useSessionStore.setState({ compositionStateLoaded: true });
    resetStore(useBlobStore);
    resetStore(useInterpretationEventsStore);
  });

  it("appends a successful upload to the ordinary composer draft", async () => {
    const sessionId = "00000000-0000-4000-8000-000000000811";
    const uploaded = {
      id: "00000000-0000-4000-8000-000000000812",
      session_id: sessionId,
      filename: "intended.csv",
      mime_type: "text/csv",
      size_bytes: 12,
      content_hash: "f".repeat(64),
      created_at: "2026-07-26T09:00:00Z",
      created_by: "user" as const,
      source_description: null,
      status: "ready" as const,
      creation_modality: "verbatim" as const,
      created_from_message_id: null,
      creating_model_identifier: null,
      creating_model_version: null,
      creating_provider: null,
      creating_composer_skill_hash: null,
      creating_arguments_hash: null,
    };
    useSessionStore.setState({ activeSessionId: sessionId });
    useBlobStore.setState({ uploadBlob: vi.fn().mockResolvedValue(uploaded) });
    render(
      <ChatInput
        onSend={vi.fn()}
        disabled={false}
        inputRef={{ current: null } as RefObject<HTMLTextAreaElement>}
      />,
    );
    const fileInput = document.querySelector<HTMLInputElement>('input[type="file"]');
    expect(fileInput).not.toBeNull();

    await userEvent.upload(fileInput!, new File(["id\n1\n"], "intended.csv", { type: "text/csv" }));

    const draft = await waitFor(() => {
      const value = (screen.getByLabelText(/message input/i) as HTMLTextAreaElement).value;
      expect(value).toContain('I\'ve uploaded "intended.csv"');
      return value;
    });
    expect(draft).toContain('I\'ve uploaded "intended.csv"');
    expect(draft).toContain("pipeline input, reference table, or LLM prompt");
  });

  it("does not publish or append a completion rejected by its owner fence", async () => {
    let resolveUpload: (blob: BlobMetadata) => void = () => undefined;
    const uploadPromise = new Promise<BlobMetadata>((resolve) => {
      resolveUpload = resolve;
    });
    const sessionId = "00000000-0000-4000-8000-000000000821";
    const uploaded: BlobMetadata = {
      id: "00000000-0000-4000-8000-000000000822",
      session_id: sessionId,
      filename: "stale.csv",
      mime_type: "text/csv",
      size_bytes: 12,
      content_hash: "f".repeat(64),
      created_at: "2026-07-26T09:00:00Z",
      created_by: "user",
      source_description: null,
      status: "ready",
      creation_modality: "verbatim",
      created_from_message_id: null,
      creating_model_identifier: null,
      creating_model_version: null,
      creating_provider: null,
      creating_composer_skill_hash: null,
      creating_arguments_hash: null,
    };
    const onBlobUploadCompleted = vi.fn().mockReturnValue(false);
    useSessionStore.setState({ activeSessionId: sessionId });
    useBlobStore.setState({ uploadBlob: vi.fn().mockReturnValue(uploadPromise) });

    function ControlledUploadHarness() {
      const [value, setValue] = useState("");
      return (
        <ChatInput
          onSend={vi.fn()}
          disabled={false}
          inputRef={{ current: null } as RefObject<HTMLTextAreaElement>}
          value={value}
          onChange={setValue}
          onBlobUploadCompleted={onBlobUploadCompleted}
        />
      );
    }

    render(<ControlledUploadHarness />);
    const fileInput = document.querySelector<HTMLInputElement>('input[type="file"]');
    expect(fileInput).not.toBeNull();
    await userEvent.upload(
      fileInput!,
      new File(["id\n1\n"], "stale.csv", { type: "text/csv" }),
    );

    await act(async () => {
      resolveUpload(uploaded);
      await uploadPromise;
    });
    await waitFor(() => expect(onBlobUploadCompleted).toHaveBeenCalledOnce());
    expect(screen.getByLabelText(/message input/i)).toHaveValue("");
  });

  it("does not show a late upload failure rejected by its owner fence", async () => {
    let rejectUpload: (reason?: unknown) => void = () => undefined;
    const uploadPromise = new Promise<BlobMetadata>((_resolve, reject) => {
      rejectUpload = reject;
    });
    const sessionId = "00000000-0000-4000-8000-000000000831";
    const onBlobUploadRejected = vi.fn().mockReturnValue(false);
    useSessionStore.setState({ activeSessionId: sessionId });
    useBlobStore.setState({ uploadBlob: vi.fn().mockReturnValue(uploadPromise) });

    render(
      <ChatInput
        onSend={vi.fn()}
        disabled={false}
        inputRef={{ current: null } as RefObject<HTMLTextAreaElement>}
        onBlobUploadRejected={onBlobUploadRejected}
      />,
    );
    const fileInput = document.querySelector<HTMLInputElement>(
      'input[type="file"]',
    );
    expect(fileInput).not.toBeNull();
    await userEvent.upload(
      fileInput!,
      new File(["id\n1\n"], "stale.csv", { type: "text/csv" }),
    );

    await act(async () => {
      rejectUpload(new Error("late upload failure"));
    });
    await waitFor(() => expect(onBlobUploadRejected).toHaveBeenCalledOnce());
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it.each([
    [900 * 1024 ** 3, "900.0 GB"],
    [2 * 1024 ** 2, "2.0 MB"],
    [1024 ** 2 + 1, "1,048,577 bytes"],
  ])("rejects %i bytes before sending", async (size, shown) => {
    // reset() clears the file list but leaves actions installed by other tests.
    useBlobStore.setState({ uploadBlob: useBlobStore.getInitialState().uploadBlob });
    const request = vi.spyOn(globalThis, "fetch").mockImplementation(async () => Response.json({ max_upload_bytes: 1024 ** 2 }));
    try {
      await fetchSystemStatus();
      request.mockClear();
      request.mockImplementation(async () => Response.json({ error: "Request body too large (max 10 MB)" }, { status: 413 }));
      useSessionStore.setState({ activeSessionId: "session-current" });
      render(<ChatInput onSend={vi.fn()} disabled={false} inputRef={{ current: null }} />);
      const input = document.querySelector<HTMLInputElement>('input[type="file"]')!;
      const file = new File(["a"], "big.csv", { type: "text/csv" });
      Object.defineProperty(file, "size", { configurable: true, value: size });
      await userEvent.upload(input, file);
      const alert = await screen.findByRole("alert");
      expect([request.mock.calls.length, alert.textContent]).toEqual([0, `This file is ${shown}. Choose a file of 1.0 MB or less.`]);
      Object.defineProperty(file, "size", { value: 1024 ** 2 });
      await userEvent.upload(input, file);
      await waitFor(() => expect(request).toHaveBeenCalledTimes(1));
    } finally { request.mockRestore(); }
  });

  it.each(["A run is active in this session. Wait for it to finish or stop it, then try again.",
    "Composer is busy in this session. Wait for the turn or edit to finish, then try again."])("keeps the draft and file on refusal: %s", async (detail) => {
    const upload = vi.fn().mockRejectedValueOnce({status: 409, detail}).mockResolvedValue({ filename: "keep.csv" });
    useSessionStore.setState({ activeSessionId: "session-current" });
    useBlobStore.setState({ uploadBlob: upload });
    render(<ChatInput onSend={vi.fn()} disabled={false} inputRef={{ current: null }} />);
    const input = screen.getByRole("textbox");
    fireEvent.change(input, { target: { value: "keep draft" } });
    const file = new File(["x"], "keep.csv", {type: "text/csv"});
    await userEvent.upload(document.querySelector<HTMLInputElement>('input[type="file"]')!, file);
    expect(await screen.findByRole("alert")).toHaveTextContent(detail);
    expect(input).toHaveValue("keep draft");
    await userEvent.click(screen.getByRole("button", {name: /Retry keep.csv/}));
    expect(upload.mock.calls[1][1]).toBe(file);
    await waitFor(() => expect((input as HTMLTextAreaElement).value).toContain("keep.csv"));
  });

  it("shows a current upload failure accepted by its owner fence", async () => {
    const uploadError = new Error("current upload failure");
    const onBlobUploadRejected = vi.fn().mockReturnValue(true);
    useSessionStore.setState({ activeSessionId: "session-current" });
    useBlobStore.setState({ uploadBlob: vi.fn().mockRejectedValue(uploadError) });

    render(
      <ChatInput
        onSend={vi.fn()}
        disabled={false}
        inputRef={{ current: null } as RefObject<HTMLTextAreaElement>}
        onBlobUploadRejected={onBlobUploadRejected}
      />,
    );
    const fileInput = document.querySelector<HTMLInputElement>(
      'input[type="file"]',
    );
    expect(fileInput).not.toBeNull();
    await userEvent.upload(
      fileInput!,
      new File(["id\n1\n"], "current.csv", { type: "text/csv" }),
    );

    await waitFor(() => expect(onBlobUploadRejected).toHaveBeenCalledOnce());
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Upload failed. Please try again.",
    );
    expect(screen.queryByText(/file manager/i)).not.toBeInTheDocument();
  });

  it.each([
    [{ status: 422, detail: "Filename cannot be blank" }, "Filename cannot be blank", false],
    [{ status: 408 }, "The upload timed out.", true],
    [{ status: 503, detail: "Service Unavailable" }, "Uploads are busy.", true],
    [{ status: 503 }, "Uploads are busy.", true],
    [{ status: 503, detail: "Storage accounting is unavailable." }, "Storage accounting is unavailable.", true],
    [{ status: 403, detail: "Upload refused." }, "Upload refused.", false],
    [new TypeError("Failed to fetch"), "Check your connection", true],
    [{ status: 415, detail: "Unsupported Media Type" }, "Unsupported file type. Please use CSV, JSON, JSONL, or plain text.", false],
    [{ status: 413, detail: "Payload Too Large" }, "File exceeds the maximum upload size.", false],
    [{ status: 413, error_type: "storage_quota_exceeded" }, "Storage quota reached.", true],
  ])("shows the upload refusal reason beside the chat upload control (%o)", async (refusal, reason, retry) => {
    useSessionStore.setState({ activeSessionId: "session-current" });
    useBlobStore.setState({ uploadBlob: vi.fn().mockRejectedValue(refusal) });

    render(
      <ChatInput
        onSend={vi.fn()}
        disabled={false}
        inputRef={{ current: null } as RefObject<HTMLTextAreaElement>}
      />,
    );
    const fileInput = document.querySelector<HTMLInputElement>(
      'input[type="file"]',
    );
    expect(fileInput).not.toBeNull();
    await userEvent.upload(
      fileInput!,
      new File(["id\n1\n"], "current.csv", { type: "text/csv" }),
    );

    expect(await screen.findByRole("alert")).toHaveTextContent(reason);
    expect(screen.queryByRole("button", { name: "Retry current.csv" }) !== null).toBe(retry);
  });

  it("shows an upload in progress beside the input until it settles", async () => {
    let finishUpload: (reason: unknown) => void = () => undefined;
    useSessionStore.setState({ activeSessionId: "session-current" });
    useBlobStore.setState({
      uploadBlob: vi.fn().mockReturnValue(new Promise<BlobMetadata>((_resolve, reject) => { finishUpload = reject; })),
    });

    render(
      <ChatInput
        onSend={vi.fn()}
        disabled={false}
        inputRef={{ current: null } as RefObject<HTMLTextAreaElement>}
      />,
    );
    const fileInput = document.querySelector<HTMLInputElement>(
      'input[type="file"]',
    );
    expect(fileInput).not.toBeNull();
    await userEvent.upload(
      fileInput!,
      new File(["id\n1\n"], "slow.csv", { type: "text/csv" }),
    );

    expect(screen.getByRole("status")).toHaveTextContent("Uploading slow.csv…");
    expect(screen.getByText("The AI assistant may read some or all of your files to help you build the pipeline.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Upload file" })).toHaveAccessibleDescription("Upload file. The AI assistant may read some or all of your files to help you build the pipeline.");
    expect(screen.getByRole("button", { name: "Upload file" })).toBeDisabled();
    await act(async () => { finishUpload({ status: 503, detail: "unavailable" }); });
    expect(screen.queryByText("Uploading slow.csv…")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Upload file" })).toBeEnabled();
  });
});

describe("ChatInput message length", () => {
  beforeEach(() => {
    resetStore(useSessionStore);
    useSessionStore.setState({ compositionStateLoaded: true });
    resetStore(useBlobStore);
    resetStore(useInterpretationEventsStore);
  });

  function open(onSend = vi.fn()) {
    const inputRef = { current: null } as RefObject<HTMLTextAreaElement>;
    render(<ChatInput onSend={onSend} disabled={false} inputRef={inputRef} />);
    const input = screen.getByLabelText<HTMLTextAreaElement>(/message input/i);
    const write = (value: string) => fireEvent.change(input, { target: { value } });
    return { onSend, input, write, send: screen.getByRole("button", { name: "Send message" }) };
  }

  it("shows no count for an ordinary message", () => {
    const { write } = open();
    write("x".repeat(8_999));
    expect(screen.queryByText(/of 10,000 characters/)).toBeNull();
  });

  it("sends a message at the limit and counts an emoji as one character", () => {
    const { onSend, input, write, send } = open();
    const message = `  ${"\u{1F600}".repeat(9_996)}\n\n`;
    write(message);
    expect(screen.getByText("10,000 of 10,000 characters")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(input).toHaveAccessibleDescription(/10,000 of 10,000 characters/);
    fireEvent.click(send);
    expect(onSend).toHaveBeenCalledWith(message);
  });

  it("keeps the whole of a longer text and says why it cannot be sent", () => {
    const { onSend, input, write, send } = open();
    const text = `  ${"x".repeat(9_997)}\n\n`;
    write(text);
    expect(input).not.toHaveAttribute("maxlength");
    expect(input.value).toBe(text);
    expect(screen.getByText("10,001 of 10,000 characters")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(MESSAGE_TOO_LONG);
    expect(send).toBeDisabled();
    fireEvent.keyDown(input, { key: "Enter" });
    expect(onSend).not.toHaveBeenCalled();
    expect(input.value).toBe(text);
  });
});

describe("ChatInput mobile density CSS", () => {
  const chatCss = readFileSync("src/components/chat/chat.css", "utf8");

  it("bounds textarea growth against the desktop dynamic viewport", () => {
    expect(chatCss).toMatch(
      /\.chat-input-textarea\s*\{[^}]*max-height:\s*min\(28dvh, 240px\);[^}]*overflow-y:\s*auto;/s,
    );
  });

  // chat.css has more than one `@media (max-width: 760px)` block (this
  // composer-density block among them). A plain indexOf lands on whichever comes first in
  // the file — not necessarily the composer-density block these tests mean
  // to pin — and then over-reads to the next top-level comment, which
  // happens to swallow the intended block too, so the assertions passed by
  // accident (elspeth-05d5caa717). Bound each candidate block to its OWN
  // closing brace (mirrors Layout.test.tsx's regex idiom: nested rules
  // close on an indented `}`, the media block itself closes on an
  // unindented `\n}`) and disambiguate among same-breakpoint blocks by a
  // selector marker unique to the one under test.
  function mediaBlock(maxWidth: number, marker: string): string {
    const pattern = new RegExp(
      `@media \\(max-width: ${maxWidth}px\\)\\s*\\{([\\s\\S]*?)\\n\\}`,
      "g",
    );
    for (const match of chatCss.matchAll(pattern)) {
      if (match[1].includes(marker)) {
        return match[1];
      }
    }
    throw new Error(
      `No max-width ${maxWidth}px media block in chat.css contains "${marker}"`,
    );
  }

  it("compacts the composer chrome on phones without shrinking the textarea out of view", () => {
    const block = mediaBlock(760, ".chat-input-textarea");

    expect(block).toContain(".chat-input {");
    expect(block).toContain("padding: var(--space-xs) var(--space-sm)");
    expect(block).toContain("min-height: 54px");
    expect(block).toContain("max-height: 28vh");
    expect(block).toContain(".chat-input-icon-btn");
    expect(block).toContain("min-width: 44px");
    expect(block).toContain("min-height: var(--size-control)");
    expect(block).toContain(".chat-input-send-btn");
  });

  it("gives composer controls overflow-safe labels on narrow screens", () => {
    const block = mediaBlock(760, ".chat-input-textarea");

    expect(block).toContain("min-width: 0");
    expect(block).toContain("overflow-wrap: anywhere");
  });
});

// ============================================================================
// ChatInput — pending-interpretation placeholder cue (Phase 5b Task 8).
//
// When an InterpretationReviewTurn widget is awaiting the user's decision and
// the underlying interpretation event has a non-null `user_term`, the
// chat-input placeholder briefly cues the user toward the widget above.
// Auto-baked rows (interpretation_source = auto_interpreted_*) have
// user_term=null and MUST NOT trigger the cue — they have no term to echo.
// The cue sits between the explicit `placeholder` prop (still wins) and
// the empty-state / standard placeholders (both lose to the cue when present).
// ============================================================================

describe("ChatInput pending-interpretation placeholder cue", () => {
  const EMPTY_STATE =
    "Describe your pipeline, paste a URL, or type a few rows of data to start...";
  const ACTIVE_SESSION_ID = "sess-1";

  function StandaloneHarness(props: { placeholder?: string }) {
    const inputRef = useRef<HTMLTextAreaElement>(
      null,
    ) as RefObject<HTMLTextAreaElement>;
    return (
      <ChatInput
        onSend={vi.fn()}
        disabled={false}
        inputRef={inputRef}
        placeholder={props.placeholder}
      />
    );
  }

  function makePendingEvent(
    overrides: Partial<InterpretationEvent> = {},
  ): InterpretationEvent {
    // Spread overrides last so explicit `null` (e.g. user_term=null for
    // auto-baked rows) overrides the defaults.  `??` short-circuits on
    // null/undefined and would silently drop intentional null overrides
    // — spread semantics keep them.
    const defaults: InterpretationEvent = {
      id: "evt-1",
      session_id: ACTIVE_SESSION_ID,
      composition_state_id: "state-1",
      affected_node_id: "node-1",
      tool_call_id: "tool-1",
      user_term: "cool",
      kind: "vague_term",
      llm_draft: "interesting and engaging",
      accepted_value: null,
      choice: "pending",
      created_at: "2026-05-18T00:00:00Z",
      resolved_at: null,
      actor: "user:owner:u-1",
      interpretation_source: "user_approved",
      model_identifier: "anthropic/claude-opus-4-7",
      model_version: "20260518",
      provider: "anthropic",
      composer_skill_hash: "deadbeef",
      arguments_hash: null,
      hash_domain_version: null,
      runtime_model_identifier_at_resolve: null,
      runtime_model_version_at_resolve: null,
    approved_prompt_artifact_hash: null,
    };
    return { ...defaults, ...overrides };
  }

  beforeEach(() => {
    resetStore(useSessionStore);
    useSessionStore.setState({ compositionStateLoaded: true });
    resetStore(useBlobStore);
    resetStore(useInterpretationEventsStore);
  });

  it("shows the interpretation-review cue when a pending event with a user_term exists for the active session", () => {
    // arrange: active session + one pending event with user_term="cool"
    useSessionStore.setState({ activeSessionId: ACTIVE_SESSION_ID });
    const event = makePendingEvent({ user_term: "cool" });
    useInterpretationEventsStore.setState({
      pendingBySession: { [ACTIVE_SESSION_ID]: { [event.id]: event } },
    });

    render(<StandaloneHarness />);

    const textarea = screen.getByLabelText(/message input/i) as HTMLTextAreaElement;
    expect(textarea.placeholder).toBe(
      'Reviewing your interpretation of "cool" — pick Acknowledge or Change… on the review card to continue.',
    );
  });

  it("names the card's exact button labels in the cue (anti-drift, elspeth-0a9f77dd75)", () => {
    // Truth test via the shared constants: the cue must name the buttons the
    // card actually renders, and the retired inline-review vocabulary must
    // not resurface.
    useSessionStore.setState({ activeSessionId: ACTIVE_SESSION_ID });
    const event = makePendingEvent({ user_term: "cool" });
    useInterpretationEventsStore.setState({
      pendingBySession: { [ACTIVE_SESSION_ID]: { [event.id]: event } },
    });

    render(<StandaloneHarness />);

    const textarea = screen.getByLabelText(/message input/i) as HTMLTextAreaElement;
    expect(textarea.placeholder).toContain(ACKNOWLEDGEMENT_ACCEPT_LABEL);
    expect(textarea.placeholder).toContain(ACKNOWLEDGEMENT_AMEND_LABEL);
    expect(textarea.placeholder).not.toContain("Use mine");
    expect(textarea.placeholder).not.toContain("Change it");
  });

  it("prompt-template cue names View prompt then Approve, never the vague-term buttons (kind-aware, ux-review 2026-08-13)", () => {
    // Prompt-template cards render "View prompt" + "Approve" — neither
    // "Acknowledge" nor "Change…" exists on them, so the cue must not name
    // absent controls.  The machine-facing user_term
    // ("llm_prompt_template:<node id>") is deliberately not echoed.
    useSessionStore.setState({ activeSessionId: ACTIVE_SESSION_ID });
    const event = makePendingEvent({
      kind: "llm_prompt_template",
      user_term: "llm_prompt_template:node-1",
      llm_draft: "Summarise {{ row.body }} for an auditor.",
    });
    useInterpretationEventsStore.setState({
      pendingBySession: { [ACTIVE_SESSION_ID]: { [event.id]: event } },
    });

    render(<StandaloneHarness />);

    const textarea = screen.getByLabelText(/message input/i) as HTMLTextAreaElement;
    expect(textarea.placeholder).toBe(
      "Reviewing an LLM-drafted prompt — pick " +
        `${ACKNOWLEDGEMENT_VIEW_PROMPT_LABEL}, then ` +
        `${ACKNOWLEDGEMENT_APPROVE_LABEL} on the review card to continue.`,
    );
    expect(textarea.placeholder).not.toContain(ACKNOWLEDGEMENT_ACCEPT_LABEL);
    expect(textarea.placeholder).not.toContain(ACKNOWLEDGEMENT_AMEND_LABEL);
    expect(textarea.placeholder).not.toContain("llm_prompt_template:node-1");
  });

  it("drops the Change… half for kinds without the amend affordance (kind-aware, ux-review 2026-08-13)", () => {
    // supportsAmendment gates "Change…" to vague_term / legacy-null cards;
    // a model-choice card renders Acknowledge alone, so the cue must too.
    useSessionStore.setState({ activeSessionId: ACTIVE_SESSION_ID });
    const event = makePendingEvent({
      kind: "llm_model_choice",
      user_term: "a good model",
      llm_draft: "anthropic/claude-sonnet-4.6",
    });
    useInterpretationEventsStore.setState({
      pendingBySession: { [ACTIVE_SESSION_ID]: { [event.id]: event } },
    });

    render(<StandaloneHarness />);

    const textarea = screen.getByLabelText(/message input/i) as HTMLTextAreaElement;
    // The NOUN is kind-branched too (ux-review 2026-08-13): an
    // llm_model_choice is the composer's pick, not "your interpretation".
    expect(textarea.placeholder).toBe(
      "Reviewing the model the composer picked — pick " +
        `${ACKNOWLEDGEMENT_ACCEPT_LABEL} on the review card to continue.`,
    );
    expect(textarea.placeholder).not.toContain(ACKNOWLEDGEMENT_AMEND_LABEL);
  });

  // ── Per-kind subject noun (ux-review 2026-08-13) ─────────────────────────
  //
  // The fallback branch used to call EVERY kind "your interpretation of X".
  // That is a category error, not a loose synonym: a pipeline_decision, an
  // llm_model_choice and an invented_source are things the COMPOSER chose,
  // and telling an operator they are their own interpretation reassigns
  // authorship at the moment they are asked to attest.  Only vague_term /
  // legacy-null echo the term, because only there is the term the user's.
  it.each([
    [
      "pipeline_decision" as const,
      "Reviewing a decision the composer made",
    ],
    [
      "invented_source" as const,
      "Reviewing source data the composer invented",
    ],
  ])("names %s as the composer's choice, not the user's interpretation", (
    kind,
    expectedSubject,
  ) => {
    useSessionStore.setState({ activeSessionId: ACTIVE_SESSION_ID });
    const event = makePendingEvent({ kind, user_term: "the fast path" });
    useInterpretationEventsStore.setState({
      pendingBySession: { [ACTIVE_SESSION_ID]: { [event.id]: event } },
    });

    render(<StandaloneHarness />);

    const textarea = screen.getByLabelText(/message input/i) as HTMLTextAreaElement;
    expect(textarea.placeholder).toBe(
      `${expectedSubject} — pick ${ACKNOWLEDGEMENT_ACCEPT_LABEL} ` +
        "on the review card to continue.",
    );
    // The authorship claim is the whole point of the fix.
    expect(textarea.placeholder).not.toContain("your interpretation");
  });

  // ── Set-aware cue (ux-review 2026-08-13) ─────────────────────────────────
  //
  // The selector used to return on the FIRST pending event carrying a
  // user_term and speak in the singular, so a mixed pending set named
  // controls some visible cards do not render — the elspeth-0a9f77dd75
  // defect surviving in this sibling surface.  subscriptions.ts already
  // solved it; both callers now share characterisePendingControls.
  it("names no control and pluralises when the pending set is mixed", () => {
    useSessionStore.setState({ activeSessionId: ACTIVE_SESSION_ID });
    // A prompt review plus a term review from the same turn — routine.
    const promptEvent = makePendingEvent({
      id: "evt-prompt",
      kind: "llm_prompt_template",
      user_term: "llm_prompt_template:node-1",
    });
    const termEvent = makePendingEvent({ id: "evt-term", user_term: "cool" });
    useInterpretationEventsStore.setState({
      pendingBySession: {
        [ACTIVE_SESSION_ID]: {
          [promptEvent.id]: promptEvent,
          [termEvent.id]: termEvent,
        },
      },
    });

    render(<StandaloneHarness />);

    const textarea = screen.getByLabelText(/message input/i) as HTMLTextAreaElement;
    expect(textarea.placeholder).toBe(
      "Reviewing 2 composer choices — use the buttons on the review cards " +
        "to continue.",
    );
    // No single control name is true of both cards, so name none of them.
    for (const label of [
      ACKNOWLEDGEMENT_ACCEPT_LABEL,
      ACKNOWLEDGEMENT_AMEND_LABEL,
      ACKNOWLEDGEMENT_APPROVE_LABEL,
      ACKNOWLEDGEMENT_VIEW_PROMPT_LABEL,
    ]) {
      expect(textarea.placeholder).not.toContain(label);
    }
  });

  it("keeps naming the shared controls when every pending card is the same kind", () => {
    // The mixed-set fallback must not swallow the case it does NOT apply to:
    // two prompt cards still render View prompt + Approve on each.
    useSessionStore.setState({ activeSessionId: ACTIVE_SESSION_ID });
    const first = makePendingEvent({
      id: "evt-a",
      kind: "llm_prompt_template",
      user_term: "llm_prompt_template:node-1",
    });
    const second = makePendingEvent({
      id: "evt-b",
      kind: "llm_prompt_template",
      user_term: "llm_prompt_template:node-2",
    });
    useInterpretationEventsStore.setState({
      pendingBySession: {
        [ACTIVE_SESSION_ID]: { [first.id]: first, [second.id]: second },
      },
    });

    render(<StandaloneHarness />);

    const textarea = screen.getByLabelText(/message input/i) as HTMLTextAreaElement;
    expect(textarea.placeholder).toBe(
      "Reviewing 2 LLM-drafted prompts — pick " +
        `${ACKNOWLEDGEMENT_VIEW_PROMPT_LABEL}, then ` +
        `${ACKNOWLEDGEMENT_APPROVE_LABEL} on each review card to continue.`,
    );
  });

  it("does not show the cue when the pending event has user_term=null (auto-baked row)", () => {
    // Auto-baked rows (auto_interpreted_opt_out / no_surfaces) have no term
    // to echo.  Cue falls through to the empty-state placeholder.
    useSessionStore.setState({ activeSessionId: ACTIVE_SESSION_ID });
    const event = makePendingEvent({
      user_term: null,
      kind: null,
      interpretation_source: "auto_interpreted_opt_out",
      model_identifier: null,
      model_version: null,
      provider: null,
    });
    useInterpretationEventsStore.setState({
      pendingBySession: { [ACTIVE_SESSION_ID]: { [event.id]: event } },
    });

    render(<StandaloneHarness />);

    const textarea = screen.getByLabelText(/message input/i) as HTMLTextAreaElement;
    expect(textarea.placeholder).toBe(EMPTY_STATE);
  });

  it("does not show the cue when there is no active session", () => {
    // Pending events keyed under a different session must not leak through
    // when activeSessionId is null.
    const event = makePendingEvent({ user_term: "cool" });
    useInterpretationEventsStore.setState({
      pendingBySession: { [ACTIVE_SESSION_ID]: { [event.id]: event } },
    });

    render(<StandaloneHarness />);

    const textarea = screen.getByLabelText(/message input/i) as HTMLTextAreaElement;
    expect(textarea.placeholder).toBe(EMPTY_STATE);
  });

  it("respects an explicit `placeholder` prop override even when a pending cue would otherwise fire", () => {
    useSessionStore.setState({ activeSessionId: ACTIVE_SESSION_ID });
    const event = makePendingEvent({ user_term: "cool" });
    useInterpretationEventsStore.setState({
      pendingBySession: { [ACTIVE_SESSION_ID]: { [event.id]: event } },
    });

    render(<StandaloneHarness placeholder="step-specific nudge" />);

    const textarea = screen.getByLabelText(/message input/i) as HTMLTextAreaElement;
    expect(textarea.placeholder).toBe("step-specific nudge");
  });
});


describe("ChatInput — compose timeout readiness gate (bootstrap race)", () => {
  beforeEach(() => {
    resetStore(useSessionStore);
    useSessionStore.setState({ compositionStateLoaded: true });
    resetStore(useBlobStore);
    resetStore(useInterpretationEventsStore);
  });

  function renderInput(onSend: (c: string) => void) {
    const inputRef = { current: null } as RefObject<HTMLTextAreaElement>;
    render(<ChatInput onSend={onSend} disabled={false} inputRef={inputRef} />);
  }

  it("gates Send behind a visible loading reason until session state is ready", async () => {
    // A session has not loaded its authoritative base yet. Explain the
    // disabled action while preserving the draft text.
    useSessionStore.setState({ compositionStateLoaded: false });
    const onSend = vi.fn();
    renderInput(onSend);
    const user = userEvent.setup();
    await user.type(screen.getByLabelText(/message input/i), "build a pipeline");

    expect(screen.getByLabelText(/send message/i)).toBeDisabled();
    expect(
      screen.getByText(/loading this session/i),
    ).toBeInTheDocument();

    await user.keyboard("{Enter}");
    expect(onSend).not.toHaveBeenCalled();
  });

  it("enables Send once authoritative session state has loaded", async () => {
    useSessionStore.setState({ compositionStateLoaded: true });
    const onSend = vi.fn();
    renderInput(onSend);
    const user = userEvent.setup();
    await user.type(screen.getByLabelText(/message input/i), "build a pipeline");

    expect(screen.getByLabelText(/send message/i)).toBeEnabled();
    expect(screen.queryByText(/loading this session/i)).toBeNull();

    await user.keyboard("{Enter}");
    expect(onSend).toHaveBeenCalledWith("build a pipeline");
  });

  it.each([
    ["isComposing", { isComposing: true }],
    ["keyCode 229", { keyCode: 229 }],
  ])("does not send on an Enter that confirms an input-method candidate (%s)", async (_label, composing) => {
    const onSend = vi.fn();
    renderInput(onSend);
    const textarea = screen.getByLabelText(/message input/i);
    await userEvent.setup().type(textarea, "build a pipeline");

    fireEvent.keyDown(textarea, { key: "Enter", ...composing });

    expect(onSend).not.toHaveBeenCalled();
    expect(textarea).toHaveValue("build a pipeline");
    fireEvent.keyDown(textarea, { key: "Enter" });
    expect(onSend).toHaveBeenCalledWith("build a pipeline");
  });

  it("keeps session loading visible until authoritative hydration finishes", () => {
    useSessionStore.setState({ compositionStateLoaded: false });
    renderInput(vi.fn());

    expect(
      screen.getByText(/loading this session/i),
    ).toBeInTheDocument();
    expect(screen.getByLabelText(/send message/i)).toBeDisabled();
  });

  it("blocks sending while the current graph needs recovery", () => {
    useSessionStore.setState({ compositionStateLoaded: true, unavailableCompositionHead: {
      sessionId: "session-1", state_id: "44444444-4444-4444-8444-444444444444", version: 1, revert_target: "empty",
    } });
    const onSend = vi.fn();
    renderInput(onSend);
    const input = screen.getByRole("textbox", { name: "Message input" });
    expect(input).toHaveAccessibleDescription(/recover draft/i);
    fireEvent.change(input, { target: { value: "Keep this text" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(screen.getByRole("button", { name: "Send message" })).toBeDisabled();
    expect(onSend).not.toHaveBeenCalled();
    expect(input).toHaveValue("Keep this text");
  });

  it("disables composition with the inconsistent reason instead of the loading status", () => {
    const message = "This session contains inconsistent records. Start a new session to continue.";
    useSessionStore.setState({ compositionStateLoaded: false, inconsistentConversation: message });
    const onSend = vi.fn();
    renderInput(onSend);

    const input = screen.getByRole("textbox", { name: "Message input" });
    expect(input).toBeDisabled();
    expect(input).toHaveAccessibleDescription(message);
    expect(screen.getByRole("button", { name: "Send message" })).toBeDisabled();
    expect(screen.queryByText(/loading this session/i)).toBeNull();
    fireEvent.keyDown(input, { key: "Enter" });
    expect(onSend).not.toHaveBeenCalled();
  });
});

describe("ChatInput — rare-action overflow (elspeth-8fa71e6d15)", () => {
  // The file-manager toggle and secrets entry fold behind one "More"
  // trigger so the textarea keeps a usable width in the 360px authoring
  // column. Upload stays persistent — it is the core "give the composer
  // your data" action.
  beforeEach(() => {
    resetStore(useSessionStore);
    useSessionStore.setState({ compositionStateLoaded: true });
    resetStore(useBlobStore);
    resetStore(useInterpretationEventsStore);
  });

  function renderInput(overrides?: {
    onToggleBlobManager?: () => void;
    onOpenSecrets?: () => void;
  }) {
    const inputRef = { current: null } as RefObject<HTMLTextAreaElement>;
    return render(
      <ChatInput
        onSend={() => undefined}
        disabled={false}
        inputRef={inputRef}
        onToggleBlobManager={overrides?.onToggleBlobManager}
        onOpenSecrets={overrides?.onOpenSecrets}
      />,
    );
  }

  it("keeps only Upload persistent — folder and key live behind More", () => {
    renderInput({
      onToggleBlobManager: vi.fn(),
      onOpenSecrets: vi.fn(),
    });
    expect(screen.getByLabelText(/upload file/i)).toBeInTheDocument();
    expect(screen.getByLabelText(/more actions/i)).toBeInTheDocument();
    // Closed menu: neither rare action renders as a top-level row button.
    expect(
      screen.queryByLabelText(/show file manager|hide file manager/i),
    ).toBeNull();
    expect(screen.queryByRole("button", { name: /API keys & secrets/i })).toBeNull();
  });

  it("opens the menu, dispatches each action, and closes on selection", async () => {
    const onToggleBlobManager = vi.fn();
    const onOpenSecrets = vi.fn();
    renderInput({ onToggleBlobManager, onOpenSecrets });

    const trigger = screen.getByLabelText(/more actions/i);
    expect(trigger).toHaveAttribute("aria-expanded", "false");

    await userEvent.click(trigger);
    expect(trigger).toHaveAttribute("aria-expanded", "true");
    await userEvent.click(screen.getByLabelText(/show file manager/i));
    expect(onToggleBlobManager).toHaveBeenCalledTimes(1);
    // Selection closes the menu.
    expect(screen.queryByLabelText(/show file manager/i)).toBeNull();

    await userEvent.click(trigger);
    await userEvent.click(screen.getByRole("button", { name: /API keys & secrets/i }));
    expect(onOpenSecrets).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("button", { name: /API keys & secrets/i })).toBeNull();
  });

  it("closes on Escape without dispatching", async () => {
    const onToggleBlobManager = vi.fn();
    renderInput({ onToggleBlobManager, onOpenSecrets: vi.fn() });

    await userEvent.click(screen.getByLabelText(/more actions/i));
    await userEvent.keyboard("{Escape}");
    expect(screen.queryByLabelText(/show file manager/i)).toBeNull();
    expect(onToggleBlobManager).not.toHaveBeenCalled();
  });

  it("renders no More trigger when both rare actions are absent", () => {
    renderInput();
    expect(screen.queryByLabelText(/more actions/i)).toBeNull();
  });

  it("pins the narrow-pane wrap mechanics in chat.css (container query, break, floor)", () => {
    // The wrap rule keys off the PANE's width (container query), not the
    // viewport — 360px is the shipped default pane width at 1280-1535px
    // viewports, which no viewport media query can see. The min-width floor
    // is the backstop that makes a wrap-rule regression visible.
    const css = readFileSync("src/components/chat/chat.css", "utf8");
    expect(css).toMatch(/\.chat-input\s*\{[^}]*container-type:\s*inline-size/s);
    const textareaRule = css.match(/\.chat-input-textarea\s*\{([^}]*)\}/s)?.[1];
    expect(textareaRule).toMatch(/min-width:\s*160px/);
    const containerBlock = css.match(
      /@container \(max-width: 429px\)\s*\{([\s\S]*?)\n\}/,
    )?.[1];
    expect(containerBlock).toBeDefined();
    expect(containerBlock).toMatch(
      /\.chat-input-row-break\s*\{[^}]*flex-basis:\s*100%/s,
    );
    expect(containerBlock).toMatch(
      /\.chat-input-upload-btn,\s*\.chat-input-more\s*\{[^}]*order:\s*2/s,
    );
  });
});

// ============================================================================
// ChatInput — placeholder legibility and the overflow glyph.
// ============================================================================

describe("ChatInput placeholder legibility (elspeth-244b8ba932)", () => {
  beforeEach(() => {
    resetStore(useSessionStore);
    useSessionStore.setState({ compositionStateLoaded: true });
    resetStore(useBlobStore);
    resetStore(useInterpretationEventsStore);
  });

  function renderInput() {
    const inputRef = { current: null } as RefObject<HTMLTextAreaElement>;
    return render(
      <ChatInput
        onSend={() => undefined}
        disabled={false}
        inputRef={inputRef}
        onChange={() => undefined}
      />,
    );
  }

  it("gives the editable composer four rows", () => {
    renderInput();
    expect(screen.getByLabelText(/message input/i)).toHaveAttribute("rows", "4");
  });

  // The growth ceiling pinned above ("bounds textarea growth against the
  // desktop dynamic viewport") is NOT dead code and must not be "cleaned up"
  // on the grounds that nothing autosizes into it: `resize: vertical` is what
  // reaches it, and the ceiling is what bounds the box the user drags.
  it("keeps the user-drag affordance the growth ceiling exists to bound", () => {
    const css = readFileSync("src/components/chat/chat.css", "utf8");
    const rule = css.match(/\.chat-input-textarea\s*\{([^}]*)\}/s)?.[1];
    expect(rule).toMatch(/resize:\s*vertical/);
  });
});

describe("ChatInput keyboard hint in the composition row (elspeth-1b7227936c)", () => {
  beforeEach(() => {
    resetStore(useSessionStore);
    useSessionStore.setState({ compositionStateLoaded: true });
    resetStore(useBlobStore);
    resetStore(useInterpretationEventsStore);
  });

  it("renders the hint as the row's last child, still wired to the textarea", () => {
    const inputRef = { current: null } as RefObject<HTMLTextAreaElement>;
    render(
      <ChatInput onSend={() => undefined} disabled={false} inputRef={inputRef} />,
    );
    const textarea = screen.getByLabelText(/message input/i);
    const hint = screen.getByText(/shift\+enter for new line/i);
    // The relocation must not sever the description linkage.
    expect(textarea.getAttribute("aria-describedby")).toBe(hint.id);
    // Only as a flex CHILD of the row can flex-basis/order place the hint —
    // its own full-width line at ordinary pane widths, the wrapped Upload
    // row's dead gutter under the narrow-pane container query. As a row
    // SIBLING (the old arrangement) both rules are inert.
    const row = textarea.closest(".chat-input-row");
    expect(row).not.toBeNull();
    expect(hint.parentElement).toBe(row);
    expect(row!.lastElementChild).toBe(hint);
  });


  it("seats the hint above the buttons inside the textarea's height at ordinary pane widths", () => {
    // Operator request 2026-08-16: the composer region ends flush with the
    // textarea. The hint used to be a full-width flex line of its own BELOW
    // the controls — one text row of region height under the box. Now it is
    // positioned inside the row, right-aligned above the buttons, and the
    // row is the textarea's height. The three parts have to agree: the row
    // is the containing block, the hint is positioned against its bottom by
    // one control height, and the row carries a floor so a user-shortened
    // textarea cannot let the hint escape the row's top.
    //
    // Anchored to the line start: the base rules are unindented, while the
    // container-query `.chat-input-row .chat-input-hint` rule also ends in
    // this class name and must not be the one inspected here.
    const css = readFileSync("src/components/chat/chat.css", "utf8");
    const rowRule = css.match(/\n\.chat-input-row\s*\{([^}]*)\}/s)?.[1];
    expect(rowRule).toMatch(/position:\s*relative/);
    expect(rowRule).toMatch(/min-height:\s*calc\([^;]*var\(--size-control\)/s);
    const hintRule = css.match(/\n\.chat-input-hint\s*\{([^}]*)\}/s)?.[1];
    expect(hintRule).toMatch(/position:\s*absolute/);
    // The row is the composer well (padding --space-sm): Send sits inside
    // that padding, so the hint takes the same inset to share Send's right
    // edge (pinned as a rendered fact by expectComposerInputGeometry).
    expect(hintRule).toMatch(/right:\s*var\(--space-sm\)/);
    expect(hintRule).toMatch(/bottom:\s*calc\(var\(--size-control\)/);
    // Still carries its own-line basis for the regimes that put it back in
    // flow (below); inert while positioned.
    expect(hintRule).toMatch(/flex-basis:\s*100%/);
  });

  it("puts the hint back in flow wherever the buttons already take a second line", () => {
    // Two regimes: the narrow-pane container query (the hint fills the wrapped
    // attachment row's gutter) and the ≤760px viewport regime (the buttons
    // are on their own line and the positioned placement would land on the
    // textarea's bottom-right corner). Each must reset BOTH halves — the
    // hint's position and the row's floor — or the row would keep a 74px
    // floor for a hint that no longer needs it.
    const css = readFileSync("src/components/chat/chat.css", "utf8");
    const container = css.match(
      /@container \(max-width: 429px\)\s*\{([\s\S]*?)\n\}/,
    )?.[1];
    expect(container).toMatch(
      /\.chat-input-row \.chat-input-hint\s*\{[^}]*position:\s*static/s,
    );
    expect(container).toMatch(/\.chat-input-row\s*\{[^}]*min-height:\s*0/s);
    const blocks = Array.from(
      css.matchAll(/@media \(max-width: 760px\)\s*\{([\s\S]*?)\n\}/g),
      (m) => m[1],
    );
    const composerBlock = blocks.find((b) => b.includes(".chat-input-textarea"));
    expect(composerBlock).toMatch(
      /\.chat-input-row \.chat-input-hint\s*\{[^}]*position:\s*static/s,
    );
    expect(composerBlock).toMatch(/\.chat-input-row\s*\{[^}]*min-height:\s*0/s);
  });

  it("sends the hint onto the wrapped attachment row's own flex line", () => {
    // The hint fills what was ~344px of dead gutter beside a lone 44px
    // Upload button, so it must join the SAME order group the attachment
    // buttons are wrapped with — equality with the buttons' order, not a
    // pinned number.
    const css = readFileSync("src/components/chat/chat.css", "utf8");
    const container = css.match(
      /@container \(max-width: 429px\)\s*\{([\s\S]*?)\n\}/,
    )?.[1];
    expect(container).toBeDefined();
    const buttonsOrder = container!.match(
      /\.chat-input-upload-btn,\s*\.chat-input-more\s*\{[^}]*order:\s*(\d+)/s,
    )?.[1];
    const hintRule = container!.match(
      /\.chat-input-row \.chat-input-hint\s*\{([^}]*)\}/s,
    )?.[1];
    expect(hintRule).toBeDefined();
    expect(hintRule!.match(/order:\s*(\d+)/)?.[1]).toBe(buttonsOrder);
    // Auto basis + grow is what lets it FILL the gutter instead of forcing
    // yet another line.
    expect(hintRule).toMatch(/flex:\s*1 1 auto/);
  });

  it("pays the wrapped row's inter-line gap exactly once", () => {
    // The forced .chat-input-row-break is a zero-height flex LINE of its
    // own, so a plain row-gap is paid on BOTH sides of it — the declared 8px
    // rendered as 16px. The constraint: inside the container block the row's
    // row-gap is zero, and every item ordered onto the attachment row
    // carries ONE base-gap margin — the same token the row's own gap uses.
    const css = readFileSync("src/components/chat/chat.css", "utf8");
    const container = css.match(
      /@container \(max-width: 429px\)\s*\{([\s\S]*?)\n\}/,
    )?.[1];
    expect(container).toMatch(/\.chat-input-row\s*\{[^}]*row-gap:\s*0/s);
    const baseGap = css
      .match(/\.chat-input-row\s*\{[^}]*?[^-]gap:\s*([^;]+);/s)?.[1]
      ?.trim();
    expect(baseGap).toBeDefined();
    const margins = Array.from(
      container!.matchAll(/margin-top:\s*([^;]+);/g),
      (m) => m[1].trim(),
    );
    // One declaration for the attachment buttons, one for the hint.
    expect(margins.length).toBeGreaterThanOrEqual(2);
    for (const margin of margins) {
      expect(margin, "attachment-row margin must equal the row's own gap").toBe(
        baseGap,
      );
    }
  });

  it("keeps the ≤760px regime's own gap from stacking with those margins", () => {
    // The phone regime restores its own row gap (its `gap` shorthand wins
    // the container block by source order), so the single-paid-gap margins
    // must come off there or the two mechanisms stack to gap+8.
    const css = readFileSync("src/components/chat/chat.css", "utf8");
    const blocks = Array.from(
      css.matchAll(/@media \(max-width: 760px\)\s*\{([\s\S]*?)\n\}/g),
      (m) => m[1],
    );
    const composerBlock = blocks.find((b) => b.includes(".chat-input-textarea"));
    expect(composerBlock).toBeDefined();
    expect(composerBlock).toMatch(
      /\.chat-input-upload-btn,\s*\.chat-input-more\s*\{[^}]*margin-top:\s*0/s,
    );
    expect(composerBlock).toMatch(
      /\.chat-input-row \.chat-input-hint\s*\{[^}]*margin-top:\s*0/s,
    );
  });
});

describe("chat-input controls consume the motion tokens (elspeth-616a236fc3)", () => {
  it("eases every input-row control from the shared token, never a raw duration", () => {
    // The same hover gesture snapped on these three controls while every
    // .btn eased at 100ms — and a raw literal, even a numerically identical
    // one, is invisible to any future motion-scale change.
    const css = readFileSync("src/components/chat/chat.css", "utf8");
    for (const selector of [
      ".chat-input-icon-btn",
      ".chat-input-cancel-btn",
      ".chat-input-send-btn",
    ]) {
      // `\n` anchor: the base rule is unindented; the same class names also
      // appear indented inside the reduced-motion enumeration, whose
      // `transition: none` must not satisfy this check.
      const start = css.indexOf(`\n${selector} {`);
      expect(start, `${selector} base rule must exist`).toBeGreaterThan(-1);
      const base = css.slice(start);
      const rule = base.slice(0, base.indexOf("}"));
      const transition = rule.match(/transition:([^;]+);/s)?.[1];
      expect(transition, `${selector} must declare a transition`).toBeDefined();
      expect(transition).toContain("var(--transition-");
      expect(
        /\d+(\.\d+)?m?s\b/.test(transition!),
        `${selector} transition must not carry a raw duration: ${transition}`,
      ).toBe(false);
    }
  });
});

describe("ChatInput overflow glyph (elspeth-b720e0b932)", () => {
  beforeEach(() => {
    resetStore(useSessionStore);
    useSessionStore.setState({ compositionStateLoaded: true });
    resetStore(useBlobStore);
    resetStore(useInterpretationEventsStore);
  });

  function renderInput() {
    const inputRef = { current: null } as RefObject<HTMLTextAreaElement>;
    return render(
      <ChatInput
        onSend={() => undefined}
        disabled={false}
        inputRef={inputRef}
        onToggleBlobManager={() => undefined}
        onOpenSecrets={() => undefined}
      />,
    );
  }

  // The "…" trigger used to be three ZERO-LENGTH path segments
  // ("M5 12h.01M12 12h.01M19 12h.01") relying on `stroke-linecap: round` to
  // become dots. At 20px on a 24-unit viewBox that cap is 1.5px, which cannot
  // rasterise round and carries roughly an order of magnitude less ink than
  // the Upload glyph in the identically-sized button beside it — so the
  // control read as disabled. Explicit filled circles are the fix.
  it("draws the overflow trigger as filled circles, not zero-length strokes", () => {
    renderInput();
    const svg = screen
      .getByLabelText(/more actions/i)
      .querySelector("svg.chat-input-icon");
    expect(svg).not.toBeNull();

    const circles = Array.from(svg!.querySelectorAll("circle"));
    expect(circles).toHaveLength(3);
    for (const circle of circles) {
      // A presentation attribute ON the circle beats the `fill: none` it would
      // otherwise INHERIT from .chat-input-icon, and currentColor keeps the
      // glyph tracking --color-text in both themes.
      expect(circle.getAttribute("fill")).toBe("currentColor");
      expect(Number(circle.getAttribute("r"))).toBeGreaterThan(0);
    }
    // Distinct centres — three dots, not one drawn three times.
    expect(new Set(circles.map((c) => c.getAttribute("cx"))).size).toBe(3);

    // No stroked path survives on this glyph, so the zero-length-segment
    // idiom cannot creep back in beside the circles.
    expect(svg!.querySelector("path")).toBeNull();
  });

  it("leaves the sibling Upload glyph a stroked path", () => {
    renderInput();
    const svg = screen
      .getByLabelText(/upload file/i)
      .querySelector("svg.chat-input-icon");
    expect(svg!.querySelectorAll("path")).toHaveLength(1);
    expect(svg!.querySelectorAll("circle")).toHaveLength(0);
  });

  it("keeps the round-cap stroke settings the other glyphs in the family rely on", () => {
    const css = readFileSync("src/components/chat/chat.css", "utf8");
    const rule = css.match(/\.chat-input-icon\s*\{([^}]*)\}/s)?.[1];
    expect(rule).toMatch(/stroke:\s*currentColor/);
    expect(rule).toMatch(/fill:\s*none/);
  });
});

describe("ChatInput composer well CSS (ARGOnite Task 8)", () => {
  const css = readFileSync("src/components/chat/chat.css", "utf8");
  const rule = (selector: string): string => {
    const escaped = selector.replace(/[.:()-]/g, "\\$&");
    return css.match(new RegExp(`\\n${escaped}\\s*\\{([^}]*)\\}`, "s"))?.[1] ?? "";
  };

  it("makes the row a recessed card well", () => {
    const row = rule(".chat-input-row");
    expect(row).toMatch(/border-radius:\s*var\(--radius-card\)/);
    expect(row).toMatch(/background-color:\s*var\(--color-surface-input\)/);
    expect(row).toMatch(/box-shadow:\s*var\(--shadow-track\)/);
    expect(row).toMatch(/border:\s*1px solid var\(--color-input-border\)/);
  });

  it("strips the textarea's own border and background", () => {
    const textarea = rule(".chat-input-textarea");
    expect(textarea).toMatch(/border:\s*none/);
    expect(textarea).toMatch(/background-color:\s*transparent/);
  });

  it("moves the keyboard focus indication onto the well", () => {
    expect(css).toMatch(
      /\.chat-input-row:has\(\.chat-input-textarea:focus-visible\)\s*\{[^}]*outline:\s*2px solid var\(--color-focus-ring\)/s,
    );
    // Buttons inside the well must not light it (double ring, mouse clicks).
    expect(css).not.toMatch(/\.chat-input-row:focus-within/);
  });

  it("puts the focus ring back on the textarea where :has() is unsupported", () => {
    // The textarea's own outline is removed, so an engine that cannot match
    // the :has() rule above would show no keyboard focus at all.
    const removal = css.indexOf("\n.chat-input-textarea:focus-visible {");
    const fallback = css.match(
      /@supports not selector\(:has\(\*\)\)\s*\{\s*\.chat-input-textarea:focus-visible\s*\{[^}]*outline:\s*2px solid var\(--color-focus-ring\)/s,
    );
    expect(removal).toBeGreaterThan(-1);
    expect(fallback).not.toBeNull();
    // Equal specificity: the fallback only wins if it comes later.
    expect(fallback?.index ?? -1).toBeGreaterThan(removal);
  });

  it("rounds the icon buttons into circles and the send button into a pill", () => {
    expect(rule(".chat-input-icon-btn")).toMatch(/border-radius:\s*var\(--radius-pill\)/);
    expect(rule(".chat-input-send-btn")).toMatch(/border-radius:\s*var\(--radius-pill\)/);
  });
});
