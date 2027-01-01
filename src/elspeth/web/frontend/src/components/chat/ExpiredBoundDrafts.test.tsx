import { act, fireEvent, render, renderHook, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { MessageBubble } from "./MessageBubble";
import { useInterpretationResolver } from "@/hooks/useInterpretationResolver";
import {
  authenticateComposerDrafts,
  captureExpiredComposerDrafts,
  composerBoundDraftKey,
  purgeComposerDrafts,
  releaseComposerDrafts,
  useComposerDraftStore,
} from "@/stores/composerDraftStore";
import type { ChatMessage } from "@/types/api";
import type { InterpretationEvent } from "@/types/interpretation";

vi.mock("@/api/client", () => ({
  listInterpretationEvents: vi.fn(),
  resolveInterpretation: vi.fn(),
  optOutOfInterpretations: vi.fn(),
}));
import * as api from "@/api/client";

const sessionId = "11111111-1111-4111-8111-111111111111";
const messageId = "22222222-2222-4222-8222-222222222222";
const eventId = "33333333-3333-4333-8333-333333333333";
const otherId = "44444444-4444-4444-8444-444444444444";
const typed = "  exact recovered text\n  ";
const scope = { principalId: "alice", authProvider: "local" };

function message(id: string): ChatMessage {
  return { id, session_id: sessionId, role: "user", content: "original", tool_calls: null, created_at: "2026-12-31T00:00:00Z" };
}

function event(id: string): InterpretationEvent {
  return {
    id, session_id: sessionId, composition_state_id: otherId, affected_node_id: "node", tool_call_id: "tool",
    user_term: "cool", kind: "vague_term", llm_draft: "interesting", earlier_answer: null,
    accepted_value: null, choice: "pending", created_at: "2026-12-31T00:00:00Z", resolved_at: null,
    actor: "user:alice", interpretation_source: "user_approved", model_identifier: "model", model_version: "version",
    provider: "provider", composer_skill_hash: "hash", arguments_hash: null, hash_domain_version: null,
    runtime_model_identifier_at_resolve: null, runtime_model_version_at_resolve: null, approved_prompt_artifact_hash: null,
  };
}

beforeEach(() => {
  sessionStorage.clear();
  purgeComposerDrafts();
  authenticateComposerDrafts(scope);
});

afterEach(() => purgeComposerDrafts());

it("reopens an edited earlier message only on its original message and never forks by itself", () => {
  const onFork = vi.fn();
  const first = render(<MessageBubble message={message(messageId)} onFork={onFork} />);
  fireEvent.click(screen.getByLabelText("Edit and fork from this message"));
  fireEvent.change(screen.getByLabelText("Edit message"), { target: { value: typed } });
  captureExpiredComposerDrafts(scope);
  first.unmount();
  authenticateComposerDrafts(scope);
  releaseComposerDrafts(sessionId);

  const wrong = render(<MessageBubble message={message(otherId)} onFork={onFork} />);
  expect(screen.queryByLabelText("Edit message")).toBeNull();
  wrong.unmount();
  render(<MessageBubble message={message(messageId)} onFork={onFork} />);
  expect(screen.getByLabelText("Edit message")).toHaveValue(typed);
  expect(onFork).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Fork" }));
  expect(onFork).toHaveBeenCalledWith(messageId, typed);
  // The server has not answered yet, so the text stays.
  expect(useComposerDraftStore.getState().drafts.get(composerBoundDraftKey("message_edit", sessionId, messageId))).toMatchObject({ text: typed });
});

it("reopens a card answer only for the same pending event and never resolves it by itself", () => {
  const first = renderHook(() => useInterpretationResolver({ event: event(eventId), sessionId }));
  act(() => { first.result.current.handleOpenAmend(); first.result.current.setAmendText(typed); });
  captureExpiredComposerDrafts(scope);
  first.unmount();
  authenticateComposerDrafts(scope);
  releaseComposerDrafts(sessionId);

  const wrong = renderHook(() => useInterpretationResolver({ event: event(otherId), sessionId }));
  expect(wrong.result.current.mode).toBe("choose");
  wrong.unmount();
  const restored = renderHook(() => useInterpretationResolver({ event: event(eventId), sessionId }));
  expect(restored.result.current).toMatchObject({ mode: "amend", amendText: typed });
  expect(api.resolveInterpretation).not.toHaveBeenCalled();
  act(() => restored.result.current.handleCancelAmend());
  expect(useComposerDraftStore.getState().drafts.get(composerBoundDraftKey("card_answer", sessionId, eventId))).toBeUndefined();
});
