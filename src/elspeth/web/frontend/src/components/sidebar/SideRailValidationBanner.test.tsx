import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { SideRailValidationBanner } from "./SideRailValidationBanner";
import { OPEN_GRAPH_MODAL_EVENT } from "@/lib/composer-events";
import { SUGGESTION_TOO_LONG } from "@/lib/messageLength";
import { useExecutionStore } from "@/stores/executionStore";
import { usePreferencesStore } from "@/stores/preferencesStore";
import { useSessionStore } from "@/stores/sessionStore";
import { resetStore } from "@/test/store-helpers";
import { makeComposition } from "@/test/composerFixtures";

const SUGGESTION = {
  component: "csv_source",
  message: "Consider increasing batch size",
  severity: "info",
};
const BLOCKED_READINESS = {
  authoring_valid: false,
  execution_ready: false,
  completion_ready: false,
  blockers: [],
};

describe("SideRailValidationBanner", () => {
  beforeEach(() => {
    resetStore(useSessionStore);
    useSessionStore.setState({ compositionStateLoaded: true });
    useExecutionStore.getState().reset();
  });

  it("renders execution-store errors as side-rail alerts", () => {
    useExecutionStore.setState({ error: "Validation service unavailable" });

    render(<SideRailValidationBanner />);

    expect(screen.getByRole("alert")).toHaveTextContent(
      "Validation service unavailable",
    );
  });

  it("renders validation results from the execution store", () => {
    useSessionStore.setState({
      compositionState: makeComposition(1),
    } as never);
    useExecutionStore.setState({
      validationResult: {
        is_valid: false,
        summary: "Validation failed",
        checks: [],
        errors: [
          {
            component_id: "select_columns",
            component_type: "transform",
            message: "Bad transform",
            suggestion: "Choose a supported projection.",
          },
        ],
        warnings: [],
        readiness: {
          ...BLOCKED_READINESS,
          blockers: [
            {
              code: "validation_error",
              component_id: "select_columns",
              component_type: "transform",
              detail: "select_columns",
              suggestion: null,
              note: null,
            },
          ],
        },
      },
    });

    render(<SideRailValidationBanner />);

    expect(screen.getByRole("alert")).toHaveTextContent("Bad transform");
    expect(
      screen.getByRole("button", { name: /transform:select_columns/ }),
    ).toBeInTheDocument();
  });

  it("selects node ids and opens the graph modal without dispatching retired inspector tab events", async () => {
    const user = userEvent.setup();
    const selectNode = vi.fn();
    const onSwitchTab = vi.fn();
    const onOpenGraph = vi.fn();
    window.addEventListener("elspeth-switch-tab", onSwitchTab);
    window.addEventListener(OPEN_GRAPH_MODAL_EVENT, onOpenGraph);
    useSessionStore.setState({
      compositionState: makeComposition(1),
      selectNode,
    } as never);
    useExecutionStore.setState({
      validationResult: {
        is_valid: false,
        summary: "Validation failed",
        checks: [],
        errors: [
          {
            component_id: "select_columns",
            component_type: "transform",
            message: "Bad transform",
            suggestion: null,
          },
        ],
        warnings: [],
        readiness: {
          ...BLOCKED_READINESS,
          blockers: [
            {
              code: "validation_error",
              component_id: "select_columns",
              component_type: "transform",
              detail: "select_columns",
              suggestion: null,
              note: null,
            },
          ],
        },
      },
    });

    render(<SideRailValidationBanner />);
    await user.click(
      screen.getByRole("button", { name: /transform:select_columns/ }),
    );

    expect(selectNode).toHaveBeenCalledWith("select_columns");
    expect(onOpenGraph).toHaveBeenCalledTimes(1);
    expect(onSwitchTab).not.toHaveBeenCalled();
    window.removeEventListener("elspeth-switch-tab", onSwitchTab);
    window.removeEventListener(OPEN_GRAPH_MODAL_EVENT, onOpenGraph);
  });

  it("uses workspace component navigation without selecting or opening the legacy modal", async () => {
    const user = userEvent.setup();
    const selectNode = vi.fn();
    const onSelectComponent = vi.fn();
    const onOpenGraph = vi.fn();
    window.addEventListener(OPEN_GRAPH_MODAL_EVENT, onOpenGraph);
    useSessionStore.setState({
      compositionState: makeComposition(1),
      selectNode,
    } as never);
    useExecutionStore.setState({
      validationResult: {
        is_valid: false,
        summary: "Validation failed",
        checks: [],
        errors: [
          {
            component_id: "select_columns",
            component_type: "transform",
            message: "Bad transform",
            suggestion: null,
          },
        ],
        warnings: [],
        readiness: BLOCKED_READINESS,
      },
    });

    render(
      <SideRailValidationBanner onSelectComponent={onSelectComponent} />,
    );
    await user.click(
      screen.getByRole("button", { name: /transform:select_columns/ }),
    );

    expect(onSelectComponent).toHaveBeenCalledExactlyOnceWith(
      "select_columns",
    );
    expect(selectNode).not.toHaveBeenCalled();
    expect(onOpenGraph).not.toHaveBeenCalled();
    window.removeEventListener(OPEN_GRAPH_MODAL_EVENT, onOpenGraph);
  });

  it("selects source validation entries and opens the graph modal", async () => {
    const user = userEvent.setup();
    const selectNode = vi.fn();
    const onOpenGraph = vi.fn();
    window.addEventListener(OPEN_GRAPH_MODAL_EVENT, onOpenGraph);
    useSessionStore.setState({
      compositionState: makeComposition(1),
      selectNode,
    } as never);
    useExecutionStore.setState({
      validationResult: {
        is_valid: false,
        summary: "Validation failed",
        checks: [],
        errors: [
          {
            component_id: "source",
            component_type: "source",
            message: "Source path is outside the allowlist",
            suggestion: null,
          },
        ],
        warnings: [],
        readiness: BLOCKED_READINESS,
      },
    });

    render(<SideRailValidationBanner />);
    await user.click(screen.getByRole("button", { name: /source:\s*source/ }));

    expect(selectNode).toHaveBeenCalledWith("source");
    expect(onOpenGraph).toHaveBeenCalledTimes(1);
    window.removeEventListener(OPEN_GRAPH_MODAL_EVENT, onOpenGraph);
  });

  it("selects sink validation entries and opens the graph modal", async () => {
    const user = userEvent.setup();
    const selectNode = vi.fn();
    const onOpenGraph = vi.fn();
    window.addEventListener(OPEN_GRAPH_MODAL_EVENT, onOpenGraph);
    useSessionStore.setState({
      compositionState: makeComposition(1, {
        outputs: [
          {
            name: "validated_rows",
            plugin: "jsonl_file",
            options: {},
          },
        ],
      }),
      selectNode,
    } as never);
    useExecutionStore.setState({
      validationResult: {
        is_valid: false,
        summary: "Validation failed",
        checks: [],
        errors: [
          {
            component_id: "validated_rows",
            component_type: "sink",
            message: "Sink output path is outside the allowlist",
            suggestion: null,
          },
        ],
        warnings: [],
        readiness: BLOCKED_READINESS,
      },
    });

    render(<SideRailValidationBanner />);
    await user.click(
      screen.getByRole("button", { name: /sink:\s*validated_rows/ }),
    );

    expect(selectNode).toHaveBeenCalledWith("validated_rows");
    expect(onOpenGraph).toHaveBeenCalledTimes(1);
    window.removeEventListener(OPEN_GRAPH_MODAL_EVENT, onOpenGraph);
  });

  describe("SuggestionList", () => {
    it("renders suggestion text and Apply button when suggestions are present", () => {
      useSessionStore.setState({
        compositionState: makeComposition(1, {
          validation_suggestions: [SUGGESTION],
        }),
      } as never);

      render(<SideRailValidationBanner />);

      expect(
        screen.getByText(/Consider increasing batch size/),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: "Apply" }),
      ).toBeInTheDocument();
    });

    it("banner appears when only suggestions are present (error and validationResult are null)", () => {
      useSessionStore.setState({
        compositionState: makeComposition(1, {
          validation_suggestions: [SUGGESTION],
        }),
      } as never);
      // error and validationResult remain null (store reset in beforeEach)

      const { container } = render(<SideRailValidationBanner />);

      expect(container.firstChild).not.toBeNull();
      expect(
        screen.getByText(/Consider increasing batch size/),
      ).toBeInTheDocument();
    });

    it("Apply button shows 'Apply' when idle and 'Applying...' when composing, and is disabled while composing", () => {
      useSessionStore.setState({
        compositionState: makeComposition(1, {
          validation_suggestions: [SUGGESTION],
        }),
        isComposing: false,
        // Post-boot: the backend wall clock has landed, so the readiness gate
        // is open and Apply reflects only the composing state.
        compositionStateLoaded: true,
      } as never);

      const { unmount } = render(<SideRailValidationBanner />);

      expect(
        screen.getByRole("button", { name: "Apply" }),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: "Apply" }),
      ).not.toBeDisabled();

      unmount();

      useSessionStore.setState({
        compositionState: makeComposition(1, {
          validation_suggestions: [SUGGESTION],
        }),
        isComposing: true,
        compositionStateLoaded: true,
      } as never);

      render(<SideRailValidationBanner />);

      expect(
        screen.getByRole("button", { name: "Applying..." }),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: "Applying..." }),
      ).toBeDisabled();
    });

    it("handleApply sends the correct prompt when Apply is clicked", async () => {
      const user = userEvent.setup();
      const sendMessage = vi.fn().mockResolvedValue(undefined);
      useSessionStore.setState({
        activeSessionId: "session-1",
        compositionState: makeComposition(1, {
          validation_suggestions: [SUGGESTION],
        }),
        sendMessage,
        isComposing: false,
        compositionStateLoaded: true,
      } as never);

      render(<SideRailValidationBanner />);
      await user.click(screen.getByRole("button", { name: "Apply" }));

      // useComposer wraps storeSendMessage(content, signal) — assert the exact
      // prompt string; the second arg is an AbortSignal from the hook.
      expect(sendMessage).toHaveBeenCalledWith(
        "Please apply this suggestion to the pipeline:\n\n**csv_source:** Consider increasing batch size",
        expect.any(AbortSignal),
      );
    });

    it("keeps Apply closed where its whole request is too long to send", async () => {
      const sendMessage = vi.fn().mockResolvedValue(undefined);
      useSessionStore.setState({
        activeSessionId: "session-1",
        compositionState: makeComposition(1, {
          validation_suggestions: [{ ...SUGGESTION, message: "m".repeat(10_000) }],
        }),
        sendMessage,
        isComposing: false,
        compositionStateLoaded: true,
      } as never);

      render(<SideRailValidationBanner />);
      const apply = screen.getByRole("button", { name: "Apply" });
      expect(apply).toBeDisabled();
      expect(screen.getByRole("alert")).toHaveTextContent(SUGGESTION_TOO_LONG);
      await userEvent.setup().click(apply);
      expect(sendMessage).not.toHaveBeenCalled();
    });

    it("Apply button activates via keyboard (Enter key)", async () => {
      const user = userEvent.setup();
      const sendMessage = vi.fn().mockResolvedValue(undefined);
      useSessionStore.setState({
        activeSessionId: "session-1",
        compositionState: makeComposition(1, {
          validation_suggestions: [SUGGESTION],
        }),
        sendMessage,
        isComposing: false,
        compositionStateLoaded: true,
      } as never);

      render(<SideRailValidationBanner />);
      const applyBtn = screen.getByRole("button", { name: "Apply" });
      applyBtn.focus();
      await user.keyboard("{Enter}");

      expect(sendMessage).toHaveBeenCalledTimes(1);
    });

    it("holds Apply closed until authoritative session state loads", async () => {
      useSessionStore.setState({ compositionStateLoaded: false });
      // composeTimeoutReady defaults false via resetStore — the boot window.
      // The side-rail Apply is a programmatic freeform sender; it must not
      // start a compose against the stale default ceiling any more than the
      // main Send may.
      const user = userEvent.setup();
      const sendMessage = vi.fn().mockResolvedValue(undefined);
      useSessionStore.setState({
        compositionState: makeComposition(1, {
          validation_suggestions: [SUGGESTION],
        }),
        sendMessage,
        isComposing: false,
      } as never);

      render(<SideRailValidationBanner />);
      const applyBtn = screen.getByRole("button", { name: "Apply" });
      expect(applyBtn).toBeDisabled();
      await user.click(applyBtn);
      expect(sendMessage).not.toHaveBeenCalled();
    });

    it("announces the session-loading reason while Apply is unavailable", () => {
      useSessionStore.setState({ compositionStateLoaded: false });
      // The disabled reason must be perceivable to assistive tech, not conveyed
      // by the button's title attribute alone (which SRs do not reliably read).
      useSessionStore.setState({
        compositionState: makeComposition(1, {
          validation_suggestions: [SUGGESTION],
        }),
        sendMessage: vi.fn(),
        isComposing: false,
      } as never);

      render(<SideRailValidationBanner />);
      const reason = screen.getByText(/loading this session/i);
      expect(reason).toHaveAttribute("role", "status");
    });

    it("removes the connecting reason once the compose timeout is ready", () => {
      useSessionStore.setState({
        compositionState: makeComposition(1, {
          validation_suggestions: [SUGGESTION],
        }),
        sendMessage: vi.fn(),
        isComposing: false,
        compositionStateLoaded: true,
      } as never);

      render(<SideRailValidationBanner />);
      expect(screen.queryByText(/loading this session/i)).toBeNull();
    });

    it("keeps loading status independent of informational timeout availability", () => {
      useSessionStore.setState({
        compositionState: makeComposition(1, {
          validation_suggestions: [SUGGESTION],
        }),
        sendMessage: vi.fn(),
        isComposing: false,
        compositionStateLoaded: false,
        composerTimeoutUnavailable: true,
      } as never);

      render(<SideRailValidationBanner />);
      const reason = screen.getByText(/loading this session/i);
      expect(reason).toHaveAttribute("role", "status");
      expect(screen.getByRole("button", { name: "Apply" })).toBeDisabled();
    });

    it("collapses by default when more than 2 suggestions are present, expands on header click", async () => {
      const user = userEvent.setup();
      const manySuggestions = [
        SUGGESTION,
        { component: "sink_a", message: "Msg A", severity: "info" },
        { component: "sink_b", message: "Msg B", severity: "info" },
      ];
      useSessionStore.setState({
        compositionState: makeComposition(1, {
          validation_suggestions: manySuggestions,
        }),
      } as never);

      render(<SideRailValidationBanner />);

      // Default collapsed — list items should not be visible
      expect(
        screen.queryByText(/Consider increasing batch size/),
      ).not.toBeInTheDocument();

      // Click the header to expand
      await user.click(screen.getByRole("button", { name: /Suggestions \(3\)/ }));

      expect(
        screen.getByText(/Consider increasing batch size/),
      ).toBeInTheDocument();
    });

    it("collapsible header toggles on Enter keypress", async () => {
      const user = userEvent.setup();
      const manySuggestions = [
        SUGGESTION,
        { component: "sink_a", message: "Msg A", severity: "info" },
        { component: "sink_b", message: "Msg B", severity: "info" },
      ];
      useSessionStore.setState({
        compositionState: makeComposition(1, {
          validation_suggestions: manySuggestions,
        }),
      } as never);

      render(<SideRailValidationBanner />);

      const header = screen.getByRole("button", { name: /Suggestions/ });
      expect(header).toHaveAttribute("aria-expanded", "false");

      header.focus();
      await user.keyboard("{Enter}");

      expect(header).toHaveAttribute("aria-expanded", "true");
      expect(
        screen.getByText(/Consider increasing batch size/),
      ).toBeInTheDocument();

      await user.keyboard("{Enter}");

      expect(header).toHaveAttribute("aria-expanded", "false");
    });

    it("collapsible header toggles on Space keypress", async () => {
      const user = userEvent.setup();
      const manySuggestions = [
        SUGGESTION,
        { component: "sink_a", message: "Msg A", severity: "info" },
        { component: "sink_b", message: "Msg B", severity: "info" },
      ];
      useSessionStore.setState({
        compositionState: makeComposition(1, {
          validation_suggestions: manySuggestions,
        }),
      } as never);

      render(<SideRailValidationBanner />);

      const header = screen.getByRole("button", { name: /Suggestions/ });
      expect(header).toHaveAttribute("aria-expanded", "false");

      header.focus();
      await user.keyboard(" ");

      expect(header).toHaveAttribute("aria-expanded", "true");
      expect(
        screen.getByText(/Consider increasing batch size/),
      ).toBeInTheDocument();

      await user.keyboard(" ");

      expect(header).toHaveAttribute("aria-expanded", "false");
    });
  });

  it("names the suggestion's component by its plain phrase, not the raw id, and reacts to a mounted flag flip", async () => {
    const user = userEvent.setup();
    // Suggestions live on compositionState.validation_suggestions (see the
    // SUGGESTION-constant tests above), not on validationResult — the brief's
    // illustrative snippet put them on the wrong store; corrected to match
    // SideRailValidationBanner's actual `compositionState?.validation_suggestions`
    // read.
    resetStore(usePreferencesStore);
    useSessionStore.setState({
      compositionState: makeComposition(1, {
        validation_suggestions: [
          {
            component: "select_columns",
            error_code: "schema_contract_violation",
            message:
              "Schema contract violation: 'source' -> 'select_columns': required field 'id' is not guaranteed",
            severity: "info",
          },
        ],
      }),
    } as never);
    useExecutionStore.setState({
      validationResult: {
        is_valid: true,
        summary: "Validation passed",
        checks: [
          { name: "graph_structure", passed: true, detail: "Graph structure is valid", affected_nodes: [], outcome_code: null },
        ],
        errors: [],
        warnings: [],
        readiness: { authoring_valid: true, execution_ready: true, completion_ready: true, blockers: [] },
      } as never,
    });

    render(<SideRailValidationBanner />);

    const list = screen.getByRole("list", { name: /suggestions/i });
    expect(list.textContent).not.toMatch(/select_columns:/);
    expect(list.textContent).not.toMatch(/Schema contract violation/);
    expect(screen.getByText(/Schema contract violation/).closest("details")).not.toBeNull();

    // The check list under the pass banner appears only once the flag flips
    // ON A MOUNTED tree — the pass banner must also be expanded (its own
    // independent Show-details toggle, ValidationResult.test.tsx's parallel
    // "shows the check list..." case) since a collapsed banner renders
    // nothing underneath regardless of show_advanced.
    await user.click(
      screen.getByRole("button", { name: "Validation passed. Show details." }),
    );
    expect(screen.queryByText("Graph structure is valid")).not.toBeInTheDocument();
    act(() => usePreferencesStore.setState({ showAdvanced: true }));
    expect(screen.getByText("Graph structure is valid")).toBeInTheDocument();
  });

  // Review round 1, Important-2: the technical-details disclosures sit
  // OUTSIDE the <ul> (required so list.textContent excludes the raw dumps —
  // see the test above), which loses the DOM containment that would
  // otherwise tie a row to its own disclosure. With 2+ suggestions each
  // carrying raw text, every <summary> reading the same generic "Technical
  // details" left no way to tell whose dump was whose.
  it("associates each suggestion's Apply button with its OWN technical-details block, and gives each disclosure a distinguishing humanised summary", () => {
    useSessionStore.setState({
      compositionState: makeComposition(1, {
        validation_suggestions: [
          {
            component: "select_columns",
            error_code: "schema_contract_violation",
            message:
              "Schema contract violation: 'source' -> 'select_columns': required field 'id' is not guaranteed",
            severity: "info",
          },
          {
            component: "sink_a",
            error_code: "schema_contract_violation",
            message:
              "Schema contract violation: 'select_columns' -> 'sink_a': required field 'total' is not guaranteed",
            severity: "info",
          },
        ],
      }),
    } as never);

    render(<SideRailValidationBanner />);

    const applyButtons = screen.getAllByRole("button", { name: /^Apply$/ });
    expect(applyButtons).toHaveLength(2);
    const describedByIds = applyButtons.map((btn) =>
      btn.getAttribute("aria-describedby"),
    );
    expect(describedByIds.every((id) => typeof id === "string" && id.length > 0)).toBe(
      true,
    );
    // Each button points at its OWN disclosure, not a shared one.
    expect(new Set(describedByIds).size).toBe(2);
    for (const id of describedByIds) {
      const details = document.getElementById(id as string);
      expect(details).not.toBeNull();
      expect(details?.tagName).toBe("DETAILS");
    }

    // Each summary carries a distinguishing, HUMANISED label — never the raw
    // component id — so a reader encountering the second disclosure can tell
    // which suggestion it belongs to without relying on DOM order alone.
    const summaries = screen.getAllByText(/^Technical details —/);
    expect(summaries).toHaveLength(2);
    const summaryTexts = summaries.map((el) => el.textContent);
    expect(new Set(summaryTexts).size).toBe(2);
    for (const text of summaryTexts) {
      expect(text).not.toMatch(/select_columns/);
      expect(text).not.toMatch(/sink_a/);
    }

    // list.textContent still excludes both raw dumps (elspeth-27efd1e801) —
    // the association fix must not reintroduce them into the list itself.
    const list = screen.getByRole("list", { name: /suggestions/i });
    expect(list.textContent).not.toMatch(/Schema contract violation/);
  });
});
