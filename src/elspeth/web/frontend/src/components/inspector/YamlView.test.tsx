import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { YamlView } from "./YamlView";
import { useSessionStore } from "@/stores/sessionStore";
import type { CompositionProposal } from "@/types/api";
import { compositionStateAuthorityFields } from "@/test/composerFixtures";

vi.mock("@/api/client", () => ({
  fetchYaml: vi.fn(),
}));

function makeState(version = 1) {
  return {
    id: "state-1",
    ...compositionStateAuthorityFields,
    version,
    sources: { source: { plugin: "text", options: { content: "hello" } } },
    nodes: [],
    edges: [],
    outputs: [],
    metadata: { name: "test", description: "" },
  };
}

function makeMetadataOnlyState(version = 1) {
  return {
    ...makeState(version),
    sources: {},
  };
}

function makeProposal(
  overrides: Partial<CompositionProposal> = {},
): CompositionProposal {
  return {
    id: "proposal-1",
    session_id: "session-1",
    tool_call_id: "call-1",
    tool_name: "set_pipeline",
    status: "pending",
    summary: "Replace the pipeline.",
    rationale: "Requested by the current composer turn.",
    affects: ["yaml"],
    declared_order: { sources: [], branches: {} },
    arguments_redacted_json: {},
    base_state_id: null,
    committed_state_id: null,
    audit_event_id: "event-1",
    created_at: "2026-05-14T00:00:00Z",
    updated_at: "2026-05-14T00:00:00Z",
    ...overrides,
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((promiseResolve, promiseReject) => {
    resolve = promiseResolve;
    reject = promiseReject;
  });

  return { promise, resolve, reject };
}

describe("YamlView", () => {
  beforeEach(async () => {
    useSessionStore.setState({
      activeSessionId: null,
      sessions: [],
      compositionState: null,
      inconsistentConversation: null,
      compositionProposals: [],
      staleProposalIds: [],
      // Reset the export sidecar binding (setState merges); the binding tests
      // below would otherwise leak their stashed value across cases.
      exportedYamlBlobBinding: null,
    });

    const { fetchYaml } = await import("@/api/client");
    vi.mocked(fetchYaml).mockReset();
  });

  it("renders the empty state when there is no composition state", () => {
    render(<YamlView />);

    expect(
      screen.getByText("YAML will appear here once your pipeline has components."),
    ).toBeInTheDocument();
  });

  it.each([
    {
      scenario: "a hydrated session with no version in the export response",
      title: "Sales Analysis",
      compositionVersion: 7,
      response: { yaml: "sources: {}" },
      filename: "sales-analysis-v7.yaml",
    },
    {
      scenario: "a refused session with no known version",
      title: "Earlier Session",
      compositionVersion: null,
      response: { yaml: "sources: {}" },
      filename: "earlier-session.yaml",
    },
    {
      scenario: "an unsafe title",
      title: " ../Quarterly\\SALES__--- 2026?. ",
      compositionVersion: 7,
      response: { yaml: "sources: {}" },
      filename: "quarterly-sales-2026-v7.yaml",
    },
    {
      scenario: "a title that sanitises to empty",
      title: "🧪 / ? ---",
      compositionVersion: 7,
      response: { yaml: "sources: {}" },
      filename: "a1b2c3d4-v7.yaml",
    },
    {
      scenario: "a long title with a separator at the length limit",
      title: `${"A".repeat(63)} / next`,
      compositionVersion: 7,
      response: { yaml: "sources: {}" },
      filename: `${"a".repeat(63)}-v7.yaml`,
    },
  ])("names a YAML download for $scenario", async ({ title, compositionVersion, response, filename }) => {
    const { fetchYaml } = await import("@/api/client");
    vi.mocked(fetchYaml).mockResolvedValue(response);
    const sessionId = "a1b2c3d4-1111-4111-8111-111111111111";
    useSessionStore.setState({
      activeSessionId: sessionId,
      sessions: [{ id: sessionId, title, created_at: "", updated_at: "" }],
      compositionState: compositionVersion === null ? null : makeState(compositionVersion),
      inconsistentConversation: compositionVersion === null
        ? "This session contains inconsistent records. Start a new session to continue."
        : null,
    });

    render(<YamlView />);
    const download = await screen.findByRole("button", { name: "Download YAML file" });
    expect(fetchYaml).toHaveBeenCalledWith(sessionId);

    const createUrl = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:yaml");
    const revokeUrl = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
    const filenames: string[] = [];
    const clickAnchor = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(
      function (this: HTMLAnchorElement) {
        filenames.push(this.download);
      },
    );
    try {
      await userEvent.click(download);
      expect(filenames).toEqual([filename]);
    } finally {
      clickAnchor.mockRestore();
      revokeUrl.mockRestore();
      createUrl.mockRestore();
    }
  });

  it("surfaces a pending pipeline proposal instead of an empty YAML panel", () => {
    useSessionStore.setState({
      activeSessionId: "session-1",
      compositionState: null,
      compositionProposals: [makeProposal()],
    });

    render(<YamlView />);

    expect(screen.getByText(/Pending YAML change/)).toBeInTheDocument();
    expect(screen.getByText(/not been applied yet/i)).toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: /accept.*proposal/i,
      }),
    ).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /reject.*proposal/i })).not.toBeInTheDocument();
    expect(screen.getByText(/Awaiting your decision/)).toBeInTheDocument();
  });

  it("preserves stale YAML proposal details without suggesting it can be accepted", () => {
    useSessionStore.setState({
      activeSessionId: "session-1",
      compositionProposals: [makeProposal()],
      staleProposalIds: ["proposal-1"],
    });
    render(<YamlView />);
    expect(screen.getByText(/Pending YAML change: Replace the pipeline/)).toBeInTheDocument();
    expect(screen.getByText(/Stale proposal/)).toBeInTheDocument();
    expect(screen.queryByText(/Awaiting your decision/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /accept|reject/i })).not.toBeInTheDocument();
  });

  it("does not fetch YAML for a metadata-only composition state", async () => {
    const { fetchYaml } = await import("@/api/client");
    vi.mocked(fetchYaml).mockResolvedValue({
      yaml: "source:\n  plugin: text\n",
    });

    useSessionStore.setState({
      activeSessionId: "session-1",
      compositionState: makeMetadataOnlyState(),
    });

    render(<YamlView />);

    expect(
      screen.getByText("YAML will appear here once your pipeline has components."),
    ).toBeInTheDocument();
    expect(fetchYaml).not.toHaveBeenCalled();
  });

  it("preserves the validation reason when YAML export returns 409", async () => {
    const { fetchYaml } = await import("@/api/client");
    vi.mocked(fetchYaml).mockRejectedValue({
      status: 409,
      detail: "Current composition state is invalid. Fix validation errors before exporting YAML.",
    });

    useSessionStore.setState({
      activeSessionId: "session-1",
      compositionState: makeState(),
    });

    render(<YamlView />);

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Failed to load YAML.",
    );
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Current composition state is invalid. Fix validation errors before exporting YAML.",
    );
    expect(
      screen.queryByText("YAML will appear here once your pipeline has components."),
    ).not.toBeInTheDocument();
  });

  it("allows retrying a busy export without claiming pipeline invalidity", async () => {
    const { fetchYaml } = await import("@/api/client");
    vi.mocked(fetchYaml)
      .mockRejectedValueOnce({ status: 409, detail: "Session operation is already active" })
      .mockResolvedValueOnce({ yaml: "source:\n  plugin: text\n" });
    useSessionStore.setState({ activeSessionId: "session-1", compositionState: makeState() });
    render(<YamlView />);

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Session operation is already active");
    expect(alert).not.toHaveTextContent("validation errors");
    await userEvent.click(screen.getByRole("button", { name: "Retry YAML export" }));

    await screen.findByRole("button", { name: "Copy YAML to clipboard" });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(fetchYaml).toHaveBeenCalledTimes(2);
    expect(fetchYaml).toHaveBeenLastCalledWith("session-1");
  });

  it("clears stale YAML controls while refetching after a composition version change", async () => {
    const { fetchYaml } = await import("@/api/client");
    const secondFetch = deferred<{ yaml: string }>();
    vi.mocked(fetchYaml)
      .mockResolvedValueOnce({
        yaml: "source:\n  plugin: old_text\n",
      })
      .mockReturnValueOnce(secondFetch.promise);

    useSessionStore.setState({
      activeSessionId: "session-1",
      compositionState: makeState(1),
    });

    render(<YamlView />);

    expect(await screen.findByText("old_text")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Copy YAML to clipboard" }),
    ).toBeEnabled();

    act(() => {
      useSessionStore.setState({
        compositionState: makeState(2),
      });
    });

    expect(screen.getByRole("status")).toHaveTextContent("Loading YAML...");
    expect(screen.queryByText("old_text")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Copy YAML to clipboard" }),
    ).not.toBeInTheDocument();

    await act(async () => {
      secondFetch.resolve({
        yaml: "source:\n  plugin: new_text\n",
      });
      await secondFetch.promise;
    });

    expect(await screen.findByText("new_text")).toBeInTheDocument();
  });

  it("exposes copied state as a data attribute for forced-colors CSS", async () => {
    const { fetchYaml } = await import("@/api/client");
    vi.mocked(fetchYaml).mockResolvedValue({
      yaml: "source:\n  plugin: text\n",
    });
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    useSessionStore.setState({
      activeSessionId: "session-1",
      compositionState: makeState(),
    });

    render(<YamlView />);
    const user = userEvent.setup();

    const copyButton = await screen.findByRole("button", {
      name: "Copy YAML to clipboard",
    });
    expect(copyButton).toHaveAttribute("data-copied", "false");

    await user.click(copyButton);

    await waitFor(() => {
      expect(copyButton).toHaveAttribute("data-copied", "true");
    });
  });

  it("hides visual line numbers from assistive technology", async () => {
    const { fetchYaml } = await import("@/api/client");
    vi.mocked(fetchYaml).mockResolvedValue({
      yaml: "source:\n  plugin: text\n",
    });

    useSessionStore.setState({
      activeSessionId: "session-1",
      compositionState: makeState(),
    });

    const { container } = render(<YamlView />);

    await screen.findByRole("button", { name: "Copy YAML to clipboard" });
    const lineNumbers = container.querySelectorAll(".yaml-view-line-number");

    expect(lineNumbers.length).toBeGreaterThan(0);
    lineNumbers.forEach((lineNumber) => {
      expect(lineNumber).toHaveAttribute("aria-hidden", "true");
    });
  });

  it("explains the deployment-owned scope above every exported YAML", async () => {
    const { fetchYaml } = await import("@/api/client");
    vi.mocked(fetchYaml).mockResolvedValue({
      yaml: "source:\n  plugin: text\n",
    });
    useSessionStore.setState({
      activeSessionId: "session-1",
      compositionState: makeState(),
    });

    render(<YamlView />);

    const note = await screen.findByTestId("yaml-export-scope-note");
    expect(note).toHaveTextContent(
      "This is the pipeline definition only. Deployment-owned configuration — including the landscape audit destination — is supplied by the environment at run time and is never written here.",
    );
    const display = screen.getByRole("button", {
      name: "Copy YAML to clipboard",
    });
    expect(
      note.compareDocumentPosition(display) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).not.toBe(0);
  });

  it("adds the blob-binding note only for the active session's exported binding", async () => {
    const { fetchYaml } = await import("@/api/client");
    vi.mocked(fetchYaml).mockResolvedValue({
      yaml: "source:\n  plugin: text\n",
      source_blob_ids: { source: "22222222-2222-2222-2222-222222222222" },
    });
    useSessionStore.setState({
      activeSessionId: "session-1",
      compositionState: makeState(),
    });

    render(<YamlView />);

    expect(await screen.findByTestId("yaml-export-blob-note")).toHaveTextContent(
      "Source data is session-bound: this pipeline reads an uploaded file held in this session, so the path is not in the YAML. To run it elsewhere, bind an uploaded file on import.",
    );
  });

  it("renders pending YAML change summary when proposals affect yaml", async () => {
    const { fetchYaml } = await import("@/api/client");
    vi.mocked(fetchYaml).mockResolvedValue({
      yaml: "source:\n  plugin: text\n",
    });

    useSessionStore.setState({
      activeSessionId: "session-1",
      compositionState: makeState(),
      compositionProposals: [makeProposal()],
    });

    render(<YamlView />);

    expect(await screen.findByText(/Pending YAML change/)).toBeInTheDocument();
    expect(screen.getByText(/Replace the pipeline/)).toBeInTheDocument();
  });

  it("keeps a read-only proposal summary when current YAML export is invalid", async () => {
    const { fetchYaml } = await import("@/api/client");
    vi.mocked(fetchYaml).mockRejectedValue({
      status: 409,
      detail: "Current composition state is invalid.",
    });
    useSessionStore.setState({
      activeSessionId: "session-1",
      compositionState: makeState(),
      compositionProposals: [makeProposal()],
    });

    render(<YamlView />);

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Failed to load YAML.",
    );
    expect(screen.getByText(/Pending YAML change/)).toBeInTheDocument();

    expect(screen.queryByRole("button", { name: /accept|reject/i })).not.toBeInTheDocument();
    expect(screen.getByText(/Awaiting your decision/)).toBeInTheDocument();
  });

  // ── source_blob_ids sidecar capture (for the import round-trip) ─────────────

  it("stashes the source_blob_ids sidecar paired to the session + exact YAML on export fetch", async () => {
    const { fetchYaml } = await import("@/api/client");
    vi.mocked(fetchYaml).mockResolvedValue({
      yaml: "source:\n  plugin: text\n",
      source_blob_ids: { source: "22222222-2222-2222-2222-222222222222" },
    });

    useSessionStore.setState({
      activeSessionId: "session-1",
      compositionState: makeState(),
    });

    render(<YamlView />);
    await screen.findByRole("button", { name: "Copy YAML to clipboard" });

    expect(useSessionStore.getState().exportedYamlBlobBinding).toEqual({
      sessionId: "session-1",
      yaml: "source:\n  plugin: text\n",
      sourceBlobIds: { source: "22222222-2222-2222-2222-222222222222" },
    });
  });

  it("clears a same-session blob binding when a replacement YAML fetch fails", async () => {
    const { fetchYaml } = await import("@/api/client");
    const replacementFetch = deferred<{
      yaml: string;
      source_blob_ids?: Record<string, string>;
    }>();
    vi.mocked(fetchYaml)
      .mockResolvedValueOnce({
        yaml: "source:\n  plugin: old_text\n",
        source_blob_ids: { source: "22222222-2222-2222-2222-222222222222" },
      })
      .mockReturnValueOnce(replacementFetch.promise);

    useSessionStore.setState({
      activeSessionId: "session-1",
      compositionState: makeState(1),
    });

    render(<YamlView />);
    await screen.findByRole("button", { name: "Copy YAML to clipboard" });
    expect(useSessionStore.getState().exportedYamlBlobBinding).not.toBeNull();

    act(() => {
      useSessionStore.setState({ compositionState: makeState(2) });
    });

    // A replacement request invalidates the old YAML/sidecar pair as soon as
    // it is admitted; a failed response must not revive or retain that pair.
    expect(useSessionStore.getState().exportedYamlBlobBinding).toBeNull();

    await act(async () => {
      replacementFetch.reject({
        status: 409,
        detail: "Current composition state is invalid.",
      });
      try {
        await replacementFetch.promise;
      } catch {
        // The component owns the rendered error; this await only flushes it.
      }
    });

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Failed to load YAML.",
    );
    expect(useSessionStore.getState().exportedYamlBlobBinding).toBeNull();
  });

  it("clears a stale sidecar binding when the export fetch returns no source_blob_ids", async () => {
    const { fetchYaml } = await import("@/api/client");
    vi.mocked(fetchYaml).mockResolvedValue({ yaml: "source:\n  plugin: text\n" });

    useSessionStore.setState({
      activeSessionId: "session-1",
      compositionState: makeState(),
      exportedYamlBlobBinding: {
        sessionId: "session-1",
        yaml: "stale",
        sourceBlobIds: { source: "old" },
      },
    } as never);

    render(<YamlView />);
    await screen.findByRole("button", { name: "Copy YAML to clipboard" });

    expect(useSessionStore.getState().exportedYamlBlobBinding).toBeNull();
  });
});
