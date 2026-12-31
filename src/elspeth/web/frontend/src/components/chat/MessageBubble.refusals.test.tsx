import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { MessageBubble } from "./MessageBubble";
import type { ChatMessage } from "@/types/index";
afterEach(cleanup);
function row(code: string): ChatMessage { return { id: "message", session_id: "session", role: "user", content: "hello", tool_calls: null, created_at: "2026-10-06T00:00:00Z", local_status: "failed", local_failure_code: code, local_error: "refused" }; }
it("permanent operation conflict has no inert Retry", () => {
  render(<MessageBubble message={row("composer_operation_conflict")} isComposing={false} onRetry={vi.fn()} />);
  expect(screen.queryByRole("button", { name: "Retry" })).not.toBeInTheDocument();
});
it("unknown outcome retains Refresh action", () => {
  render(<MessageBubble message={row("compose_outcome_unconfirmed")} isComposing={false} onRetry={vi.fn()} />);
  expect(screen.getByRole("button", { name: "Refresh" })).toBeInTheDocument();
});
it("offers the edit button after a content check block and after no other failure", () => {
  const onFork = vi.fn();
  const button = () => screen.queryByRole("button", { name: "Edit and fork from this message" });
  for (const code of ["prompt_guard_unavailable", "prompt_guard_unsupported_input", "policy_blocked", "http_error", "compose_outcome_unconfirmed"]) {
    render(<MessageBubble message={row(code)} isComposing={false} onRetry={vi.fn()} onFork={onFork} />);
    expect(button(), code).toBeNull();
    cleanup();
  }
  // The server does not know a message that has only its local id.
  render(<MessageBubble message={{ ...row("prompt_guard_blocked"), id: "local-1" }} isComposing={false} onRetry={vi.fn()} onFork={onFork} />);
  expect(button()).toBeNull();
  cleanup();
  render(<MessageBubble message={row("prompt_guard_blocked")} isComposing={false} onRetry={vi.fn()} onFork={onFork} />);
  fireEvent.click(button()!);
  expect(screen.getByLabelText("Edit message")).toHaveValue("hello");
});
