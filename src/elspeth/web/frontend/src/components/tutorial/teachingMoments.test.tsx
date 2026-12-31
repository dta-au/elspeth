import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "@/api/client";
import {
  TUTORIAL_ASSUMPTION_CALLOUT,
  TUTORIAL_SHIELD_OVERRIDE_CAVEAT,
  TUTORIAL_SHIELD_WIRED_NOTE,
  TURN_4_RUN_BUTTON,
} from "./copy";
import { TutorialTurn4Run } from "./TutorialTurn4Run";
import { TutorialTurn5AuditStory } from "./TutorialTurn5AuditStory";

// The real step header around the run's body (where the shield notes live).
vi.mock("./TutorialWorkspaceFrame", () => import("@/test/tutorialWorkspaceFrameStub"));
vi.mock("@/api/client", () => ({
  runTutorialPipeline: vi.fn(),
  getRunAuditSummary: vi.fn(),
  fetchPluginPolicy: vi.fn(),
}));

/**
 * Policy snapshot varying BOTH axes that decide the shield teaching moment:
 * whether an implementation is selected, and whether the control is enforced.
 * A selected-but-`recommend` deployment asks for a shield without requiring it,
 * so policy alone cannot say whether this pipeline has one.
 */
function policyWithShield(selected: boolean, mode: "required" | "recommend" = "required") {
  return {
    data: {
      selections: [
        {
          capability: "prompt_shield",
          plugin_id: selected ? "transform:aws_bedrock_prompt_shield" : null,
        },
      ],
      control_modes: [{ capability: "prompt_shield", mode }],
    },
    snapshotFingerprint: "fp-1",
  } as unknown as Awaited<ReturnType<typeof api.fetchPluginPolicy>>;
}

function stubRun(): void {
  vi.mocked(api.runTutorialPipeline).mockResolvedValue({
    run_id: "run-1",
    output: { rows: [], source_data_hash: "h", discarded_row_count: 0 },
  } as unknown as Awaited<ReturnType<typeof api.runTutorialPipeline>>);
}

function noop(): void {}

describe("tutorial teaching moments — static copy", () => {
  it("the assumption callout names the reviewable inference", () => {
    // Must teach that an LLM transform makes REVIEWABLE assumptions you can
    // correct — not "assumptions are fine, ignore them".
    expect(TUTORIAL_ASSUMPTION_CALLOUT.toLowerCase()).toContain("assum");
    expect(TUTORIAL_ASSUMPTION_CALLOUT.toLowerCase()).toContain("review");
  });

  it("the shield-override caveat scopes the override to controlled inputs", () => {
    // The override is acceptable ONLY because we control the inputs — it must
    // NOT read as a general "skip the shield" habit.
    const lower = TUTORIAL_SHIELD_OVERRIDE_CAVEAT.toLowerCase();
    expect(lower).toContain("control");
    expect(lower).toContain("synthetic");
    expect(lower).toContain("high-risk");
  });
});

describe("tutorial teaching moments — render at the right turn", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("Turn 5 (audit story) renders the assumption callout", async () => {
    // Realistic RunAuditStoryResponse shape: once it resolves non-null the
    // component renders the summary-gated block (TutorialTurn5AuditStory.tsx:64-92),
    // which reads source_data_hash / llm_call_count / run_id / started_at and
    // calls formatPluginVersions(summary.plugin_versions) -> Object.entries(...).
    // plugin_versions MUST be an object ({}), not undefined, or Object.entries
    // throws a TypeError at render and masks the callout assertion.
    vi.mocked(api.getRunAuditSummary).mockResolvedValue({
      source_data_hash: "abc123",
      llm_call_count: 1,
      run_id: "r1",
      started_at: new Date().toISOString(),
      plugin_versions: {},
    } as unknown as Awaited<ReturnType<typeof api.getRunAuditSummary>>);
    render(
      <TutorialTurn5AuditStory
        sessionId="sess-1"
        runId="run-1"
        onContinue={noop}
        onBack={noop}
      />,
    );
    expect(screen.getByText(TUTORIAL_ASSUMPTION_CALLOUT)).toBeInTheDocument();
    // The callout shows before the summary arrives; everything below is
    // rendered with the summary, so wait for that text first.
    expect(
      await screen.findByText(/what it chose to include or leave out/i),
    ).toBeInTheDocument();
    expect(screen.queryByText(/received its score/i)).not.toBeInTheDocument();
    // The Back button here really does return to the run-results view
    // (previousStep(audit) === "run", cache-backed re-view) — not the Build editor.
    const backButton = screen.getByRole("button", {
      name: "Back to your pipeline run",
    });
    expect(backButton).toBeInTheDocument();
    expect(backButton).not.toHaveAccessibleName(/edit prompt/i);
  });

  it("Turn 5 hash-copy control composes .btn-compact (elspeth-e7dd7ae371)", async () => {
    // The copy control's rung, radius, transition and hover come from the
    // .btn-compact primitive by COMPOSITION, not by mirrored declarations
    // (which tutorialShell.test.ts used to pin and could drift). Rendered-DOM
    // truth: the ui/Button call site must emit both classes — the primitive's
    // chrome plus the divergence-only bespoke class.
    vi.mocked(api.getRunAuditSummary).mockResolvedValue({
      source_data_hash: "abc123",
      llm_call_count: 1,
      run_id: "r1",
      started_at: new Date().toISOString(),
      plugin_versions: {},
    } as unknown as Awaited<ReturnType<typeof api.getRunAuditSummary>>);
    render(
      <TutorialTurn5AuditStory
        sessionId="sess-1"
        runId="run-1"
        onContinue={noop}
        onBack={noop}
      />,
    );
    const copyButton = await screen.findByRole("button", {
      name: "Copy full source data hash",
    });
    expect(copyButton).toHaveClass("btn-compact");
    expect(copyButton).toHaveClass("tutorial-hash-copy");
  });

  it("Turn 5 offers Retry after a failed audit-summary read and re-reads the same run", async () => {
    vi.mocked(api.getRunAuditSummary)
      .mockRejectedValueOnce({ status: 503, detail: "The audit story could not be read right now." })
      .mockResolvedValueOnce({
        source_data_hash: "abc123",
        llm_call_count: 1,
        run_id: "r1",
        started_at: new Date().toISOString(),
        plugin_versions: {},
      } as unknown as Awaited<ReturnType<typeof api.getRunAuditSummary>>);
    const onContinue = vi.fn();
    render(
      <TutorialTurn5AuditStory
        sessionId="sess-1"
        runId="run-1"
        onContinue={onContinue}
      />,
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The audit story could not be read right now.",
    );
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("abc123")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(api.getRunAuditSummary).toHaveBeenCalledTimes(2);
    expect(vi.mocked(api.getRunAuditSummary).mock.calls).toEqual([
      ["sess-1", "run-1"],
      ["sess-1", "run-1"],
    ]);
    expect(api.runTutorialPipeline).not.toHaveBeenCalled();
  });

  it("Turn 4 (run) renders the shield-override caveat with no shield selected", async () => {
    stubRun();
    vi.mocked(api.fetchPluginPolicy).mockResolvedValue(policyWithShield(false));
    render(
      <TutorialTurn4Run
        sessionId="sess-shield-absent"
        onCompleted={noop}
        onCancelled={noop}
      />,
    );
    expect(
      await screen.findByText(TUTORIAL_SHIELD_OVERRIDE_CAVEAT),
    ).toBeInTheDocument();
  });

  it("Turn 4 (run) never claims an unshielded run when a shield is selected", async () => {
    // The caveat asserts a FACT about the running pipeline. Once the composer
    // began wiring an available shield instead of recommending it, rendering
    // this string over a shielded run told the user something demonstrably
    // untrue about their own pipeline.
    stubRun();
    vi.mocked(api.fetchPluginPolicy).mockResolvedValue(policyWithShield(true));
    render(
      <TutorialTurn4Run
        sessionId="sess-shield-present"
        onCompleted={noop}
        onCancelled={noop}
      />,
    );
    expect(await screen.findByText(TUTORIAL_SHIELD_WIRED_NOTE)).toBeInTheDocument();
    expect(screen.queryByText(TUTORIAL_SHIELD_OVERRIDE_CAVEAT)).toBeNull();
  });

  it("Turn 4 (run) states neither shield fact when the shield is only recommended", async () => {
    // The wired note asserts the deployment REQUIRES the shield. Under
    // 'recommend' the aid asks for one and nothing enforces it, so the pipeline
    // may or may not have a shield — asserting either way repeats the falsehood
    // this conditional exists to remove, just pointed the other way.
    stubRun();
    vi.mocked(api.fetchPluginPolicy).mockResolvedValue(
      policyWithShield(true, "recommend"),
    );
    render(
      <TutorialTurn4Run
        sessionId="sess-shield-recommended"
        onCompleted={noop}
        onCancelled={noop}
      />,
    );
    // The run waits for the learner's explicit Run click (I-1).
    fireEvent.click(screen.getByRole("button", { name: TURN_4_RUN_BUTTON }));
    await waitFor(() => {
      expect(api.runTutorialPipeline).toHaveBeenCalled();
    });
    expect(screen.queryByText(TUTORIAL_SHIELD_WIRED_NOTE)).toBeNull();
    expect(screen.queryByText(TUTORIAL_SHIELD_OVERRIDE_CAVEAT)).toBeNull();
  });

  it("Turn 4 (run) states neither shield fact when the policy is unreadable", async () => {
    // Showing nothing costs a teaching moment; guessing states a falsehood
    // about the user's own pipeline. The run itself must still proceed.
    stubRun();
    vi.mocked(api.fetchPluginPolicy).mockRejectedValue(new Error("policy down"));
    render(
      <TutorialTurn4Run
        sessionId="sess-policy-down"
        onCompleted={noop}
        onCancelled={noop}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: TURN_4_RUN_BUTTON }));
    await waitFor(() => {
      expect(api.runTutorialPipeline).toHaveBeenCalled();
    });
    expect(screen.queryByText(TUTORIAL_SHIELD_OVERRIDE_CAVEAT)).toBeNull();
    expect(screen.queryByText(TUTORIAL_SHIELD_WIRED_NOTE)).toBeNull();
  });
});
