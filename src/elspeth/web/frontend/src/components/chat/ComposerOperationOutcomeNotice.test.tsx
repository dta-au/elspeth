import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useSessionStore } from "@/stores/sessionStore";
import type { ComposerOperationFailureNotice } from "@/types/composerOperations";
import { ComposerOperationOutcomeNotice } from "./ComposerOperationOutcomeNotice";

const outcome: ComposerOperationFailureNotice = {
  session_id: "11111111-1111-4111-8111-111111111111", operation_id: "22222222-2222-4222-8222-222222222222",
  kind: "compose_message", user_message_id: null, settled_at: null, failure_code: "operation_failed", error_type: "operation_failed",
  diagnostic_id: "33333333-3333-4333-8333-333333333333", request_id: "request-reference",
  saved_revisions: { attribution: "unavailable", count: null, latest_state_id: null, latest_version: null },
};
afterEach(() => {
  cleanup();
  useSessionStore.setState(useSessionStore.getInitialState(), true);
});
describe("operation outcome notice", () => {
  it("shows uncertainty and the canonical support diagnostic without inventing settlement time", () => {
    const { container } = render(<ComposerOperationOutcomeNotice outcome={outcome} />);
    expect(screen.getByRole("note")).toHaveTextContent("Saved progress has not been confirmed");
    expect(screen.getByRole("note")).toHaveTextContent(outcome.diagnostic_id!);
    expect(container.querySelector("time")).toBeNull();
    expect(screen.getByRole("note")).not.toHaveTextContent("No draft revisions");
  });
  it("shows actual operation revision facts and timestamp without claiming request satisfaction", () => {
    const settled_at = "2026-10-14T08:00:00Z";
    render(<ComposerOperationOutcomeNotice outcome={{ ...outcome, settled_at, saved_revisions: { attribution: "fenced", count: 2, latest_state_id: outcome.operation_id, latest_version: 7 } }} />);
    expect(screen.getByRole("note")).toHaveTextContent("Your pipeline is unchanged.");
    expect(screen.getByRole("note")).toHaveTextContent("saved 2 draft revisions");
    expect(screen.getByRole("note")).toHaveTextContent("Unfinished version 7 is in the version history.");
    expect(screen.getByRole("button", { name: "Restore version 7" })).toBeInTheDocument();
    expect(screen.getByRole("time")).toHaveAttribute("datetime", settled_at);
  });
  it("offers a stopped first turn's fenced version in one step", async () => {
    const revertToVersion = vi.fn().mockResolvedValue(undefined);
    useSessionStore.setState({ activeSessionId: outcome.session_id, compositionStateLoaded: true, revertToVersion });
    render(<ComposerOperationOutcomeNotice outcome={{ ...outcome, failure_code: "request_cancelled",
      saved_revisions: { attribution: "fenced", count: 1, latest_state_id: outcome.operation_id, latest_version: 1 } }} />);
    expect(screen.getByRole("note")).toHaveTextContent("Composition stopped");
    expect(screen.getByRole("note")).toHaveTextContent("Your pipeline is unchanged.");
    expect(screen.getByRole("note")).not.toHaveTextContent(/failed/i);
    await userEvent.click(screen.getByRole("button", { name: "Restore version 1" }));
    expect(revertToVersion).toHaveBeenCalledExactlyOnceWith(outcome.operation_id, null);
  });
  it("does not promise or offer a version when nothing was saved", () => {
    render(<ComposerOperationOutcomeNotice outcome={{ ...outcome,
      saved_revisions: { attribution: "fenced", count: 0, latest_state_id: null, latest_version: null } }} />);
    expect(screen.getByRole("note")).toHaveTextContent("Your pipeline is unchanged.");
    expect(screen.getByRole("note")).not.toHaveTextContent(/saved|version history/i);
    expect(screen.queryByRole("button")).toBeNull();
  });
  it("names a context budget refusal with the server's detail and offers no retry", () => {
    render(<ComposerOperationOutcomeNotice outcome={{ ...outcome, failure_code: "http_error", error_type: "context_budget_exceeded", diagnostic_id: null }} />);
    expect(screen.getByRole("note")).toHaveTextContent(
      "A request in this turn was too large.",
    );
    expect(screen.getByRole("note")).toHaveTextContent("Saved progress has not been confirmed. Shorten your next message, upload long text as a file, or ask for less at once.");
    expect(screen.getByRole("note")).not.toHaveTextContent("unchanged");
    expect(screen.queryByRole("button")).toBeNull();
  });
  it("distinguishes a saved draft from a confirmed zero after reloading a size refusal", async () => {
    const revertToVersion = vi.fn().mockResolvedValue(undefined);
    useSessionStore.setState({ activeSessionId: outcome.session_id, compositionStateLoaded: true, revertToVersion });
    const refused = { ...outcome, failure_code: "http_error", error_type: "context_budget_exceeded" } as const;
    const { rerender } = render(<ComposerOperationOutcomeNotice outcome={{ ...refused,
      saved_revisions: { attribution: "fenced", count: 0, latest_state_id: null, latest_version: null } }} />);
    expect(screen.getByRole("note")).toHaveTextContent("Your pipeline is unchanged. Shorten your next message, upload long text as a file, or ask for less at once.");
    expect(screen.queryByRole("button")).toBeNull();
    rerender(<ComposerOperationOutcomeNotice outcome={{ ...refused,
      saved_revisions: { attribution: "fenced", count: 2, latest_state_id: outcome.operation_id, latest_version: 7 } }} />);
    expect(screen.getByRole("note")).toHaveTextContent("Restore version 7 to continue from it, and ask for less at once.");
    expect(screen.getByRole("note")).toHaveTextContent("saved 2 draft revisions");
    await userEvent.click(screen.getByRole("button", { name: "Restore version 7" }));
    expect(revertToVersion).toHaveBeenCalledExactlyOnceWith(outcome.operation_id, null);
  });
  it("adds no refusal detail to other outcomes", () => {
    render(<ComposerOperationOutcomeNotice outcome={outcome} />);
    expect(screen.getByRole("note")).not.toHaveTextContent("A request in this turn was too large.");
  });
  it("falls back to the request reference and renders it as text", () => {
    render(<ComposerOperationOutcomeNotice outcome={{ ...outcome, failure_code: "worker_lost", diagnostic_id: null, request_id: "<script>synthetic</script>" }} />);
    expect(screen.getByRole("note")).toHaveTextContent("<script>synthetic</script>");
    expect(document.querySelector("script")).toBeNull();
  });
});
