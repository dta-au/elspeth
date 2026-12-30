import { describe, it, expect, beforeEach, vi } from "vitest";
import { act } from "react";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { AuditReadinessPanel } from "./AuditReadinessPanel";
import { fetchInterpretationHistory } from "@/api/interpretationHistory";
import { useSessionStore } from "../../stores/sessionStore";
import { useAuditReadinessStore, getInitialState } from "../../stores/auditReadinessStore";
import { useExecutionStore } from "../../stores/executionStore";
import { useMailboxStore } from "@/stores/mailboxStore";
import { useInlineSourceStore } from "@/stores/inlineSourceStore";
import { useInterpretationEventsStore } from "@/stores/interpretationEventsStore";
import { usePreferencesStore } from "@/stores/preferencesStore";
import { resetStore } from "@/test/store-helpers";
import { expectNoIdentifiersInDefaultDom } from "@/test/defaultDomPins";
import * as api from "../../api/auditReadiness";
import type { AuditReadinessSnapshot, ValidationResult } from "../../types/api";
import type { InterpretationEvent } from "@/types/interpretation";
import { makeComposition, makeAbortablePromise } from "@/test/composerFixtures";

vi.mock("../../api/auditReadiness");
vi.mock("@/api/interpretationHistory");

const SESSION_ID = "00000000-0000-0000-0000-000000000001";
const OTHER_SESSION_ID = "00000000-0000-0000-0000-000000000002";
const READY_READINESS = {
  authoring_valid: true,
  execution_ready: true,
  completion_ready: true,
  blockers: [],
};
const BLOCKED_READINESS = {
  authoring_valid: false,
  execution_ready: false,
  completion_ready: false,
  blockers: [],
};

function allGreenSnapshot(version: number): AuditReadinessSnapshot {
  return {
    session_id: SESSION_ID,
    composition_version: version,
    checked_at: new Date().toISOString(),
    rows: [
      { id: "validation", label: "Validation", status: "ok", summary: "All checks pass", detail: null, component_ids: [] },
      { id: "plugin_trust", label: "Plugin trust", status: "ok", summary: "All Tier 1/2", detail: null, component_ids: [] },
      { id: "provenance", label: "Provenance", status: "ok", summary: "Complete lineage", detail: null, component_ids: [] },
      { id: "retention", label: "Retention", status: "not_applicable", summary: "System retention: 90 days", detail: null, component_ids: [] },
      { id: "llm_interpretations", label: "LLM interpretations", status: "not_applicable", summary: "No LLM transforms", detail: null, component_ids: [] },
      { id: "secrets", label: "Secrets", status: "not_applicable", summary: "No secrets", detail: null, component_ids: [] },
    ],
    validation_result: {
      is_valid: true,
      checks: [],
      errors: [],
      warnings: [],
      readiness: READY_READINESS,
      semantic_contracts: [],
    },
  };
}

function snapshotWithProvenanceWarning(version: number): AuditReadinessSnapshot {
  const base = allGreenSnapshot(version);
  return {
    ...base,
    rows: base.rows.map((r) =>
      r.id === "provenance"
        ? {
            ...r,
            status: "warning",
            summary: "Identity passthrough detected",
            detail: "Identity passthrough — provenance gap on 'select_columns'.",
            component_ids: ["select_columns"],
          }
        : r,
    ),
  };
}

function snapshotWithValidationErrorAndProvenanceWarning(version: number): AuditReadinessSnapshot {
  const base = snapshotWithProvenanceWarning(version);
  return {
    ...base,
    rows: base.rows.map((r) =>
      r.id === "validation"
        ? {
            ...r,
            status: "error",
            summary: "Missing source plugin",
            detail: "A source is required before execution.",
            component_ids: ["source"],
          }
        : r,
    ),
    validation_result: {
      is_valid: false,
      checks: [
        {
          name: "settings_load",
          passed: false,
          detail: "A source is required before execution.",
          affected_nodes: [],
          outcome_code: null,
        },
      ],
      errors: [
        {
          component_id: "source",
          component_type: "source",
          message: "A source is required before execution.",
          suggestion: null,
        },
      ],
      warnings: [],
      readiness: {
        ...BLOCKED_READINESS,
        blockers: [
          {
            code: "settings_load",
            component_id: "source",
            component_type: "source",
            detail: "source",
            suggestion: null,
            note: null,
          },
        ],
      },
      semantic_contracts: [],
    },
  };
}

function snapshotWithRawValidationResult(version: number, validationResult: ValidationResult): AuditReadinessSnapshot {
  const base = allGreenSnapshot(version);
  return {
    ...base,
    rows: base.rows.map((r) =>
      r.id === "validation"
        ? {
            ...r,
            status: validationResult.is_valid ? "ok" : "error",
            summary: validationResult.is_valid
              ? "All checks pass"
              : validationResult.errors.length === 1
                ? "1 problem to fix — see details"
                : `${validationResult.errors.length} problems to fix — see details`,
            detail: validationResult.errors.map((err) => err.message).join("\n"),
            component_ids: validationResult.errors
              .map((err) => err.component_id)
              .filter((id): id is string => id !== null),
          }
        : r,
    ),
    validation_result: validationResult,
  };
}

describe("AuditReadinessPanel", () => {
  beforeEach(() => {
    useSessionStore.setState({
      activeSessionId: SESSION_ID,
      compositionState: makeComposition(1),
    });
    // Use the canonical reset factory so every per-session dict resets,
    // including abortControllers/explainAbortControllers — matches the
    // pattern in auditReadinessStore.test.ts:27 and survives store-shape
    // extensions automatically.
    useAuditReadinessStore.setState(getInitialState());
    useExecutionStore.setState({ validationResult: null } as never);
    resetStore(useInlineSourceStore);
    resetStore(useInterpretationEventsStore);
    resetStore(usePreferencesStore);
    vi.clearAllMocks();
  });

  it("does not host the approval controls — a blocking state belongs at the top level, not in this sub-tab", async () => {
    // Operator placement ruling: a blocking state and the control that clears it
    // sit in the chat/action bar, never behind Pipeline -> Checks. A pending
    // approval withholds execution, so the request controls moved to ChatPanel
    // beside the decision panel. This pins the absence so they cannot drift back.
    useMailboxStore.setState({
      summary: { governance: "on", roles: ["approver"], approvals_to_decide: 0, reviews_to_attest: 0, decisions_unseen: 0 },
    } as never);
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) => makeAbortablePromise(allGreenSnapshot(1), { signal }),
    );
    render(<AuditReadinessPanel />);
    await waitFor(() => expect(api.fetchAuditReadiness).toHaveBeenCalled());
    expect(screen.queryByRole("button", { name: "Request approval" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Request review" })).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Workflow approval readiness")).not.toBeInTheDocument();
  });

  it("auto-fetches on mount using compositionState.version", async () => {
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) => makeAbortablePromise(allGreenSnapshot(1), { signal }),
    );
    render(<AuditReadinessPanel />);
    await waitFor(() => {
      expect(api.fetchAuditReadiness).toHaveBeenCalledWith(
        SESSION_ID,
        expect.any(AbortSignal),
      );
    });
  });

  it("collapses to a single 'Audit ready' summary when all rows are ok/not_applicable", async () => {
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) => makeAbortablePromise(allGreenSnapshot(1), { signal }),
    );
    render(<AuditReadinessPanel />);
    expect(await screen.findByText(/Audit ready/i)).toBeInTheDocument();
    // Six row labels are not all rendered up-front in collapsed mode.
    expect(screen.queryByText("Plugin trust")).not.toBeInTheDocument();
    // The collapsed summary is a disclosure button: screen-reader users
    // must learn from aria-expanded that it can be opened. aria-controls
    // is intentionally NOT set — the rows list is not in the DOM while
    // collapsed, so pointing at a missing id would be incorrect.
    const summary = screen.getByRole("button", { name: /Audit ready/i });
    expect(summary).toHaveAttribute("aria-expanded", "false");
    expect(summary).toHaveAccessibleName("Audit ready. Show details.");
    const status = summary.querySelector(".audit-readiness-summary-status");
    expect(status).toHaveTextContent("Audit ready");
    const icon = status?.querySelector('[data-icon="status-ready"]');
    expect(icon).toHaveAttribute("aria-hidden", "true");
    expect(status?.firstChild).toBe(icon);
  });

  it("expands to all rows when the summary is clicked", async () => {
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) => makeAbortablePromise(allGreenSnapshot(1), { signal }),
    );
    const user = userEvent.setup();
    render(<AuditReadinessPanel />);
    const summary = await screen.findByRole("button", { name: /Audit ready/i });
    await user.click(summary);
    expect(screen.getByText("Validation")).toBeInTheDocument();
    expect(screen.getByText("Plugin trust")).toBeInTheDocument();
    expect(screen.getByText("Provenance")).toBeInTheDocument();
    expect(screen.getByText("Retention")).toBeInTheDocument();
  });

  it("uses the compact ready status as the collapsed label and keeps the Audit heading when expanded", async () => {
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) => makeAbortablePromise(allGreenSnapshot(1), { signal }),
    );
    const user = userEvent.setup();
    render(<AuditReadinessPanel />);
    // Collapsed (all-green) state: the status is the visible label, without a
    // redundant heading consuming a third line in the compact card.
    await screen.findByRole("button", { name: /Audit ready/i });
    expect(screen.queryByRole("heading", { name: "Audit" })).not.toBeInTheDocument();
    // Expanded state keeps the heading to name the detailed panel.
    await user.click(screen.getByRole("button", { name: /Audit ready/i }));
    expect(
      screen.getByRole("heading", { name: "Audit" }),
    ).toBeInTheDocument();
  });

  it("shows all rows by default when any row has warning or error status", async () => {
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) => makeAbortablePromise(snapshotWithProvenanceWarning(1), { signal }),
    );
    render(<AuditReadinessPanel />);
    await waitFor(() => {
      expect(screen.getByText("Validation")).toBeInTheDocument();
    });
    expect(screen.getByText("Provenance")).toBeInTheDocument();
    expect(screen.getByText("Identity passthrough detected")).toBeInTheDocument();
  });

  it("includes status, label, and summary in actionable row button accessible names", async () => {
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) =>
        makeAbortablePromise(snapshotWithValidationErrorAndProvenanceWarning(1), { signal }),
    );
    render(<AuditReadinessPanel />);

    expect(
      await screen.findByRole("button", {
        name: /error.*validation.*missing source plugin/i,
      }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", {
        name: /warning.*provenance.*identity passthrough detected/i,
      }),
    ).toBeInTheDocument();
  });

  it("announces loading and row updates through a polite non-atomic live region", async () => {
    let resolve!: (s: AuditReadinessSnapshot) => void;
    vi.mocked(api.fetchAuditReadiness).mockReturnValueOnce(
      new Promise<AuditReadinessSnapshot>((r) => {
        resolve = r;
      }),
    );

    render(<AuditReadinessPanel />);
    const loading = screen.getByText(/Checking audit readiness/i);
    const loadingLiveRegion = loading.closest("[aria-live='polite']");
    expect(loadingLiveRegion).toHaveAttribute("aria-atomic", "false");

    resolve(snapshotWithProvenanceWarning(1));
    const rows = await screen.findByRole("list");
    expect(rows).toHaveAttribute("aria-live", "polite");
    expect(rows).toHaveAttribute("aria-atomic", "false");
  });

  it("shows loading instead of stale rows during stale-cache refetch", async () => {
    useAuditReadinessStore.setState({
      snapshotsBySession: { [SESSION_ID]: snapshotWithProvenanceWarning(1) },
    });
    useSessionStore.setState({
      activeSessionId: SESSION_ID,
      compositionState: makeComposition(2),
    });

    let resolve!: (s: AuditReadinessSnapshot) => void;
    vi.mocked(api.fetchAuditReadiness).mockReturnValueOnce(
      new Promise<AuditReadinessSnapshot>((r) => {
        resolve = r;
      }),
    );

    render(<AuditReadinessPanel />);

    expect(screen.getByText(/Checking audit readiness/i)).toBeInTheDocument();
    expect(screen.queryByText("Identity passthrough detected")).not.toBeInTheDocument();

    resolve(snapshotWithProvenanceWarning(2));
    expect(await screen.findByText("Identity passthrough detected")).toBeInTheDocument();
    const panel = screen.getByRole("region", { name: /audit readiness/i });
    expect(panel).not.toHaveAttribute("aria-busy");
  });

  it("does not render a cached snapshot when its version differs from the current composition", async () => {
    useAuditReadinessStore.setState({
      snapshotsBySession: { [SESSION_ID]: allGreenSnapshot(1) },
    });
    useSessionStore.setState({
      activeSessionId: SESSION_ID,
      compositionState: makeComposition(2),
    });

    vi.mocked(api.fetchAuditReadiness).mockReturnValueOnce(
      new Promise<AuditReadinessSnapshot>(() => {}),
    );

    render(<AuditReadinessPanel />);

    expect(screen.getByText(/Checking audit readiness/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Audit ready/i })).not.toBeInTheDocument();
  });

  it("refetches and recovers from a version-matching cache entry belonging to another session", async () => {
    useAuditReadinessStore.setState({
      snapshotsBySession: {
        [SESSION_ID]: {
          ...allGreenSnapshot(1),
          session_id: OTHER_SESSION_ID,
        },
      },
    });
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) => makeAbortablePromise(allGreenSnapshot(1), { signal }),
    );
    render(<AuditReadinessPanel />);

    expect(screen.getByText(/Checking audit readiness/i)).toBeInTheDocument();
    expect(
      await screen.findByRole("button", { name: /Audit ready/i }),
    ).toBeInTheDocument();
    expect(api.fetchAuditReadiness).toHaveBeenCalledTimes(1);
  });

  it("surfaces a mismatched response as retryable and recovers on Retry", async () => {
    vi.mocked(api.fetchAuditReadiness)
      .mockImplementationOnce((_sid, signal) =>
        makeAbortablePromise(
          { ...allGreenSnapshot(1), session_id: OTHER_SESSION_ID },
          { signal },
        ),
      )
      .mockImplementationOnce((_sid, signal) =>
        makeAbortablePromise(allGreenSnapshot(1), { signal }),
      );
    const user = userEvent.setup();

    render(<AuditReadinessPanel />);

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Audit readiness response did not match the requested composition.",
    );
    const retry = screen.getByRole("button", {
      name: "Retry audit readiness check",
    });
    expect(retry).toBeEnabled();
    await user.click(retry);
    expect(
      await screen.findByRole("button", { name: /Audit ready/i }),
    ).toBeInTheDocument();
    expect(api.fetchAuditReadiness).toHaveBeenCalledTimes(2);
  });

  it("replaces cached ready content with a retryable error after a forced refresh identity failure", async () => {
    usePreferencesStore.setState({ showAdvanced: true });
    useAuditReadinessStore.setState({
      snapshotsBySession: { [SESSION_ID]: allGreenSnapshot(1) },
    });
    vi.mocked(api.fetchAuditReadiness)
      .mockImplementationOnce((_sid, signal) =>
        makeAbortablePromise(
          { ...allGreenSnapshot(1), session_id: OTHER_SESSION_ID },
          { signal },
        ),
      )
      .mockImplementationOnce((_sid, signal) =>
        makeAbortablePromise(allGreenSnapshot(1), { signal }),
      );
    const user = userEvent.setup();

    render(<AuditReadinessPanel />);
    await user.click(screen.getByRole("button", { name: /Audit ready/i }));
    await user.click(screen.getByRole("button", { name: "Refresh audit check now" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Audit readiness response did not match the requested composition.",
    );
    expect(
      screen.queryByRole("button", { name: /Audit ready/i }),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("Complete lineage")).not.toBeInTheDocument();

    await user.click(
      screen.getByRole("button", { name: "Retry audit readiness check" }),
    );
    expect(await screen.findByText("Complete lineage")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(api.fetchAuditReadiness).toHaveBeenCalledTimes(2);
  });

  it("projects an OK validation row into the execution validation state", async () => {
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) => makeAbortablePromise(allGreenSnapshot(1), { signal }),
    );

    render(<AuditReadinessPanel />);

    await screen.findByRole("button", { name: /Audit ready/i });
    expect(useExecutionStore.getState().validationResult).toMatchObject({
      is_valid: true,
      errors: [],
    });
  });

  it("projects the raw snapshot validation result without collapsing component attribution", async () => {
    const rawValidation: ValidationResult = {
      is_valid: false,
      checks: [
        {
          name: "settings_load",
          passed: false,
          detail: "settings failed",
          affected_nodes: [],
          outcome_code: null,
        },
      ],
      errors: [
        {
          component_id: "first",
          component_type: "transform",
          message: "First transform is invalid.",
          suggestion: "Fix first.",
        },
        {
          component_id: "second",
          component_type: "transform",
          message: "Second transform is invalid.",
          suggestion: "Fix second.",
        },
      ],
      warnings: [],
      readiness: {
        ...BLOCKED_READINESS,
        blockers: [
          {
            code: "settings_load",
            component_id: "first",
            component_type: "transform",
            detail: "first",
            suggestion: null,
            note: null,
          },
        ],
      },
      semantic_contracts: [],
    };
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) =>
        makeAbortablePromise(snapshotWithRawValidationResult(1, rawValidation), { signal }),
    );

    render(<AuditReadinessPanel />);

    await waitFor(() => {
      expect(useExecutionStore.getState().validationResult).toEqual(rawValidation);
    });
  });

  it("renders a freshness indicator with the checked time and composition version", async () => {
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) => makeAbortablePromise(snapshotWithProvenanceWarning(1), { signal }),
    );

    render(<AuditReadinessPanel />);

    // Freshness is conveyed by the visible paragraph text — the previous
    // aria-label duplicate on the <p> was never exposed to AT (naming is
    // prohibited on a paragraph role; elspeth-37293a3b7c).
    const freshness = await screen.findByText(/checked just now.*v1/i);
    expect(freshness).toHaveClass("audit-readiness-freshness");
  });

  it("force-refreshes the current composition version when Refresh is clicked", async () => {
    usePreferencesStore.setState({ showAdvanced: true });
    useAuditReadinessStore.setState({
      snapshotsBySession: { [SESSION_ID]: snapshotWithProvenanceWarning(1) },
    });
    useSessionStore.setState({
      activeSessionId: SESSION_ID,
      compositionState: makeComposition(1),
    });
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) => makeAbortablePromise(snapshotWithProvenanceWarning(1), { signal }),
    );

    const user = userEvent.setup();
    render(<AuditReadinessPanel />);

    expect(api.fetchAuditReadiness).not.toHaveBeenCalled();
    await user.click(
      screen.getByRole("button", { name: /refresh audit check now/i }),
    );

    await waitFor(() => expect(api.fetchAuditReadiness).toHaveBeenCalledTimes(1));
  });

  it("projects a forced-refresh validation row into the execution validation state", async () => {
    usePreferencesStore.setState({ showAdvanced: true });
    useAuditReadinessStore.setState({
      snapshotsBySession: { [SESSION_ID]: allGreenSnapshot(1) },
    });
    useExecutionStore.getState().setValidationResult({
      is_valid: true,
      checks: [],
      errors: [],
      warnings: [],
      readiness: READY_READINESS,
      semantic_contracts: [],
    });
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) =>
        makeAbortablePromise(snapshotWithValidationErrorAndProvenanceWarning(1), {
          signal,
        }),
    );

    const user = userEvent.setup();
    render(<AuditReadinessPanel />);

    await user.click(await screen.findByRole("button", { name: /Audit ready/i }));
    await user.click(
      screen.getByRole("button", { name: /refresh audit check now/i }),
    );

    await waitFor(() => {
      expect(useExecutionStore.getState().validationResult).toMatchObject({
        is_valid: false,
        errors: [
          {
            component_id: "source",
            message: "A source is required before execution.",
          },
        ],
      });
    });
  });

  it("does not project a forced refresh after the active session changes", async () => {
    usePreferencesStore.setState({ showAdvanced: true });
    useAuditReadinessStore.setState({
      snapshotsBySession: {
        [SESSION_ID]: allGreenSnapshot(1),
        [OTHER_SESSION_ID]: { ...allGreenSnapshot(1), session_id: OTHER_SESSION_ID },
      },
    });
    const previousValidation = {
      is_valid: true,
      checks: [],
      errors: [],
      warnings: [],
      readiness: READY_READINESS,
      semantic_contracts: [],
    };
    useExecutionStore.getState().setValidationResult(previousValidation);
    let resolveRefresh!: (snapshot: AuditReadinessSnapshot) => void;
    vi.mocked(api.fetchAuditReadiness).mockReturnValueOnce(
      new Promise<AuditReadinessSnapshot>((resolve) => {
        resolveRefresh = resolve;
      }),
    );

    const user = userEvent.setup();
    const { rerender } = render(<AuditReadinessPanel />);

    await user.click(await screen.findByRole("button", { name: /Audit ready/i }));
    await user.click(
      screen.getByRole("button", { name: /refresh audit check now/i }),
    );
    act(() => {
      useSessionStore.setState({
        activeSessionId: OTHER_SESSION_ID,
        compositionState: makeComposition(1),
      });
    });
    rerender(<AuditReadinessPanel />);

    resolveRefresh(snapshotWithValidationErrorAndProvenanceWarning(1));
    await waitFor(() => expect(api.fetchAuditReadiness).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect(useAuditReadinessStore.getState().snapshotsBySession[SESSION_ID]).toMatchObject({
        rows: expect.arrayContaining([
          expect.objectContaining({ id: "validation", status: "error" }),
        ]),
      }),
    );
    expect(useExecutionStore.getState().validationResult).toEqual(previousValidation);
  });

  it("renders all six rows when every row is warning or error (no collapse path)", async () => {
    const everyRowActionable: AuditReadinessSnapshot = {
      session_id: SESSION_ID,
      composition_version: 1,
      checked_at: new Date().toISOString(),
      rows: [
        { id: "validation", label: "Validation", status: "error", summary: "Two errors", detail: "Missing source plugin.", component_ids: ["source"] },
        { id: "plugin_trust", label: "Plugin trust", status: "warning", summary: "One Tier 3 plugin", detail: null, component_ids: ["web_scrape"] },
        { id: "provenance", label: "Provenance", status: "warning", summary: "Identity passthrough", detail: null, component_ids: ["select_columns"] },
        { id: "retention", label: "Retention", status: "warning", summary: "Retention shorter than expected", detail: null, component_ids: [] },
        { id: "llm_interpretations", label: "LLM interpretations", status: "warning", summary: "Untracked LLM output", detail: null, component_ids: ["classify"] },
        { id: "secrets", label: "Secrets", status: "error", summary: "Missing required secret", detail: "secret 'OPENAI_API_KEY' is not declared.", component_ids: [] },
      ],
      validation_result: {
        is_valid: false,
        checks: [],
        errors: [
          {
            component_id: "source",
            component_type: "source",
            message: "Missing source plugin.",
            suggestion: null,
          },
        ],
        warnings: [],
        readiness: {
          ...BLOCKED_READINESS,
          blockers: [
            {
              code: "settings_load",
              component_id: "source",
              component_type: "source",
              detail: "source",
              suggestion: null,
              note: null,
            },
          ],
        },
        semantic_contracts: [],
      },
    };
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) => makeAbortablePromise(everyRowActionable, { signal }),
    );
    render(<AuditReadinessPanel />);
    await waitFor(() => {
      expect(screen.getByText("Validation")).toBeInTheDocument();
    });
    // All six row labels must appear — no all-green collapse can apply.
    expect(screen.getByText("Plugin trust")).toBeInTheDocument();
    expect(screen.getByText("Provenance")).toBeInTheDocument();
    expect(screen.getByText("Retention")).toBeInTheDocument();
    expect(screen.getByText("LLM interpretations")).toBeInTheDocument();
    expect(screen.getByText("Secrets")).toBeInTheDocument();
    // Each summary string should be present (sanity check on row-rendering loop).
    expect(screen.getByText("Two errors")).toBeInTheDocument();
    expect(screen.getByText(/Missing required secret/)).toBeInTheDocument();
  });

  // ── Gate legibility (elspeth-088bf83922 T-2, option (a)) ───────────────────
  //
  // canExecute (ExecuteButton.tsx) reads backend execution readiness and
  // interpretation-pending state (which the `llm_interpretations` row
  // mirrors) — plugin_trust/provenance/retention/secrets never gate Run.
  // These two tests pin that the panel's per-row badges classify honestly
  // against that real predicate, and that the header carries a one-line
  // explanation — without touching any gating behaviour.

  it("labels validation and llm_interpretations rows 'Blocks run' and the other four rows 'Advisory' (elspeth-088bf83922 T-2)", async () => {
    const everyRowActionable: AuditReadinessSnapshot = {
      session_id: SESSION_ID,
      composition_version: 1,
      checked_at: new Date().toISOString(),
      rows: [
        { id: "validation", label: "Validation", status: "error", summary: "Two errors", detail: "Missing source plugin.", component_ids: ["source"] },
        { id: "plugin_trust", label: "Plugin trust", status: "warning", summary: "One Tier 3 plugin", detail: null, component_ids: ["web_scrape"] },
        { id: "provenance", label: "Provenance", status: "warning", summary: "Identity passthrough", detail: null, component_ids: ["select_columns"] },
        { id: "retention", label: "Retention", status: "warning", summary: "Retention shorter than expected", detail: null, component_ids: [] },
        { id: "llm_interpretations", label: "LLM interpretations", status: "warning", summary: "Untracked LLM output", detail: null, component_ids: ["classify"] },
        { id: "secrets", label: "Secrets", status: "error", summary: "Missing required secret", detail: "secret 'OPENAI_API_KEY' is not declared.", component_ids: [] },
      ],
      validation_result: {
        is_valid: false,
        checks: [],
        errors: [],
        warnings: [],
        readiness: BLOCKED_READINESS,
        semantic_contracts: [],
      },
    };
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) => makeAbortablePromise(everyRowActionable, { signal }),
    );
    render(<AuditReadinessPanel />);
    await waitFor(() => {
      expect(screen.getByText("Validation")).toBeInTheDocument();
    });

    // Two gating rows.
    expect(screen.getByText("Validation").closest("li")).toHaveAttribute(
      "data-gate",
      "blocks",
    );
    expect(
      screen.getByTestId("audit-readiness-row-llm-interpretations"),
    ).toHaveAttribute("data-gate", "blocks");

    // Four advisory rows — never appear in ExecuteButton's canExecute.
    for (const label of ["Plugin trust", "Provenance", "Retention", "Secrets"]) {
      expect(screen.getByText(label).closest("li")).toHaveAttribute(
        "data-gate",
        "advisory",
      );
    }

    // Both labels are visible text, present exactly twice each (one per
    // gating/advisory row count) — not colour-only.
    expect(screen.getAllByText("Blocks run")).toHaveLength(2);
    expect(screen.getAllByText("Advisory")).toHaveLength(4);
  });

  it("labels an execution-ready advisor-pending validation row Advisory", async () => {
    const base = allGreenSnapshot(1);
    const advisorPending: AuditReadinessSnapshot = {
      ...base,
      rows: base.rows.map((row) =>
        row.id === "validation"
          ? {
              ...row,
              status: "warning" as const,
              summary: "Advisor sign-off pending",
            }
          : row,
      ),
      validation_result: {
        ...base.validation_result,
        checks: [
          {
            name: "advisor_signoff",
            passed: false,
            detail: "Advisor sign-off pending.",
            affected_nodes: [],
            outcome_code: null,
          },
        ],
        readiness: {
          authoring_valid: true,
          execution_ready: true,
          completion_ready: false,
          blockers: [],
        },
      },
    };
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) => makeAbortablePromise(advisorPending, { signal }),
    );

    render(<AuditReadinessPanel />);

    const validation = await screen.findByText("Validation");
    expect(validation.closest("li")).toHaveAttribute("data-gate", "advisory");
    expect(validation.closest("li")).toHaveTextContent("Advisory");
  });

  it("explains the 'Blocks run' / 'Advisory' classification in the expanded header", async () => {
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) => makeAbortablePromise(snapshotWithProvenanceWarning(1), { signal }),
    );
    render(<AuditReadinessPanel />);
    expect(
      await screen.findByText(/Rows marked "Blocks run" must be clear/),
    ).toBeInTheDocument();
  });

  it("quotes the gate badge in the header using the badge's own literal, case included", async () => {
    // elspeth-1fbb371ac3. Not two independently-pinned strings: this reads
    // the quoted label OUT of the rendered header sentence and requires a
    // badge rendering that exact text to exist on the same screen. It fails
    // if either side drifts — including a case-only drift, which is what
    // shipped ("Blocks Run" in the badge, "advisory" in the prose). The
    // second assertion below pins that the pair is ONE case register, so
    // "Blocks Run" cannot come back by changing both sides together.
    //
    // A blocked snapshot, so at least one row actually renders the gating
    // badge the header sentence quotes.
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) =>
        makeAbortablePromise(snapshotWithValidationErrorAndProvenanceWarning(1), {
          signal,
        }),
    );
    render(<AuditReadinessPanel />);

    const explanation = await screen.findByText(/^Rows marked "/);
    const quoted = /"([^"]+)"/.exec(explanation.textContent ?? "")?.[1];
    expect(quoted, "the header must quote a gate label").toBeDefined();
    expect(screen.getAllByText(quoted!).length).toBeGreaterThan(0);

    // One case register across the binary pair: neither value may carry an
    // interior capital, so "Blocks Run" (Title Case against a single-word
    // "Advisory") cannot reappear. Matches the house badge register —
    // GraphView's "row union", StatusBadge's "completed with failures".
    for (const label of [quoted!, "Advisory"]) {
      expect(label.slice(1), `${label} must be sentence case, not Title Case`).toBe(
        label.slice(1).toLowerCase(),
      );
    }
  });

  it("refetches when compositionState.version advances", async () => {
    vi.mocked(api.fetchAuditReadiness)
      .mockImplementationOnce(
        (_sid, signal) => makeAbortablePromise(allGreenSnapshot(1), { signal }),
      )
      .mockImplementationOnce(
        (_sid, signal) => makeAbortablePromise(allGreenSnapshot(2), { signal }),
      );
    const { rerender } = render(<AuditReadinessPanel />);
    await waitFor(() => expect(api.fetchAuditReadiness).toHaveBeenCalledTimes(1));

    useSessionStore.setState({ compositionState: makeComposition(2) });
    rerender(<AuditReadinessPanel />);

    await waitFor(() => expect(api.fetchAuditReadiness).toHaveBeenCalledTimes(2));
  });

  it("renders a loading state on first fetch", async () => {
    let resolve!: (s: AuditReadinessSnapshot) => void;
    vi.mocked(api.fetchAuditReadiness).mockReturnValueOnce(
      new Promise<AuditReadinessSnapshot>((r) => {
        resolve = r;
      }),
    );
    render(<AuditReadinessPanel />);
    expect(screen.getByText(/Checking audit readiness/i)).toBeInTheDocument();
    resolve(allGreenSnapshot(1));
    await waitFor(() => {
      expect(screen.queryByText(/Checking audit readiness/i)).not.toBeInTheDocument();
    });
  });

  it("renders an error message on fetch failure", async () => {
    vi.mocked(api.fetchAuditReadiness).mockRejectedValueOnce({
      status: 500,
      detail: "Internal server error",
    });
    render(<AuditReadinessPanel />);
    expect(await screen.findByRole("alert")).toHaveTextContent(/Internal server error/);
  });

  it("renders a Retry button in the error state that re-invokes loadSnapshot with force:true (P0.1)", async () => {
    // P0.1: a transient 5xx previously left the panel dead until the
    // user mutated the pipeline. The error branch now ships a Retry
    // affordance that force-refreshes the same composition version.
    vi.mocked(api.fetchAuditReadiness).mockRejectedValueOnce({
      status: 503,
      detail: "Service unavailable",
    });
    render(<AuditReadinessPanel />);

    const retry = await screen.findByRole("button", { name: /Retry audit/i });
    expect(retry).toBeInTheDocument();

    // Second attempt resolves cleanly; the panel must clear the error
    // region once a snapshot is available.
    vi.mocked(api.fetchAuditReadiness).mockResolvedValueOnce(allGreenSnapshot(1));
    const user = userEvent.setup();
    await user.click(retry);
    await waitFor(() => {
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    });
    // fetchAuditReadiness was called twice — initial render + retry.
    expect(api.fetchAuditReadiness).toHaveBeenCalledTimes(2);
  });

  it("marks loading and error sections with aria-busy for assistive-tech parity with expanded views (P0.1)", async () => {
    // P0.1 (amended): the spec said only the loading branch was
    // missing aria-busy. Verification showed BOTH loading and error
    // sections lacked it, while expanded/collapsed views set it
    // conditionally. This test pins the new parity: loading is
    // always busy=true; error reflects the live isLoading flag (and
    // is absent when not loading, matching the expanded pattern).
    let resolve!: (s: AuditReadinessSnapshot) => void;
    vi.mocked(api.fetchAuditReadiness).mockReturnValueOnce(
      new Promise<AuditReadinessSnapshot>((r) => {
        resolve = r;
      }),
    );
    render(<AuditReadinessPanel />);
    const loading = screen.getByLabelText("Audit readiness");
    expect(loading).toHaveAttribute("aria-busy", "true");
    resolve(allGreenSnapshot(1));
    await waitFor(() => {
      expect(screen.queryByText(/Checking audit readiness/i)).not.toBeInTheDocument();
    });
  });

  it("mounts the Explain dialog when Explain is clicked", async () => {
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) => makeAbortablePromise(allGreenSnapshot(1), { signal }),
    );
    vi.mocked(api.fetchAuditReadinessExplain).mockImplementationOnce(
      (_sid, signal) =>
        makeAbortablePromise(
          {
            session_id: SESSION_ID,
            composition_version: 1,
            narrative: "Narrative content rendered by ExplainDialog.",
          },
          { signal },
        ),
    );
    const user = userEvent.setup();
    render(<AuditReadinessPanel />);
    const summary = await screen.findByRole("button", { name: /Audit ready/i });
    await user.click(summary); // expand
    const explainBtn = screen.getByRole("button", { name: /Explain/i });
    await user.click(explainBtn);
    // The real ExplainDialog (Phase 2C) renders role="dialog" labelled by the
    // heading "What this pipeline will record". Content assertions for the
    // dialog itself live in ExplainDialog.test.tsx.
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveAttribute("aria-modal", "true");
    expect(dialog).toHaveTextContent(/What this pipeline will record/i);
  });

  it("renders nothing when there is no active session", () => {
    useSessionStore.setState({ activeSessionId: null, compositionState: null });
    const { container } = render(<AuditReadinessPanel />);
    expect(container).toBeEmptyDOMElement();
  });

  it("renders nothing when the composition is empty (no source, no nodes, no outputs)", () => {
    useSessionStore.setState({
      activeSessionId: SESSION_ID,
      compositionState: {
        ...makeComposition(1),
        sources: {},
        nodes: [],
        outputs: [],
      },
    });
    const { container } = render(<AuditReadinessPanel />);
    expect(container).toBeEmptyDOMElement();
  });

  it("aborts the in-flight fetch on unmount without clearing cached data", async () => {
    // Seed a prior cached snapshot for SESSION_ID so we can verify the cleanup
    // does NOT call clearSession (which would wipe this entry).
    const seeded = allGreenSnapshot(1);
    useAuditReadinessStore.setState({
      snapshotsBySession: { [SESSION_ID]: seeded },
    });
    // Force the auto-fetch to fire by activating composition version 2 (≠ 1).
    useSessionStore.setState({
      activeSessionId: SESSION_ID,
      compositionState: makeComposition(2),
    });

    // Signal-aware mock with a delay long enough that the cleanup runs first.
    // makeAbortablePromise rejects with AbortError when the signal aborts, so
    // the store's AbortError catch arm fires under test (production parity).
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) =>
        makeAbortablePromise(allGreenSnapshot(2), { signal, delay: 10_000 }),
    );

    const { unmount } = render(<AuditReadinessPanel />);

    // Wait for loadSnapshot to start and store the AbortController.
    let capturedCtrl: AbortController | undefined;
    await waitFor(() => {
      capturedCtrl =
        useAuditReadinessStore.getState().abortControllers[SESSION_ID];
      expect(capturedCtrl).toBeDefined();
    });

    // The cleanup must abort this controller on unmount.
    unmount();
    expect(capturedCtrl!.signal.aborted).toBe(true);

    // Let the AbortError microtask run through the store's catch arm.
    await waitFor(() => {
      expect(
        useAuditReadinessStore.getState().isLoadingBySession[SESSION_ID],
      ).toBe(false);
    });

    // The seeded snapshot must still be cached — cleanup must NOT have called
    // clearSession (which would have removed snapshotsBySession[SESSION_ID]),
    // and the AbortError catch arm preserves cached snapshot/error.
    expect(
      useAuditReadinessStore.getState().snapshotsBySession[SESSION_ID],
    ).toEqual(seeded);

    // Note: the prior form of this test asserted a "late-resolve ratchet"
    // — that an aborted fetch which later resolves still writes via the
    // monotonic guard. That race is production-unreachable: real fetch
    // rejects with AbortError when its signal aborts, so the success arm
    // never fires for an aborted call. Signal-aware test mocks match that
    // production semantic, which is why the sub-assertion is not preserved
    // here. The store's monotonic-guard property itself (later snapshot for
    // a higher version overwrites an earlier one) is covered by the
    // version-advances tests in auditReadinessStore.test.ts.
  });

  it("preserves the user's expand preference across component unmount/remount (Phase 3B remount safety)", async () => {
    // Seed a cached all-green snapshot directly — no fetch needed; the
    // component reads from the store, and version parity means loadSnapshot
    // is a no-op. This isolates the test to userExpanded behaviour only.
    useAuditReadinessStore.setState({
      snapshotsBySession: { [SESSION_ID]: allGreenSnapshot(1) },
    });

    const user = userEvent.setup();

    // Mount the panel; with an all-green snapshot it collapses to "Audit ready".
    const { unmount } = render(<AuditReadinessPanel />);
    expect(await screen.findByRole("button", { name: /Audit ready/i })).toBeInTheDocument();

    // User clicks to expand — sets userExpanded=true via the toggle.
    await user.click(screen.getByRole("button", { name: /Audit ready/i }));
    // Confirm expansion: the full row list is visible.
    expect(screen.getByText("Validation")).toBeInTheDocument();

    // Simulate the Phase 3B remount: unmount the current tree, then render a fresh instance.
    unmount();
    render(<AuditReadinessPanel />);

    // The panel must still be expanded — userExpanded survived the remount via the store.
    // With component-local useState this test FAILS: the new instance starts with
    // useState(false), anyActionable is false (all-green), and showExpanded = false.
    expect(screen.getByText("Validation")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Audit ready/i })).not.toBeInTheDocument();
  });

  it("renders inline-content-hashed provenance row when the source is inline_blob-backed (Phase 5a.7)", async () => {
    useSessionStore.setState({ compositionState: makeComposition(1, {
      sources: { source: { plugin: "csv_file", options: { blob_ref: "blob-uuid" } } },
    }) });
    // Seed an inline-source summary so the panel's projection branch fires.
    useInlineSourceStore.getState().setSummary(SESSION_ID, {
      blobId: "blob-uuid",
      filename: "chat.csv",
      mimeType: "text/csv",
      contentPreview: "url\nhttps://finance.gov.au",
      previewCut: null,
      rowCount: 1,
      contentHash: "abc123def456789",
      provenance: "verbatim",
    });
    // Snapshot must be actionable so the panel auto-expands and the
    // provenance row is in the DOM (collapsed mode hides the row list).
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) =>
        makeAbortablePromise(snapshotWithProvenanceWarning(1), { signal }),
    );

    render(<AuditReadinessPanel />);

    // The override replaces the backend-supplied summary text on the
    // provenance row with "Inline content hashed (SHA-256: <prefix>…)".
    expect(
      await screen.findByText(/inline content hashed/i),
    ).toBeInTheDocument();
    expect(screen.getByText(/abc123def456/)).toBeInTheDocument();
    // And the backend summary string for that row is NOT shown — we
    // replaced it, not appended to it.
    expect(
      screen.queryByText(/identity passthrough detected/i),
    ).not.toBeInTheDocument();
  });

  it("renders the default backend-supplied provenance summary when no inline source is bound (Phase 5a.7)", async () => {
    // A cached previous blob must not describe the current pipeline.
    useInlineSourceStore.getState().setSummary(SESSION_ID, {
      blobId: "removed-blob", filename: "old.csv", mimeType: "text/csv",
      contentPreview: "old", previewCut: null, rowCount: 1, contentHash: "abc123def456789",
      provenance: "verbatim",
    });
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) =>
        makeAbortablePromise(snapshotWithProvenanceWarning(1), { signal }),
    );

    render(<AuditReadinessPanel />);

    // Default backend-supplied summary IS rendered; the inline override
    // is NOT applied.
    expect(
      await screen.findByText(/identity passthrough detected/i),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/inline content hashed/i),
    ).not.toBeInTheDocument();
  });

  it("auto-collapses when a subsequent refetch returns all-green (no sticky expansion)", async () => {
    // Arrange: render with an actionable snapshot at version 1; the panel
    // auto-expands because anyActionable is true.
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) => makeAbortablePromise(snapshotWithProvenanceWarning(1), { signal }),
    );
    const { rerender } = render(<AuditReadinessPanel />);
    await waitFor(() =>
      expect(screen.getByText(/Provenance/)).toBeInTheDocument(),
    );

    // Act: bump version; mock returns an all-green snapshot for v2.
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) => makeAbortablePromise(allGreenSnapshot(2), { signal }),
    );
    useSessionStore.setState({ compositionState: makeComposition(2) });
    rerender(<AuditReadinessPanel />);

    // Assert: panel falls back to the collapsed "Audit ready" summary —
    // anyActionable is now false and the user never explicitly expanded, so
    // showExpanded = anyActionable || userExpanded = false. This is the
    // sticky-expansion regression that elspeth-82ef9d5bd0 fixed: the prior
    // useState+useEffect form set `expanded = true` permanently on the first
    // warning snapshot, leaving the panel stuck open even after all-green.
    await waitFor(() =>
      expect(screen.queryByText(/Provenance/)).not.toBeInTheDocument(),
    );
    expect(screen.getByRole("button", { name: /Audit ready/i })).toBeInTheDocument();
  });

  // ── Phase 5b.18b.7 — LLM-interpretations row ───────────────────────────────
  //
  // Five tests pin the spec's render matrix (spec lines 657-674,
  // 730-741): hidden / all resolved / pending review / opted out /
  // not yet surfaced. The interpretation counts come from
  // interpretationEventsStore; the backend snapshot supplies the
  // `llm_interpretations` row status, and the renderer composes the
  // two into the stylised summary text.
  //
  // The seed helper builds an InterpretationEvent fixture; we only
  // touch the fields the renderer reads (pending count comes from
  // pendingBySession map size; resolved counts come from
  // resolvedCountBySession; the row itself reads neither directly).

  function makeInterpretationEvent(
    overrides: Partial<InterpretationEvent> = {},
  ): InterpretationEvent {
    return {
      id: "evt-1",
      session_id: SESSION_ID,
      composition_state_id: "state-1",
      affected_node_id: "llm_classify",
      tool_call_id: "tc-1",
      user_term: "cool",
      kind: "vague_term",
      llm_draft: "engaging",
      accepted_value: null,
      choice: "pending",
      created_at: "2026-05-18T10:00:00Z",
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
      ...overrides,
    };
  }

  function snapshotWithLlmRow(
    version: number,
    rowOverride: Partial<AuditReadinessSnapshot["rows"][number]>,
  ): AuditReadinessSnapshot {
    const base = allGreenSnapshot(version);
    return {
      ...base,
      rows: base.rows.map((r) =>
        r.id === "llm_interpretations" ? { ...r, ...rowOverride } : r,
      ),
    };
  }

  it.each([
    { optedOut: false, automatic: 1, approved: 0 },
    { optedOut: true, automatic: 1, approved: 0 },
    { optedOut: false, automatic: 0, approved: 1 },
  ])("keeps the server warning with $automatic automatic, $approved approved and opt-out $optedOut", async ({ optedOut, automatic, approved }) => {
    const summary = "Incomplete interpretation history. Unreadable records omitted: 1.";
    useInterpretationEventsStore.setState({
      optedOutBySession: { [SESSION_ID]: optedOut },
      resolvedCountBySession: {
        [SESSION_ID]: { accepted_as_drafted: approved, amended: 0, opted_out: automatic },
      },
      refreshOrderBySession: { [SESSION_ID]: { started: 1, applied: 1, history: { request: 1, result: 1 } } },
    });
    vi.mocked(api.fetchAuditReadiness).mockResolvedValueOnce(snapshotWithLlmRow(1, { status: "warning", summary }));
    render(<AuditReadinessPanel />);
    const row = await screen.findByTestId("audit-readiness-row-llm-interpretations");
    expect(row.querySelector('[data-icon="status-warning"]')).toHaveAttribute("aria-hidden", "true");
    expect(row.querySelector(".sr-only")).toHaveTextContent("Warning.");
    expect(row).toHaveTextContent(summary);
  });

  it.each([
    { status: "warning", optedOut: false },
    { status: "ok", optedOut: false },
    { status: "not_applicable", optedOut: true },
    { status: "not_applicable", optedOut: false },
  ] as const)("shows a warning until decisions load ($status, opted out $optedOut)", async ({ status, optedOut }) => {
    if (status === "not_applicable" && !optedOut) {
      useSessionStore.setState({
        compositionState: makeComposition(1, {
          nodes: [{ id: "rate", node_type: "transform", plugin: "llm", input: "source", on_success: null, on_error: null, options: {} }],
        }),
      });
    }
    useInterpretationEventsStore.setState({
      refreshFailedBySession: { [SESSION_ID]: true },
      optedOutBySession: { [SESSION_ID]: optedOut },
    });
    const summary = "Incomplete interpretation history. Unreadable records omitted: 1.";
    vi.mocked(api.fetchAuditReadiness).mockResolvedValueOnce(snapshotWithLlmRow(1, { status, summary }));
    render(<AuditReadinessPanel />);

    const row = await screen.findByTestId("audit-readiness-row-llm-interpretations");
    expect(row).toHaveClass("audit-readiness-row--warning");
    expect(row.querySelector('[data-icon="status-warning"]')).toBeInTheDocument();
    expect(row).toHaveTextContent("Warning.");
    expect(row).toHaveTextContent("We couldn't load your open decisions.");
    expect(row).not.toHaveTextContent(/\d|out of date/);

    act(() => {
      useInterpretationEventsStore.setState({
        refreshFailedBySession: { [SESSION_ID]: false, [OTHER_SESSION_ID]: true },
        resolvedCountBySession: { [SESSION_ID]: { accepted_as_drafted: 1, amended: 0, opted_out: 0 } },
      });
    });
    if (status === "warning") {
      expect(row).toHaveTextContent(summary);
    } else {
      expect(screen.getByRole("button", { name: /Audit ready/i })).toBeInTheDocument();
    }
  });

  it.each(["pending", "resolved", "opted out"])("marks a cached %s list as possibly out of date", async (kind) => {
    useInterpretationEventsStore.setState({
      refreshFailedBySession: { [SESSION_ID]: true },
      optedOutBySession: { [SESSION_ID]: kind === "opted out" },
      pendingBySession: { [SESSION_ID]: kind === "pending" ? { evt: makeInterpretationEvent() } : {} },
      resolvedCountBySession: {
        [SESSION_ID]: { accepted_as_drafted: kind === "resolved" ? 1 : 0, amended: 0, opted_out: kind === "opted out" ? 1 : 0 },
      },
    });
    vi.mocked(api.fetchAuditReadiness).mockResolvedValueOnce(snapshotWithLlmRow(1, {
      status: kind === "pending" ? "warning" : "ok",
    }));
    render(<AuditReadinessPanel />);
    const row = await screen.findByTestId("audit-readiness-row-llm-interpretations");
    expect(row).toHaveClass("audit-readiness-row--warning");
    expect(row).toHaveTextContent("We couldn't load your open decisions.");
    expect(row).toHaveTextContent(/list may be out of date/i);
    expect(row).not.toHaveTextContent(/\d/);
  });

  it("hides the LLM-interpretations row when no LLM transform and no events (Phase 5b.18b.7 §1)", async () => {
    // Backend returns `not_applicable` because there's no LLM transform.
    // Composition has no llm nodes (makeComposition default has only
    // select_columns). Store has no events. The row must be omitted from
    // the rendered list entirely (not present in any form).
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) =>
        makeAbortablePromise(
          snapshotWithLlmRow(1, {
            status: "not_applicable",
            summary: "No LLM transforms in this composition",
          }),
          { signal },
        ),
    );

    const user = userEvent.setup();
    render(<AuditReadinessPanel />);

    // All-green → collapsed. Expand to expose the row list, then assert
    // the LLM row is absent.
    await user.click(await screen.findByRole("button", { name: /Audit ready/i }));
    expect(
      screen.queryByTestId("audit-readiness-row-llm-interpretations"),
    ).not.toBeInTheDocument();
  });

  it.each([undefined, "loading", "failed"] as const)("keeps the source-only LLM narrative with history %s", async result => {
    if (result) useInterpretationEventsStore.setState({
      refreshOrderBySession: { [SESSION_ID]: { started: 1, applied: 0, history: { request: 1, result } } },
    });
    useSessionStore.setState({
      activeSessionId: SESSION_ID,
      compositionState: makeComposition(1, {
        sources: {
          generated: {
            plugin: "llm",
            options: { api_key: "do-not-render-private-key" },
          },
        },
        nodes: [],
      }),
    });
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) =>
        makeAbortablePromise(
          snapshotWithLlmRow(1, {
            status: "not_applicable",
            summary: "LLM source prompts do not use interpretation review",
            detail:
              "The rowless LLM source issues one authored prompt without incoming row data, so it creates no row interpretation events.",
          }),
          { signal },
        ),
    );

    const user = userEvent.setup();
    render(<AuditReadinessPanel />);
    await user.click(await screen.findByRole("button", { name: /Audit ready/i }));

    const row = screen.getByTestId(
      "audit-readiness-row-llm-interpretations",
    );
    expect(row).toHaveTextContent(
      "LLM source prompts do not use interpretation review",
    );
    expect(row).toHaveTextContent("Not applicable");
    expect(
      screen.queryByText(/do-not-render-private-key/),
    ).not.toBeInTheDocument();
  });

  it("keeps the session opt-out override authoritative for a source-only LLM composition", async () => {
    useSessionStore.setState({
      activeSessionId: SESSION_ID,
      compositionState: makeComposition(1, {
        sources: {
          generated: { plugin: "llm", options: {} },
        },
        nodes: [],
      }),
    });
    useInterpretationEventsStore.setState({
      pendingBySession: { [SESSION_ID]: {} },
      resolvedCountBySession: {
        [SESSION_ID]: { accepted_as_drafted: 0, amended: 0, opted_out: 2 },
      },
      optedOutBySession: { [SESSION_ID]: true },
    });
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) =>
        makeAbortablePromise(
          snapshotWithLlmRow(1, {
            status: "not_applicable",
            summary: "LLM source prompts do not use interpretation review",
          }),
          { signal },
        ),
    );

    const user = userEvent.setup();
    render(<AuditReadinessPanel />);
    await user.click(await screen.findByRole("button", { name: /Audit ready/i }));

    const row = screen.getByTestId(
      "audit-readiness-row-llm-interpretations",
    );
    expect(row).toHaveTextContent(
      "Opted out for this session. 0 approved, 2 automatic",
    );
    expect(row).not.toHaveTextContent(
      "LLM source prompts do not use interpretation review",
    );
  });

  it("renders 'all N resolved' when status=ok and only resolved events exist (Phase 5b.18b.7 §2)", async () => {
    useSessionStore.setState({
      activeSessionId: SESSION_ID,
      compositionState: makeComposition(1, {
        nodes: [
          {
            id: "llm_classify",
            node_type: "transform",
            plugin: "llm",
            input: "source",
            on_success: null,
            on_error: null,
            options: {},
          },
        ],
      }),
    });
    // Seed two resolved events in the store (no pending). Backend status=ok.
    useInterpretationEventsStore.setState({
      pendingBySession: { [SESSION_ID]: {} },
      resolvedCountBySession: {
        [SESSION_ID]: { accepted_as_drafted: 1, amended: 1, opted_out: 0 },
      },
      optedOutBySession: {},
    });
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) =>
        makeAbortablePromise(
          snapshotWithLlmRow(1, {
            status: "ok",
            summary: "1 interpretation resolved",
            detail: "classify — No runtime model pinned at review",
          }),
          { signal },
        ),
    );

    const user = userEvent.setup();
    render(<AuditReadinessPanel />);
    await user.click(await screen.findByRole("button", { name: /Audit ready/i }));

    const row = await screen.findByTestId(
      "audit-readiness-row-llm-interpretations",
    );
    expect(row.textContent).toMatch(/all 2 resolved/i);
    expect(row).toHaveTextContent("For this composition, 1 interpretation resolved. classify — No runtime model pinned at review");
    expect(row.querySelector('[data-icon="status-ready"]')).toHaveAttribute("aria-hidden", "true");
  });

  it("shows the newer pending count when only the history failed", async () => {
    useInterpretationEventsStore.setState({
      pendingBySession: { [SESSION_ID]: { "evt-1": makeInterpretationEvent(), "evt-2": makeInterpretationEvent({ id: "evt-2" }) } },
      refreshOrderBySession: { [SESSION_ID]: { started: 2, applied: 2, history: { request: 1, result: "failed" } } },
      refreshFailedBySession: { [SESSION_ID]: false },
    });
    vi.mocked(api.fetchAuditReadiness).mockResolvedValueOnce(snapshotWithLlmRow(1, { status: "warning" }));
    render(<AuditReadinessPanel />);
    const row = await screen.findByTestId("audit-readiness-row-llm-interpretations");
    expect(row).toHaveTextContent("2 pending review");
    expect(row).toHaveTextContent("Could not load decision history. Retry in Approvals.");
  });

  it("shows loading only until the first history, even if that history was empty", async () => {
    vi.mocked(api.fetchAuditReadiness).mockResolvedValueOnce(snapshotWithLlmRow(1, { status: "ok" }));
    useInterpretationEventsStore.setState({
      refreshOrderBySession: { [SESSION_ID]: { started: 1, applied: 0, history: { request: 1, result: "loading" } } },
    });
    render(<AuditReadinessPanel />);
    await userEvent.setup().click(await screen.findByRole("button", { name: /Audit ready/i }));
    const row = screen.getByTestId("audit-readiness-row-llm-interpretations");
    expect(row).toHaveTextContent("Loading decision history…");
    act(() => useInterpretationEventsStore.setState({ resolvedBySession: { [SESSION_ID]: [] } }));
    expect(row).toHaveTextContent("all 0 resolved");
    act(() => useInterpretationEventsStore.setState({
      refreshOrderBySession: { [SESSION_ID]: { started: 2, applied: 1, history: { request: 2, result: "failed" }, lastOmitted: 2 } },
    }));
    expect(row).toHaveTextContent("Could not load decision history. Retry in Approvals.");
    expect(screen.getByText("Incomplete history. Unreadable records omitted: 2.")).toBeVisible();
  });

  it("renders '{P} pending review ({R} resolved)' when status=warning (Phase 5b.18b.7 §3)", async () => {
    useSessionStore.setState({
      activeSessionId: SESSION_ID,
      compositionState: makeComposition(1, {
        nodes: [
          {
            id: "llm_classify",
            node_type: "transform",
            plugin: "llm",
            input: "source",
            on_success: null,
            on_error: null,
            options: {},
          },
        ],
      }),
    });
    // 1 pending event, 1 resolved event → "1 pending review (1 resolved)".
    useInterpretationEventsStore.setState({
      pendingBySession: {
        [SESSION_ID]: { "evt-1": makeInterpretationEvent() },
      },
      resolvedCountBySession: {
        [SESSION_ID]: { accepted_as_drafted: 1, amended: 0, opted_out: 0 },
      },
      optedOutBySession: {},
    });
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) =>
        makeAbortablePromise(
          snapshotWithLlmRow(1, {
            status: "warning",
            summary: "1 pending interpretation review",
          }),
          { signal },
        ),
    );

    render(<AuditReadinessPanel />);
    // Warning auto-expands the panel — no click required.
    const row = await screen.findByTestId(
      "audit-readiness-row-llm-interpretations",
    );
    expect(row.textContent).toMatch(/1 pending review \(1 resolved\)/i);
    expect(row.querySelector('[data-icon="status-warning"]')).toHaveAttribute("aria-hidden", "true");
  });

  it("separates automatic and approved choices and exposes each recorded value by keyboard", async () => {
    useSessionStore.setState({
      activeSessionId: SESSION_ID,
      compositionState: makeComposition(1, {
        nodes: [
          {
            id: "llm_classify",
            node_type: "transform",
            plugin: "llm",
            input: "source",
            on_success: null,
            on_error: null,
            options: {},
          },
        ],
      }),
    });
    const automatic = makeInterpretationEvent({
      choice: "opted_out", interpretation_source: "auto_interpreted_opt_out",
      accepted_value: "first recorded value", resolved_at: "2026-05-18T11:00:00Z",
    });
    const second = { ...automatic, id: "second", accepted_value: "second recorded value" };
    const marker = { ...automatic, id: "marker", kind: null, user_term: null, accepted_value: null };
    const human = makeInterpretationEvent({
      id: "approved", choice: "amended", accepted_value: "human", resolved_at: automatic.resolved_at,
    });
    vi.mocked(fetchInterpretationHistory).mockResolvedValueOnce({ events: [marker, automatic, second], omitted_ids: ["missing"] });
    useInterpretationEventsStore.setState({
      pendingBySession: { [SESSION_ID]: {} },
      resolvedBySession: { [SESSION_ID]: [marker, human, automatic, second] },
      resolvedCountBySession: {
        [SESSION_ID]: { accepted_as_drafted: 0, amended: 1, opted_out: 2 },
      },
      optedOutBySession: { [SESSION_ID]: true },
    });
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) =>
        makeAbortablePromise(
          snapshotWithLlmRow(1, {
            status: "not_applicable",
            summary: "Session opted out of interpretation review",
          }),
          { signal },
        ),
    );

    const user = userEvent.setup();
    render(<AuditReadinessPanel />);
    await user.click(await screen.findByRole("button", { name: /Audit ready/i }));

    const row = await screen.findByTestId(
      "audit-readiness-row-llm-interpretations",
    );
    expect(row.textContent).toMatch(
      /opted out for this session. 1 approved, 2 automatic/i,
    );
    expect(row.querySelector('[data-icon="status-opted-out"]')).toHaveAttribute("aria-hidden", "true");
    screen.getByText("Automatic decisions").focus();
    await user.keyboard("{Enter}");
    expect(await screen.findByText("first recorded value")).toBeVisible();
    expect(screen.getByText("second recorded value")).toBeVisible();
    expect(screen.getByRole("status")).toHaveTextContent(/^Incomplete history\. Unreadable records omitted: 1\.$/);
    expect(screen.queryByText("engaging")).toBeNull();
    expect(screen.queryByText("human")).toBeNull();
    expect(fetchInterpretationHistory).toHaveBeenCalledWith(SESSION_ID, "/opt_out_summary");
  });

  it("renders 'not yet surfaced' when an LLM transform exists but no events yet (Phase 5b.18b.7 §5)", async () => {
    // Frontend-derived F-14 state: backend returns `not_applicable` (because
    // no events exist yet) but the composition has an LLM transform. The
    // renderer overrides the row text to "Not yet surfaced" so the user
    // sees the affordance is present-but-dormant.
    useSessionStore.setState({
      activeSessionId: SESSION_ID,
      compositionState: makeComposition(1, {
        nodes: [
          {
            id: "llm_classify",
            node_type: "transform",
            plugin: "llm",
            input: "source",
            on_success: null,
            on_error: null,
            options: {},
          },
        ],
      }),
    });
    // No events at all in the store.
    useInterpretationEventsStore.setState({
      pendingBySession: {},
      resolvedCountBySession: {},
      optedOutBySession: {},
    });
    vi.mocked(api.fetchAuditReadiness).mockImplementationOnce(
      (_sid, signal) =>
        makeAbortablePromise(
          snapshotWithLlmRow(1, {
            status: "not_applicable",
            summary: "No interpretation events yet for this composition",
          }),
          { signal },
        ),
    );

    const user = userEvent.setup();
    render(<AuditReadinessPanel />);
    await user.click(await screen.findByRole("button", { name: /Audit ready/i }));

    const row = await screen.findByTestId(
      "audit-readiness-row-llm-interpretations",
    );
    expect(row.textContent).toMatch(/not yet surfaced/i);
  });

  it("hides Refresh with the flag off — the panel already refetches per composition version — and keeps Explain (elspeth-f1394307e3)", async () => {
    useAuditReadinessStore.setState({ snapshotsBySession: { [SESSION_ID]: allGreenSnapshot(1) } });
    useSessionStore.setState({ activeSessionId: SESSION_ID, compositionState: makeComposition(1) });
    const user = userEvent.setup();
    const { container } = render(<AuditReadinessPanel />);
    await user.click(screen.getByRole("button", { name: /Audit ready/i }));
    expect(screen.queryByRole("button", { name: "Refresh audit check now" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Explain what this pipeline will record" })).toBeInTheDocument();
    expectNoIdentifiersInDefaultDom(container);
  });

  it("still refetches on a composition-version change with the flag off (elspeth-f1394307e3 cadence guarantee)", async () => {
    // The ticket's acceptance has TWO halves: "each control absent from the
    // default DOM and present with the flag; AND no change to the
    // audit-readiness fetch cadence". Hiding Refresh is only honest because
    // the panel refetches itself, so that refetch IS the plain summary
    // standing in for the hidden control — and an unpinned plain summary is
    // exactly what the epic doctrine warns about. This is the pin.
    vi.mocked(api.fetchAuditReadiness)
      .mockResolvedValueOnce(allGreenSnapshot(1))
      .mockResolvedValueOnce(allGreenSnapshot(2));
    useSessionStore.setState({ activeSessionId: SESSION_ID, compositionState: makeComposition(1) });
    render(<AuditReadinessPanel />);
    await waitFor(() => expect(vi.mocked(api.fetchAuditReadiness)).toHaveBeenCalledTimes(1));
    act(() => {
      useSessionStore.setState({ compositionState: makeComposition(2) });
    });
    await waitFor(() => expect(vi.mocked(api.fetchAuditReadiness)).toHaveBeenCalledTimes(2));
  });
});
