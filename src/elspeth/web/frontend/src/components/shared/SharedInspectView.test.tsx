import { readFileSync } from "node:fs";
import type { JSX } from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { parseResponse } from "@/api/client";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useSessionStore } from "@/stores/sessionStore";
import { axe, toHaveNoViolations } from "jest-axe";
import { SharedInspectView } from "./SharedInspectView";
import { ReadOnlyProvider, useReadOnly } from "@/contexts/ReadOnlyContext";
import * as api from "@/api/shareableReviews";
import type {
  AuditReadinessSnapshot,
  SharedInspectResponse,
} from "@/types/api";

expect.extend(toHaveNoViolations);

const READY_READINESS = {
  authoring_valid: true,
  execution_ready: true,
  completion_ready: true,
  blockers: [],
};

const _validReadiness: AuditReadinessSnapshot = {
  session_id: "00000000-0000-0000-0000-000000000001",
  composition_version: 3,
  checked_at: "2026-05-19T00:00:00+00:00",
  rows: [
    { id: "validation", label: "Validation", status: "ok", summary: "All checks pass", detail: null, component_ids: [] },
    { id: "plugin_trust", label: "Plugin trust", status: "ok", summary: "All tier 1/2", detail: null, component_ids: [] },
    { id: "provenance", label: "Provenance", status: "warning", summary: "Identity passthrough", detail: "passthrough", component_ids: ["t1"] },
    { id: "retention", label: "Retention", status: "not_applicable", summary: "90 days", detail: null, component_ids: [] },
    { id: "llm_interpretations", label: "LLM interpretations", status: "not_applicable", summary: "No LLM", detail: null, component_ids: [] },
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

const _validResponse: SharedInspectResponse = {
  session_id: "00000000-0000-0000-0000-000000000001",
  state_id: "11111111-1111-1111-1111-111111111111",
  pipeline_metadata: { name: "Demo Pipeline", description: "A test" },
  // FIX-K: full CompositionState shape now required at the type level.
  // The wire shape (CompositionState.to_dict()) does not include `id`
  // or `validation_*` runtime-only fields. We cast through `unknown`
  // because the front-end type retains those for compat with live
  // composer surfaces; the shared-inspect wire genuinely lacks them.
  // See SharedInspectResponse docstring at types/api.ts for the
  // wire-vs-runtime caveat.
  composition_snapshot: {
    version: 1,
    metadata: { name: "Demo Pipeline", description: "A test" },
    sources: {},
    nodes: [],
    edges: [],
    outputs: [],
  } as unknown as SharedInspectResponse["composition_snapshot"],
  yaml: "version: 1\nname: Demo\n",
  audit_readiness: _validReadiness,
  // Opaque identity id and human-readable username are deliberately
  // different values here: a banner that renders the wrong one must fail.
  created_by_user_id: "4b3f0e0a-4c2e-4c8f-9b3a-1f2c3d4e5f60",
  created_by_username: "alice-the-analyst",
  created_at: "2026-05-19T00:00:00+00:00",
  expires_at: "2026-06-19T00:00:00+00:00",
  import_allowed: false,
  files: [],
};

describe("SharedInspectView", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("refuses a malformed route locally without fetching a token or showing a graph", () => {
    const fetch = vi.spyOn(api, "fetchSharedInspect");
    render(<SharedInspectView token={null} />);
    expect(screen.getByTestId("shared-inspect-error")).toHaveTextContent("This share link is malformed");
    expect(screen.queryByTestId("shared-inspect-graph")).toBeNull();
    expect(fetch).not.toHaveBeenCalled();
  });

  it("shows the loading state while the request is in flight", () => {
    vi.spyOn(api, "fetchSharedInspect").mockImplementation(
      () => new Promise(() => {}), // never resolves
    );
    render(<SharedInspectView token="abc" />);
    expect(screen.getByTestId("shared-inspect-loading")).toBeInTheDocument();
  });

  it("renders the pipeline metadata + YAML + audit-readiness panel on success", async () => {
    vi.spyOn(api, "fetchSharedInspect").mockResolvedValueOnce(_validResponse);
    render(<SharedInspectView token="abc" />);
    await waitFor(() =>
      expect(screen.getByTestId("shared-inspect-loaded")).toBeInTheDocument(),
    );
    expect(screen.getByTestId("shared-inspect-pipeline-name")).toHaveTextContent("Demo Pipeline");
    expect(screen.getByTestId("shared-inspect-pipeline-description")).toHaveTextContent("A test");
    expect(screen.getByTestId("shared-inspect-yaml")).toHaveTextContent("version: 1");
    // Six readiness rows visible.
    expect(screen.getByTestId("shared-inspect-readiness-row-validation")).toBeInTheDocument();
    expect(screen.getByTestId("shared-inspect-readiness-row-plugin_trust")).toBeInTheDocument();
    expect(screen.getByTestId("shared-inspect-readiness-row-provenance")).toBeInTheDocument();
    expect(screen.getByTestId("shared-inspect-readiness-row-retention")).toBeInTheDocument();
    expect(screen.getByTestId("shared-inspect-readiness-row-llm_interpretations")).toBeInTheDocument();
    expect(screen.getByTestId("shared-inspect-readiness-row-secrets")).toBeInTheDocument();
  });

  it("names the sharer by username, not by the opaque identity id", async () => {
    // The recipient of a share link has no login, so the identity id names
    // nobody to them. The banner must show the username the backend froze
    // into the snapshot.
    vi.spyOn(api, "fetchSharedInspect").mockResolvedValueOnce(_validResponse);
    render(<SharedInspectView token="abc" />);
    await waitFor(() =>
      expect(screen.getByTestId("shared-inspect-loaded")).toBeInTheDocument(),
    );
    expect(screen.getByTestId("shared-inspect-shared-by")).toHaveTextContent(
      "alice-the-analyst",
    );
    expect(screen.getByTestId("shared-inspect-banner")).not.toHaveTextContent(
      _validResponse.created_by_user_id,
    );
  });

  it("renders the 401 error path for tampered/expired tokens", async () => {
    vi.spyOn(api, "fetchSharedInspect").mockRejectedValueOnce({
      status: 401,
      detail: "Invalid or expired share token",
    });
    render(<SharedInspectView token="bad-token" />);
    await waitFor(() =>
      expect(screen.getByTestId("shared-inspect-error")).toBeInTheDocument(),
    );
    expect(screen.getByTestId("shared-inspect-error")).toHaveTextContent(/no longer valid/i);
    expect(screen.getByTestId("shared-inspect-return-link")).toBeInTheDocument();
  });

  it("describes an authentication refusal without declaring the shared link invalid", async () => {
    vi.spyOn(api, "fetchSharedInspect").mockRejectedValueOnce({
      status: 401,
      error_type: "authentication_required",
      detail: "Invalid or expired share token",
    });
    render(<SharedInspectView token="valid-share-token" />);
    const error = await screen.findByTestId("shared-inspect-error");
    expect(error).toHaveTextContent(/sign.in/i);
    expect(error).not.toHaveTextContent(/no longer valid|expired or been revoked/i);
    expect(screen.queryByTestId("shared-inspect-graph")).toBeNull();
  });

  it("renders the 404 error path for expired blobs", async () => {
    vi.spyOn(api, "fetchSharedInspect").mockRejectedValueOnce({
      status: 404,
      detail: "Shared snapshot is no longer available",
    });
    render(<SharedInspectView token="stale-token" />);
    await waitFor(() =>
      expect(screen.getByTestId("shared-inspect-error")).toBeInTheDocument(),
    );
    expect(screen.getByTestId("shared-inspect-error")).toHaveTextContent(
      /no longer available|fresh link/i,
    );
  });

  it("renders a generic error path for network failures", async () => {
    vi.spyOn(api, "fetchSharedInspect").mockRejectedValueOnce(new Error("network down"));
    render(<SharedInspectView token="any" />);
    await waitFor(() =>
      expect(screen.getByTestId("shared-inspect-error")).toBeInTheDocument(),
    );
    expect(screen.getByTestId("shared-inspect-error")).toHaveTextContent("network down");
  });

  it("re-fetches when the token prop changes", async () => {
    const fetchSpy = vi
      .spyOn(api, "fetchSharedInspect")
      .mockResolvedValue(_validResponse);
    const { rerender } = render(<SharedInspectView token="t1" />);
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledTimes(1));
    rerender(<SharedInspectView token="t2" />);
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledTimes(2));
    expect(fetchSpy.mock.calls[0][0]).toBe("t1");
    expect(fetchSpy.mock.calls[1][0]).toBe("t2");
  });

  // FIX-C: structural assertions for the refactored composition that
  // uses SharedAuditReadinessPanel / YamlDisplay / GraphMiniView
  // primitives wrapped in ReadOnlyProvider.

  it("renders the SharedAuditReadinessPanel primitive (not an inline table)", async () => {
    vi.spyOn(api, "fetchSharedInspect").mockResolvedValueOnce(_validResponse);
    render(<SharedInspectView token="abc" />);
    await waitFor(() =>
      expect(screen.getByTestId("shared-inspect-loaded")).toBeInTheDocument(),
    );
    expect(
      screen.getByTestId("shared-audit-readiness-panel"),
    ).toBeInTheDocument();
    // The pre-FIX-C inline 3-column table is gone — verify there's no
    // <th>Status</th> column header anymore (we don't render a table).
    expect(
      screen.queryByRole("columnheader", { name: /^Status$/i }),
    ).not.toBeInTheDocument();
  });

  it("renders the YamlDisplay primitive in place of the inline <pre>", async () => {
    vi.spyOn(api, "fetchSharedInspect").mockResolvedValueOnce(_validResponse);
    render(<SharedInspectView token="abc" />);
    await waitFor(() =>
      expect(screen.getByTestId("shared-inspect-loaded")).toBeInTheDocument(),
    );
    expect(screen.getByTestId("yaml-display")).toBeInTheDocument();
    // The Copy / Download chrome from YamlDisplay must be present.
    expect(
      screen.getByRole("button", { name: "Copy YAML to clipboard" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Download YAML file" }),
    ).toBeInTheDocument();
  });

  it("renders the GraphMiniView primitive with the frozen composition", async () => {
    vi.spyOn(api, "fetchSharedInspect").mockResolvedValueOnce(_validResponse);
    render(<SharedInspectView token="abc" />);
    await waitFor(() =>
      expect(screen.getByTestId("shared-inspect-loaded")).toBeInTheDocument(),
    );
    expect(screen.getByTestId("shared-inspect-graph")).toBeInTheDocument();
    // The fixture's composition_snapshot has no source / nodes / outputs
    // — the mini view renders its empty-state badge in that case (using
    // the OVERRIDE, not the store, which is what we're verifying: the
    // composer's session store is not populated in this test, so an
    // un-overridden GraphMiniView would also be empty — to disambiguate,
    // use a fixture with non-empty composition in the next test).
    expect(screen.getByTestId("graph-mini-empty")).toBeInTheDocument();
  });

  it("renders the populated GraphMiniView when the composition_snapshot has nodes", async () => {
    const populated: SharedInspectResponse = {
      ..._validResponse,
      composition_snapshot: {
        version: 1,
        metadata: { name: "Demo Pipeline", description: "A test" },
        sources: { source: { plugin: "csv", options: {} } },
        nodes: [
          {
            id: "tx-1",
            node_type: "transform",
            plugin: "field_mapper",
            options: {},
          },
        ],
        edges: [],
        outputs: [{ name: "out", plugin: "stdout", options: {} }],
      } as unknown as SharedInspectResponse["composition_snapshot"],
    };
    vi.spyOn(api, "fetchSharedInspect").mockResolvedValueOnce(populated);
    render(<SharedInspectView token="abc" />);
    await waitFor(() =>
      expect(screen.getByTestId("shared-inspect-loaded")).toBeInTheDocument(),
    );
    // Populated override → the clickable wrapper renders (not empty).
    expect(
      screen.getByRole("button", { name: /pipeline graph/i }),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("graph-mini-empty")).not.toBeInTheDocument();
  });

  it("propagates a true read-only signal through ReadOnlyProvider", async () => {
    function ReadOnlyProbe(): JSX.Element {
      const readOnly = useReadOnly();
      return <span data-testid="read-only-probe">{String(readOnly)}</span>;
    }
    // Inject the probe by wrapping the test render in a custom shell —
    // since we can't pass children to SharedInspectView, we verify the
    // contract by mounting a probe inside the same provider tree that
    // SharedInspectView establishes. The probe component itself is
    // identical to one inside a ReadOnlyProvider wrapper.
    //
    // The contract here is that SharedInspectView wraps its loaded
    // render in <ReadOnlyProvider value={true}> — this is exercised by
    // every existing rendered-tree test (the absence of clickable
    // audit-readiness buttons is the indirect proof). Add a direct
    // assertion by patching the loaded render via composition: render
    // the view, then walk the DOM for the data-testid the panel emits
    // and confirm no <button> within it.
    const provenanceErrorResponse: SharedInspectResponse = {
      ..._validResponse,
      audit_readiness: {
        ..._validResponse.audit_readiness,
        rows: _validResponse.audit_readiness.rows.map((r) =>
          r.id === "provenance" ? { ...r, status: "error" as const } : r,
        ),
      },
    };
    vi.spyOn(api, "fetchSharedInspect").mockResolvedValueOnce(
      provenanceErrorResponse,
    );
    render(
      <>
        <ReadOnlyProvider value={false}>
          <ReadOnlyProbe />
        </ReadOnlyProvider>
        <SharedInspectView token="abc" />
      </>,
    );
    await waitFor(() =>
      expect(screen.getByTestId("shared-inspect-loaded")).toBeInTheDocument(),
    );
    // The probe outside SharedInspectView reads false (its explicit
    // wrapper). Inside SharedInspectView, ReadOnlyProvider value={true}
    // is active — verify by checking that the provenance row (now
    // status=error, which would be a clickable button in the composer
    // path) renders as a static group, not a button.
    expect(screen.getByTestId("read-only-probe")).toHaveTextContent("false");
    expect(
      screen.queryByRole("button", { name: /provenance/i }),
    ).not.toBeInTheDocument();
  });

  // FIX-H (gap-analysis remediation): widened read-only enforcement
  // audit per plan 19b:484-494. The pre-FIX-H assertion above checked
  // only the provenance <button>; the multi-reviewer revision requires
  // a tree-wide scan covering inputs, textareas, selects, interactive
  // buttons (excluding the YamlDisplay Copy / Download chrome which is
  // a non-edit affordance), contentEditable, draggable, and
  // role={combobox,listbox,textbox,spinbutton}. We scope the
  // interactive-button scan to the edit surfaces (header metadata
  // block + audit-readiness panel) — that is honest about "no edit
  // affordances on edit surfaces" without snagging on the legitimate
  // YamlDisplay buttons.
  it(
    "renders no editable controls anywhere in the loaded shared view " +
      "(widened read-only audit per plan 19b:484-494)",
    async () => {
      vi.spyOn(api, "fetchSharedInspect").mockResolvedValueOnce(_validResponse);
      const { container } = render(<SharedInspectView token="abc" />);
      await waitFor(() =>
        expect(screen.getByTestId("shared-inspect-loaded")).toBeInTheDocument(),
      );

      // Tree-wide scan: these element types must NOT appear anywhere
      // in the loaded surface — no input, no textarea, no select, no
      // contentEditable, no draggable, no editable-widget roles. The
      // matched count must be zero. (Any of these existing implies an
      // editable surface, which contradicts read-only mode.)
      expect(container.querySelectorAll("input").length).toBe(0);
      expect(container.querySelectorAll("textarea").length).toBe(0);
      expect(container.querySelectorAll("select").length).toBe(0);
      expect(
        container.querySelectorAll('[contenteditable="true"]').length,
      ).toBe(0);
      expect(container.querySelectorAll('[draggable="true"]').length).toBe(0);
      expect(container.querySelectorAll('[role="combobox"]').length).toBe(0);
      expect(container.querySelectorAll('[role="listbox"]').length).toBe(0);
      expect(container.querySelectorAll('[role="textbox"]').length).toBe(0);
      expect(container.querySelectorAll('[role="spinbutton"]').length).toBe(0);

      // Interactive-button scan: the global tree legitimately contains
      // the YamlDisplay "Copy YAML" / "Download YAML" buttons, which
      // are non-edit affordances and are excluded from the read-only
      // ban. So we narrow the scan to the editable surfaces:
      //   1. The pipeline-metadata header block (name + description).
      //   2. The audit-readiness panel.
      // Both should contain zero interactive <button> elements.
      const metadataHeader = screen
        .getByTestId("shared-inspect-pipeline-name")
        .closest("header");
      expect(metadataHeader).not.toBeNull();
      expect(
        metadataHeader!.querySelectorAll("button").length,
      ).toBe(0);
      const auditPanel = screen.getByTestId("shared-audit-readiness-panel");
      expect(auditPanel.querySelectorAll("button").length).toBe(0);
    },
  );

  // FIX-H Test 7 (plan 19b:467): the shared view does NOT render the
  // <CompletionBar /> or the composer chat panel. Both are owner-side
  // affordances; a reviewer following a share link must not see them.
  // CompletionBar exposes data-testid="completion-bar" on its <div
  // role="group">. The chat panel is a <div aria-label="Chat panel">
  // (no semantic role); the canonical query is by accessible name.
  it(
    "does not render <CompletionBar /> or the composer chat panel " +
      "(plan 19b:467)",
    async () => {
      vi.spyOn(api, "fetchSharedInspect").mockResolvedValueOnce(_validResponse);
      render(<SharedInspectView token="abc" />);
      await waitFor(() =>
        expect(screen.getByTestId("shared-inspect-loaded")).toBeInTheDocument(),
      );
      expect(screen.queryByTestId("completion-bar")).toBeNull();
      // ChatPanel sets aria-label="Chat panel" on its outer <div>. No
      // role is assigned, so role-based queries don't match — query by
      // accessible name via aria-label.
      expect(screen.queryByLabelText(/^Chat panel$/i)).toBeNull();
    },
  );

  // FIX-H Test 8 (plan 19b:468): pipeline metadata fields are not
  // editable — no <input>, <textarea>, or editable widget exists in
  // the metadata block. This is a narrower, surface-specific version
  // of the widened audit above; keeping it as its own test so the
  // plan's enumerated step 8 is independently auditable.
  it(
    "does not render any <input> elements inside the metadata block " +
      "(plan 19b:468)",
    async () => {
      vi.spyOn(api, "fetchSharedInspect").mockResolvedValueOnce(_validResponse);
      render(<SharedInspectView token="abc" />);
      await waitFor(() =>
        expect(screen.getByTestId("shared-inspect-loaded")).toBeInTheDocument(),
      );
      // The metadata block is the <header> housing the pipeline name
      // and description. Scope to that element.
      const metadataHeader = screen
        .getByTestId("shared-inspect-pipeline-name")
        .closest("header");
      expect(metadataHeader).not.toBeNull();
      expect(metadataHeader!.querySelectorAll("input").length).toBe(0);
      expect(metadataHeader!.querySelectorAll("textarea").length).toBe(0);
      expect(metadataHeader!.querySelectorAll("select").length).toBe(0);
      // No editable widgets either.
      expect(
        within(metadataHeader as HTMLElement).queryAllByRole("textbox").length,
      ).toBe(0);
      expect(
        within(metadataHeader as HTMLElement).queryAllByRole("combobox").length,
      ).toBe(0);
    },
  );

  // Plan line 470: jest-axe accessibility assertion on the shared
  // inspect view. The loaded state is the user-visible terminal happy
  // path — every reviewer who follows a shared link lands here.
  it("has no accessibility violations in the loaded state", async () => {
    vi.spyOn(api, "fetchSharedInspect").mockResolvedValueOnce(_validResponse);
    const { container } = render(<SharedInspectView token="abc" />);
    await waitFor(() =>
      expect(screen.getByTestId("shared-inspect-loaded")).toBeInTheDocument(),
    );
    const results = await axe(container);
    expect(results).toHaveNoViolations();
  });
});

// ── Scroll ownership (elspeth-2ff1b0b4ad) ───────────────────────────────────
//
// `.shared-inspect-view` is declared by no stylesheet, so this <main> was an
// unstyled flex item inside `.app-root` (100dvh column) under
// `body { overflow: hidden }`. No element on the page claimed the scroll, so
// the readiness rows, the YAML and "Return to my workspace" were cut at the
// fold with no scrollbar and no wheel response — on the one artifact a user
// hands to a reviewer.
describe("SharedInspectView scroll ownership", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it.each([
    ["loaded", "shared-inspect-loaded"],
    ["error", "shared-inspect-error"],
  ])("claims the scroll in the %s state", async (state, testId) => {
    if (state === "loaded") {
      vi.spyOn(api, "fetchSharedInspect").mockResolvedValueOnce(_validResponse);
    } else {
      vi.spyOn(api, "fetchSharedInspect").mockRejectedValueOnce({
        status: 401,
        detail: "revoked",
      });
    }
    render(<SharedInspectView token="abc" />);
    const main = await screen.findByTestId(testId);
    const style = getComputedStyle(main);

    // All three declarations are load-bearing together. `flex: 1` claims the
    // column's spare height, `min-height: 0` releases the flex item's
    // content-height floor (`min-height: auto` is the default and defeats
    // overflow outright), and only then does `overflow-y: auto` produce a
    // scrollbar rather than silent clipping.
    expect(style.flexGrow).toBe("1");
    expect(style.minHeight).toBe("0px");
    expect(style.overflowY).toBe("auto");
  });

  it("caps the reading measure instead of running the full frame width", async () => {
    vi.spyOn(api, "fetchSharedInspect").mockResolvedValueOnce(_validResponse);
    render(<SharedInspectView token="abc" />);
    const style = getComputedStyle(await screen.findByTestId("shared-inspect-loaded"));

    expect(style.maxWidth).toBe("1080px");
    expect(style.marginInline).toBe("auto");
    expect(style.padding).not.toBe("");
  });

  it("puts the loading state on the same scroll contract as the others", async () => {
    vi.spyOn(api, "fetchSharedInspect").mockReturnValue(new Promise(() => {}));
    render(<SharedInspectView token="abc" />);
    const style = getComputedStyle(
      await screen.findByTestId("shared-inspect-loading"),
    );
    expect(style.overflowY).toBe("auto");
    expect(style.minHeight).toBe("0px");
  });
});

describe("SharedInspectView import", () => {
  const importable: SharedInspectResponse = {
    ..._validResponse,
    import_allowed: true,
    files: [
      { filename: "people.csv", size_bytes: 2048 },
      { filename: "notes.txt", size_bytes: 12 },
    ],
  };
  const BUTTON = { name: "Import a copy into my workspace" };

  beforeEach(() => {
    vi.restoreAllMocks();
    window.location.hash = "#/shared/abc";
  });

  async function renderImportable(): Promise<void> {
    vi.spyOn(api, "fetchSharedInspect").mockResolvedValueOnce(importable);
    render(<SharedInspectView token="abc" />);
    await screen.findByTestId("shared-inspect-loaded");
  }

  it("offers no import button for a view-only link", async () => {
    vi.spyOn(api, "fetchSharedInspect").mockResolvedValueOnce(_validResponse);
    render(<SharedInspectView token="abc" />);
    await screen.findByTestId("shared-inspect-loaded");
    expect(screen.queryByRole("button", BUTTON)).toBeNull();
    expect(screen.queryByTestId("shared-inspect-import-files")).toBeNull();
  });

  it("lists the files an import would copy, with sizes", async () => {
    await renderImportable();
    const list = screen.getByRole("list", { name: "Files that will be copied" });
    const items = within(list).getAllByRole("listitem");
    expect(items.map((i) => i.textContent)).toEqual([
      "people.csv (2.0 KB)",
      "notes.txt (12 B)",
    ]);
  });

  it("imports, reloads sessions, then navigates to the new session", async () => {
    await renderImportable();
    const order: string[] = [];
    vi.spyOn(api, "importSharedSnapshot").mockResolvedValueOnce({
      session_id: "sess-new",
      state_id: "st-1",
    });
    const loadSessions = vi.fn().mockImplementation(async () => {
      order.push(`load:${window.location.hash}`);
    });
    vi.spyOn(useSessionStore, "getState").mockReturnValue({ loadSessions } as never);
    await userEvent.click(screen.getByRole("button", BUTTON));
    await waitFor(() => expect(window.location.hash).toBe("#/sess-new"));
    expect(api.importSharedSnapshot).toHaveBeenCalledWith("abc", expect.anything());
    expect(order).toEqual(["load:#/shared/abc"]);
  });

  it.each([
    ["before the import returns", "import"],
    ["while the session list reloads", "sessions"],
  ])("does not navigate when the user left the link %s", async (_label, leaveDuring) => {
    vi.spyOn(api, "fetchSharedInspect").mockResolvedValueOnce(importable);
    const view = render(<SharedInspectView token="abc" />);
    await screen.findByTestId("shared-inspect-loaded");
    let resolveImport!: (v: { session_id: string; state_id: string }) => void;
    vi.spyOn(api, "importSharedSnapshot").mockImplementationOnce(
      () => new Promise((r) => { resolveImport = r; }),
    );
    let resolveSessions!: () => void;
    const loadSessions = vi.fn().mockImplementation(
      () => new Promise<void>((r) => { resolveSessions = r; }),
    );
    vi.spyOn(useSessionStore, "getState").mockReturnValue({ loadSessions } as never);
    await userEvent.click(screen.getByRole("button", BUTTON));

    // The user picks another pipeline: App unmounts this view.
    const leave = (): void => {
      window.location.hash = "#/other-session";
      view.unmount();
    };
    if (leaveDuring === "import") leave();
    resolveImport({ session_id: "sess-new", state_id: "st-1" });
    await waitFor(() => expect(loadSessions).toHaveBeenCalledTimes(1));
    if (leaveDuring === "sessions") leave();
    resolveSessions();
    await new Promise((r) => setTimeout(r, 0));

    expect(window.location.hash).toBe("#/other-session");
  });

  it("disables the button while the import is in flight", async () => {
    await renderImportable();
    let resolve!: (v: { session_id: string; state_id: string }) => void;
    const imp = vi.spyOn(api, "importSharedSnapshot").mockImplementationOnce(
      () => new Promise((r) => { resolve = r; }),
    );
    vi.spyOn(useSessionStore, "getState").mockReturnValue({
      loadSessions: vi.fn().mockResolvedValue(undefined),
    } as never);
    await userEvent.click(screen.getByRole("button", BUTTON));
    expect(screen.getByRole("button", BUTTON)).toBeDisabled();
    await userEvent.click(screen.getByRole("button", BUTTON));
    expect(imp).toHaveBeenCalledTimes(1);
    resolve({ session_id: "s2", state_id: "x" });
    await waitFor(() => expect(window.location.hash).toBe("#/s2"));
  });

  it.each([
    [{ status: 401, detail: "bad token" }, "This share link has expired", true],
    [{ status: 403, detail: "This share link does not allow import" }, "This link doesn't allow importing", false],
    [
      {
        status: 403,
        error_type: "user_role_required",
        detail: "A live deployment-wide user role is required for pipeline authoring and execution",
      },
      "Your account doesn't have the role needed to import pipelines. Ask an administrator for access.",
      false,
    ],
    [{ status: 404, detail: "gone" }, "ask the sender for a fresh link", true],
    [{ status: 413, detail: "quota" }, "You don't have enough storage to import these files", true],
    [{ status: 422 }, "This pipeline can't be imported into your workspace", false],
    [{ status: 400 }, "This pipeline can't be imported into your workspace", false],
    [{ status: 429, detail: "Rate limit exceeded" }, "Too many import attempts. Wait a minute and try again.", true],
    [
      { status: 503, detail: "Importing a shared pipeline is unavailable" },
      "Importing shared pipelines is unavailable right now. Try again later.",
      true,
    ],
    [{ status: 500, detail: "boom" }, "Couldn't import the shared pipeline", true],
  ])("shows the mapped message for %j", async (failure, text, retryable) => {
    await renderImportable();
    vi.spyOn(api, "importSharedSnapshot").mockRejectedValueOnce(failure);
    await userEvent.click(screen.getByRole("button", BUTTON));
    const alert = await screen.findByTestId("shared-inspect-import-error");
    expect(alert).toHaveTextContent(text);
    expect(alert).toHaveAttribute("role", "alert");
    if (retryable) expect(screen.getByRole("button", BUTTON)).toBeEnabled();
    else expect(screen.getByRole("button", BUTTON)).toBeDisabled();
    expect(window.location.hash).toBe("#/shared/abc");
    // The loaded view stays on screen after a failed import.
    expect(screen.getByTestId("shared-inspect-loaded")).toBeInTheDocument();
  });

  // Refusal bodies recorded from the real import route. The backend test
  // (tests/unit/web/shareable_reviews/test_importer.py) asserts the server
  // still sends exactly these, so this replay cannot drift from the wire.
  const REFUSALS = JSON.parse(
    readFileSync("src/test/fixtures/shared-import-refusals.json", "utf8"),
  ) as Record<string, { status: number; statusText: string; body: unknown }>;

  /** The error the real client parser raises for a recorded response. */
  async function parsedRefusal(
    recorded: { status: number; statusText: string; body: unknown },
  ): Promise<unknown> {
    const response = new Response(JSON.stringify(recorded.body), {
      status: recorded.status,
      statusText: recorded.statusText,
      headers: { "Content-Type": "application/json" },
    });
    try {
      await parseResponse<unknown>(response);
    } catch (error) {
      return error;
    }
    throw new Error("expected the recorded refusal to be rejected");
  }

  async function importFailsWith(failure: unknown): Promise<HTMLElement> {
    await renderImportable();
    vi.spyOn(api, "importSharedSnapshot").mockRejectedValueOnce(failure);
    await userEvent.click(screen.getByRole("button", BUTTON));
    return screen.findByTestId("shared-inspect-import-error");
  }

  it("names the component a plugin-policy refusal is about", async () => {
    const alert = await importFailsWith(await parsedRefusal(REFUSALS.plugin_policy));
    expect(alert).toHaveTextContent(
      'This pipeline uses source:blob_rows (in "docs"), which isn\'t enabled for your account, '
        + "so it can't be imported into your workspace.",
    );
    expect(alert).not.toHaveTextContent("Unprocessable Entity");
    expect(screen.getByRole("button", BUTTON)).toBeDisabled();
  });

  it("still explains a plugin-policy refusal behind a proxy that drops the status text", async () => {
    const alert = await importFailsWith(
      await parsedRefusal({ ...REFUSALS.plugin_policy, statusText: "" }),
    );
    expect(alert).toHaveTextContent("This pipeline uses source:blob_rows");
    expect(screen.getByRole("button", BUTTON)).toBeDisabled();
  });

  it("says the pipeline is too large when the YAML cap refuses it", async () => {
    const alert = await importFailsWith(await parsedRefusal(REFUSALS.yaml_too_large));
    expect(alert).toHaveTextContent("This pipeline is too large to import into your workspace.");
    expect(alert).not.toHaveTextContent("Unprocessable Entity");
    expect(screen.getByRole("button", BUTTON)).toBeDisabled();
  });

  it("explains a non-text saved name without offering a retry", async () => {
    const alert = await importFailsWith(await parsedRefusal(REFUSALS.non_text_pipeline_name));
    expect(alert).toHaveTextContent(
      "This pipeline can't be imported into your workspace: The shared pipeline name must be text.",
    );
    expect(screen.getByRole("button", BUTTON)).toBeDisabled();
  });

  it("explains an unreadable shared pipeline without offering a retry", async () => {
    const alert = await importFailsWith(await parsedRefusal(REFUSALS.unreadable_composition));
    expect(alert).toHaveTextContent(
      "This pipeline can't be imported into your workspace: The shared pipeline cannot be read.",
    );
    expect(screen.getByRole("button", BUTTON)).toBeDisabled();
  });

  it("shows an unreadable shared pipeline as a final page when the link is opened", async () => {
    vi.spyOn(api, "fetchSharedInspect").mockRejectedValueOnce(await parsedRefusal(REFUSALS.unreadable_composition));
    render(<SharedInspectView token="unreadable-token" />);
    const error = await screen.findByTestId("shared-inspect-error");
    expect(error).toHaveTextContent("The shared pipeline cannot be read.");
    expect(screen.queryByTestId("shared-inspect-graph")).toBeNull();
    expect(screen.queryByRole("button", BUTTON)).toBeNull();
  });

  it("shows the seeder's reason for a 400 refusal and does not offer a retry", async () => {
    const alert = await importFailsWith(await parsedRefusal({
      status: 400,
      statusText: "Bad Request",
      body: { detail: "source_blob_rows.docs lists the same blob more than once" },
    }));
    expect(alert).toHaveTextContent(
      "This pipeline can't be imported into your workspace: source_blob_rows.docs lists the same blob more than once",
    );
    expect(screen.getByRole("button", BUTTON)).toBeDisabled();
  });

  it("does not show a bare status text as the reason", async () => {
    const alert = await importFailsWith(await parsedRefusal({
      status: 422,
      statusText: "Unprocessable Entity",
      body: { detail: { error_type: "something_new" } },
    }));
    expect(alert).toHaveTextContent("This pipeline can't be imported into your workspace");
    expect(alert).not.toHaveTextContent("Unprocessable Entity");
  });

  it("does not blame the link for a missing role", async () => {
    await renderImportable();
    vi.spyOn(api, "importSharedSnapshot").mockRejectedValueOnce({
      status: 403,
      error_type: "user_role_required",
      detail: "A live deployment-wide user role is required for pipeline authoring and execution",
    });
    await userEvent.click(screen.getByRole("button", BUTTON));
    const alert = await screen.findByTestId("shared-inspect-import-error");
    expect(alert).not.toHaveTextContent(/link/i);
  });

  it("treats an authentication 401 as sign-in recovery, not an expired link", async () => {
    await renderImportable();
    vi.spyOn(api, "importSharedSnapshot").mockRejectedValueOnce({
      status: 401,
      error_type: "authentication_required",
      detail: "Not authenticated",
    });
    await userEvent.click(screen.getByRole("button", BUTTON));
    const alert = await screen.findByTestId("shared-inspect-import-error");
    expect(alert).toHaveTextContent(/sign.in/i);
    expect(alert).not.toHaveTextContent(/expired/i);
    expect(screen.getByRole("button", BUTTON)).toBeEnabled();
  });

  it("has no axe violations with the import affordance", async () => {
    await renderImportable();
    expect(await axe(screen.getByTestId("shared-inspect-loaded"))).toHaveNoViolations();
  });
});
