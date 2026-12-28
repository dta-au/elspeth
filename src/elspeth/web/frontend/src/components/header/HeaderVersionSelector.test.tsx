import { readFileSync } from "node:fs";

import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HeaderVersionSelector } from "./HeaderVersionSelector";
import { usePreferencesStore } from "@/stores/preferencesStore";
import { useSessionStore } from "@/stores/sessionStore";
import { makeComposition, makeVersionHistory } from "@/test/composerFixtures";
import { resetStore } from "@/test/store-helpers";
import { expectNoIdentifiersInDefaultDom } from "@/test/defaultDomPins";
import type { ChatMessage, CompositionStateVersion, NodeSpec } from "@/types/index";

// The selector reads show_advanced (Wave 2 Task 7): the flag flattens the
// history tree. The store is a module singleton, so reset it for every test
// in the file — including the sizing describe below, which renders the same
// component.
beforeEach(() => resetStore(usePreferencesStore));

// Wire-shaped version rows: GET /state/versions delivers full
// CompositionStateResponse rows (nodes/edges/outputs/sources/metadata),
// NOT a node_count — the selector derives the count from nodes.length.
function makeNode(id: string, options: Record<string, unknown> = {}): NodeSpec {
  return {
    id,
    node_type: "transform",
    plugin: "field_mapper",
    input: "source",
    on_success: null,
    on_error: null,
    options,
  };
}

function makeVersion(
  overrides: Partial<CompositionStateVersion> & {
    id: string;
    version: number;
  },
): CompositionStateVersion {
  return {
    created_at: "2026-05-15T10:00:00Z",
    sources: { main: { plugin: "csv_source", options: { path: "in.csv" } } },
    nodes: [makeNode(`n${overrides.version}`)],
    edges: [],
    outputs: [],
    metadata: { name: "pipeline", description: null },
    ...overrides,
  };
}

// Distinct nodes per version so no row is snapshot-only unless a test
// deliberately makes adjacent content identical.
const defaultVersions = [
  makeVersion({ id: "st-1", version: 1, nodes: [makeNode("a")] }),
  makeVersion({ id: "st-2", version: 2, nodes: [makeNode("a"), makeNode("b")] }),
  makeVersion({
    id: "st-3",
    version: 3,
    nodes: [makeNode("a"), makeNode("b"), makeNode("c")],
  }),
];

describe("unavailable composition recovery", () => {
  const head = {
    sessionId: "sess-1", state_id: "44444444-4444-4444-8444-444444444444", version: 7,
    revert_target: { state_id: "55555555-5555-4555-8555-555555555555", version: 4 },
  };
  beforeEach(() => {
    resetStore(useSessionStore);
    useSessionStore.setState({
      activeSessionId: head.sessionId, compositionState: null, compositionStateLoaded: true,
      unavailableCompositionHead: head, revertToVersion: vi.fn(), loadStateVersions: vi.fn(),
    });
  });
  afterEach(() => resetStore(useSessionStore));

  it.each([false, true])("requires confirmation and preserves history (empty=%s)", async (empty) => {
    if (empty) useSessionStore.setState({ unavailableCompositionHead: { ...head, revert_target: "empty" } });
    const user = userEvent.setup();
    render(<HeaderVersionSelector />);
    const trigger = screen.getByRole("button", { name: /recover draft/i });
    await user.click(trigger);
    const dialog = screen.getByRole("alertdialog");
    expect(dialog).toHaveTextContent(/version 7/i);
    expect(dialog).toHaveTextContent(empty ? /empty draft/i : /version 4/i);
    expect(dialog).toHaveTextContent(/history/i);
    await user.click(within(dialog).getByRole("button", { name: /cancel/i }));
    const store = useSessionStore.getState();
    expect(store.revertToVersion).not.toHaveBeenCalled();
    await user.click(trigger);
    await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: empty ? /start empty draft/i : /restore version 4/i }));
    expect(store.revertToVersion).toHaveBeenCalledExactlyOnceWith(empty ? "empty" : head.revert_target.state_id, head.state_id);
    expect(store.loadStateVersions).not.toHaveBeenCalled();
  });

  it.each([
    { activeSessionId: "sess-2" }, { isComposing: true }, { earlierReleaseConversation: "Earlier release" },
    { unavailableCompositionHead: { ...head, version: 8 } },
    { unavailableCompositionHead: { ...head, revert_target: "empty" as const } },
  ])("withdraws stale confirmation when authority changes %j", async (change) => {
    render(<HeaderVersionSelector />);
    fireEvent.click(screen.getByRole("button", { name: /recover draft/i }));
    expect(screen.getByRole("alertdialog")).toBeInTheDocument();
    act(() => useSessionStore.setState(change));
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(useSessionStore.getState().revertToVersion).not.toHaveBeenCalled();
  });
});

describe("HeaderVersionSelector", () => {
  beforeEach(() => {
    useSessionStore.setState({
      activeSessionId: "sess-1",
      compositionState: {
        version: 3,
        sources: {},
        nodes: [],
        edges: [],
        outputs: [],
      } as never,
      messages: [],
      stateVersions: [],
      historyStatus: "idle",
      loadStateVersions: vi.fn(),
      revertToVersion: vi.fn(),
    } as never);
  });

  const unavailable = {
    id: "st-2", session_id: "sess-1", version: 2, created_at: "2026-05-15T10:00:00Z",
    error_type: "composition_state_unavailable" as const,
  };

  it.each([true, false])("keeps unavailable versions visible but inert between edits (advanced %s)", async (showAdvanced) => {
    usePreferencesStore.setState({ showAdvanced });
    useSessionStore.setState({
      compositionState: makeComposition(6),
      stateVersions: [
        defaultVersions[0], unavailable, defaultVersions[2],
        { ...unavailable, version: 4, id: "st-4" },
        makeVersion({ version: 5, id: "st-5" }), makeVersion({ version: 6, id: "st-6" }),
      ],
    });
    const user = userEvent.setup();
    render(<HeaderVersionSelector />);
    await user.click(screen.getByRole("button", { name: /composition history/i }));
    const rows = screen.getAllByRole("treeitem");
    expect(rows.map((row) => row.textContent?.slice(0, 2))).toEqual(["v6", "v5", "v4", "v3", "v2", "v1"]);
    expect(rows[2]).toHaveTextContent(/saved graph unavailable/i);
    expect(rows[4]).toHaveTextContent(/unavailable/i);
    for (const row of [rows[2], rows[4]]) {
      expect(row).toHaveAttribute("aria-disabled", "true");
      expect(row).not.toHaveTextContent(/node/i);
      await user.click(row);
      expect(row).toHaveAttribute("aria-selected", "false");
    }
    const tree = screen.getByRole("tree");
    fireEvent.mouseEnter(rows[2]);
    fireEvent.keyDown(tree, { key: "Enter" });
    fireEvent.mouseEnter(rows[4]);
    fireEvent.keyDown(tree, { key: " " });
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(useSessionStore.getState().revertToVersion).not.toHaveBeenCalled();
    await user.click(rows[3]);
    expect(screen.getByRole("button", { name: "Revert to version 3" })).toBeEnabled();
  });

  it("withdraws a pending confirmation if the selected version becomes unavailable", async () => {
    useSessionStore.setState({ stateVersions: defaultVersions });
    const user = userEvent.setup();
    render(<HeaderVersionSelector />);
    await user.click(screen.getByRole("button", { name: /composition history/i }));
    await user.keyboard("{ArrowDown}{Enter}");
    expect(screen.getByRole("alertdialog")).toBeInTheDocument();
    act(() => useSessionStore.setState({ stateVersions: [defaultVersions[0], unavailable, defaultVersions[2]] }));
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(useSessionStore.getState().revertToVersion).not.toHaveBeenCalled();
  });

  it("renders nothing when no active session", () => {
    useSessionStore.setState({ activeSessionId: null } as never);
    const { container } = render(<HeaderVersionSelector />);
    expect(container.firstChild).toBeNull();
  });

  it("shows the unfinished snapshot in history even before the first successful edit", async () => {
    const user = userEvent.setup();
    useSessionStore.setState({
      compositionState: null, compositionStateLoaded: true,
      stateVersions: [defaultVersions[0], { ...defaultVersions[0], id: "st-2", version: 2, is_unfinished: true }],
      loadStateVersions: vi.fn(),
    });
    render(<HeaderVersionSelector />);
    await user.click(screen.getByRole("button", { name: /composition history/i }));
    expect(screen.getByRole("treeitem", { name: /Version 2 .*Unfinished/ })).toBeInTheDocument();
    expect(screen.queryByRole("treeitem", { name: /current/i })).toBeNull();
    await user.click(screen.getByRole("treeitem", { name: /Version 2 .*Unfinished/ }));
    await user.click(screen.getByRole("button", { name: "Revert to version 2" }));
    await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Revert" }));
    expect(useSessionStore.getState().revertToVersion).toHaveBeenCalledExactlyOnceWith("st-2", null);
  });

  it("shows the current composition version label", () => {
    render(<HeaderVersionSelector />);
    expect(screen.getByText(/v3|version 3/i)).toBeInTheDocument();
  });

  it("uses the design-spec label 'Composition history' on the dropdown trigger", () => {
    render(<HeaderVersionSelector />);
    expect(
      screen.getByRole("button", { name: /composition history/i }),
    ).toBeInTheDocument();
  });

  it("calls loadStateVersions when the dropdown opens", () => {
    const loadStateVersions = vi.fn();
    useSessionStore.setState({ loadStateVersions } as never);
    render(<HeaderVersionSelector />);

    fireEvent.click(
      screen.getByRole("button", { name: /composition history/i }),
    );

    expect(loadStateVersions).toHaveBeenCalled();
  });

  it("refreshes an open menu after a turn that left the current version alone", async () => {
    const loadStateVersions = vi.fn();
    useSessionStore.setState({ isComposing: true, loadStateVersions, stateVersions: defaultVersions });
    render(<HeaderVersionSelector />);
    fireEvent.click(screen.getByRole("button", { name: /composition history/i }));
    expect(loadStateVersions).toHaveBeenCalledTimes(1);
    useSessionStore.setState({ isComposing: false });
    await waitFor(() => expect(loadStateVersions).toHaveBeenCalledTimes(2));
  });

  it("checks an open menu again when the current version advances", async () => {
    const loadStateVersions = vi.fn();
    useSessionStore.setState({ loadStateVersions, stateVersions: defaultVersions } as never);
    render(<HeaderVersionSelector />);
    fireEvent.click(screen.getByRole("button", { name: /composition history/i }));
    expect(loadStateVersions).toHaveBeenCalledTimes(1);
    useSessionStore.setState({ compositionState: makeComposition(4) });
    await waitFor(() => expect(loadStateVersions).toHaveBeenCalledTimes(2));
    expect(screen.getByRole("treeitem", { name: /Version 4 \(current\) — Checking saved version/ })).toBeInTheDocument();
  });

  it("marks a published page as refreshing while the head is moving", () => {
    useSessionStore.setState({ stateVersions: defaultVersions, historyStatus: "loading" });
    render(<HeaderVersionSelector />);
    fireEvent.click(screen.getByRole("button", { name: /composition history/i }));
    expect(screen.getByRole("status")).toHaveTextContent("Refreshing versions...");
  });

  it("shows a retryable failed history in one status region", () => {
    const loadStateVersions = vi.fn();
    useSessionStore.setState({ stateVersions: defaultVersions, historyStatus: "failed", loadStateVersions });
    render(<HeaderVersionSelector />);
    fireEvent.click(screen.getByRole("button", { name: /composition history/i }));
    expect(screen.getAllByRole("status")).toHaveLength(1);
    expect(screen.getByRole("status")).toHaveTextContent("Could not load versions.");
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(loadStateVersions).toHaveBeenCalledTimes(2);
  });

  it("describes a current version outside a settled window", () => {
    useSessionStore.setState({ compositionState: makeComposition(2), stateVersions: [makeVersion({ id: "st-70", version: 70 })], historyStatus: "settled" });
    render(<HeaderVersionSelector />);
    fireEvent.click(screen.getByRole("button", { name: /composition history/i }));
    expect(screen.getByRole("treeitem", { name: /Version 2 \(current\) — Not in the 50 most recent versions/ })).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("Version 2 is not in the 50 most recent versions.");
  });

  it("refreshes a different session with the same current version", async () => {
    const loadStateVersions = vi.fn();
    useSessionStore.setState({ stateVersions: defaultVersions, loadStateVersions });
    render(<HeaderVersionSelector />);
    fireEvent.click(screen.getByRole("button", { name: /composition history/i }));
    useSessionStore.setState({ activeSessionId: "sess-2", stateVersions: [] });
    await waitFor(() => expect(loadStateVersions).toHaveBeenCalledTimes(2));
  });

  it("offers a retry for unsettled history and cancels its follow-up on close", async () => {
    vi.useFakeTimers();
    try {
      const loadStateVersions = vi.fn();
      useSessionStore.setState({ stateVersions: defaultVersions, historyStatus: "unsettled", loadStateVersions });
      render(<HeaderVersionSelector />);
      fireEvent.click(screen.getByRole("button", { name: /composition history/i }));
      expect(screen.getAllByRole("status")).toHaveLength(1);
      expect(screen.getByRole("status")).toHaveTextContent("Versions changed while loading.");
      expect(vi.getTimerCount()).toBeGreaterThan(0);
      await vi.advanceTimersByTimeAsync(1000);
      expect(loadStateVersions).toHaveBeenCalledTimes(2);
      fireEvent.click(screen.getByRole("button", { name: /composition history/i }));
      await vi.advanceTimersByTimeAsync(10000);
      expect(loadStateVersions).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("does not call a missing strict version 51 Edited after a one-write race", () => {
    useSessionStore.setState({ compositionState: makeComposition(51), stateVersions: [makeVersion({ id: "st-50", version: 50 })] });
    render(<HeaderVersionSelector />);
    fireEvent.click(screen.getByRole("button", { name: /composition history/i }));
    expect(screen.getByRole("treeitem", { name: "Version 51 (current) — Checking saved version" })).toBeInTheDocument();
  });

  it("confirms and calls revertToVersion when the user picks an older version", () => {
    const revertToVersion = vi.fn();
    useSessionStore.setState({
      stateVersions: defaultVersions,
      revertToVersion,
    } as never);
    render(<HeaderVersionSelector />);

    fireEvent.click(
      screen.getByRole("button", { name: /composition history/i }),
    );
    fireEvent.click(
      screen.getByRole("treeitem", { name: /^version 2 — edited$/i }),
    );
    fireEvent.click(screen.getByRole("button", { name: /revert to version 2/i }));
    fireEvent.click(screen.getByRole("button", { name: /^revert$/i }));

    expect(revertToVersion).toHaveBeenCalledWith("st-2");
  });

  // Regression for the undefined node_count bug: fetched rows carry nodes,
  // not node_count, and the count must come from nodes.length.
  it("renders the real node count for fetched rows", () => {
    useSessionStore.setState({ stateVersions: defaultVersions } as never);
    render(<HeaderVersionSelector />);

    fireEvent.click(
      screen.getByRole("button", { name: /composition history/i }),
    );

    const item = screen.getByRole("treeitem", {
      name: /^version 2 — edited$/i,
    });
    expect(within(item).getByText("2 nodes")).toBeInTheDocument();
  });

  // The plural case above has an oracle; this is the singular one it was
  // missing. v1 of defaultVersions has exactly one node.
  it("renders a single-node version as '1 node', not '1 nodes'", () => {
    useSessionStore.setState({ stateVersions: defaultVersions } as never);
    render(<HeaderVersionSelector />);

    fireEvent.click(
      screen.getByRole("button", { name: /composition history/i }),
    );

    const item = screen.getByRole("treeitem", {
      name: /^version 1 — session created$/i,
    });
    expect(within(item).getByText("1 node")).toBeInTheDocument();
    expect(within(item).queryByText("1 nodes")).not.toBeInTheDocument();
  });

  it("labels version 1 as the session seed", () => {
    useSessionStore.setState({ stateVersions: defaultVersions } as never);
    render(<HeaderVersionSelector />);

    fireEvent.click(
      screen.getByRole("button", { name: /composition history/i }),
    );

    expect(
      screen.getByRole("treeitem", { name: /^version 1 — session created$/i }),
    ).toBeInTheDocument();
  });

  it("labels a version from its applied tool-call stamp and joins it into the tree item name", () => {
    useSessionStore.setState({
      stateVersions: defaultVersions,
      messages: [
        {
          id: "msg-1",
          session_id: "sess-1",
          role: "assistant",
          content: "",
          tool_calls: [
            {
              id: "call-1",
              type: "function",
              function: { name: "upsert_edge", arguments: "{}" },
              outcome: "applied",
              applied_state_version: 2,
            },
          ],
          created_at: "2026-05-15T10:10:00Z",
        },
      ],
    } as never);
    render(<HeaderVersionSelector />);

    fireEvent.click(
      screen.getByRole("button", { name: /composition history/i }),
    );

    const item = screen.getByRole("treeitem", {
      name: /^version 2 — applied: draws a connection\. a link to an output can also change where rows go\.$/i,
    });
    expect(
      within(item).getByText(
        "Applied: Draws a connection. A link to an output can also change where rows go.",
      ),
    ).toBeInTheDocument();
  });

  // Snapshot-only rows carry nothing a user can decide on ("no visible
  // change"), so they are hidden from the history list entirely. Version
  // numbers stay REAL — they must keep agreeing with the chat revert
  // message and the audit trail — so the list shows honest gaps.
  it("keeps a validated twin visible and marked beside its non-milestone predecessor", () => {
    const v2 = makeVersion({ id: "st-2", version: 2 });
    const v3 = { ...v2, id: "st-3", version: 3, is_milestone: true };
    useSessionStore.setState({
      compositionState: makeComposition(4),
      stateVersions: [defaultVersions[0], v2, v3, makeVersion({ id: "st-4", version: 4 })],
      messages: [{
        id: "msg-1", session_id: "sess-1", role: "assistant", content: "", created_at: "2026-05-15T10:10:00Z",
        tool_calls: [{ id: "call-1", type: "function", function: { name: "upsert_edge", arguments: "{}" }, outcome: "applied", applied_state_version: 2 }],
      }],
    });
    render(<HeaderVersionSelector />);
    fireEvent.click(screen.getByRole("button", { name: /composition history/i }));
    const milestone = screen.getByRole("treeitem", {
      name: "Version 3 — Validated version — passed validation when saved; no visible change since the previous version",
    });
    expect(within(milestone).getByText(/passed validation when saved/)).toBeVisible();
    expect(screen.getByRole("treeitem", { name: /^Version 2 — Applied:/ })).toBeVisible();
  });

  it("keeps a milestone inside an edited run standing alone", () => {
    const versions = [1, 2, 3, 4, 5, 6].map((version) => makeVersion({
      id: `st-${version}`, version, is_milestone: version === 3,
    }));
    useSessionStore.setState({ stateVersions: versions, compositionState: makeComposition(6) });
    render(<HeaderVersionSelector />);
    fireEvent.click(screen.getByRole("button", { name: /composition history/i }));
    expect(screen.getByRole("treeitem", { name: "Version 3 — Validated version — passed validation when saved" })).toBeVisible();
    expect(screen.getByRole("treeitem", { name: /Versions 4 to 5/ })).toBeVisible();
  });

  it("hides snapshot-only rows from the history list", () => {
    // v2 content-identical to v1 — a bookkeeping snapshot; v3 differs.
    const v1 = makeVersion({ id: "st-1", version: 1, nodes: [makeNode("a")] });
    const v2 = makeVersion({ id: "st-2", version: 2, nodes: [makeNode("a")] });
    const v3 = makeVersion({
      id: "st-3",
      version: 3,
      nodes: [makeNode("a"), makeNode("b")],
    });
    useSessionStore.setState({ stateVersions: [v1, v2, v3] } as never);
    render(<HeaderVersionSelector />);

    fireEvent.click(
      screen.getByRole("button", { name: /composition history/i }),
    );

    expect(
      screen.queryByRole("treeitem", { name: /^version 2/i }),
    ).not.toBeInTheDocument();
    // Classification runs against the FULL fetched list: v3 is judged
    // relative to its true predecessor v2 even though v2 is hidden.
    expect(
      screen.getByRole("treeitem", { name: /^version 3 \(current\) — edited$/i }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("treeitem", { name: /^version 1 — session created$/i }),
    ).toBeInTheDocument();
  });

  it("keeps the current version visible and labeled when it is itself snapshot-only", () => {
    const v1 = makeVersion({ id: "st-1", version: 1, nodes: [makeNode("a")] });
    const v2 = makeVersion({
      id: "st-2",
      version: 2,
      nodes: [makeNode("a"), makeNode("b")],
    });
    // v3 (current) content-identical to v2: the current row is the anchor
    // the trigger displays, so it stays visible with its honest label.
    const v3 = makeVersion({
      id: "st-3",
      version: 3,
      nodes: [makeNode("a"), makeNode("b")],
    });
    useSessionStore.setState({ stateVersions: [v1, v2, v3] } as never);
    render(<HeaderVersionSelector />);

    fireEvent.click(
      screen.getByRole("button", { name: /composition history/i }),
    );

    const current = screen.getByRole("treeitem", {
      name: /^version 3 \(current\) — no visible change$/i,
    });
    expect(current.className).toContain("version-selector-item--snapshot");
    expect(
      within(current).getByText("no visible change"),
    ).toBeInTheDocument();
    // The stronger claim is not made anywhere on the row: the predicate
    // compares a redacted projection and cannot prove the pipeline itself
    // was unchanged.
    expect(current.textContent).not.toContain("no pipeline change");
    expect(current.getAttribute("aria-label")).not.toContain(
      "no pipeline change",
    );
    // v2 differs from v1 and stays visible.
    expect(
      screen.getByRole("treeitem", { name: /^version 2 — edited$/i }),
    ).toBeInTheDocument();
  });

  // Hiding happens only on POSITIVE evidence of "no visible change".
  // A row whose predecessor is outside the fetched pagination window
  // cannot be classified and must stay visible.
  it("keeps a row visible when its predecessor is outside the fetched window", () => {
    const v2 = makeVersion({ id: "st-2", version: 2, nodes: [makeNode("a")] });
    const v3 = makeVersion({
      id: "st-3",
      version: 3,
      nodes: [makeNode("a"), makeNode("b")],
    });
    // v1 is not in the fetched list — the window edge.
    useSessionStore.setState({ stateVersions: [v2, v3] } as never);
    render(<HeaderVersionSelector />);

    fireEvent.click(
      screen.getByRole("button", { name: /composition history/i }),
    );

    expect(
      screen.getByRole("treeitem", { name: /^version 2 — edited$/i }),
    ).toBeInTheDocument();
  });

  it("reverts to a visible version across a hidden snapshot-only gap", () => {
    const revertToVersion = vi.fn();
    const v1 = makeVersion({ id: "st-1", version: 1, nodes: [makeNode("a")] });
    // v2 hidden (identical to v1); v3 differs.
    const v2 = makeVersion({ id: "st-2", version: 2, nodes: [makeNode("a")] });
    const v3 = makeVersion({
      id: "st-3",
      version: 3,
      nodes: [makeNode("a"), makeNode("b")],
    });
    useSessionStore.setState({
      stateVersions: [v1, v2, v3],
      revertToVersion,
    } as never);
    render(<HeaderVersionSelector />);

    fireEvent.click(
      screen.getByRole("button", { name: /composition history/i }),
    );
    fireEvent.click(
      screen.getByRole("treeitem", { name: /^version 1 — session created$/i }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: /revert to version 1/i }),
    );
    fireEvent.click(screen.getByRole("button", { name: /^revert$/i }));

    expect(revertToVersion).toHaveBeenCalledWith("st-1");
  });

  // elspeth-83eb51334f: focus leaving the selector subtree closes the
  // dropdown — a keyboard user must not be able to Tab away while the
  // tree stays visually open.
  it("closes the dropdown when focus moves outside the selector", () => {
    render(
      <div>
        <HeaderVersionSelector />
        <button type="button">outside</button>
      </div>,
    );

    fireEvent.click(
      screen.getByRole("button", { name: /composition history/i }),
    );
    const list = screen.getByRole("tree", { name: /composition history/i });
    const outside = screen.getByRole("button", { name: /^outside$/i });
    fireEvent.blur(list, { relatedTarget: outside });

    expect(
      screen.queryByRole("tree", { name: /composition history/i }),
    ).not.toBeInTheDocument();
  });

  it("keeps the dropdown open when focus moves within the selector", () => {
    render(<HeaderVersionSelector />);

    const trigger = screen.getByRole("button", {
      name: /composition history/i,
    });
    fireEvent.click(trigger);
    const list = screen.getByRole("tree", { name: /composition history/i });
    fireEvent.blur(list, { relatedTarget: trigger });

    expect(
      screen.getByRole("tree", { name: /composition history/i }),
    ).toBeInTheDocument();
  });

  // Consecutive "Edited" rows are indistinguishable to a reader, so they
  // collapse into one expandable node. Grouping is PRESENTATION ONLY: every
  // version stays reachable and revertable, and the Revert target is keyed
  // by version NUMBER so expanding a group can never re-aim a destructive,
  // audit-visible action at a different version.
  describe("grouping (elspeth-c8a402a9a4)", () => {
    /** An assistant turn whose settled set_pipeline call stamps `version`. */
    function appliedSetPipelineMessage(version: number): ChatMessage {
      return {
        id: `msg-${version}`,
        session_id: "sess-1",
        role: "assistant",
        content: "",
        tool_calls: [
          {
            id: `call-${version}`,
            type: "function",
            function: { name: "set_pipeline", arguments: "{}" },
            outcome: "applied",
            applied_state_version: version,
          },
        ],
        created_at: "2026-08-29T04:00:00Z",
      } as ChatMessage;
    }

    beforeEach(() => {
      useSessionStore.setState({
        compositionState: {
          version: 19,
          sources: {},
          nodes: [],
          edges: [],
          outputs: [],
        } as never,
        stateVersions: makeVersionHistory(),
        messages: [appliedSetPipelineMessage(14)],
      } as never);
    });

    it("renders 4 top-level items by default and every version via expansion", async () => {
      const user = userEvent.setup();
      const { container } = render(<HeaderVersionSelector />);
      await user.click(screen.getByRole("button", { name: /Composition history/ }));
      // v19 (current), v15–v18 group, v14 (applied), v11–v13 group — from the
      // helper's unit test.
      expect(screen.getAllByRole("treeitem")).toHaveLength(4);
      // The wave's shared acceptance pin, allowing nothing: version labels and
      // group ranges are authored prose, and the applied stamp is a curated
      // sentence — no tool name, no state id.
      expectNoIdentifiersInDefaultDom(container);
      const group = screen.getByRole("treeitem", {
        name: /Versions 15 to 18 — 4 edits/,
      });
      expect(group).toHaveAttribute("aria-expanded", "false");
      await user.click(group);
      expect(group).toHaveAttribute("aria-expanded", "true");
      expect(
        screen.getByRole("treeitem", { name: /^Version 17 / }),
      ).toBeInTheDocument();
      expect(screen.getAllByRole("treeitem")).toHaveLength(8); // 4 top-level + 4 members
      // A member <li> is nested INSIDE its group's <li>, so its click bubbles
      // to the group's toggle handler. Selecting a member must not collapse
      // the group out from under the user's pointer.
      await user.click(screen.getByRole("treeitem", { name: /^Version 17 / }));
      expect(group).toHaveAttribute("aria-expanded", "true");
    });

    it("keeps the Revert target on the version the user selected across a group expansion", async () => {
      const user = userEvent.setup();
      const revertToVersion = vi.fn();
      useSessionStore.setState({ revertToVersion } as never);
      render(<HeaderVersionSelector />);
      await user.click(screen.getByRole("button", { name: /Composition history/ }));
      await user.click(screen.getByRole("treeitem", { name: /^Version 14 / }));
      expect(
        screen.getByRole("button", { name: "Revert to version 14" }),
      ).toBeInTheDocument();
      await user.click(
        screen.getByRole("treeitem", { name: /Versions 15 to 18/ }),
      );
      // Rows changed under the selection; the target did not.
      expect(
        screen.getByRole("button", { name: "Revert to version 14" }),
      ).toBeInTheDocument();
      await user.click(
        screen.getByRole("button", { name: "Revert to version 14" }),
      );
      await user.click(
        within(
          screen.getByRole("alertdialog", { name: "Revert pipeline" }),
        ).getByRole("button", { name: "Revert" }),
      );
      expect(revertToVersion).toHaveBeenCalledWith("state-14");
    });

    // The other direction of the same audit-required constraint: grouping is
    // PRESENTATION ONLY, so a version selected inside a group stays selected —
    // and stays revertable — when the group closes over it. Collapsing must
    // never silently disarm or re-aim Revert just because the chosen row is no
    // longer on screen.
    it("keeps the Revert target on a member version after its group collapses", async () => {
      const user = userEvent.setup();
      const revertToVersion = vi.fn();
      useSessionStore.setState({ revertToVersion } as never);
      render(<HeaderVersionSelector />);
      await user.click(screen.getByRole("button", { name: /Composition history/ }));

      const group = screen.getByRole("treeitem", {
        name: /Versions 15 to 18/,
      });
      await user.click(group); // expand
      await user.click(screen.getByRole("treeitem", { name: /^Version 17 / }));
      expect(
        screen.getByRole("button", { name: "Revert to version 17" }),
      ).toBeInTheDocument();

      await user.click(group); // collapse the group back over v17
      expect(group).toHaveAttribute("aria-expanded", "false");
      expect(
        screen.queryByRole("treeitem", { name: /^Version 17 / }),
      ).not.toBeInTheDocument();
      // The chosen version is off screen but still the target.
      expect(
        screen.getByRole("button", { name: "Revert to version 17" }),
      ).toBeInTheDocument();

      // And it is still genuinely revertable, not merely still labelled.
      await user.click(
        screen.getByRole("button", { name: "Revert to version 17" }),
      );
      await user.click(
        within(
          screen.getByRole("alertdialog", { name: "Revert pipeline" }),
        ).getByRole("button", { name: "Revert" }),
      );
      expect(revertToVersion).toHaveBeenCalledWith("state-17");
    });

    it("keyboard path: arrow to the group, Right expands, arrow into a member, Enter arms revert", async () => {
      const user = userEvent.setup();
      render(<HeaderVersionSelector />);
      await user.click(screen.getByRole("button", { name: /Composition history/ }));
      await user.keyboard("{ArrowDown}{ArrowRight}"); // focus v15–v18, expand
      await user.keyboard("{ArrowDown}{Enter}"); // focus v18, arm revert
      expect(
        screen.getByRole("alertdialog", { name: "Revert pipeline" }),
      ).toBeInTheDocument();
      expect(screen.getByRole("alertdialog")).toHaveTextContent("version 18");
    });

    // WAI-ARIA tree pattern: a member must be able to walk back OUT to its
    // parent. Without it an expanded group is a one-way door — the only exit
    // is ArrowUp past every sibling — and a subsequent collapse would strand
    // the roving cursor on a row that no longer exists.
    it("keyboard path: ArrowLeft on a member returns focus to its group, then collapses it", async () => {
      const user = userEvent.setup();
      render(<HeaderVersionSelector />);
      await user.click(screen.getByRole("button", { name: /Composition history/ }));
      await user.keyboard("{ArrowDown}{ArrowRight}"); // focus v15–v18, expand
      const tree = screen.getByRole("tree", { name: /composition history/i });
      const group = screen.getByRole("treeitem", {
        name: /Versions 15 to 18/,
      });
      await user.keyboard("{ArrowDown}"); // into the first member, v18
      expect(tree).toHaveAttribute(
        "aria-activedescendant",
        screen.getByRole("treeitem", { name: /^Version 18 / }).id,
      );

      await user.keyboard("{ArrowLeft}"); // back out to the parent group
      expect(tree).toHaveAttribute("aria-activedescendant", group.id);
      expect(group).toHaveAttribute("aria-expanded", "true");

      await user.keyboard("{ArrowLeft}"); // now collapse it
      expect(group).toHaveAttribute("aria-expanded", "false");
      expect(screen.getAllByRole("treeitem")).toHaveLength(4);
      // The cursor is on the group, not stranded where the members were.
      expect(tree).toHaveAttribute("aria-activedescendant", group.id);
    });

    it("renders every version flat with show_advanced on", async () => {
      usePreferencesStore.setState({ showAdvanced: true });
      const user = userEvent.setup();
      render(<HeaderVersionSelector />);
      await user.click(screen.getByRole("button", { name: /Composition history/ }));
      expect(screen.getAllByRole("treeitem")).toHaveLength(9);
    });
  });
});

// ── Header control sizing (elspeth-2d29ccf56e) ──────────────────────────────
//
// The trigger composed `.btn`, which binds to the 44px --size-control rung,
// inside the 40px --size-header-height band: 2px of the button was clipped at
// the top of the header and the overflow bled into the workspace below, at
// every viewport taller than 800px. (header.css compacts this exact selector
// under `@media (min-width: 961px) and (max-height: 800px)` — precisely the
// regime that did NOT clip.)
//
// This is deliberately an arithmetic test against the tokens, not a
// class-name spelling test: it asks whether the rung the trigger binds to
// actually fits the band it lives in.
describe("header version selector control rung", () => {
  const tokensCss = readFileSync("src/styles/tokens.css", "utf8");

  function tokenPx(name: string): number {
    const declared = new RegExp(`${name}\\s*:\\s*(\\d+)px`).exec(tokensCss);
    if (declared === null) {
      throw new Error(`${name} is not declared as a px value in tokens.css`);
    }
    return Number(declared[1]);
  }

  /** min-height each button base class binds to, from tokens.css. */
  const rungs: Record<string, number> = {
    btn: tokenPx("--size-control"),
    "btn-compact": tokenPx("--size-control-compact"),
  };

  it("binds the trigger to a rung that fits inside the header band", () => {
    render(<HeaderVersionSelector />);
    const trigger = screen.getByRole("button", {
      name: /composition history/i,
    });

    const composed = Object.keys(rungs).filter((base) =>
      trigger.classList.contains(base),
    );
    expect(
      composed,
      "the trigger must compose exactly one declared button rung — " +
        "tokens.css:248 forbids redeclaring min-height literally",
    ).toHaveLength(1);

    // .app-header is `height: var(--size-header-height)` with a 1px bottom
    // border inside that box (box-sizing: border-box is global), so the
    // content box is one pixel shorter than the band.
    const contentBox = tokenPx("--size-header-height") - 1;
    expect(rungs[composed[0]]).toBeLessThanOrEqual(contentBox);
  });
});
