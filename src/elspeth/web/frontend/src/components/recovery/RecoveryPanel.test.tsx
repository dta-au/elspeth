import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { RecoveryPanel } from "./RecoveryPanel";
import type { CompositionState, ComposerRecoveryError } from "@/types/api";
import { compositionStateAuthorityFields } from "@/test/composerFixtures";
import { usePreferencesStore } from "@/stores/preferencesStore";
import { resetStore } from "@/test/store-helpers";
import { expectNoIdentifiersInDefaultDom } from "@/test/defaultDomPins";

vi.mock("./RecoveryTranscript", () => ({
  RecoveryTranscript: () => <div>Tool transcript</div>,
}));

function makeState(version = 2): CompositionState {
  return {
    id: `state-${version}`,
    ...compositionStateAuthorityFields,
    version,
    sources: {},
    nodes: [],
    edges: [],
    outputs: [],
    metadata: { name: null, description: null },
  };
}

function makeRecoveryError(): ComposerRecoveryError {
  return {
    status: 500,
    detail: "Composer failed after a tool call",
    error_type: "composer_plugin_crash",
    partial_state: makeState(3),
    failed_turn: {
      assistant_message_id: "assistant-1",
      tool_calls_attempted: 2,
      tool_responses_persisted: 1,
      transcript_url: null,
    },
  };
}

function renderPanel(
  overrides: Partial<React.ComponentProps<typeof RecoveryPanel>> = {},
) {
  const props: React.ComponentProps<typeof RecoveryPanel> = {
    activeSessionId: "session-1",
    currentState: makeState(1),
    recoveryError: makeRecoveryError(),
    onApply: vi.fn(() => ({ applied: true, needsConfirmation: false })),
    onDiscard: vi.fn(),
    ...overrides,
  };
  const result = render(<RecoveryPanel {...props} />);
  return { ...result, props };
}

it("offers a named unfinished version without requiring transcript evidence", async () => {
  const { props } = renderPanel({ currentState: null, recoveryError: { ...makeRecoveryError(), failed_turn: null } });
  expect(screen.getByRole("dialog")).toHaveTextContent("Your pipeline is unchanged. Unfinished version 3 is in the version history.");
  await userEvent.setup().click(screen.getByRole("button", { name: "Restore version 3" }));
  expect(props.onApply).toHaveBeenCalledOnce();
});

function Harness({
  onApply,
  onDiscard,
}: {
  onApply: React.ComponentProps<typeof RecoveryPanel>["onApply"];
  onDiscard: React.ComponentProps<typeof RecoveryPanel>["onDiscard"];
}) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button type="button" onClick={() => setOpen(true)}>
        Return target
      </button>
      {open ? (
        <RecoveryPanel
          activeSessionId="session-1"
          currentState={makeState(1)}
          recoveryError={makeRecoveryError()}
          onApply={async (options) => {
            const result = await onApply(options);
            if (result.applied) {
              setOpen(false);
            }
            return result;
          }}
          onDiscard={() => {
            onDiscard();
            setOpen(false);
          }}
        />
      ) : null}
    </>
  );
}

describe("RecoveryPanel", () => {
  beforeEach(() => resetStore(usePreferencesStore));

  it.each([
    { label: "failed persistence", id: "state-3", saveFailed: true },
    { label: "missing saved identity", id: "", saveFailed: false },
    { label: "blank saved identity", id: "   ", saveFailed: false },
  ])("explains $label inside the dialog and offers only discard", async ({ id, saveFailed }) => {
    const user = userEvent.setup();
    const recoveryError = makeRecoveryError();
    recoveryError.partial_state.id = id;
    recoveryError.partial_state_save_failed = saveFailed;
    const { props } = renderPanel({ recoveryError });
    const dialog = within(screen.getByRole("dialog"));

    expect(dialog.getByRole("alert")).toHaveTextContent(
      "No version was saved. Close this dialog and retry the Composer step.",
    );
    expect(dialog.queryByRole("button", { name: /Restore version/ })).not.toBeInTheDocument();
    expect(dialog.queryByRole("button", { name: "Restore version 3 anyway" })).not.toBeInTheDocument();
    await waitFor(() => expect(dialog.getByRole("button", { name: "Discard recovery" })).toHaveFocus());
    await user.keyboard("{Enter}");
    expect(props.onDiscard).toHaveBeenCalledTimes(1);
    expect(props.onApply).not.toHaveBeenCalled();
  });

  it("renders headline reason evidence diff transcript and controls", () => {
    usePreferencesStore.setState({ showAdvanced: true });
    renderPanel();

    expect(
      screen.getByRole("dialog", { name: "Restore version 3" }),
    ).toHaveAttribute("aria-modal", "true");
    expect(screen.getByText("Composer failed after a tool call")).toBeInTheDocument();
    // The reason badge carries a visually-hidden "Recovery reason:" prefix
    // (an aria-label on a role-less span is not exposed to AT — WCAG 1.3.1,
    // elspeth-37293a3b7c).
    const reasonBadge = screen.getByText("Composer plugin crash");
    expect(reasonBadge).toHaveClass("recovery-panel-reason");
    expect(reasonBadge).toHaveTextContent(
      "Recovery reason: Composer plugin crash",
    );
    expect(screen.getByText("2 tool calls attempted")).toBeInTheDocument();
    expect(screen.getByText("1 tool response persisted")).toBeInTheDocument();
    expect(screen.getByText("Pipeline changes")).toBeInTheDocument();
    expect(screen.getByText("Tool transcript")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Restore version 3" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Discard recovery" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "View raw transcript controls" })).toBeInTheDocument();
  });

  it("omits the raw transcript and its controls with the flag off; keeps the diff and both actions (elspeth-f1394307e3)", () => {
    const { container } = renderPanel();
    expect(screen.getByText("Pipeline changes")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Restore version 3" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Discard recovery" })).toBeInTheDocument();
    expect(screen.queryByText("Tool transcript")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "View raw transcript controls" })).not.toBeInTheDocument();
    expectNoIdentifiersInDefaultDom(container);
  });

  it("does not restore automatically when Enter is pressed on the dialog", async () => {
    const user = userEvent.setup();
    const onApply = vi.fn(() => ({ applied: true, needsConfirmation: false }));
    renderPanel({ onApply });

    screen.getByRole("dialog").focus();
    await user.keyboard("{Enter}");

    expect(onApply).not.toHaveBeenCalled();
  });

  // elspeth-83eb51334f: this panel was the only role=dialog surface without
  // Escape dismissal. Escape routes through Discard — the panel's safe exit
  // (it drops the recovery OFFER, not composed state).
  it("dismisses via Discard when Escape is pressed", async () => {
    const user = userEvent.setup();
    const onDiscard = vi.fn();
    const onApply = vi.fn(() => ({ applied: false, needsConfirmation: false }));
    renderPanel({ onDiscard, onApply });

    screen.getByRole("dialog").focus();
    await user.keyboard("{Escape}");

    expect(onDiscard).toHaveBeenCalledTimes(1);
    expect(onApply).not.toHaveBeenCalled();
  });

  it("opens inline confirmation when restore reports a concurrent edit", async () => {
    const user = userEvent.setup();
    const onApply = vi
      .fn()
      .mockReturnValueOnce({ applied: false, needsConfirmation: true })
      .mockReturnValueOnce({ applied: true, needsConfirmation: false });
    renderPanel({ onApply });

    await user.click(screen.getByRole("button", { name: "Restore version 3" }));
    expect(screen.getByRole("alert")).toHaveTextContent(
      "The current pipeline changed after this turn started. Restoring version 3 will replace the current pipeline.",
    );

    await user.click(screen.getByRole("button", { name: "Restore version 3 anyway" }));
    expect(onApply).toHaveBeenNthCalledWith(2, { confirmed: true });
  });

  it("discard closes without restoring", async () => {
    const user = userEvent.setup();
    const onApply = vi.fn(() => ({ applied: true, needsConfirmation: false }));
    const onDiscard = vi.fn();
    renderPanel({ onApply, onDiscard });

    await user.click(screen.getByRole("button", { name: "Discard recovery" }));

    expect(onDiscard).toHaveBeenCalledTimes(1);
    expect(onApply).not.toHaveBeenCalled();
  });

  it("does not discard when the backdrop is clicked", async () => {
    const user = userEvent.setup();
    const onDiscard = vi.fn();
    const { container } = renderPanel({ onDiscard });

    const backdrop = container.querySelector(".recovery-panel-backdrop");
    expect(backdrop).not.toBeNull();
    await user.click(backdrop!);

    expect(onDiscard).not.toHaveBeenCalled();
  });

  it("initial focus lands on the restore action", async () => {
    renderPanel();

    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Restore version 3" })).toHaveFocus(),
    );
  });

  it("restores focus after discard restore confirm and cancel confirmation", async () => {
    const user = userEvent.setup();

    const discardApply = vi.fn(() => ({ applied: true, needsConfirmation: false }));
    const discardClose = vi.fn();
    const discardRender = render(
      <Harness onApply={discardApply} onDiscard={discardClose} />,
    );
    const discardReturn = screen.getByRole("button", { name: "Return target" });
    discardReturn.focus();
    await user.click(discardReturn);
    await user.click(screen.getByRole("button", { name: "Discard recovery" }));
    await waitFor(() => expect(discardReturn).toHaveFocus());
    discardRender.unmount();

    const applyFn = vi.fn(() => ({ applied: true, needsConfirmation: false }));
    const applyRender = render(<Harness onApply={applyFn} onDiscard={vi.fn()} />);
    const applyReturn = screen.getByRole("button", { name: "Return target" });
    applyReturn.focus();
    await user.click(applyReturn);
    await user.click(screen.getByRole("button", { name: "Restore version 3" }));
    await waitFor(() => expect(applyReturn).toHaveFocus());
    applyRender.unmount();

    const confirmFn = vi
      .fn()
      .mockReturnValueOnce({ applied: false, needsConfirmation: true })
      .mockReturnValueOnce({ applied: true, needsConfirmation: false });
    const confirmRender = render(<Harness onApply={confirmFn} onDiscard={vi.fn()} />);
    const confirmReturn = screen.getByRole("button", { name: "Return target" });
    confirmReturn.focus();
    await user.click(confirmReturn);
    await user.click(screen.getByRole("button", { name: "Restore version 3" }));
    await user.click(screen.getByRole("button", { name: "Restore version 3 anyway" }));
    await waitFor(() => expect(confirmReturn).toHaveFocus());
    confirmRender.unmount();

    const cancelFn = vi.fn(() => ({ applied: false, needsConfirmation: true }));
    const cancelRender = render(<Harness onApply={cancelFn} onDiscard={vi.fn()} />);
    const cancelReturn = screen.getByRole("button", { name: "Return target" });
    cancelReturn.focus();
    await user.click(cancelReturn);
    await user.click(screen.getByRole("button", { name: "Restore version 3" }));
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Discard recovery" }));
    await waitFor(() => expect(cancelReturn).toHaveFocus());
    cancelRender.unmount();
  });
});
