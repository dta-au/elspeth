import { describe, it, expect, beforeEach, vi } from "vitest";
import { readFileSync } from "node:fs";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import dagre from "@dagrejs/dagre";
import { GraphView } from "./GraphView";
import { useSessionStore } from "@/stores/sessionStore";
import { useBlobStore } from "@/stores/blobStore";
import { useExecutionStore } from "@/stores/executionStore";
import { useInterpretationEventsStore } from "@/stores/interpretationEventsStore";
import { usePreferencesStore } from "@/stores/preferencesStore";
import { usePluginCatalogStore } from "@/stores/pluginCatalogStore";
import { resetStore } from "@/test/store-helpers";
import type { CompositionProposal, CompositionState, NodeSpec, EdgeSpec, BlobMetadata } from "@/types/index";
import type { InterpretationEvent } from "@/types/interpretation";
import { compositionStateAuthorityFields } from "@/test/composerFixtures";
import { projectValidationWorkspaceStatus } from "@/components/workspace/workspaceStatus";
import { KNOWN_COST_COPY, knownCostFigure } from "@/lib/knownCostCopy";
import type { KnownCostsReport, KnownCostUnpricedReason, KnownPricedRowCost, KnownRowCost, ValidationResult } from "@/types/index";
import { useAuditReadinessStore } from "@/stores/auditReadinessStore";
import { projectMatchingSnapshotToExecution } from "@/components/audit/useAuditReadinessSync";

// React Flow's measurement seam: the onNodesChange the graph hands the library,
// and the updateNodeInternals spy its custom node calls when handles change.
const flowProbe = vi.hoisted(() => ({
  onNodesChange: undefined as undefined | ((changes: unknown[]) => void),
  onInit: undefined as undefined | ((instance: unknown) => void),
  updateNodeInternals: vi.fn(),
}));

// Mock @xyflow/react — jsdom cannot do DOM measurements required by React Flow.
// Render ordinary elements directly and invoke custom node/edge renderers with
// deterministic coordinates so geometry and handle placement stay testable.
vi.mock("@xyflow/react", () => ({
  MarkerType: { ArrowClosed: "arrowclosed" },
  // Provider shares the flow store so Controls/MiniMap can render OUTSIDE
  // <ReactFlow> (they are siblings of the role="img" diagram scope —
  // elspeth-37f6f13132). The mock just passes children through.
  ReactFlowProvider: ({ children }: any) => (
    <div data-testid="react-flow-provider">{children}</div>
  ),
  ReactFlow: ({
    nodes,
    edges,
    edgeTypes,
    nodeTypes,
    children,
    colorMode,
    fitView,
    onInit,
    fitViewOptions,
    minZoom,
    onNodeClick,
    onPaneClick,
    onNodesChange,
    nodesFocusable,
    edgesFocusable,
  }: any) => {
    flowProbe.onNodesChange = onNodesChange;
    flowProbe.onInit = onInit;
    return (
    <div
      data-testid="react-flow"
      data-color-mode={colorMode}
      // Structural assertions: bug elspeth-0e2d449d82 (GraphView fitView reset).
      // `fitView` boolean prop must NOT be passed — it re-fires on every
      // topology change and resets the operator's pan/zoom. `onInit` must be
      // passed so the imperative fitView() runs once on mount only.
      data-fit-view-prop={fitView === undefined ? "absent" : String(Boolean(fitView))}
      data-has-on-init={String(typeof onInit === "function")}
      data-fit-view-options={fitViewOptions ? JSON.stringify(fitViewOptions) : ""}
      data-min-zoom={minZoom}
      // Focusability assertions (elspeth-437caadef3): both must be explicitly
      // false — React Flow defaults them to true, which puts invisible tab
      // stops inside the role="img" (children-presentational) diagram scope.
      data-nodes-focusable={nodesFocusable === undefined ? "absent" : String(Boolean(nodesFocusable))}
      data-edges-focusable={edgesFocusable === undefined ? "absent" : String(Boolean(edgesFocusable))}
    >
      <div data-testid="react-flow-pane" onClick={() => onPaneClick?.()} />
      {nodes?.map((n: any) => {
        const NodeRenderer = nodeTypes?.[n.type];
        return (
          <div
            key={n.id}
            data-testid={`node-${n.id}`}
            className={n.className}
            style={n.style}
            // jsdom cannot compute a var()-bearing shorthand, and React Flow's
            // real geometry never runs here, so the node's style OBJECT is the
            // testable truth about what GraphView hands the library
            // (elspeth-003794d55c).
            data-node-style={JSON.stringify(n.style ?? null)}
            data-measured={JSON.stringify(n.measured ?? null)}
            onClick={(event) => onNodeClick?.(event, n)}
          >
            {NodeRenderer
              ? <NodeRenderer id={n.id} data={n.data} />
              : typeof n.data?.label === "string"
                ? n.data.label
                : n.data?.label}
          </div>
        );
      })}
      {edges?.map((e: any) => {
        const EdgeRenderer = edgeTypes?.[e.type];
        if (EdgeRenderer) {
          return (
            <svg
              key={e.id}
              data-testid={`edge-${e.id}`}
              data-edge-source={e.source}
              data-edge-target={e.target}
              data-source-handle={e.sourceHandle}
              data-target-handle={e.targetHandle}
              // The edge's OWN markerEnd, before the harness overrides it below
              // with a synthetic url(#...) so BaseEdge has something to render.
              // Direction must reach every edge, lane-assigned or not
              // (elspeth-ddae27dff1).
              data-marker-end={JSON.stringify(e.markerEnd ?? null)}
            >
              <EdgeRenderer
                {...e}
                sourceX={100 + (e.data?.laneOffset ?? 0)}
                sourceY={80}
                targetX={100 + (e.data?.laneOffset ?? 0)}
                targetY={260}
                sourcePosition="bottom"
                targetPosition="top"
                markerEnd={`url(#marker-${e.id})`}
              />
            </svg>
          );
        }
        return (
          <div
            key={e.id}
            data-testid={`edge-${e.id}`}
            data-edge-source={e.source}
            data-edge-target={e.target}
            data-marker-end={JSON.stringify(e.markerEnd ?? null)}
          >
            {e.label}
          </div>
        );
      })}
      {children}
    </div>
    );
  },
  useUpdateNodeInternals: () => flowProbe.updateNodeInternals,
  BaseEdge: ({
    id,
    path,
    label,
    labelX,
    labelY,
    markerEnd,
  }: any) => (
    <g>
      <path
        data-edge-path-id={id}
        d={path}
        markerEnd={markerEnd}
      />
      <text x={labelX} y={labelY}>{label}</text>
    </g>
  ),
  Handle: ({ id, type, position, style }: any) => (
    <span
      data-handle-id={id}
      data-handle-type={type}
      data-handle-position={position}
      style={style}
    />
  ),
  Position: { Top: "top", Bottom: "bottom" },
  Background: ({ color, gap, size }: any) => (
    <div
      data-testid="react-flow-background"
      data-color={color}
      data-gap={gap}
      data-size={size}
    />
  ),
  Controls: ({ showInteractive, fitViewOptions, children }: any) => (
    <div
      data-testid="react-flow-controls"
      data-show-interactive={String(showInteractive)}
      // ControlsComponent calls fitView() with its OWN fitViewOptions prop, not
      // <ReactFlow>'s, so the two must be asserted separately
      // (elspeth-a8074a3a7b).
      data-fit-view-options={fitViewOptions ? JSON.stringify(fitViewOptions) : ""}
    >
      {children}
    </div>
  ),
  ControlButton: ({ children, ...props }: any) => (
    <button type="button" {...props}>{children}</button>
  ),
  MiniMap: ({ nodeColor, nodeStrokeColor, bgColor, nodeStrokeWidth, style }: any) => (
    <div
      data-testid="minimap"
      data-bg-color={bgColor}
      data-node-stroke-width={nodeStrokeWidth}
      // Inline insets STACK on .react-flow__panel's own 15px margin rather than
      // replacing it, so their absence is the assertion (elspeth-a7ce6e6a4c).
      data-style={JSON.stringify(style ?? null)}
      data-source-color={nodeColor?.({ id: "source" })}
      data-gate-color={nodeColor?.({ id: "quality_gate" })}
      data-sink-color={nodeColor?.({ id: "results" })}
      // Queue-kind probe: a queue node with id "inbound" must colour via its
      // own --color-badge-queue token (Task 6 minimap recognition). Harmless
      // for compositions without such a node — it resolves to the fallback.
      data-queue-color={nodeColor?.({ id: "inbound" })}
      data-row-union-color={nodeColor?.({ id: "variant_union" })}
      data-unknown-color={nodeColor?.({ id: "unknown" })}
      data-stroke-color={nodeStrokeColor?.({ id: "source" })}
    />
  ),
}));

vi.mock("@/hooks/useTheme", () => ({
  useTheme: () => ({
    theme: "system",
    resolvedTheme: "light",
    setTheme: vi.fn(),
    toggleTheme: vi.fn(),
  }),
}));

// Keep deterministic positions while recording the actual layout inputs.
vi.mock("@dagrejs/dagre", () => ({
  default: {
    graphlib: {
      Graph: class {
        private nodeIds = new Set<string>();
        private connections = new Map<string, { v: string; w: string }>();
        setDefaultEdgeLabel() {}
        setGraph() {}
        setNode(id: string) { this.nodeIds.add(id); }
        setEdge(v: string, w: string) { this.connections.set(JSON.stringify([v, w]), { v, w }); }
        nodes() { return [...this.nodeIds]; }
        edges() { return [...this.connections.values()]; }
        node(_id: string) { return { x: 0, y: 0 }; }
        // Keep the graph dimensions available to the layout harness.
        graph() { return { width: 480, height: 200 }; }
      },
    },
    layout: vi.fn(),
  },
}));

// Mock React Flow CSS to avoid import errors in jsdom.
vi.mock("@xyflow/react/dist/style.css", () => ({}));

// ── Helpers ──────────────────────────────────────────────────────────────────

function makeNode(overrides: Partial<NodeSpec> = {}): NodeSpec {
  return {
    id: "n1",
    node_type: "transform",
    plugin: "llm_transform",
    input: "source_out",
    on_success: "main",
    on_error: null,
    options: {},
    ...overrides,
  };
}

function makeEdge(overrides: Partial<EdgeSpec> = {}): EdgeSpec {
  return {
    id: "e1",
    from_node: "n1",
    to_node: "n2",
    edge_type: "on_success",
    label: null,
    ...overrides,
  };
}

const COST_SESSION = "graph-session";
const BASE_VERDICT: ValidationResult = {
  is_valid: true, checks: [], errors: [],
  readiness: { authoring_valid: true, execution_ready: true, completion_ready: true, blockers: [] },
};

/** Store route-only costs as validate() does: apart from the verdict, keyed to the state. */
function seedKnownCosts(report: KnownCostsReport, version = 1): void {
  useExecutionStore.setState({
    validationResult: BASE_VERDICT,
    knownCosts: { sessionId: COST_SESSION, stateId: "test-session", version, report },
  });
}

function computedCosts(nodeId: string, cost: KnownRowCost): KnownCostsReport {
  return { status: "computed", reason: null, nodes: { [nodeId]: { state: "known", cost } } };
}

/** The new typed fields every fixture shares: an own-encoding count priced from the catalogue. */
const OWN_BASIS: Pick<KnownPricedRowCost, "basis" | "price_source" | "priced_field" | "unpriced_reason" | "caveats"> = {
  basis: "static_text_model_encoding",
  price_source: "price_catalogue",
  priced_field: "model_setting",
  unpriced_reason: null,
  caveats: [],
};

function makeState(overrides: Partial<CompositionState> = {}): CompositionState {
  return {
    id: "test-session",
    ...compositionStateAuthorityFields,
    version: 1,
    sources: {},
    nodes: [],
    edges: [],
    outputs: [],
    metadata: { name: "test", description: "" },
    ...overrides,
  };
}

// ARGOnite: the Wiring summary splits its count into a pill span (the
// parentheses stay in the text, visually hidden), so getByText's own-text
// match can no longer see "Wiring (n)" as one string. Match the <summary> by
// its whole text content instead — the same text the user and AT receive.
function wiringSummary(count: number) {
  return (_content: string, element: Element | null) =>
    element?.tagName === "SUMMARY" && element.textContent === `Wiring (${count})`;
}

it("toggles quarantine routes with the keyboard, retains shared sinks and restores the complete presentation", async () => {
  resetStore(useSessionStore);
  resetStore(useExecutionStore);
  const state = makeState({
    sources: { source: { plugin: "csv", options: {}, on_success: "rows", on_validation_failure: "quarantine" } },
    nodes: [makeNode({ id: "step", input: "rows", on_success: "shared", on_error: "shared" })],
    outputs: [
      { name: "shared", plugin: "json", options: {}, on_write_failure: "quarantine" },
      { name: "quarantine", plugin: "json", options: {}, on_write_failure: "discard" },
    ],
  });
  useSessionStore.setState({ compositionState: state });
  const before = JSON.stringify(useSessionStore.getState().compositionState);
  const user = userEvent.setup();
  const { container, unmount } = render(<GraphView />);
  const layoutInputs = () => {
    const call = vi.mocked(dagre.layout).mock.lastCall;
    expect(call).toBeDefined();
    const graph = call![0];
    return { nodes: graph.nodes().sort(), edges: graph.edges().map(({ v, w }) => `${v}->${w}`).sort() };
  };
  const originalLayout = layoutInputs();
  expect(originalLayout).toEqual({
    nodes: ["quarantine", "shared", "source", "step"],
    edges: ["shared->quarantine", "source->quarantine", "source->step", "step->shared"],
  });
  const originalEdges = [...container.querySelectorAll("[data-edge-source]")].map((edge) => ({
    id: edge.getAttribute("data-testid"), source: edge.getAttribute("data-edge-source"), target: edge.getAttribute("data-edge-target"),
    sourceHandle: edge.getAttribute("data-source-handle"), targetHandle: edge.getAttribute("data-target-handle"),
  }));
  // ARGOnite: the Hide/Show aria-pressed button became a switch with one fixed
  // label (design doc "Controls"); checked means the routes are shown.
  const toggle = screen.getByRole("switch", { name: "Show quarantine and discard routes" });
  expect(toggle).toBeChecked();
  expect(screen.getByTestId("node-quarantine")).toBeInTheDocument();
  await user.click(screen.getByText(wiringSummary(4)));
  const routeList = screen.getByRole("list", { name: "Inspect pipeline routes" });
  await user.click(within(routeList).getAllByRole("button", { name: /\(error\)/ })[0]);
  expect(screen.getByText(/Selected route:/)).toBeInTheDocument();
  // ARGOnite: a selected route's endpoint carries the forced-colours class too.
  expect(screen.getByTestId("node-quarantine")).toHaveClass("graph-node--selected");
  // ARGOnite: and the same gap ring as a selected node (final review I5).
  expect(JSON.parse(screen.getByTestId("node-quarantine").getAttribute("data-node-style") ?? "null").boxShadow).toBe(
    "0 0 0 2px var(--color-well), 0 0 0 4px var(--color-selected-ring), var(--shadow-card)",
  );
  await user.click(screen.getByRole("button", { name: /^sink: quarantine/ }));
  expect(useSessionStore.getState().selectedNodeId).toBe("quarantine");
  toggle.focus();
  await user.keyboard(" ");
  expect(toggle).not.toBeChecked();
  expect(toggle).toHaveAccessibleName("Show quarantine and discard routes");
  expect(layoutInputs()).toEqual({
    nodes: ["shared", "source", "step"],
    edges: ["source->step", "step->shared"],
  });
  const sharedArrival = container.querySelector('[data-edge-source="step"][data-edge-target="shared"]');
  expect(sharedArrival).not.toBeNull();
  expect(sharedArrival).not.toHaveAttribute("data-source-handle");
  expect(sharedArrival).not.toHaveAttribute("data-target-handle");
  expect(screen.getByTestId("node-shared")).toBeInTheDocument();
  expect(screen.queryByTestId("node-quarantine")).not.toBeInTheDocument();
  expect(useSessionStore.getState().selectedNodeId).toBeNull();
  expect(screen.queryByText(/Selected route:/)).not.toBeInTheDocument();
  expect(screen.getByRole("list", { name: "Pipeline branch connections" })).not.toHaveTextContent("(error)");
  // ARGOnite: a checkbox switch toggles on Space, not Enter (native semantics).
  await user.keyboard(" ");
  expect(toggle).toBeChecked();
  expect(toggle).toHaveAccessibleName("Show quarantine and discard routes");
  expect(layoutInputs()).toEqual(originalLayout);
  expect(screen.getByTestId("node-quarantine")).toBeInTheDocument();
  expect([...container.querySelectorAll("[data-edge-source]")].map((edge) => ({
    id: edge.getAttribute("data-testid"), source: edge.getAttribute("data-edge-source"), target: edge.getAttribute("data-edge-target"),
    sourceHandle: edge.getAttribute("data-source-handle"), targetHandle: edge.getAttribute("data-target-handle"),
  }))).toEqual(originalEdges);
  expect(JSON.stringify(useSessionStore.getState().compositionState)).toBe(before);
  await user.click(toggle);
  expect(toggle).not.toBeChecked();
  expect(screen.queryByTestId("node-quarantine")).not.toBeInTheDocument();
  unmount();
  render(<GraphView />);
  // ARGOnite: a fresh mount shows the routes again, so the switch is checked.
  expect(screen.getByRole("switch", { name: "Show quarantine and discard routes" })).toBeChecked();
  expect(screen.getByTestId("node-quarantine")).toBeInTheDocument();
});

it("keeps the toggle available when every node of an incomplete sink-only graph is hidden", async () => {
  resetStore(useSessionStore);
  resetStore(useExecutionStore);
  const state = makeState({
    outputs: [
      { name: "first", plugin: "json", options: {}, on_write_failure: "second" },
      { name: "second", plugin: "json", options: {}, on_write_failure: "first" },
    ],
  });
  useSessionStore.setState({ compositionState: state });
  const before = JSON.stringify(state);
  const user = userEvent.setup();
  render(<GraphView />);
  expect(screen.getByTestId("node-first")).toBeInTheDocument();
  expect(screen.getByTestId("node-second")).toBeInTheDocument();
  // ARGOnite: one switch, one label; checked iff the routes are shown.
  const toggle = screen.getByRole("switch", { name: "Show quarantine and discard routes" });
  expect(toggle).toBeChecked();
  await user.click(toggle);
  expect(toggle).not.toBeChecked();
  expect(screen.queryByTestId("node-first")).not.toBeInTheDocument();
  expect(screen.queryByTestId("node-second")).not.toBeInTheDocument();
  expect(screen.getByTestId("react-flow")).toBeInTheDocument();
  await user.click(toggle);
  expect(toggle).toBeChecked();
  expect(screen.getByTestId("node-first")).toBeInTheDocument();
  expect(screen.getByTestId("node-second")).toBeInTheDocument();
  expect(JSON.stringify(useSessionStore.getState().compositionState)).toBe(before);
});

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
    affects: ["graph", "validation", "yaml"],
    arguments_redacted_json: {},
    base_state_id: null,
    committed_state_id: null,
    audit_event_id: "event-1",
    created_at: "2026-05-14T00:00:00Z",
    updated_at: "2026-05-14T00:00:00Z",
    ...overrides,
  };
}

// ── Tests ────────────────────────────────────────────────────────────────────

describe("GraphView", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useBlobStore.getState().reset();
    useSessionStore.setState({
      activeSessionId: null,
      compositionState: null,
      compositionProposals: [],
    });
    // selectedNodeId is store state, not a per-render prop: a test that opens
    // the NodeConfigPanel leaks its selection into every later test in file
    // order unless it is reset here.
    useSessionStore.setState({ selectedNodeId: null } as never);
    useExecutionStore.setState({ validationResult: null, knownCosts: null } as never);
    resetStore(useAuditReadinessStore);
    resetStore(usePreferencesStore);
    resetStore(useInterpretationEventsStore);
    // OptionRows (rendered inside the node config panel) now reads the
    // catalog store's schema cache; reset it so no test's seeded schema
    // leaks into a later one.
    resetStore(usePluginCatalogStore);
    document.documentElement.removeAttribute("style");
  });

  it("renders nodes with type badge and plugin name", () => {
    useSessionStore.setState({
      compositionState: makeState({
        nodes: [makeNode({ id: "classify", node_type: "transform", plugin: "llm_transform" })],
      }),
    });
    render(<GraphView />);
    // The badge renders node.node_type
    expect(screen.getByText("transform")).toBeInTheDocument();
    // The node ID as display name
    expect(within(screen.getByTestId("node-classify")).getByText("classify")).toBeInTheDocument();
    // The plugin name
    expect(within(screen.getByTestId("node-classify")).getByText("llm_transform")).toBeInTheDocument();
  });

  it("keeps unsaved prompt text through a canvas click, another step, and the Files table's Show node and Edit file", async () => {
    const SHA = "a".repeat(64);
    const fetchStub = vi.fn(async () => new Response("original prompt text", { status: 200, headers: { "X-Content-SHA256": SHA } }));
    vi.stubGlobal("fetch", fetchStub);
    try {
      const marker = { blob_ref: "prompt-file", mode: "inline_content", sha256: SHA };
      useSessionStore.setState({ activeSessionId: "session-1", selectedNodeId: "step", compositionState: makeState({
        nodes: [makeNode({ id: "step", plugin: "llm", options: { prompt_template: marker } }), makeNode({ id: "other", plugin: "llm" })],
      }) });
      useBlobStore.setState({ activeSessionId: "session-1", listCurrent: true, isLoading: false, error: null, loadBlobs: vi.fn().mockResolvedValue(undefined),
        blobs: [{ id: "prompt-file", filename: "prompt.txt", session_id: "session-1", mime_type: "text/plain", status: "ready", content_hash: SHA,
          size_bytes: 20, created_at: "2026-01-01T00:00:00Z", created_by: "user", source_description: null, creation_modality: "verbatim",
          created_from_message_id: null, creating_model_identifier: null, creating_model_version: null, creating_provider: null,
          creating_composer_skill_hash: null, creating_arguments_hash: null } as BlobMetadata] });
      const user = userEvent.setup();
      render(<GraphView />);
      act(() => useBlobStore.getState().requestPromptEdit("step", "prompt_template"));
      const box = await screen.findByRole("textbox", { name: /Edit prompt file/ });
      await waitFor(() => expect(box).toHaveValue("original prompt text"));
      fireEvent.change(box, { target: { value: "unsaved words" } });
      // Canvas click deselects: the panel and its editor unmount.
      await user.click(screen.getByTestId("react-flow-pane"));
      expect(screen.queryByRole("textbox", { name: /Edit prompt file/ })).not.toBeInTheDocument();
      await user.click(screen.getByTestId("node-step"));
      expect(await screen.findByRole("textbox", { name: /Edit prompt file/ })).toHaveValue("unsaved words");
      // Another step, then back through the Files table.
      await user.click(screen.getByTestId("node-other"));
      expect(screen.queryByRole("textbox", { name: /Edit prompt file/ })).not.toBeInTheDocument();
      await user.click(screen.getByText((_content, element) => element?.tagName === "SUMMARY" && element.textContent?.trim().startsWith("Files") === true));
      expect(screen.getByRole("row", { name: /prompt\.txt/ })).toHaveTextContent("Unsaved changes");
      await user.click(screen.getByRole("button", { name: "Show node step" }));
      expect(await screen.findByRole("textbox", { name: /Edit prompt file/ })).toHaveValue("unsaved words");
      await user.click(screen.getByTestId("node-other"));
      await user.click(screen.getByRole("button", { name: "Edit file for step" }));
      expect(await screen.findByRole("textbox", { name: /Edit prompt file/ })).toHaveValue("unsaved words");
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("shows a file's component from the Files table: selects it, fits it, and refuses one the view hides", async () => {
    const marker = { blob_ref: "prompt-file", mode: "inline_content", sha256: "a".repeat(64) };
    useSessionStore.setState({ compositionState: makeState({
      sources: { source: { plugin: "csv", options: {}, on_success: "rows", on_validation_failure: "quarantine" } },
      nodes: [makeNode({ id: "step", plugin: "llm", input: "rows", on_success: "shared", options: { prompt_template: marker } })],
      outputs: [
        { name: "shared", plugin: "json", options: {}, on_write_failure: "quarantine" },
        { name: "quarantine", plugin: "json", options: { path: "blob:dump-file" }, on_write_failure: "discard" },
      ],
    }) });
    render(<GraphView />);
    const fitView = vi.fn().mockResolvedValue(true);
    act(() => flowProbe.onInit?.({ fitView }));
    const user = userEvent.setup();
    await user.click(screen.getByText((_content, element) => element?.tagName === "SUMMARY" && element.textContent?.trim() === "Files"));
    await user.click(screen.getByRole("button", { name: "Show node step" }));
    expect(useSessionStore.getState().selectedNodeId).toBe("step");
    expect(fitView).toHaveBeenLastCalledWith(expect.objectContaining({ nodes: [{ id: "step" }] }));
    expect(screen.getByRole("button", { name: "Show node quarantine" })).toHaveAttribute("aria-disabled", "false");
    // Hiding quarantine and discard routes removes the quarantine sink from the view.
    await user.click(screen.getByRole("switch", { name: "Show quarantine and discard routes" }));
    expect(screen.queryByTestId("node-quarantine")).not.toBeInTheDocument();
    const hidden = screen.getByRole("button", { name: "Show node quarantine" });
    expect(hidden).toHaveAttribute("aria-disabled", "true");
    fitView.mockClear();
    await user.click(hidden);
    expect(useSessionStore.getState().selectedNodeId).toBe("step");
    expect(fitView).not.toHaveBeenCalled();
  });

  it("places the file mapping dropdown above Wiring", () => {
    useSessionStore.setState({ compositionState: makeState({ nodes: [makeNode()] }) });
    render(<GraphView />);
    const summary = screen.getByText((_content, element) => element?.tagName === "SUMMARY" && element.textContent?.trim() === "Files");
    const wiring = screen.getByText(wiringSummary(1));
    expect(summary.compareDocumentPosition(wiring) & Node.DOCUMENT_POSITION_FOLLOWING).not.toBe(0);
    expect(summary.closest("details")).not.toHaveAttribute("open");
  });

  it.each([
    { options: { model: "anthropic/claude-sonnet-4" }, label: "model anthropic/claude-sonnet-4" },
    { options: { profile: "sonnet", resolved_model: "private-deployment" }, label: "profile sonnet" },
    { options: {}, label: "configured LLM" },
  ])("shows $label inside the LLM transform box and accessible description", ({ options, label }) => {
    useSessionStore.setState({
      compositionState: makeState({
        nodes: [makeNode({ id: "classify", plugin: "llm", options })],
      }),
    });
    render(<GraphView />);
    const node = screen.getByTestId("node-classify");
    expect(within(node).getByText(`llm · ${label}`)).toHaveAttribute("title", `llm · ${label}`);
    expect(screen.getByRole("button", { name: new RegExp(`transform: classify.*${label}`) })).toBeInTheDocument();
    expect(node).not.toHaveTextContent("private-deployment");
  });

  it.each([
    { certainty: "exact", basis: "static_text_model_encoding", label: KNOWN_COST_COPY.chips.exact },
    { certainty: "fixed_text", basis: "static_text_proxy_encoding", label: KNOWN_COST_COPY.chips.fixed_text },
    { certainty: "plus_row_data", basis: "static_text_proxy_encoding", label: KNOWN_COST_COPY.chips.plus_row_data },
    { certainty: "highest_fixed", basis: "static_text_model_encoding", label: KNOWN_COST_COPY.chips.highest_fixed },
    { certainty: "rough", basis: "static_text_proxy_encoding", label: KNOWN_COST_COPY.chips.rough },
  ] as const)("shows the $label known-cost chip with a focusable explanation", ({ certainty, basis, label }) => {
    const cost: KnownRowCost = {
      certainty, scope: "input_only", calls: [{ name: "single prompt", quantity: 1234, unit: "input_tokens", cost_usd: 0.0037 }],
      per_row_quantity: 1234, per_row_cost_usd: 0.0037, priced: true, ...OWN_BASIS, basis, caveats: ["quantity_approximate"],
    };
    useSessionStore.setState({ activeSessionId: COST_SESSION, compositionState: makeState({ nodes: [makeNode({ id: "classify", plugin: "llm" })] }) });
    seedKnownCosts(computedCosts("classify", cost));
    render(<GraphView />);
    const node = screen.getByTestId("node-classify");
    const chip = within(node).getByText(label);
    const accessibleList = screen.getByRole("list", { name: /Pipeline components in source-to-sink order/ });
    const focusTarget = within(accessibleList).getByRole("button", { name: new RegExp(label) });
    expect(node).toHaveTextContent(KNOWN_COST_COPY.inputTokensPerRow);
    expect(node).toHaveTextContent(KNOWN_COST_COPY.reply);
    expect(node).toHaveTextContent(KNOWN_COST_COPY.note);
    expect(chip).toHaveClass("graph-known-cost-chip", `graph-known-cost-chip--${certainty}`);
    focusTarget.focus();
    expect(focusTarget).toHaveFocus();
    expect(focusTarget).toHaveAttribute("aria-describedby", "a11y-known-cost-tip-classify");
    const tip = within(node).getByRole("tooltip");
    expect(tip).toHaveTextContent(KNOWN_COST_COPY.explanations[certainty]);
    expect(tip).toHaveTextContent(KNOWN_COST_COPY.tokenizer);
    // "Here's how I know": the basis, the price source and the caveats.
    expect(tip).toHaveTextContent(KNOWN_COST_COPY.basis[basis]);
    expect(tip).toHaveTextContent(KNOWN_COST_COPY.pricedField.model_setting);
    expect(tip).toHaveTextContent(KNOWN_COST_COPY.caveats.quantity_approximate);
    expect(within(accessibleList).getByRole("tooltip")).toHaveTextContent(KNOWN_COST_COPY.explanations[certainty]);
  });

  it("never shows a proxy-counted fixed prompt as exact or in the success colour", () => {
    const cost: KnownRowCost = {
      certainty: "fixed_text", scope: "input_only", calls: [{ name: "single prompt", quantity: 40, unit: "input_tokens", cost_usd: 0.0001 }],
      per_row_quantity: 40, per_row_cost_usd: 0.0001, priced: true, ...OWN_BASIS, basis: "static_text_proxy_encoding",
    };
    useSessionStore.setState({ activeSessionId: COST_SESSION, compositionState: makeState({ nodes: [makeNode({ id: "classify", plugin: "llm" })] }) });
    seedKnownCosts(computedCosts("classify", cost));
    render(<GraphView />);
    const node = screen.getByTestId("node-classify");
    expect(node).not.toHaveTextContent(KNOWN_COST_COPY.chips.exact);
    const chip = within(node).getByText(KNOWN_COST_COPY.chips.fixed_text);
    expect(chip).not.toHaveClass("graph-known-cost-chip--exact");
    const css = readFileSync("src/components/inspector/inspector.css", "utf8");
    const rule = (certainty: string) => css.match(new RegExp(`\\.graph-known-cost-chip--${certainty} \\{ color: ([^;]+); \\}`))?.[1];
    // Control: the exact chip's rule is found and is the success colour.
    expect(rule("exact")).toBe("var(--color-success)");
    for (const certainty of ["fixed_text", "plus_row_data", "highest_fixed", "rough"]) {
      expect(rule(certainty)).toBeDefined();
      expect(rule(certainty)).not.toBe("var(--color-success)");
    }
  });

  it("labels a maximum as the highest fixed part with the warning, and only a floor as at least", () => {
    const base: KnownRowCost = {
      certainty: "highest_fixed", scope: "input_only", calls: [{ name: "single prompt", quantity: 40, unit: "input_tokens", cost_usd: 0.0001 }],
      per_row_quantity: 40, per_row_cost_usd: 0.0001, priced: true, ...OWN_BASIS,
    };
    expect(KNOWN_COST_COPY.explanations.highest_fixed).toBe(
      "This counts only the fixed text in the longest version of this prompt. Your row data is extra, so a row can cost more, and the total grows with every row.",
    );
    expect(KNOWN_COST_COPY.chips.highest_fixed).toBe("Highest fixed part");
    expect(knownCostFigure(base)).not.toContain(KNOWN_COST_COPY.floorPrefix.trim());
    expect(knownCostFigure({ ...base, certainty: "rough" }).startsWith(KNOWN_COST_COPY.floorPrefix)).toBe(true);
    // Row data of unknown size is added on top of a plus-row-data figure, so it too is a floor.
    expect(knownCostFigure({ ...base, certainty: "plus_row_data" }).startsWith(KNOWN_COST_COPY.floorPrefix)).toBe(true);
    for (const certainty of ["exact", "fixed_text"] as const) {
      expect(knownCostFigure({ ...base, certainty })).not.toContain(KNOWN_COST_COPY.floorPrefix.trim());
      // A response schema is billed as input but not counted, so the figure is a floor.
      expect(knownCostFigure({ ...base, certainty, caveats: ["schema_parameter_not_counted"] }).startsWith(KNOWN_COST_COPY.floorPrefix)).toBe(true);
    }
    // A highest fixed part stays unprefixed even with the schema caveat.
    expect(knownCostFigure({ ...base, caveats: ["schema_parameter_not_counted"] })).not.toContain(KNOWN_COST_COPY.floorPrefix.trim());
    useSessionStore.setState({ activeSessionId: COST_SESSION, compositionState: makeState({ nodes: [makeNode({ id: "classify", plugin: "llm" })] }) });
    seedKnownCosts(computedCosts("classify", base));
    render(<GraphView />);
    const node = screen.getByTestId("node-classify");
    expect(within(node).getByText(KNOWN_COST_COPY.chips.highest_fixed)).toBeInTheDocument();
    expect(within(node).getByRole("tooltip")).toHaveTextContent(KNOWN_COST_COPY.explanations.highest_fixed);
    expect(node).not.toHaveTextContent(KNOWN_COST_COPY.floorPrefix.trim());
  });

  it("shows no price listed, a price that failed and no cost data as three distinct states", () => {
    const cost: KnownRowCost = {
      certainty: "plus_row_data", scope: "input_only", calls: [{ name: "single prompt", quantity: 12, unit: "input_tokens", cost_usd: null }],
      per_row_quantity: 12, per_row_cost_usd: null, priced: false, ...OWN_BASIS, price_source: "none", priced_field: "none",
      unpriced_reason: "model_not_listed",
    };
    useSessionStore.setState({
      activeSessionId: COST_SESSION,
      compositionState: makeState({
        nodes: [
          makeNode({ id: "classify", plugin: "llm" }),
          makeNode({ id: "mapper", plugin: "field_mapper" }),
          makeNode({ id: "unpriceable", plugin: "llm" }),
        ],
      }),
    });
    seedKnownCosts({
      status: "computed",
      reason: null,
      nodes: {
        classify: { state: "known", cost },
        mapper: { state: "no_cost_data", cost: null },
        unpriceable: { state: "price_unavailable", cost: null },
      },
    });
    render(<GraphView />);
    // Each card shows its own state's text and none of the other two.
    const labels = {
      classify: KNOWN_COST_COPY.noPrice,
      mapper: KNOWN_COST_COPY.noCostData,
      unpriceable: KNOWN_COST_COPY.priceUnavailable,
    };
    expect(new Set(Object.values(labels)).size).toBe(3);
    for (const [nodeId, label] of Object.entries(labels)) {
      const node = screen.getByTestId(`node-${nodeId}`);
      expect(node).toHaveTextContent(label);
      for (const other of Object.values(labels).filter((text) => text !== label)) {
        expect(node).not.toHaveTextContent(other);
      }
    }
    // A failed price carries no figure.
    expect(screen.getByTestId("node-unpriceable")).not.toHaveTextContent(KNOWN_COST_COPY.inputTokensPerRow);
    expect(screen.getByTestId("node-classify")).toHaveTextContent(KNOWN_COST_COPY.inputTokensPerRow);
    const accessibleList = screen.getByRole("list", { name: /Pipeline components in source-to-sink order/ });
    expect(within(accessibleList).getByRole("button", { name: new RegExp(KNOWN_COST_COPY.noCostData) })).toBeInTheDocument();
    expect(within(accessibleList).getByRole("button", { name: new RegExp(KNOWN_COST_COPY.priceUnavailable) })).toBeInTheDocument();
  });

  it.each([
    {
      reason: "model_not_listed",
      // The approved remedy: the step's model setting is not listed, so name the override field.
      text: "No price is listed for this model. An operator can set pricing_model on this step to name the model it is priced as.",
    },
    {
      reason: "override_not_listed",
      // The override is already set, so the operator is never told to set it.
      text: "The pricing model named on this step is not in the price list, so no price is shown.",
    },
    {
      reason: "price_not_looked_up",
      // The price is listed but deliberately not looked up, so the card never says it is not listed.
      text: "This model's price is not looked up, because the price library would contact the provider or sign in to find it. An operator can set pricing_model on this step to name the model it is priced as.",
    },
    {
      reason: "override_price_not_looked_up",
      // The override is already set, so the operator is never told to set it.
      text: "The price of the pricing model named on this step is not looked up, because the price library would contact the provider or sign in to find it.",
    },
  ] as const)("explains an unpriced figure by its typed reason ($reason)", ({ reason, text }) => {
    const cost: KnownRowCost = {
      certainty: "plus_row_data", scope: "input_only", calls: [{ name: "single prompt", quantity: 12, unit: "input_tokens", cost_usd: null }],
      per_row_quantity: 12, per_row_cost_usd: null, priced: false, ...OWN_BASIS, price_source: "none", priced_field: "none",
      unpriced_reason: reason,
    };
    expect(KNOWN_COST_COPY.unpriced[reason]).toBe(text);
    useSessionStore.setState({ activeSessionId: COST_SESSION, compositionState: makeState({ nodes: [makeNode({ id: "classify", plugin: "llm" })] }) });
    seedKnownCosts(computedCosts("classify", cost));
    render(<GraphView />);
    const tip = within(screen.getByTestId("node-classify")).getByRole("tooltip");
    expect(tip).toHaveTextContent(text);
    // Wording each reason must never show: an override reason never asks for
    // the field that is already set, and a price that is not looked up never
    // says the model is unlisted. Total over the reasons, so a new one must say.
    const forbidden: Record<KnownCostUnpricedReason, readonly string[]> = {
      model_not_listed: ["The pricing model named on this step"],
      override_not_listed: ["set pricing_model", "No price is listed for this model."],
      price_not_looked_up: ["No price is listed for this model.", "not in the price list"],
      override_price_not_looked_up: ["set pricing_model", "No price is listed for this model.", "not in the price list"],
    };
    for (const phrase of forbidden[reason]) {
      expect(tip).not.toHaveTextContent(phrase);
    }
    // A priced field's wording never appears on an unpriced figure.
    for (const priced of Object.values(KNOWN_COST_COPY.pricedField)) {
      expect(tip).not.toHaveTextContent(priced);
    }
  });

  it("pins the note and identical tokenizer wording", () => {
    expect(KNOWN_COST_COPY.note).toBe("any additional data you send is on top of this");
    expect(KNOWN_COST_COPY.tokenizer).toBe("Token counts are approximate and can be higher or lower than the model's own count. Real usage is usually higher.");
    const css = readFileSync("src/components/inspector/inspector.css", "utf8");
    expect(css).toContain(".graph-a11y-list li:focus-within .graph-a11y-known-cost-tip");
    expect(css).toContain(".graph-known-cost-tip-wrap:hover .graph-known-cost-tip");
  });

  it("shows tokens without a price and nothing when figures are unavailable", () => {
    const cost: KnownRowCost = {
      certainty: "plus_row_data", scope: "input_only", calls: [{ name: "single prompt", quantity: 12, unit: "input_tokens", cost_usd: null }],
      per_row_quantity: 12, per_row_cost_usd: null, priced: false, ...OWN_BASIS, price_source: "none", priced_field: "none",
      unpriced_reason: "model_not_listed",
    };
    useSessionStore.setState({ activeSessionId: COST_SESSION, compositionState: makeState({ nodes: [makeNode({ id: "classify", plugin: "llm" })] }) });
    seedKnownCosts(computedCosts("classify", cost));
    const view = render(<GraphView />);
    expect(screen.getByTestId("node-classify")).toHaveTextContent(KNOWN_COST_COPY.noPrice);
    // The no-price help names the operator's remedy.
    expect(within(screen.getByTestId("node-classify")).getByRole("tooltip")).toHaveTextContent(KNOWN_COST_COPY.unpriced.model_not_listed);
    // A priced figure says which configured field was priced instead.
    act(() =>
      seedKnownCosts(
        computedCosts("classify", {
          ...cost, priced: true, per_row_cost_usd: 0.0001, price_source: "price_catalogue", priced_field: "pricing_model_override", unpriced_reason: null,
        }),
      ),
    );
    view.rerender(<GraphView />);
    const pricedTip = within(screen.getByTestId("node-classify")).getByRole("tooltip");
    expect(pricedTip).toHaveTextContent(KNOWN_COST_COPY.pricedField.pricing_model_override);
    expect(pricedTip).not.toHaveTextContent(KNOWN_COST_COPY.pricedField.model_setting);
    expect(pricedTip).not.toHaveTextContent(KNOWN_COST_COPY.unpriced.model_not_listed);
    act(() => seedKnownCosts({ status: "unavailable", reason: "before_plugin_instantiation", nodes: {} }));
    view.rerender(<GraphView />);
    expect(screen.getByTestId("node-classify")).not.toHaveTextContent(KNOWN_COST_COPY.noPrice);
    expect(screen.getByTestId("node-classify")).not.toHaveTextContent(KNOWN_COST_COPY.inputTokensPerRow);
    expect(within(screen.getByTestId("node-classify")).queryByText(KNOWN_COST_COPY.chips.plus_row_data)).not.toBeInTheDocument();
  });

  it.each(["validate first", "audit snapshot first"] as const)(
    "keeps the cost card across a matching audit-readiness projection (%s)",
    (order) => {
      const cost: KnownRowCost = {
        certainty: "exact", scope: "input_only", calls: [{ name: "single prompt", quantity: 40, unit: "input_tokens", cost_usd: 0.0001 }],
        per_row_quantity: 40, per_row_cost_usd: 0.0001, priced: true, ...OWN_BASIS,
      };
      useSessionStore.setState({ activeSessionId: COST_SESSION, compositionState: makeState({ nodes: [makeNode({ id: "classify", plugin: "llm" })] }) });
      useAuditReadinessStore.setState({
        snapshotsBySession: {
          [COST_SESSION]: { session_id: COST_SESSION, composition_version: 1, checked_at: "2026-11-28T00:00:00Z", rows: [], validation_result: BASE_VERDICT },
        },
      } as never);
      const project = () => projectMatchingSnapshotToExecution(COST_SESSION, 1, useExecutionStore.getState().setValidationResult);
      if (order === "validate first") {
        seedKnownCosts(computedCosts("classify", cost));
        project();
      } else {
        project();
        seedKnownCosts(computedCosts("classify", cost));
      }
      render(<GraphView />);
      expect(useExecutionStore.getState().validationResult).toEqual(BASE_VERDICT);
      expect(screen.getByTestId("node-classify")).toHaveTextContent(KNOWN_COST_COPY.inputTokensPerRow);
      act(() => project());
      expect(screen.getByTestId("node-classify")).toHaveTextContent(KNOWN_COST_COPY.inputTokensPerRow);
    },
  );

  it("hides the cost card once the graph shows another version or session", () => {
    const cost: KnownRowCost = {
      certainty: "exact", scope: "input_only", calls: [{ name: "single prompt", quantity: 40, unit: "input_tokens", cost_usd: 0.0001 }],
      per_row_quantity: 40, per_row_cost_usd: 0.0001, priced: true, ...OWN_BASIS,
    };
    const nodes = [makeNode({ id: "classify", plugin: "llm" })];
    useSessionStore.setState({ activeSessionId: COST_SESSION, compositionState: makeState({ nodes }) });
    seedKnownCosts(computedCosts("classify", cost));
    render(<GraphView />);
    expect(screen.getByTestId("node-classify")).toHaveTextContent(KNOWN_COST_COPY.inputTokensPerRow);
    act(() => useSessionStore.setState({ compositionState: makeState({ nodes, version: 2 }) }));
    expect(screen.getByTestId("node-classify")).not.toHaveTextContent(KNOWN_COST_COPY.inputTokensPerRow);
    act(() => useSessionStore.setState({ compositionState: makeState({ nodes, id: "other-state" }) }));
    expect(screen.getByTestId("node-classify")).not.toHaveTextContent(KNOWN_COST_COPY.inputTokensPerRow);
    act(() => useSessionStore.setState({ activeSessionId: "other-session", compositionState: makeState({ nodes }) }));
    expect(screen.getByTestId("node-classify")).not.toHaveTextContent(KNOWN_COST_COPY.inputTokensPerRow);
    act(() => useSessionStore.setState({ activeSessionId: COST_SESSION }));
    expect(screen.getByTestId("node-classify")).toHaveTextContent(KNOWN_COST_COPY.inputTokensPerRow);
  });

  it("counts nodes and shows success and failure outputs with LLM selection in the Graph tab", async () => {
    useSessionStore.setState({
      compositionState: makeState({
        sources: {
          source: {
            plugin: "csv", options: {}, on_success: "rows", on_validation_failure: "discard",
          },
        },
        nodes: [makeNode({
          id: "classify", input: "rows", plugin: "llm", options: { profile: "sonnet" },
          on_error: "quarantine", on_success: "results",
        })],
        outputs: [{ name: "results", plugin: "csv", options: {}, on_write_failure: "discard" }],
      }),
    });

    render(<GraphView />);
    const summary = screen.getByText(wiringSummary(3));
    const policies = summary.closest("details");
    expect(policies).not.toHaveAttribute("open");
    await userEvent.setup().click(summary);
    expect(policies).toHaveAttribute("open");
    const table = within(policies as HTMLElement).getByRole("table");
    expect(within(table).getByRole("columnheader", { name: "Component" })).toBeInTheDocument();
    expect(within(table).getByRole("columnheader", { name: "On success" })).toBeInTheDocument();
    expect(within(table).getByRole("columnheader", { name: "On failure" })).toBeInTheDocument();
    expect(within(table).getByText("llm")).toHaveClass("graph-output-detail");
    expect(within(table).getByText("profile sonnet")).toHaveClass("graph-output-detail");
    expect(within(table).getByRole("row", { name: /Source: source/ })).toHaveTextContent(
      "Send to classifyRow fails validationDiscard row (audit recorded)",
    );
    expect(within(table).getByRole("row", { name: /Transform: classify/ })).toHaveTextContent(
      "profile sonnetSend to resultsRow processing failsSend to quarantine (not connected)",
    );
    expect(within(table).getByRole("row", { name: /Sink: results/ })).toHaveTextContent(
      "Row writtenRow write failsDiscard row (audit recorded)",
    );
  });

  it("keeps Wiring collapsed in Workflow without duplicating the Approvals tab", async () => {
    const user = userEvent.setup();
    const approved: InterpretationEvent = {
      id: "approval-1", session_id: "session-1", composition_state_id: "state-1",
      affected_node_id: "classify", tool_call_id: "tool-1", user_term: "category",
      kind: "vague_term", llm_draft: "initial definitions",
      accepted_value: "billing, outage, or other", choice: "amended",
      created_at: "2026-09-20T07:23:00Z", resolved_at: "2026-09-20T07:24:00Z",
      actor: "user:owner:1", interpretation_source: "user_approved",
      model_identifier: "model", model_version: "1", provider: "provider",
      composer_skill_hash: "hash", arguments_hash: "hash", hash_domain_version: "v2",
      runtime_model_identifier_at_resolve: null, runtime_model_version_at_resolve: null,
      approved_prompt_artifact_hash: null,
    };
    useSessionStore.setState({ activeSessionId: "session-1", compositionState: makeState({ nodes: [makeNode()] }) });
    useInterpretationEventsStore.setState({
      resolvedBySession: {
        "session-1": [
          approved,
          {
            ...approved, id: "prompt-approval", kind: "llm_prompt_template",
            user_term: "llm_prompt_template:classify",
            accepted_value: "System prompt:\nClassify carefully.\n\nPrompt template:\nClassify each complaint",
          },
          {
            ...approved, id: "legacy-prompt-approval", kind: "llm_prompt_template",
            user_term: "llm_prompt_template:summarize", affected_node_id: "summarize",
            accepted_value: "Summarize each complaint",
          },
          { ...approved, id: "opted-out", choice: "opted_out" },
        ],
        "other-session": [{ ...approved, id: "other-session" }],
      },
    });

    render(<GraphView />);
    const wiring = screen.getByText(wiringSummary(1)).closest("details") as HTMLDetailsElement;
    expect(screen.queryByText(/^Approvals/)).not.toBeInTheDocument();
    expect(screen.queryByText(approved.accepted_value!)).not.toBeInTheDocument();
    expect(wiring.open).toBe(false);
    await user.click(screen.getByText(wiringSummary(1)));
    expect(wiring.open).toBe(true);
    await user.click(screen.getByText(wiringSummary(1)));
    expect(wiring.open).toBe(false);
  });

  it("keeps the graph and the Wiring table when an approval is malformed (L9)", () => {
    const malformed = {
      id: "approval-bad", session_id: "session-1", composition_state_id: "state-1",
      affected_node_id: "classify", tool_call_id: "tool-1", user_term: "category",
      kind: "vague_term", llm_draft: "initial definitions",
      accepted_value: null, choice: "amended",
      created_at: "2026-09-20T07:23:00Z", resolved_at: "2026-09-20T07:24:00Z",
    } as unknown as InterpretationEvent;
    useSessionStore.setState({ activeSessionId: "session-1", compositionState: makeState({ nodes: [makeNode()] }) });
    useInterpretationEventsStore.setState({ resolvedBySession: { "session-1": [malformed] } });
    render(<GraphView />);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.getByText(wiringSummary(1))).toBeInTheDocument();
  });

  it("renders a pending proposal pill when proposal affects graph", () => {
    useSessionStore.setState({
      compositionState: makeState({
        nodes: [
          makeNode({
            id: "classify",
            node_type: "transform",
            plugin: "llm_transform",
          }),
        ],
      }),
      compositionProposals: [makeProposal()],
    });

    render(<GraphView />);

    expect(screen.getByText("pending #1")).toBeInTheDocument();
  });

  it("opens a structured plugin configuration panel when a graph node is clicked", async () => {
    const user = userEvent.setup();
    useSessionStore.setState({
      compositionState: makeState({
        nodes: [
          makeNode({
            id: "colour_lookup",
            node_type: "transform",
            plugin: "llm",
            options: {
              prompt: "Find colours",
              output_schema: {
                fields: ["url", "colours"],
              },
            },
          }),
        ],
      }),
    });

    render(<GraphView />);
    await user.click(screen.getByTestId("node-colour_lookup"));

    const panel = screen.getByRole("complementary", {
      name: /colour_lookup configuration/i,
    });
    expect(panel).toBeInTheDocument();
    expect(
      within(panel).getByRole("heading", { name: /colour_lookup config/i }),
    ).toBeInTheDocument();
    // elspeth-e1c5ad0b53: the panel's type chip is the ui/TypeBadge primitive
    // composing the shared .type-badge-* token classes.
    const typeChip = within(panel).getByText("transform");
    expect(typeChip).toHaveClass("type-badge", "type-badge-transform");
    // elspeth-ca456d9d8d: the config panel's plugin line reads in the catalog
    // register ("LLM"), with the raw id kept in `title` for operators.
    const pluginLine = within(panel).getByText("LLM");
    expect(pluginLine).toBeInTheDocument();
    expect(pluginLine).toHaveAttribute("title", "llm");
    // "prompt" and "output_schema" are not in FALLBACK_VISIBLE_OPTION_KEYS, so
    // they land under "Advanced settings" and are relabeled by optionLabel's
    // titleCaseLabel fallback like every other row (copy register: no
    // internal identifiers in visible text) — elspeth-a6ea581e8a. The
    // NESTED key `fields` inside `output_schema` gets the same treatment
    // from ConfigValue's own titleCaseLabel humanising (elspeth-b9ebdf9011
    // live-check fix) — only the structural key is relabeled; "url" is the
    // reader's own field-name data and stays verbatim.
    expect(within(panel).getByText("Prompt")).toBeInTheDocument();
    expect(within(panel).getByText("Find colours")).toBeInTheDocument();
    expect(within(panel).getByText("Output Schema")).toBeInTheDocument();
    expect(within(panel).getByText("Fields")).toBeInTheDocument();
    expect(within(panel).getByText("url")).toBeInTheDocument();
    expect(within(panel).queryByText(/^\{.*\}$/)).not.toBeInTheDocument();
    // Authored settings come first; wiring is collapsed (elspeth-a6ea581e8a).
    const settings = within(panel).getByRole("heading", { name: "Settings" });
    const connections = within(panel).getByText("Connections & schema");
    expect(
      settings.compareDocumentPosition(connections) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).not.toBe(0);
    expect(connections.closest("details")).not.toHaveAttribute("open");
  });

  it("names a bound prompt file in the inspector without exposing its marker", async () => {
    const blobId = "f976fd8b-4432-4f8f-bbc3-2d8a9f2114e0";
    useBlobStore.setState({ activeSessionId: "session-1", listCurrent: true, fileManagerHosts: 1, blobs: [{ id: blobId, filename: "prompt.md", content_hash: "a".repeat(64), status: "ready", mime_type: "text/plain" } as BlobMetadata] });
    useSessionStore.setState({ activeSessionId: "session-1", compositionState: makeState({ nodes: [makeNode({
      id: "classify", plugin: "llm", options: { prompt_template: { blob_ref: blobId, mode: "inline_content", sha256: "a".repeat(64) } },
    })] }) });
    render(<GraphView />);
    await userEvent.setup().click(screen.getByTestId("node-classify"));
    const panel = screen.getByRole("complementary", { name: /classify configuration/i });
    expect(within(panel).getAllByText(/prompt\.md/).length).toBeGreaterThanOrEqual(1);
    expect(panel.textContent).not.toMatch(/blob_ref|inline_content|f976fd8b-4432|a{64}/);
    expect(within(panel).getByRole("button", { name: "Show in files: prompt.md (User prompt)" })).toBeInTheDocument();
    expect(within(panel).getByRole("button", { name: "Edit prompt.md (User prompt)" })).toBeInTheDocument();
  });

  it("omits Show in files in the modal graph, whose focus trap hides the file manager", async () => {
    const blobId = "f976fd8b-4432-4f8f-bbc3-2d8a9f2114e0";
    useBlobStore.setState({ activeSessionId: "session-1", listCurrent: true, fileManagerHosts: 1, blobs: [{ id: blobId, filename: "prompt.md", content_hash: "a".repeat(64), status: "ready", mime_type: "text/plain" } as BlobMetadata] });
    useSessionStore.setState({ activeSessionId: "session-1", compositionState: makeState({ nodes: [makeNode({
      id: "classify", plugin: "llm", options: { prompt_template: { blob_ref: blobId, mode: "inline_content", sha256: "a".repeat(64) } },
    })] }) });
    render(<GraphView inModal />);
    await userEvent.setup().click(screen.getByTestId("node-classify"));
    const panel = screen.getByRole("complementary", { name: /classify configuration/i });
    expect(within(panel).queryByText("Show in files")).not.toBeInTheDocument();
    expect(within(panel).getByRole("button", { name: "Edit prompt.md (User prompt)" })).toBeInTheDocument();
  });

  it("exposes every collector scope binding from the keyboard inspector", async () => {
    const user = userEvent.setup();
    useSessionStore.setState({
      selectedNodeId: null,
      selectNode: (nodeId: string | null) =>
        useSessionStore.setState({ selectedNodeId: nodeId } as never),
      compositionState: makeState({
        nodes: [
          makeNode({
            id: "collect_pages",
            node_type: "collector",
            plugin: "batch_summary",
            scope_name: "page_group",
            scope_opener: "expand_pages",
            scope_policy: "require_all",
          }),
        ],
      }),
    } as never);
    render(<GraphView />);

    const list = screen.getByRole("list", { name: /pipeline components/i });
    const collector = within(list).getByRole("button", {
      name: /collector: collect_pages/i,
    });
    collector.focus();
    await user.keyboard("{Enter}");

    const panel = screen.getByRole("complementary", {
      name: /collect_pages configuration/i,
    });
    expect(panel).toHaveFocus();
    await user.click(within(panel).getByText("Connections & schema"));
    expect(within(panel).getByText("scope_name")).toBeInTheDocument();
    expect(within(panel).getByText("page_group")).toBeInTheDocument();
    expect(within(panel).getByText("scope_opener")).toBeInTheDocument();
    expect(within(panel).getByText("expand_pages")).toBeInTheDocument();
    expect(within(panel).getByText("scope_policy")).toBeInTheDocument();
    expect(within(panel).getByText("require_all")).toBeInTheDocument();
  });

  it("renders edge labels for on_success", () => {
    useSessionStore.setState({
      compositionState: makeState({
        nodes: [
          makeNode({ id: "n1", node_type: "transform", plugin: "p" }),
          makeNode({ id: "n2", node_type: "transform", plugin: "q" }),
        ],
        edges: [makeEdge({ id: "e1", from_node: "n1", to_node: "n2", edge_type: "on_success" })],
      }),
    });
    render(<GraphView />);
    // EDGE_LABEL_MAP maps on_success -> "success"
    expect(screen.getByText("success")).toBeInTheDocument();
  });

  it("renders edge labels for on_error", () => {
    useSessionStore.setState({
      compositionState: makeState({
        nodes: [
          makeNode({ id: "n1", node_type: "transform", plugin: "p" }),
          makeNode({ id: "n2", node_type: "transform", plugin: "q" }),
        ],
        edges: [makeEdge({ id: "e1", from_node: "n1", to_node: "n2", edge_type: "on_error" })],
      }),
    });
    render(<GraphView />);
    // EDGE_LABEL_MAP maps on_error -> "error"
    expect(screen.getByText("error")).toBeInTheDocument();
  });

  it("does not render or announce a legacy collector on_error edge", () => {
    useSessionStore.setState({
      compositionState: makeState({
        sources: {},
        nodes: [
          makeNode({
            id: "stitch",
            node_type: "collector",
            plugin: "batch_stats",
            input: "pages",
            on_success: "assembled",
            on_error: "legacy_errors",
            scope_name: "document_pages",
            scope_opener: "explode",
            scope_policy: "require_all",
          }),
        ],
        outputs: [
          { name: "assembled", plugin: "json", options: {} },
          { name: "legacy_errors", plugin: "json", options: {} },
        ],
        edges: [
          makeEdge({
            id: "legacy-collector-error",
            from_node: "stitch",
            to_node: "legacy_errors",
            edge_type: "on_error",
          }),
        ],
      }),
    });

    render(<GraphView />);

    expect(screen.getByTestId("edge-inferred-sink-stitch-assembled-success-success")).toBeInTheDocument();
    expect(screen.queryByTestId("edge-e-stitch-legacy_errors-0")).not.toBeInTheDocument();
    expect(screen.queryByTestId("edge-inferred-sink-stitch-legacy_errors-error-error")).not.toBeInTheDocument();
    const connections = within(screen.getByRole("list", {
      name: "Pipeline branch connections",
    }));
    expect(connections.getByText("stitch to assembled: success (success)")).toBeInTheDocument();
    expect(connections.queryByText("stitch to legacy_errors: error (error)")).not.toBeInTheDocument();
  });

  it("shows minimap for >8 nodes", () => {
    const nodes = Array.from({ length: 9 }, (_, i) =>
      makeNode({ id: `n${i}`, node_type: "transform", plugin: "p" }),
    );
    useSessionStore.setState({
      compositionState: makeState({ nodes }),
    });
    render(<GraphView />);
    expect(screen.getByTestId("minimap")).toBeInTheDocument();
  });

  it("hides minimap for 6-node graphs that still fit the main viewport", () => {
    const nodes = Array.from({ length: 6 }, (_, i) =>
      makeNode({ id: `n${i}`, node_type: "transform", plugin: "p" }),
    );
    useSessionStore.setState({
      compositionState: makeState({ nodes }),
    });
    render(<GraphView />);
    expect(screen.queryByTestId("minimap")).not.toBeInTheDocument();
  });

  it("passes resolved theme and token-backed colours into React Flow controls", () => {
    document.documentElement.style.setProperty("--color-badge-source", "#4db89a");
    document.documentElement.style.setProperty("--color-badge-gate", "#c390f9");
    document.documentElement.style.setProperty("--color-badge-sink", "#e07040");
    document.documentElement.style.setProperty("--color-border-strong", "rgba(1, 2, 3, 0.4)");
    document.documentElement.style.setProperty("--color-text-muted", "#7a9a9a");

    const nodes = Array.from({ length: 6 }, (_, i) =>
      makeNode({ id: `n${i}`, node_type: "transform", plugin: "p" }),
    );
    useSessionStore.setState({
      compositionState: makeState({
        sources: {
          source: {
            plugin: "csv",
            options: {},
            on_success: "gate_in",
          },
        },
        nodes: [
          {
            id: "quality_gate",
            node_type: "gate" as const,
            plugin: null,
            input: "gate_in",
            on_success: null,
            on_error: null,
            options: {},
            condition: "row['score'] >= 0.8",
            routes: null,
          },
          ...nodes,
        ],
        outputs: [{ name: "results", plugin: "csv", options: {} }],
      }),
    });

    render(<GraphView />);

    expect(screen.getByTestId("react-flow")).toHaveAttribute("data-color-mode", "light");
    expect(screen.getByTestId("react-flow-background")).toHaveAttribute("data-color", "var(--color-canvas-grid)");
    expect(screen.getByTestId("react-flow-background")).toHaveAttribute("data-gap", "16");
    expect(screen.getByTestId("react-flow-background")).toHaveAttribute("data-size", "1");

    const minimap = screen.getByTestId("minimap");
    expect(minimap).toHaveAttribute("data-bg-color", "var(--color-surface)");
    expect(minimap).toHaveAttribute("data-source-color", "#4db89a");
    expect(minimap).toHaveAttribute("data-gate-color", "#c390f9");
    expect(minimap).toHaveAttribute("data-sink-color", "#e07040");
    expect(minimap).toHaveAttribute("data-unknown-color", "#7a9a9a");
    expect(minimap).toHaveAttribute("data-stroke-color", "rgba(1, 2, 3, 0.4)");
  });

  it("renders validation status markers with accessible names and non-colour glyphs", () => {
    useSessionStore.setState({
      compositionState: makeState({
        nodes: [
          makeNode({ id: "needs_fix", node_type: "transform", plugin: "p" }),
          makeNode({ id: "needs_review", node_type: "transform", plugin: "p" }),
        ],
      }),
    });
    useExecutionStore.setState({
      validationResult: {
        is_valid: false,
        checks: [],
        errors: [
          {
            component_id: "needs_fix",
            component_type: "transform",
            message: "Missing source plugin",
            suggestion: null,
          },
        ],
        warnings: [
          {
            component_id: "needs_review",
            component_type: "transform",
            message: "Review optional mapping",
            suggestion: null,
          },
        ],
      },
    } as never);

    render(<GraphView />);

    const errorMarker = screen.getByRole("img", {
      name: /validation: error/i,
    });
    const warningMarker = screen.getByRole("img", {
      name: /validation: warning/i,
    });

    // Non-colour-alone (WCAG 1.4.1): each dot carries a SHAPE, and the two
    // shapes differ. Stroked paths on a shared 12x12 viewBox replaced the old
    // letter `x` / `!` text glyphs, which mixed registers and left 1px of
    // clearance inside the 14px circle (elspeth-ac3fff7ef2).
    const errorMark = errorMarker.querySelector("svg");
    const warningMark = warningMarker.querySelector("svg");
    expect(errorMark).not.toBeNull();
    expect(warningMark).not.toBeNull();
    const errorPaths = [...errorMarker.querySelectorAll("path")].map((p) =>
      p.getAttribute("d"),
    );
    const warningPaths = [...warningMarker.querySelectorAll("path")].map((p) =>
      p.getAttribute("d"),
    );
    expect(errorPaths.length).toBeGreaterThan(0);
    expect(warningPaths.length).toBeGreaterThan(0);
    expect(errorPaths).not.toEqual(warningPaths);
  });

  // The mark is drawn, not typed, so the 12px type floor cannot pin it against
  // the 14px circle. Both marks must share one geometry: same box, same stroke
  // weight, same viewBox — an icon set, not two freelanced glyphs.
  it("draws every validation mark at one size, stroke weight and viewBox", () => {
    useSessionStore.setState({
      compositionState: makeState({
        nodes: [
          makeNode({ id: "needs_fix", node_type: "transform", plugin: "p" }),
          makeNode({ id: "needs_review", node_type: "transform", plugin: "p" }),
        ],
      }),
    });
    useExecutionStore.setState({
      validationResult: {
        is_valid: false,
        checks: [],
        errors: [
          {
            component_id: "needs_fix",
            component_type: "transform",
            message: "Missing source plugin",
            suggestion: null,
          },
        ],
        warnings: [
          {
            component_id: "needs_review",
            component_type: "transform",
            message: "Review optional mapping",
            suggestion: null,
          },
        ],
      },
    } as never);

    render(<GraphView />);

    const marks = [
      screen.getByRole("img", { name: /validation: error/i }),
      screen.getByRole("img", { name: /validation: warning/i }),
    ].map((marker) => marker.querySelector("svg")!);

    for (const mark of marks) {
      expect(mark).not.toBeNull();
      // 8px inside the 14px .graph-validation-dot circle = 3px of clearance on
      // every side, where a 12px text glyph left 1px.
      expect(mark.getAttribute("width")).toBe("8");
      expect(mark.getAttribute("height")).toBe("8");
      expect(mark.getAttribute("viewBox")).toBe("0 0 12 12");
      expect(mark.getAttribute("stroke-width")).toBe("2");
      expect(mark.getAttribute("stroke")).toBe("currentColor");
      // The dot's own aria-label is the accessible name; the drawing must not
      // add a second one.
      expect(mark.getAttribute("aria-hidden")).toBe("true");
    }
  });

  // The bridge from React Flow's --xy-* variables to the Elspeth tokens used
  // to be asserted here as DECLARATION TEXT: eleven toContain() calls over
  // inspector.css. Every one of them passed while the controls panel and the
  // minimap rendered completely unthemed for months, because the block was
  // scoped to `.react-flow` and both panels mount OUTSIDE it (elspeth-1adf90c933,
  // elspeth-525d335cbc). A stylesheet read as a string cannot see a scope bug:
  // the declarations were present and correct, and they reached nothing.
  // The replacement — reactFlowThemeScope.test.tsx, next to this file — runs
  // each declaring rule's selector list against the rendered ancestry with
  // Element.closest(), so it fails when the theme cannot arrive. What is kept
  // here is only the pairing that is genuinely a text fact: the two variables
  // whose VALUES are theme-specific literals rather than token references.
  it("bridges React Flow CSS variables to the Elspeth theme tokens", () => {
    const appCss = readFileSync("src/components/inspector/inspector.css", "utf8");

    // Which Elspeth token each React Flow variable maps to. These are value
    // facts, and they stay — it is the two SELECTOR assertions that used to
    // sit alongside them (`:root .react-flow.react-flow` and the light block's
    // selector) that were removed: they pinned a scope that reached nothing.
    // ARGOnite: the flow is transparent so the canvas's recessed well (fill
    // and inset shadow) shows through, instead of painting the page bg.
    expect(appCss).toContain("--xy-background-color-default: transparent;");
    expect(appCss).toMatch(/\.graph-view-canvas\s*\{[^}]*background-color:\s*var\(--color-well\)/);
    // ARGOnite: ordinary edges read the graph-edge role (3:1 on the well).
    expect(appCss).toContain("--xy-edge-stroke-default: var(--color-graph-edge);");
    expect(appCss).toContain("--xy-controls-button-background-color-default: var(--color-surface-elevated);");
    expect(appCss).toContain("--xy-controls-button-background-color-hover-default: var(--color-surface-raised);");
    expect(appCss).toContain("--xy-controls-button-color-default: var(--color-text);");
    expect(appCss).toContain("--xy-minimap-background-color-default: var(--color-surface);");
    expect(appCss).toContain("--xy-minimap-mask-stroke-color-default: var(--color-border-strong);");
    expect(appCss).toContain("--xy-edge-stroke-selected-default: var(--color-selected-ring);");
    expect(appCss).not.toContain("--xy-edge-stroke-selected-default: var(--color-focus-ring);");
    expect(appCss).toMatch(
      /\[data-theme="light"\][\s\S]*--xy-minimap-mask-background-color-default:\s*rgba\(15, 45, 53, 0\.12\);/,
    );
    expect(appCss).toContain(".react-flow__controls-button:focus-visible");
    expect(appCss).toContain("outline: 2px solid var(--color-focus-ring);");
  });

  // Edge inference tests — verify connection point matching
  describe("edge inference via connection points", () => {
    it("infers source→transform edge when node.input matches source.on_success", () => {
      // This is the ELSPETH connection model: source.on_success is a connection point
      // name that must match node.input for data to flow.
      useSessionStore.setState({
        compositionState: makeState({
          sources: {
            source: {
              plugin: "text",
              options: {},
              on_success: "transform_in",  // Connection point name
            },
          },
          nodes: [
            makeNode({
              id: "my_transform",
              input: "transform_in",  // Matches source.on_success
              on_success: "results",
            }),
          ],
          outputs: [{ name: "results", plugin: "csv", options: {} }],
          edges: [],  // No explicit edges — should be inferred
        }),
      });
      render(<GraphView />);
      // Should infer edge from source to my_transform
      expect(screen.getByTestId("edge-inferred-conn-source-my_transform-success-success")).toBeInTheDocument();
    });

    it("infers transform→transform edge when inputs match on_success values", () => {
      useSessionStore.setState({
        compositionState: makeState({
          sources: {
            source: {
              plugin: "csv",
              options: {},
              on_success: "step1_in",
            },
          },
          nodes: [
            makeNode({
              id: "transform1",
              input: "step1_in",
              on_success: "step2_in",
            }),
            makeNode({
              id: "transform2",
              input: "step2_in",
              on_success: "results",
            }),
          ],
          outputs: [{ name: "results", plugin: "csv", options: {} }],
          edges: [],
        }),
      });
      render(<GraphView />);
      // Should infer: source → transform1 → transform2
      expect(screen.getByTestId("edge-inferred-conn-source-transform1-success-success")).toBeInTheDocument();
      expect(screen.getByTestId("edge-inferred-conn-transform1-transform2-success-success")).toBeInTheDocument();
    });

    it("infers error routing via connection points", () => {
      // Error handler receives rows via on_error connection point matching
      useSessionStore.setState({
        compositionState: makeState({
          sources: {
            source: {
              plugin: "csv",
              options: {},
              on_success: "process_in",
            },
          },
          nodes: [
            makeNode({
              id: "processor",
              input: "process_in",
              on_success: "results",
              on_error: "error_handler_in",  // Connection point for error routing
            }),
            makeNode({
              id: "error_handler",
              input: "error_handler_in",  // Receives errors from processor
              on_success: "errors",
            }),
          ],
          outputs: [
            { name: "results", plugin: "csv", options: {} },
            { name: "errors", plugin: "json", options: {} },
          ],
          edges: [],
        }),
      });
      render(<GraphView />);
      // Error edge should be inferred with error styling
      expect(screen.getByTestId("edge-inferred-conn-processor-error_handler-error-error")).toBeInTheDocument();
      // Label should be "error"
      expect(screen.getByText("error")).toBeInTheDocument();
    });

    it("infers gate routes via connection points", () => {
      // Gate routes to different nodes via connection point matching
      useSessionStore.setState({
        compositionState: makeState({
          sources: {
            source: {
              plugin: "csv",
              options: {},
              on_success: "gate_in",
            },
          },
          nodes: [
            {
              id: "quality_gate",
              node_type: "gate" as const,
              plugin: null,
              input: "gate_in",
              on_success: null,
              on_error: null,
              options: {},
              condition: "row['score'] >= 0.8",
              routes: { "true": "high_quality_in", "false": "low_quality_in" },
            },
            makeNode({
              id: "high_quality_handler",
              input: "high_quality_in",
              on_success: "good_output",
            }),
            makeNode({
              id: "low_quality_handler",
              input: "low_quality_in",
              on_success: "review_output",
            }),
          ],
          outputs: [
            { name: "good_output", plugin: "csv", options: {} },
            { name: "review_output", plugin: "csv", options: {} },
          ],
          edges: [],
        }),
      });
      render(<GraphView />);
      // Gate → handlers via route connection matching
      expect(screen.getByTestId("edge-inferred-conn-quality_gate-high_quality_handler-true-success")).toBeInTheDocument();
      expect(screen.getByTestId("edge-inferred-conn-quality_gate-low_quality_handler-false-success")).toBeInTheDocument();
      // Route labels should be present
      expect(screen.getByText("true")).toBeInTheDocument();
      expect(screen.getByText("false")).toBeInTheDocument();
    });

    it("merges inferred edges with partial explicit edges", () => {
      // When some edges are explicit and others need inference
      useSessionStore.setState({
        compositionState: makeState({
          sources: {
            source: {
              plugin: "csv",
              options: {},
              on_success: "step1_in",
            },
          },
          nodes: [
            makeNode({
              id: "transform1",
              input: "step1_in",
              on_success: "step2_in",
            }),
            makeNode({
              id: "transform2",
              input: "step2_in",
              on_success: "results",
            }),
          ],
          outputs: [{ name: "results", plugin: "csv", options: {} }],
          // Only one explicit edge — the other should be inferred
          edges: [makeEdge({ id: "e1", from_node: "source", to_node: "transform1" })],
        }),
      });
      render(<GraphView />);
      // Explicit edge exists
      expect(screen.getByTestId("edge-e-source-transform1-0")).toBeInTheDocument();
      // Second edge should be inferred (not blocked by explicit edge existing)
      expect(screen.getByTestId("edge-inferred-conn-transform1-transform2-success-success")).toBeInTheDocument();
    });

    it("shows one route per connection when explicit success edges have descriptive labels", () => {
      useSessionStore.setState({
        compositionState: makeState({
          sources: {
            source: { plugin: "csv", options: {}, on_success: "content_rows" },
          },
          nodes: [makeNode({
            id: "split_lines",
            plugin: "line_explode",
            input: "content_rows",
            on_success: "lines_out",
          })],
          outputs: [{ name: "lines_out", plugin: "text", options: {} }],
          edges: [
            makeEdge({ from_node: "source", to_node: "split_lines", label: "csv rows" }),
            makeEdge({ from_node: "split_lines", to_node: "lines_out", label: "one line per record" }),
          ],
        }),
      });

      const { container } = render(<GraphView />);
      const connections = screen.getByRole("list", { name: "Pipeline branch connections" });

      expect(container.querySelectorAll('[data-edge-source="source"][data-edge-target="split_lines"]')).toHaveLength(1);
      expect(container.querySelectorAll('[data-edge-source="split_lines"][data-edge-target="lines_out"]')).toHaveLength(1);
      expect(within(connections).getAllByRole("listitem").map((item) => item.textContent)).toEqual([
        "source to split_lines: csv rows (success)",
        "split_lines to lines_out: one line per record (success)",
      ]);
    });

    it("infers transform→sink edges via direct sink references", () => {
      // When on_success points directly to a sink name (not a connection point)
      useSessionStore.setState({
        compositionState: makeState({
          sources: {
            source: {
              plugin: "csv",
              options: {},
              on_success: "process_in",
            },
          },
          nodes: [
            makeNode({
              id: "processor",
              input: "process_in",
              on_success: "results",  // Direct sink reference
              on_error: "errors",     // Direct sink reference
            }),
          ],
          outputs: [
            { name: "results", plugin: "csv", options: {} },
            { name: "errors", plugin: "json", options: {} },
          ],
          edges: [],
        }),
      });
      render(<GraphView />);
      // Sink edges should be inferred
      expect(screen.getByTestId("edge-inferred-sink-processor-results-success-success")).toBeInTheDocument();
      expect(screen.getByTestId("edge-inferred-sink-processor-errors-error-error")).toBeInTheDocument();
    });
  });

  describe("parallel semantic edges with shared endpoints", () => {
    function gate(overrides: Partial<NodeSpec> = {}): NodeSpec {
      return {
        id: "route_rows",
        node_type: "gate",
        plugin: null,
        input: "gate_in",
        on_success: null,
        on_error: null,
        options: {},
        condition: "row['accepted']",
        routes: {
          accepted: "shared_rows",
          rejected: "shared_rows",
        },
        ...overrides,
      };
    }

    function edgeElements(
      container: HTMLElement,
      source: string,
      target: string,
    ): Element[] {
      return Array.from(
        container.querySelectorAll(
          `[data-edge-source="${source}"][data-edge-target="${target}"]`,
        ),
      );
    }

    function expectDistinctVisibleLanes(edges: Element[]): void {
      const ids = edges.map((edge) => edge.getAttribute("data-testid"));
      expect(ids.every((id) => id !== null)).toBe(true);
      expect(new Set(ids).size).toBe(edges.length);

      const paths = edges.map((edge) =>
        edge.querySelector("path[data-edge-path-id]")?.getAttribute("d"),
      );
      expect(paths.every((path) => path !== undefined && path !== null)).toBe(true);
      expect(new Set(paths).size).toBe(edges.length);

      const sourceHandles = edges.map((edge) =>
        edge.getAttribute("data-source-handle"),
      );
      const targetHandles = edges.map((edge) =>
        edge.getAttribute("data-target-handle"),
      );
      expect(new Set(sourceHandles).size).toBe(edges.length);
      expect(new Set(targetHandles).size).toBe(edges.length);
    }

    function connectionTexts(prefix: string): string[] {
      const list = screen.getByRole("list", {
        name: "Pipeline branch connections",
      });
      return Array.from(list.querySelectorAll("li"), (item) =>
        item.textContent ?? "",
      )
        .filter((text) => text.startsWith(prefix))
        .sort();
    }

    it("keeps both gate route labels when one ordinary consumer reads their shared connection", () => {
      useSessionStore.setState({
        compositionState: makeState({
          sources: {
            source: { plugin: "csv", options: {}, on_success: "gate_in" },
          },
          nodes: [
            gate(),
            makeNode({
              id: "handle_rows",
              input: "shared_rows",
              on_success: "results",
            }),
          ],
          outputs: [{ name: "results", plugin: "csv", options: {} }],
        }),
      });

      const { container } = render(<GraphView />);

      const routes = edgeElements(container, "route_rows", "handle_rows");
      expect(routes).toHaveLength(2);
      expect(routes.map((edge) => edge.textContent).sort()).toEqual([
        "accepted",
        "rejected",
      ]);
      expectDistinctVisibleLanes(routes);
      expect(connectionTexts("route_rows to handle_rows:")).toEqual([
        "route_rows to handle_rows: accepted (success)",
        "route_rows to handle_rows: rejected (success)",
      ]);
    });

    it("keeps both gate route labels when they target one sink directly", () => {
      useSessionStore.setState({
        compositionState: makeState({
          sources: {
            source: { plugin: "csv", options: {}, on_success: "gate_in" },
          },
          nodes: [
            gate({
              routes: { accepted: "results", rejected: "results" },
            }),
          ],
          outputs: [{ name: "results", plugin: "csv", options: {} }],
        }),
      });

      const { container } = render(<GraphView />);

      const routes = edgeElements(container, "route_rows", "results");
      expect(routes).toHaveLength(2);
      expect(routes.map((edge) => edge.textContent).sort()).toEqual([
        "accepted",
        "rejected",
      ]);
      expectDistinctVisibleLanes(routes);
      expect(connectionTexts("route_rows to results:")).toEqual([
        "route_rows to results: accepted (success)",
        "route_rows to results: rejected (success)",
      ]);
    });

    it("uses matching explicit render hints without adding inferred copies", () => {
      useSessionStore.setState({
        compositionState: makeState({
          sources: {
            source: { plugin: "csv", options: {}, on_success: "gate_in" },
          },
          nodes: [
            gate({
              routes: { accepted: "results", rejected: "results" },
            }),
          ],
          edges: [
            makeEdge({
              id: "accepted-hint",
              from_node: "route_rows",
              to_node: "results",
              edge_type: "route_true",
              label: "accepted",
            }),
            makeEdge({
              id: "rejected-hint",
              from_node: "route_rows",
              to_node: "results",
              edge_type: "route_false",
              label: "rejected",
            }),
          ],
          outputs: [{ name: "results", plugin: "csv", options: {} }],
        }),
      });

      const { container } = render(<GraphView />);

      const routes = edgeElements(container, "route_rows", "results");
      expect(routes).toHaveLength(2);
      expect(routes.map((edge) => edge.textContent).sort()).toEqual([
        "accepted",
        "rejected",
      ]);
      expect(connectionTexts("route_rows to results:")).toEqual([
        "route_rows to results: accepted (success)",
        "route_rows to results: rejected (success)",
      ]);
    });

    it("completes a partial explicit route hint with only the missing semantic", () => {
      useSessionStore.setState({
        compositionState: makeState({
          sources: {
            source: { plugin: "csv", options: {}, on_success: "gate_in" },
          },
          nodes: [
            gate({
              routes: { accepted: "results", rejected: "results" },
            }),
          ],
          edges: [
            makeEdge({
              id: "accepted-hint",
              from_node: "route_rows",
              to_node: "results",
              edge_type: "route_true",
              label: "accepted",
            }),
          ],
          outputs: [{ name: "results", plugin: "csv", options: {} }],
        }),
      });

      const { container } = render(<GraphView />);

      const routes = edgeElements(container, "route_rows", "results");
      expect(routes).toHaveLength(2);
      expect(routes.map((edge) => edge.textContent).sort()).toEqual([
        "accepted",
        "rejected",
      ]);
      expectDistinctVisibleLanes(routes);
      expect(connectionTexts("route_rows to results:")).toEqual([
        "route_rows to results: accepted (success)",
        "route_rows to results: rejected (success)",
      ]);
    });

    it("keeps converging gate routes compact at a queue without direct-edge copies", () => {
      useSessionStore.setState({
        compositionState: makeState({
          sources: {
            source: { plugin: "csv", options: {}, on_success: "gate_in" },
          },
          nodes: [
            gate({
              routes: { accepted: "holding", rejected: "holding" },
            }),
            makeNode({
              id: "holding",
              node_type: "queue",
              plugin: null,
              input: "holding",
              on_success: null,
              on_error: null,
            }),
            makeNode({
              id: "handle_rows",
              input: "holding",
              on_success: "results",
            }),
          ],
          outputs: [{ name: "results", plugin: "csv", options: {} }],
        }),
      });

      const { container } = render(<GraphView />);

      const routes = edgeElements(container, "route_rows", "holding");
      expect(routes).toHaveLength(2);
      expect(routes.map((edge) => edge.textContent).sort()).toEqual([
        "accepted",
        "rejected",
      ]);
      expectDistinctVisibleLanes(routes);
      expect(connectionTexts("route_rows to holding:")).toEqual([
        "route_rows to holding: accepted (success)",
        "route_rows to holding: rejected (success)",
      ]);
      expect(edgeElements(container, "holding", "handle_rows")).toHaveLength(1);
    });

    it("keeps success and error semantics when both target the same sink", () => {
      useSessionStore.setState({
        compositionState: makeState({
          sources: {
            source: { plugin: "csv", options: {}, on_success: "process_in" },
          },
          nodes: [
            makeNode({
              id: "process",
              input: "process_in",
              on_success: "results",
              on_error: "results",
            }),
          ],
          outputs: [{ name: "results", plugin: "csv", options: {} }],
        }),
      });

      const { container } = render(<GraphView />);

      const routes = edgeElements(container, "process", "results");
      expect(routes).toHaveLength(2);
      expect(routes.map((edge) => edge.textContent).sort()).toEqual([
        "error",
        "success",
      ]);
      expectDistinctVisibleLanes(routes);
      expect(connectionTexts("process to results:")).toEqual([
        "process to results: error (error)",
        "process to results: success (success)",
      ]);
    });

    it("keeps source success and validation-failure semantics when both target the same sink", () => {
      useSessionStore.setState({
        compositionState: makeState({
          sources: {
            source: {
              plugin: "csv",
              options: {},
              on_success: "quarantine",
              on_validation_failure: "quarantine",
            },
          },
          outputs: [{ name: "quarantine", plugin: "json", options: {} }],
        }),
      });

      const { container } = render(<GraphView />);

      const routes = edgeElements(container, "source", "quarantine");
      expect(routes).toHaveLength(2);
      expect(routes.map((edge) => edge.textContent).sort()).toEqual([
        "error",
        "success",
      ]);
      expectDistinctVisibleLanes(routes);
      expect(connectionTexts("source to quarantine:")).toEqual([
        "source to quarantine: error (error)",
        "source to quarantine: success (success)",
      ]);
    });

    it("draws output write-failure routing and exposes it through the keyboard inspector", async () => {
      const user = userEvent.setup();
      useSessionStore.setState({
        selectedNodeId: null,
        selectNode: (nodeId: string | null) =>
          useSessionStore.setState({ selectedNodeId: nodeId } as never),
        compositionState: makeState({
          sources: {
            source: { plugin: "csv", options: {}, on_success: "results" },
          },
          outputs: [
            {
              name: "results",
              plugin: "csv",
              options: {},
              on_write_failure: "failed_writes",
            },
            {
              name: "failed_writes",
              plugin: "json",
              options: {},
              on_write_failure: "discard",
            },
          ],
        }),
      } as never);

      const { container } = render(<GraphView />);

      const failureRoutes = edgeElements(container, "results", "failed_writes");
      expect(failureRoutes).toHaveLength(1);
      expect(failureRoutes[0]).toHaveTextContent("error");
      expect(connectionTexts("results to failed_writes:")).toEqual([
        "results to failed_writes: error (error)",
      ]);

      const components = screen.getByRole("list", {
        name: /pipeline components in source-to-sink order/i,
      });
      const results = within(components).getByRole("button", {
        name: /sink: results/i,
      });
      results.focus();
      await user.keyboard("{Enter}");

      const panel = screen.getByRole("complementary", {
        name: /results configuration/i,
      });
      expect(panel).toHaveFocus();
      await user.click(within(panel).getByText("Connections & schema"));
      expect(within(panel).getByText("on_write_failure")).toBeInTheDocument();
      expect(within(panel).getByText("failed_writes")).toBeInTheDocument();
    });

    it("does not duplicate engine failure routes already represented by explicit edge hints", () => {
      useSessionStore.setState({
        compositionState: makeState({
          sources: {
            source: {
              plugin: "csv",
              options: {},
              on_success: "results",
              on_validation_failure: "quarantine",
            },
          },
          edges: [
            makeEdge({
              id: "source-failure-hint",
              from_node: "source",
              to_node: "quarantine",
              edge_type: "on_error",
              label: "error",
            }),
            makeEdge({
              id: "write-failure-hint",
              from_node: "results",
              to_node: "failed_writes",
              edge_type: "on_error",
              label: "error",
            }),
          ],
          outputs: [
            {
              name: "results",
              plugin: "csv",
              options: {},
              on_write_failure: "failed_writes",
            },
            {
              name: "quarantine",
              plugin: "json",
              options: {},
              on_write_failure: "discard",
            },
            {
              name: "failed_writes",
              plugin: "json",
              options: {},
              on_write_failure: "discard",
            },
          ],
        }),
      });

      const { container } = render(<GraphView />);

      expect(edgeElements(container, "source", "quarantine")).toHaveLength(1);
      expect(edgeElements(container, "results", "failed_writes")).toHaveLength(1);
      expect(connectionTexts("source to quarantine:")).toEqual([
        "source to quarantine: error (error)",
      ]);
      expect(connectionTexts("results to failed_writes:")).toEqual([
        "results to failed_writes: error (error)",
      ]);
    });

    it("keeps named error edges without adding generic error lines to the same sinks", () => {
      useSessionStore.setState({
        compositionState: makeState({
          nodes: [
            makeNode({ id: "lookup_category", on_error: "join_failures" }),
            makeNode({ id: "generate_text", on_error: "llm_failures" }),
          ],
          edges: [
            makeEdge({ from_node: "lookup_category", to_node: "join_failures", edge_type: "on_error", label: "category lookup failures" }),
            makeEdge({ from_node: "generate_text", to_node: "llm_failures", edge_type: "on_error", label: "chaos LLM failures" }),
          ],
          outputs: [
            { name: "join_failures", plugin: "json", options: {} },
            { name: "llm_failures", plugin: "json", options: {} },
          ],
        }),
      });

      const { container } = render(<GraphView />);
      expect(edgeElements(container, "lookup_category", "join_failures").map((edge) => edge.textContent)).toEqual(["category lookup failures"]);
      expect(edgeElements(container, "generate_text", "llm_failures").map((edge) => edge.textContent)).toEqual(["chaos LLM failures"]);
      expect(connectionTexts("lookup_category to join_failures:")).toEqual([
        "lookup_category to join_failures: category lookup failures (error)",
      ]);
      expect(connectionTexts("generate_text to llm_failures:")).toEqual([
        "generate_text to llm_failures: chaos LLM failures (error)",
      ]);
    });

    it("keeps a named error edge to a transform without adding a generic line", () => {
      useSessionStore.setState({
        compositionState: makeState({
          nodes: [
            makeNode({ id: "generate_text", on_error: "recovery_in" }),
            makeNode({ id: "recover", input: "recovery_in" }),
          ],
          edges: [makeEdge({
            from_node: "generate_text", to_node: "recover",
            edge_type: "on_error", label: "chaos LLM failures",
          })],
        }),
      });

      const { container } = render(<GraphView />);
      expect(edgeElements(container, "generate_text", "recover").map((edge) => edge.textContent)).toEqual(["chaos LLM failures"]);
      expect(connectionTexts("generate_text to recover:")).toEqual([
        "generate_text to recover: chaos LLM failures (error)",
      ]);
    });

    it("keeps discard failure settings inspectable without inventing a node or edge", async () => {
      const user = userEvent.setup();
      useSessionStore.setState({
        selectedNodeId: null,
        selectNode: (nodeId: string | null) =>
          useSessionStore.setState({ selectedNodeId: nodeId } as never),
        compositionState: makeState({
          sources: {
            source: {
              plugin: "csv",
              options: {},
              on_success: "results",
              on_validation_failure: "discard",
            },
          },
          outputs: [
            {
              name: "results",
              plugin: "csv",
              options: {},
              on_write_failure: "discard",
            },
          ],
        }),
      } as never);

      const { container } = render(<GraphView />);

      expect(screen.queryByTestId("node-discard")).not.toBeInTheDocument();
      expect(container.querySelectorAll('[data-edge-target="discard"]')).toHaveLength(0);
      expect(connectionTexts("source to discard:")).toEqual([]);
      expect(connectionTexts("results to discard:")).toEqual([]);

      const components = screen.getByRole("list", {
        name: /pipeline components in source-to-sink order/i,
      });
      const source = within(components).getByRole("button", {
        name: /^source:/i,
      });
      source.focus();
      await user.keyboard("{Enter}");
      let panel = screen.getByRole("complementary", {
        name: /source configuration/i,
      });
      await user.click(within(panel).getByText("Connections & schema"));
      expect(within(panel).getByText("on_validation_failure")).toBeInTheDocument();
      expect(within(panel).getByText("discard")).toBeInTheDocument();

      const results = within(components).getByRole("button", {
        name: /sink: results/i,
      });
      results.focus();
      await user.keyboard("{Enter}");
      panel = screen.getByRole("complementary", {
        name: /results configuration/i,
      });
      await user.click(within(panel).getByText("Connections & schema"));
      expect(within(panel).getByText("on_write_failure")).toBeInTheDocument();
      expect(within(panel).getByText("discard")).toBeInTheDocument();
    });

    it("keeps a fork branch edge and a route edge that re-enters the same branch", () => {
      useSessionStore.setState({
        compositionState: makeState({
          sources: {
            source: { plugin: "csv", options: {}, on_success: "gate_in" },
          },
          nodes: [
            gate({
              routes: { every: "fork", retry: "branch_a" },
              fork_to: ["branch_a", "branch_b"],
            }),
            makeNode({
              id: "merge_rows",
              node_type: "coalesce",
              plugin: null,
              input: "branch_a",
              on_success: "results",
              branches: {
                primary: "branch_a",
                secondary: "branch_b",
              },
            }),
          ],
          outputs: [{ name: "results", plugin: "csv", options: {} }],
        }),
      });

      const { container } = render(<GraphView />);

      const routes = edgeElements(container, "route_rows", "merge_rows");
      expect(routes).toHaveLength(3);
      expect(routes.map((edge) => edge.textContent).sort()).toEqual([
        "primary",
        "retry",
        "secondary",
      ]);
      expectDistinctVisibleLanes(routes);
      expect(connectionTexts("route_rows to merge_rows:")).toEqual([
        "route_rows to merge_rows: primary (success)",
        "route_rows to merge_rows: retry (success)",
        "route_rows to merge_rows: secondary (success)",
      ]);
    });

    it("collapses a route and fork arm only when their full rendered semantics are identical", () => {
      useSessionStore.setState({
        compositionState: makeState({
          sources: {
            source: { plugin: "csv", options: {}, on_success: "gate_in" },
          },
          nodes: [
            gate({
              routes: { every: "fork", branch_a: "branch_a" },
              fork_to: ["branch_a"],
            }),
            makeNode({
              id: "merge_rows",
              node_type: "coalesce",
              plugin: null,
              input: "branch_a",
              on_success: "results",
              branches: ["branch_a"],
            }),
          ],
          outputs: [{ name: "results", plugin: "csv", options: {} }],
        }),
      });

      const { container } = render(<GraphView />);

      const routes = edgeElements(container, "route_rows", "merge_rows");
      expect(routes).toHaveLength(1);
      expect(routes[0]).toHaveTextContent("branch_a");
      expect(connectionTexts("route_rows to merge_rows:")).toEqual([
        "route_rows to merge_rows: branch_a (success)",
      ]);
    });
  });

  // Honest structural queue fan-in (elspeth-a5b86149d4 / elspeth-6421ffa028).
  // Many producers publish one connection name; a declared queue node consumes
  // it and one ordinary node consumes the queue. The graph must draw every
  // producer -> queue edge and exactly one queue -> consumer edge — never a
  // dishonest producer -> consumer bypass, and never a queue self-loop.
  describe("queue fan-in", () => {
    function queueState(order: "orders-first" | "refunds-first" = "orders-first"): CompositionState {
      const orders: [string, unknown] = [
        "orders",
        { plugin: "csv", options: {}, on_success: "inbound" },
      ];
      const refunds: [string, unknown] = [
        "refunds",
        { plugin: "csv", options: {}, on_success: "inbound" },
      ];
      const entries = order === "orders-first" ? [orders, refunds] : [refunds, orders];
      return makeState({
        sources: Object.fromEntries(entries) as never,
        nodes: [
          {
            id: "inbound",
            node_type: "queue",
            plugin: null,
            input: "inbound",
            on_success: null,
            on_error: null,
            options: {},
          },
          makeNode({
            id: "normalize",
            node_type: "transform",
            plugin: "passthrough",
            input: "inbound",
            on_success: "combined",
          }),
        ],
        outputs: [{ name: "combined", plugin: "json", options: {} }],
      });
    }

    function renderedEdgeIds(): string[] {
      return Array.from(document.querySelectorAll('[data-testid^="edge-"]'))
        .map((el) => el.getAttribute("data-testid") ?? "")
        .sort();
    }

    it("draws every producer->queue edge and one queue->consumer edge, no bypass, no self-loop", () => {
      useSessionStore.setState({ compositionState: queueState() });
      render(<GraphView />);
      const ids = renderedEdgeIds();

      // Both sources draw distinct edges to the queue node.
      expect(ids).toContain("edge-inferred-queue-in-source:orders-inbound-success-success");
      expect(ids).toContain("edge-inferred-queue-in-source:refunds-inbound-success-success");
      // The queue draws exactly one edge to the downstream consumer of `inbound`.
      expect(ids).toContain("edge-inferred-queue-out-inbound-normalize-success-success");
      // NO dishonest producer -> consumer bypass edge (the current-code defect).
      expect(ids.some((id) => id.includes("source:orders-normalize"))).toBe(false);
      expect(ids.some((id) => id.includes("source:refunds-normalize"))).toBe(false);
      // The only edge terminating at the consumer comes from the queue.
      expect(ids.filter((id) => id.includes("-inbound-normalize-"))).toEqual([
        "edge-inferred-queue-out-inbound-normalize-success-success",
      ]);
      // No queue self-loop (the queue's implicit output uses its own id).
      expect(ids.some((id) => id.includes("inbound-inbound"))).toBe(false);

      // The hidden list is the graph's text alternative, not secondary
      // decoration. Pin the queue's implicit self-published output there too:
      // one queue -> consumer edge, never one bypass per upstream producer.
      const connections = within(screen.getByRole("list", {
        name: "Pipeline branch connections",
      }));
      expect(
        connections.getAllByText(
          "inbound to normalize: success (success)",
        ),
      ).toHaveLength(1);
      expect(
        connections.queryByText(
          "source:orders to normalize: success (success)",
        ),
      ).not.toBeInTheDocument();
      expect(
        connections.queryByText(
          "source:refunds to normalize: success (success)",
        ),
      ).not.toBeInTheDocument();
    });

    it("produces the same edge set when source insertion order is reversed", () => {
      useSessionStore.setState({ compositionState: queueState("orders-first") });
      const { unmount } = render(<GraphView />);
      const forward = renderedEdgeIds();
      unmount();

      useSessionStore.setState({ compositionState: queueState("refunds-first") });
      render(<GraphView />);
      const reversed = renderedEdgeIds();

      expect(reversed).toEqual(forward);
    });

    it("exposes the queue node in the keyboard list and opens its config panel with the queue badge", async () => {
      useSessionStore.setState({
        selectedNodeId: null,
        selectNode: (nodeId: string | null) =>
          useSessionStore.setState({ selectedNodeId: nodeId } as never),
        compositionState: queueState(),
      } as never);
      render(<GraphView />);

      const list = screen.getByRole("list", { name: /pipeline components/i });
      await userEvent.click(
        within(list).getByRole("button", { name: /queue: inbound/i }),
      );
      const panel = screen.getByRole("complementary", {
        name: /inbound configuration/i,
      });
      expect(panel).toHaveFocus();
      expect(within(panel).getByText("queue")).toHaveClass(
        "type-badge",
        "type-badge-queue",
      );
    });

    it("colours the queue node in the minimap by its queue token", () => {
      document.documentElement.style.setProperty("--color-badge-queue", "#ff91c8");
      const padding = Array.from({ length: 8 }, (_, i) =>
        makeNode({ id: `pad${i}`, node_type: "transform", plugin: "p" }),
      );
      useSessionStore.setState({
        compositionState: makeState({
          sources: {
            orders: { plugin: "csv", options: {}, on_success: "inbound" },
          } as never,
          nodes: [
            {
              id: "inbound",
              node_type: "queue",
              plugin: null,
              input: "inbound",
              on_success: null,
              on_error: null,
              options: {},
            },
            ...padding,
          ],
          outputs: [{ name: "combined", plugin: "json", options: {} }],
        }),
      });
      render(<GraphView />);
      expect(screen.getByTestId("minimap")).toHaveAttribute(
        "data-queue-color",
        "#ff91c8",
      );
    });
  });

  describe("row_union correlated branch fan-in", () => {
    function rowUnionState(): CompositionState {
      return makeState({
        sources: {
          experiments: {
            plugin: "csv",
            options: {},
            on_success: "routed",
          },
        },
        nodes: [
          makeNode({
            id: "experiment_gate",
            node_type: "gate",
            plugin: null,
            input: "routed",
            on_success: null,
            routes: {
              split: "fork",
            },
            fork_to: ["control_raw", "treatment_raw"],
          }),
          makeNode({
            id: "control_score",
            input: "control_raw",
            on_success: "control_done",
          }),
          makeNode({
            id: "treatment_score",
            input: "treatment_raw",
            on_success: "treatment_done",
          }),
          {
            id: "variant_union",
            node_type: "row_union",
            plugin: null,
            // Backend compatibility placeholder only. It must not invent an
            // extra scalar input edge in the graph.
            input: "control_done",
            on_success: "experiment_rows",
            on_error: null,
            options: {},
            branches: {
              control: "control_done",
              treatment: "treatment_done",
            },
            timeout_seconds: 12.5,
          },
          makeNode({
            id: "compare",
            node_type: "aggregation",
            plugin: "batch_experiment_compare",
            input: "experiment_rows",
            on_success: "results",
          }),
        ],
        outputs: [{ name: "results", plugin: "json", options: {} }],
        edges: [],
      });
    }

    function renderedEdgeIds(): string[] {
      return Array.from(document.querySelectorAll('[data-testid^="edge-"]'))
        .map((el) => el.getAttribute("data-testid") ?? "")
        .sort();
    }

    it("draws every branch producer into row_union by alias and one success edge without placeholder bypasses", () => {
      useSessionStore.setState({ compositionState: rowUnionState() });
      render(<GraphView />);

      const ids = renderedEdgeIds();
      expect(ids).toContain(
        "edge-inferred-fan-in-control_score-variant_union-control-success",
      );
      expect(ids).toContain(
        "edge-inferred-fan-in-treatment_score-variant_union-treatment-success",
      );
      expect(
        screen.getByTestId(
          "edge-inferred-fan-in-control_score-variant_union-control-success",
        ),
      ).toHaveTextContent("control");
      expect(
        screen.getByTestId(
          "edge-inferred-fan-in-treatment_score-variant_union-treatment-success",
        ),
      ).toHaveTextContent("treatment");
      expect(
        screen.getByTestId(
          "edge-inferred-conn-experiment_gate-control_score-control_raw-success",
        ),
      ).toHaveTextContent("control_raw");
      expect(
        screen.getByTestId(
          "edge-inferred-conn-experiment_gate-treatment_score-treatment_raw-success",
        ),
      ).toHaveTextContent("treatment_raw");
      expect(ids).toContain(
        "edge-inferred-row-union-out-variant_union-compare-success-success",
      );

      // The scalar placeholder input is the first branch's connection for
      // backend compatibility. Rendering it through ordinary input inference
      // would create a duplicate, unlabelled edge.
      expect(ids).not.toContain(
        "edge-inferred-conn-control_score-variant_union-success-success",
      );
      // Every route into compare comes from the union itself: no branch
      // producer bypass and no union self-loop.
      expect(ids.filter((id) => id.includes("-variant_union-compare-"))).toEqual([
        "edge-inferred-row-union-out-variant_union-compare-success-success",
      ]);
      expect(
        ids.some((id) => id.includes("variant_union-variant_union")),
      ).toBe(false);
    });

    it("draws identity fork branches directly from their owning gate to row union", () => {
      const state = rowUnionState();
      state.nodes = state.nodes.filter(
        (node) => !["control_score", "treatment_score"].includes(node.id),
      );
      const union = state.nodes.find((node) => node.id === "variant_union");
      expect(union).toBeDefined();
      union!.input = "control_raw";
      union!.branches = {
        control: "control_raw",
        treatment: "treatment_raw",
      };
      useSessionStore.setState({ compositionState: state });

      render(<GraphView />);

      const identityEdges = Array.from(
        document.querySelectorAll(
          '[data-edge-source="experiment_gate"][data-edge-target="variant_union"]',
        ),
      );
      expect(identityEdges).toHaveLength(2);
      expect(identityEdges.map((edge) => edge.textContent).sort()).toEqual([
        "control",
        "treatment",
      ]);
    });

    it("routes parallel identity-fork aliases through distinct visible edge geometry", () => {
      const state = rowUnionState();
      state.nodes = state.nodes.filter(
        (node) => !["control_score", "treatment_score"].includes(node.id),
      );
      const union = state.nodes.find((node) => node.id === "variant_union");
      expect(union).toBeDefined();
      union!.input = "control_raw";
      union!.branches = {
        control: "control_raw",
        treatment: "treatment_raw",
      };
      useSessionStore.setState({ compositionState: state });

      const { container } = render(<GraphView />);

      const paths = Array.from(
        container.querySelectorAll(
          '[data-edge-source="experiment_gate"][data-edge-target="variant_union"] path[data-edge-path-id]',
        ),
      );
      expect(paths).toHaveLength(2);
      expect(paths[0]?.getAttribute("d")).not.toBe(paths[1]?.getAttribute("d"));

      const visualEdges = Array.from(
        container.querySelectorAll(
          '[data-edge-source="experiment_gate"][data-edge-target="variant_union"]',
        ),
      );
      const sourceHandleIds = visualEdges.map(
        (edge) => edge.getAttribute("data-source-handle"),
      );
      const targetHandleIds = visualEdges.map(
        (edge) => edge.getAttribute("data-target-handle"),
      );
      expect(new Set(sourceHandleIds).size).toBe(2);
      expect(new Set(targetHandleIds).size).toBe(2);
      const sourceHandleOffsets: string[] = [];
      for (const handleId of sourceHandleIds) {
        const handle = screen.getByTestId("node-experiment_gate").querySelector(
          `[data-handle-type="source"][data-handle-id="${handleId}"]`,
        );
        expect(handle).not.toBeNull();
        sourceHandleOffsets.push((handle as HTMLElement).style.left);
      }
      const targetHandleOffsets: string[] = [];
      for (const handleId of targetHandleIds) {
        const handle = screen.getByTestId("node-variant_union").querySelector(
          `[data-handle-type="target"][data-handle-id="${handleId}"]`,
        );
        expect(handle).not.toBeNull();
        targetHandleOffsets.push((handle as HTMLElement).style.left);
      }
      expect(new Set(sourceHandleOffsets).size).toBe(2);
      expect(new Set(targetHandleOffsets).size).toBe(2);
      for (const offset of [...sourceHandleOffsets, ...targetHandleOffsets]) {
        expect(Number.parseFloat(offset)).toBeGreaterThan(0);
        expect(Number.parseFloat(offset)).toBeLessThan(100);
      }

      const pathEndpoints = paths.map((path) => {
        const coordinates = path.getAttribute("d")?.match(
          /M ([\d.-]+) ([\d.-]+).* ([\d.-]+) ([\d.-]+)$/,
        );
        expect(coordinates).not.toBeNull();
        return coordinates?.slice(1);
      });
      expect(new Set(pathEndpoints.map((point) => point?.join(","))).size).toBe(2);
      expect(paths.every((path) => path.getAttribute("marker-end"))).toBe(true);

      const connectionList = screen.getByRole("list", {
        name: "Pipeline branch connections",
      });
      expect(within(connectionList).getByText(
        "experiment_gate to variant_union: control (success)",
      )).toBeInTheDocument();
      expect(within(connectionList).getByText(
        "experiment_gate to variant_union: treatment (success)",
      )).toBeInTheDocument();
    });

    it.each([
      ["a partial branch set", ["control"]],
      ["one null-labelled identity edge", [null]],
      ["two null-labelled identity edges", [null, null]],
      ["a labelled edge after a null-labelled edge", [null, "control"]],
    ])(
      "preserves every identity-fork alias with %s",
      (_caseName, explicitLabels) => {
        const state = rowUnionState();
        state.nodes = state.nodes.filter(
          (node) => !["control_score", "treatment_score"].includes(node.id),
        );
        const union = state.nodes.find((node) => node.id === "variant_union");
        expect(union).toBeDefined();
        union!.input = "control_raw";
        union!.branches = {
          control: "control_raw",
          treatment: "treatment_raw",
        };
        state.edges = explicitLabels.map((label, index) =>
          makeEdge({
            id: `partial-identity-fork-${index}`,
            from_node: "experiment_gate",
            to_node: "variant_union",
            edge_type: "fork",
            label,
          }),
        );
        useSessionStore.setState({ compositionState: state });

        render(<GraphView />);

        const identityEdges = Array.from(
          document.querySelectorAll(
            '[data-edge-source="experiment_gate"][data-edge-target="variant_union"]',
          ),
        );
        expect(identityEdges).toHaveLength(2);
        expect(identityEdges.map((edge) => edge.textContent).sort()).toEqual([
          "control",
          "treatment",
        ]);
      },
    );

    it("uses a queue as the authoritative row union producer without an upstream bypass", () => {
      const state = rowUnionState();
      state.nodes = [
        makeNode({
          id: "experiment_gate",
          node_type: "gate",
          plugin: null,
          input: "routed",
          on_success: null,
          routes: { split: "fork" },
          fork_to: ["control_queue", "treatment_raw"],
        }),
        makeNode({
          id: "control_queue",
          node_type: "queue",
          plugin: null,
          input: "control_queue",
          on_success: null,
        }),
        makeNode({
          id: "treatment_score",
          input: "treatment_raw",
          on_success: "treatment_done",
        }),
        {
          id: "variant_union",
          node_type: "row_union",
          plugin: null,
          input: "control_queue",
          on_success: "experiment_rows",
          on_error: null,
          options: {},
          branches: {
            control: "control_queue",
            treatment: "treatment_done",
          },
          timeout_seconds: null,
        },
        makeNode({
          id: "compare",
          node_type: "aggregation",
          plugin: "batch_experiment_compare",
          input: "experiment_rows",
          on_success: "results",
        }),
      ];
      useSessionStore.setState({ compositionState: state });

      render(<GraphView />);

      expect(
        document.querySelector(
          '[data-edge-source="experiment_gate"][data-edge-target="control_queue"]',
        ),
      ).not.toBeNull();
      expect(
        document.querySelector(
          '[data-edge-source="control_queue"][data-edge-target="variant_union"]',
        ),
      ).toHaveTextContent("control");
      expect(
        document.querySelector(
          '[data-edge-source="experiment_gate"][data-edge-target="variant_union"]',
        ),
      ).toBeNull();
    });

    it("gives adversarial hyphenated ids and aliases collision-proof inferred edge ids", () => {
      const state = makeState({
        nodes: [
          makeNode({
            id: "a-b",
            input: "unused-left",
            on_success: "left-ready",
          }),
          makeNode({
            id: "a",
            input: "unused-right",
            on_success: "right-ready",
          }),
          makeNode({
            id: "c",
            node_type: "row_union",
            plugin: null,
            input: "left-ready",
            on_success: null,
            branches: { "d-e": "left-ready" },
          }),
          makeNode({
            id: "b-c",
            node_type: "row_union",
            plugin: null,
            input: "right-ready",
            on_success: null,
            branches: { "d-e": "right-ready" },
          }),
        ],
      });
      useSessionStore.setState({ compositionState: state });

      render(<GraphView />);

      const left = document.querySelector(
        '[data-edge-source="a-b"][data-edge-target="c"]',
      );
      const right = document.querySelector(
        '[data-edge-source="a"][data-edge-target="b-c"]',
      );
      expect(left).not.toBeNull();
      expect(right).not.toBeNull();
      expect(left?.getAttribute("data-testid")).not.toBe(
        right?.getAttribute("data-testid"),
      );
    });

    it("exposes row union branch ownership in the accessible graph alternative and summary", () => {
      const state = rowUnionState();
      state.nodes = state.nodes.filter(
        (node) => !["control_score", "treatment_score"].includes(node.id),
      );
      const union = state.nodes.find((node) => node.id === "variant_union");
      expect(union).toBeDefined();
      union!.input = "control_raw";
      union!.branches = {
        control: "control_raw",
        treatment: "treatment_raw",
      };
      useSessionStore.setState({ compositionState: state });

      render(<GraphView />);

      expect(
        screen.getByRole("img", { name: /1 row union/i }),
      ).toBeInTheDocument();
      const branchConnections = screen.getByRole("list", {
        name: /pipeline branch connections/i,
      });
      expect(
        within(branchConnections).getByText(
          "experiment_gate to variant_union: control (success)",
        ),
      ).toBeInTheDocument();
      expect(
        within(branchConnections).getByText(
          "experiment_gate to variant_union: treatment (success)",
        ),
      ).toBeInTheDocument();
      expect(
        within(screen.getByTestId("node-variant_union")).getByText("row union"),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("button", {
          name: /row union: variant_union/i,
        }),
      ).toBeInTheDocument();
    });

    it("preserves canonical explicit row_union branch labels without inferred duplicates", () => {
      const state = rowUnionState();
      state.edges = [
        makeEdge({
          id: "control-to-union",
          from_node: "control_score",
          to_node: "variant_union",
          edge_type: "on_success",
          label: "control",
        }),
        makeEdge({
          id: "treatment-to-union",
          from_node: "treatment_score",
          to_node: "variant_union",
          edge_type: "on_success",
          label: "treatment",
        }),
      ];
      useSessionStore.setState({ compositionState: state });

      render(<GraphView />);

      expect(
        screen.getByTestId("edge-e-control_score-variant_union-0"),
      ).toHaveTextContent("control");
      expect(
        screen.getByTestId("edge-e-treatment_score-variant_union-1"),
      ).toHaveTextContent("treatment");

      const ids = renderedEdgeIds();
      expect(
        ids.filter((id) => id.includes("-control_score-variant_union")),
      ).toEqual(["edge-e-control_score-variant_union-0"]);
      expect(
        ids.filter((id) => id.includes("-treatment_score-variant_union")),
      ).toEqual(["edge-e-treatment_score-variant_union-1"]);
      expect(ids).not.toContain(
        "edge-inferred-conn-control_score-variant_union-success-success",
      );
      expect(ids.filter((id) => id.includes("-variant_union-compare-"))).toEqual([
        "edge-inferred-row-union-out-variant_union-compare-success-success",
      ]);
      expect(
        ids.some((id) => id.includes("variant_union-variant_union")),
      ).toBe(false);
    });

    it("keeps only the authoritative row union successor after its output is repointed", () => {
      // Reachable `with_node` state: the union now publishes a new connection,
      // the old consumer has been rewired, but the materialized explicit edge
      // still names the old union → consumer topology.
      const state = rowUnionState();
      const union = state.nodes.find((node) => node.id === "variant_union");
      const oldConsumer = state.nodes.find((node) => node.id === "compare");
      expect(union).toBeDefined();
      expect(oldConsumer).toBeDefined();
      union!.on_success = "repointed_rows";
      oldConsumer!.input = "control_done";
      state.nodes.push(
        makeNode({
          id: "new_compare",
          node_type: "aggregation",
          plugin: "batch_experiment_compare",
          input: "repointed_rows",
          on_success: "results",
        }),
      );
      state.edges = [
        makeEdge({
          id: "stale-union-successor",
          from_node: "variant_union",
          to_node: "compare",
          edge_type: "on_success",
          label: "success",
        }),
        makeEdge({
          id: "unrelated-explicit-edge",
          from_node: "control_score",
          to_node: "compare",
          edge_type: "on_success",
          label: "success",
        }),
      ];
      useSessionStore.setState({ compositionState: state });

      const { container } = render(<GraphView />);

      const unionOutbound = Array.from(
        container.querySelectorAll('[data-edge-source="variant_union"]'),
      );
      expect(unionOutbound).toHaveLength(1);
      expect(unionOutbound[0]).toHaveAttribute(
        "data-edge-target",
        "new_compare",
      );
      expect(unionOutbound[0]).toHaveTextContent("success");
      expect(unionOutbound[0]).toHaveAttribute(
        "data-testid",
        "edge-inferred-row-union-out-variant_union-new_compare-success-success",
      );
      expect(
        screen.getByTestId("edge-e-control_score-compare-1"),
      ).toHaveTextContent("success");

      const connections = screen.getByRole("list", {
        name: "Pipeline branch connections",
      });
      expect(
        within(connections).queryByText(
          "variant_union to compare: success (success)",
        ),
      ).not.toBeInTheDocument();
      expect(
        within(connections).getByText(
          "variant_union to new_compare: success (success)",
        ),
      ).toBeInTheDocument();
    });

    it("drops a stale error lane that shares the authoritative row union success endpoint", () => {
      const state = rowUnionState();
      state.edges = [
        makeEdge({
          id: "live-union-success",
          from_node: "variant_union",
          to_node: "compare",
          edge_type: "on_success",
          label: "success",
        }),
        makeEdge({
          id: "stale-union-error",
          from_node: "variant_union",
          to_node: "compare",
          edge_type: "on_error",
          label: "error",
        }),
      ];
      useSessionStore.setState({ compositionState: state });

      const { container } = render(<GraphView />);

      const unionOutbound = Array.from(
        container.querySelectorAll(
          '[data-edge-source="variant_union"][data-edge-target="compare"]',
        ),
      );
      expect(unionOutbound).toHaveLength(1);
      expect(unionOutbound[0]).toHaveTextContent("success");

      const connections = screen.getByRole("list", {
        name: "Pipeline branch connections",
      });
      expect(
        within(connections).getByText(
          "variant_union to compare: success (success)",
        ),
      ).toBeInTheDocument();
      expect(
        within(connections).queryByText(
          "variant_union to compare: error (error)",
        ),
      ).not.toBeInTheDocument();
    });

    it("replaces a stale row union outbound label with authoritative success semantics", () => {
      const state = rowUnionState();
      state.edges = [
        makeEdge({
          id: "stale-union-label",
          from_node: "variant_union",
          to_node: "compare",
          edge_type: "on_success",
          label: "legacy_success",
        }),
      ];
      useSessionStore.setState({ compositionState: state });

      const { container } = render(<GraphView />);

      const unionOutbound = container.querySelectorAll(
        '[data-edge-source="variant_union"][data-edge-target="compare"]',
      );
      expect(unionOutbound).toHaveLength(1);
      expect(unionOutbound[0]).toHaveAttribute(
        "data-testid",
        "edge-e-variant_union-compare-0",
      );
      expect(unionOutbound[0]).toHaveTextContent("success");
      const connections = screen.getByRole("list", {
        name: "Pipeline branch connections",
      });
      expect(
        within(connections).getAllByText(
          "variant_union to compare: success (success)",
        ),
      ).toHaveLength(1);
      expect(
        within(connections).queryByText(/legacy_success/),
      ).not.toBeInTheDocument();
    });

    it.each([
      {
        caseName: "an explicit queue edge",
        target: "union_queue",
        configure: (state: CompositionState) => {
          const union = state.nodes.find(
            (node) => node.id === "variant_union",
          );
          expect(union).toBeDefined();
          union!.on_success = "union_queue";
          state.nodes.push(
            makeNode({
              id: "union_queue",
              node_type: "queue",
              plugin: null,
              input: "union_queue",
              on_success: null,
              on_error: null,
            }),
          );
          state.edges = [
            makeEdge({
              id: "union-to-queue",
              from_node: "variant_union",
              to_node: "union_queue",
              edge_type: "on_success",
              label: "success",
            }),
          ];
        },
        expectedConnections: [
          "variant_union to union_queue: success (success)",
        ],
      },
      {
        caseName: "an explicit direct-sink edge",
        target: "results",
        configure: (state: CompositionState) => {
          const union = state.nodes.find(
            (node) => node.id === "variant_union",
          );
          expect(union).toBeDefined();
          union!.on_success = "results";
          state.edges = [
            makeEdge({
              id: "union-to-sink",
              from_node: "variant_union",
              to_node: "results",
              edge_type: "on_success",
              label: "success",
            }),
          ];
        },
        expectedConnections: [
          "variant_union to results: success (success)",
        ],
      },
      {
        caseName: "parallel explicit success and error lanes",
        target: "compare",
        configure: (state: CompositionState) => {
          const union = state.nodes.find(
            (node) => node.id === "variant_union",
          );
          const consumer = state.nodes.find((node) => node.id === "compare");
          expect(union).toBeDefined();
          expect(consumer).toBeDefined();
          union!.on_success = "shared_rows";
          union!.on_error = "shared_rows";
          consumer!.input = "shared_rows";
          state.edges = [
            makeEdge({
              id: "union-success-lane",
              from_node: "variant_union",
              to_node: "compare",
              edge_type: "on_success",
              label: "success",
            }),
            makeEdge({
              id: "union-error-lane",
              from_node: "variant_union",
              to_node: "compare",
              edge_type: "on_error",
              label: "error",
            }),
          ];
        },
        expectedConnections: [
          "variant_union to compare: success (success)",
          "variant_union to compare: error (error)",
        ],
      },
    ])(
      "preserves live row union outbound topology for $caseName",
      ({ target, configure, expectedConnections }) => {
        const state = rowUnionState();
        configure(state);
        useSessionStore.setState({ compositionState: state });

        render(<GraphView />);

        const connections = screen.getByRole("list", {
          name: "Pipeline branch connections",
        });
        expect(
          within(connections).getAllByText(
            new RegExp(`^variant_union to ${target}:`),
          ),
        ).toHaveLength(expectedConnections.length);
        for (const expectedConnection of expectedConnections) {
          expect(
            within(connections).getByText(expectedConnection),
          ).toBeInTheDocument();
        }
      },
    );

    it.each([
      {
        authoritativeRoute: "on_success",
        explicitRoute: "on_error",
        expectedAccessibleText:
          "control_score to variant_union: control (success)",
      },
      {
        authoritativeRoute: "on_error",
        explicitRoute: "on_success",
        expectedAccessibleText:
          "control_score to variant_union: control (error)",
      },
    ] as const)(
      "announces a claimed row union alias as its authoritative $authoritativeRoute route",
      ({
        authoritativeRoute,
        explicitRoute,
        expectedAccessibleText,
      }) => {
        const state = rowUnionState();
        const producer = state.nodes.find(
          (node) => node.id === "control_score",
        );
        expect(producer).toBeDefined();
        producer!.on_success =
          authoritativeRoute === "on_success" ? "control_done" : "unused";
        producer!.on_error =
          authoritativeRoute === "on_error" ? "control_done" : null;
        state.edges = [
          makeEdge({
            id: "stale-route-type",
            from_node: "control_score",
            to_node: "variant_union",
            edge_type: explicitRoute,
            label: "control",
          }),
        ];
        useSessionStore.setState({ compositionState: state });

        const { container } = render(<GraphView />);

        const claimedEdges = container.querySelectorAll(
          '[data-edge-source="control_score"][data-edge-target="variant_union"]',
        );
        expect(claimedEdges).toHaveLength(1);
        expect(claimedEdges[0]).toHaveAttribute(
          "data-testid",
          "edge-e-control_score-variant_union-0",
        );
        expect(claimedEdges[0]).toHaveTextContent("control");

        const connections = screen.getByRole("list", {
          name: "Pipeline branch connections",
        });
        expect(
          within(connections).getByText(expectedAccessibleText),
        ).toBeInTheDocument();
      },
    );

    it("drops a stale-label explicit edge into an alias-mapped row union", () => {
      // Reachable state: `with_node` (upsert_node) replaces a row_union in
      // place and never reconciles `edges` (contrast `without_node`, which
      // prunes edges touching the removed node), and validation only checks
      // that edge endpoints resolve — never that a label names a live branch
      // alias. So renaming an alias leaves a validation-VALID composition
      // carrying an edge labelled with the OLD alias.
      const state = rowUnionState();
      state.edges = [
        makeEdge({
          id: "legacy-control-to-union",
          from_node: "control_score",
          to_node: "variant_union",
          edge_type: "on_success",
          label: "legacy_control",
        }),
      ];
      useSessionStore.setState({ compositionState: state });

      render(<GraphView />);

      const ids = renderedEdgeIds();
      expect(
        ids.filter((id) => id.includes("-control_score-variant_union")),
      ).toEqual([
        "edge-inferred-fan-in-control_score-variant_union-control-success",
      ]);
      expect(
        Array.from(document.querySelectorAll('[data-testid^="edge-"]')).some(
          (edge) => edge.textContent?.includes("legacy_control"),
        ),
      ).toBe(false);
    });

    it("drops a stale-source explicit edge into an alias-mapped row union", () => {
      // Same reachable path, other shape: the branch was repointed at a new
      // producer, so the surviving edge names a source that no longer feeds
      // any branch connection. Its label matches a live alias, so a
      // label-only check would wave it through.
      const state = rowUnionState();
      state.edges = [
        makeEdge({
          id: "stale-gate-to-union",
          from_node: "experiment_gate",
          to_node: "variant_union",
          edge_type: "on_success",
          label: "control",
        }),
      ];
      useSessionStore.setState({ compositionState: state });

      const { container } = render(<GraphView />);

      expect(
        container.querySelectorAll(
          '[data-edge-source="experiment_gate"][data-edge-target="variant_union"]',
        ),
      ).toHaveLength(0);
      expect(renderedEdgeIds()).toContain(
        "edge-inferred-fan-in-control_score-variant_union-control-success",
      );
    });

    it("drops an explicit edge whose alias names a connection no node publishes", () => {
      // Deliberate, not an oversight: the alias is live but its connection has
      // no producer, so the authoritative mapping cannot draw the lane and
      // nothing replaces the dropped edge. An edge asserting a route the
      // branches mapping cannot produce is the same phantom this guard exists
      // to remove — and widening the guard to "alias with a resolvable
      // producer" would resurrect stale edges every time a producer is
      // momentarily unwired mid-authoring.
      const state = rowUnionState();
      const union = state.nodes.find((node) => node.id === "variant_union");
      expect(union).toBeDefined();
      union!.branches = {
        control: "control_done",
        treatment: "unpublished_connection",
      };
      state.edges = [
        makeEdge({
          id: "treatment-to-union",
          from_node: "treatment_score",
          to_node: "variant_union",
          edge_type: "on_success",
          label: "treatment",
        }),
      ];
      useSessionStore.setState({ compositionState: state });

      render(<GraphView />);

      const ids = renderedEdgeIds();
      expect(
        ids.filter((id) => id.includes("-treatment_score-variant_union")),
      ).toEqual([]);
      expect(ids).toContain(
        "edge-inferred-fan-in-control_score-variant_union-control-success",
      );
    });

    it("keeps explicit edges into a row union with no alias mapping", () => {
      // Without a branches mapping there is no authoritative inbound wiring to
      // be the single source of truth, so the explicit edge is all the
      // operator has — dropping it would blank the union's inbound routes.
      const state = rowUnionState();
      const union = state.nodes.find((node) => node.id === "variant_union");
      expect(union).toBeDefined();
      union!.branches = null;
      state.edges = [
        makeEdge({
          id: "control-to-union",
          from_node: "control_score",
          to_node: "variant_union",
          edge_type: "on_success",
          label: "control",
        }),
      ];
      useSessionStore.setState({ compositionState: state });

      render(<GraphView />);

      expect(
        screen.getByTestId("edge-e-control_score-variant_union-0"),
      ).toHaveTextContent("control");
    });

    it("preserves every alias when two branches name the same producer connection", () => {
      const state = rowUnionState();
      const union = state.nodes.find((node) => node.id === "variant_union");
      expect(union).toBeDefined();
      union!.branches = {
        control: "control_done",
        treatment: "control_done",
      };
      useSessionStore.setState({ compositionState: state });

      render(<GraphView />);

      expect(
        screen.getByTestId(
          "edge-inferred-fan-in-control_score-variant_union-control-success",
        ),
      ).toHaveTextContent("control");
      expect(
        screen.getByTestId(
          "edge-inferred-fan-in-control_score-variant_union-treatment-success",
        ),
      ).toHaveTextContent("treatment");
    });

    it("exposes a distinct row union badge in the keyboard inspector", async () => {
      useSessionStore.setState({
        selectedNodeId: null,
        selectNode: (nodeId: string | null) =>
          useSessionStore.setState({ selectedNodeId: nodeId } as never),
        compositionState: rowUnionState(),
      } as never);
      render(<GraphView />);

      const list = screen.getByRole("list", {
        name: /pipeline components/i,
      });
      await userEvent.click(
        within(list).getByRole("button", {
          name: /row union: variant_union/i,
        }),
      );

      const panel = screen.getByRole("complementary", {
        name: /variant_union configuration/i,
      });
      expect(within(panel).getByText("row union")).toHaveClass(
        "type-badge",
        "type-badge-row_union",
      );
      expect(within(panel).getByText("12.5")).toBeInTheDocument();
    });

    it("colours row_union in the minimap using its dedicated kebab-case token", () => {
      document.documentElement.style.setProperty(
        "--color-badge-row-union",
        "#aeb8ff",
      );
      const state = rowUnionState();
      state.nodes.push(
        makeNode({ id: "padding-1", input: "unused-1" }),
        makeNode({ id: "padding-2", input: "unused-2" }),
      );
      useSessionStore.setState({ compositionState: state });

      render(<GraphView />);

      expect(screen.getByTestId("minimap")).toHaveAttribute(
        "data-row-union-color",
        "#aeb8ff",
      );
    });
  });

  // Regression: bug elspeth-625e85c59b.
  //
  // `coalesce` is the fan-in kind the composer actually authors — across 666
  // saved composition states the corpus holds 38 coalesces and zero row
  // unions. Both kinds declare their inbound topology the same way, in
  // `branches`, with `input` carrying only the backend-compatible first-branch
  // placeholder. Phase 1 originally enumerated `branches` for row_union alone,
  // so a coalesce fell through to ordinary `input` inference: exactly ONE
  // inbound edge appeared — from whichever producer happened to own the
  // placeholder connection — and every other branch producer was drawn nowhere
  // at all. The operator saw a merge node with a missing arm and no indication
  // that the arm existed.
  //
  // These fixtures are the two shapes the corpus actually contains, reproduced
  // verbatim.
  describe("coalesce correlated branch fan-in (elspeth-625e85c59b)", () => {
    function coalesceState(): CompositionState {
      return makeState({
        sources: {
          colours: {
            plugin: "csv",
            options: {},
            on_success: "colours_raw",
          },
        },
        nodes: [
          makeNode({
            id: "fan_out",
            node_type: "gate",
            plugin: null,
            input: "colours_raw",
            on_success: null,
            routes: { true: "fork", false: "fork" },
            fork_to: ["branch_a", "branch_b"],
          }),
          makeNode({
            id: "recommend_pairing",
            input: "branch_a",
            on_success: "pairing_done",
          }),
          makeNode({
            id: "get_hex",
            input: "branch_b",
            on_success: "hex_done",
          }),
          {
            id: "merge_branches",
            node_type: "coalesce",
            plugin: null,
            // Backend-compatible first-branch placeholder only. Rendering it
            // through ordinary input inference is what produced the single
            // mislabelled arm.
            input: "pairing_done",
            on_success: "final_out",
            on_error: null,
            options: {},
            branches: {
              branch_a: "pairing_done",
              branch_b: "hex_done",
            },
            policy: "require_all",
            merge: "union",
          },
        ],
        outputs: [{ name: "final_out", plugin: "csv", options: {} }],
        edges: [],
      });
    }

    function edgeIds(): string[] {
      return Array.from(document.querySelectorAll('[data-testid^="edge-"]'))
        .map((el) => el.getAttribute("data-testid") ?? "")
        .sort();
    }

    /** Rendered edge testids whose TARGET is `target`, sorted. */
    function inboundEdgeIds(target: string): string[] {
      return Array.from(
        document.querySelectorAll(`[data-edge-target="${target}"]`),
      )
        .map((el) => el.getAttribute("data-testid") ?? "")
        .sort();
    }

    it("draws every branch producer into a coalesce by alias, with no placeholder bypass", () => {
      useSessionStore.setState({ compositionState: coalesceState() });
      render(<GraphView />);

      const ids = edgeIds();
      expect(ids).toContain(
        "edge-inferred-fan-in-recommend_pairing-merge_branches-branch_a-success",
      );
      expect(ids).toContain(
        "edge-inferred-fan-in-get_hex-merge_branches-branch_b-success",
      );
      expect(
        screen.getByTestId(
          "edge-inferred-fan-in-recommend_pairing-merge_branches-branch_a-success",
        ),
      ).toHaveTextContent("branch_a");
      expect(
        screen.getByTestId(
          "edge-inferred-fan-in-get_hex-merge_branches-branch_b-success",
        ),
      ).toHaveTextContent("branch_b");

      // The placeholder must not also arrive as a generic connection edge:
      // that is the duplicate-arm regression, and it is the shape the bug
      // originally rendered ALONE, labelled "success" rather than "branch_a".
      expect(ids).not.toContain(
        "edge-inferred-conn-recommend_pairing-merge_branches-success-success",
      );
      expect(inboundEdgeIds("merge_branches")).toEqual([
        "edge-inferred-fan-in-get_hex-merge_branches-branch_b-success",
        "edge-inferred-fan-in-recommend_pairing-merge_branches-branch_a-success",
      ]);
    });

    it("draws the outbound edge of a NON-TERMINAL coalesce, which publishes under its own id", () => {
      // elspeth session 3f02c8fa. `CoalesceSettings.on_success` is OPTIONAL —
      // "Required when coalesce is terminal (no downstream transforms)". Omit
      // it and the coalesce publishes under its own NODE ID, which is exactly
      // what `_producer_resolver.published_success_connection` returns and
      // what a downstream node names in its `input`. 32 of the 59 coalesces
      // in the saved corpus are this shape — the majority, and the one the
      // fixture above does not cover, because it declares on_success.
      //
      // Registering producers from `on_success` ALONE leaves this coalesce
      // publishing nothing, so `select_fields` finds no upstream and the
      // diagram splits a working pipeline into two disconnected fragments:
      // source -> fan_out -> 2 llms -> merge (dead end), and
      // select_fields -> sink (orphan). The pipeline ran perfectly.
      const state = coalesceState();
      const merge = state.nodes.find((node) => node.id === "merge_branches")!;
      merge.on_success = null;
      state.nodes.push(
        makeNode({
          id: "select_fields",
          plugin: "field_mapper",
          input: "merge_branches",
          on_success: "final_out",
        }),
      );
      useSessionStore.setState({ compositionState: state });
      render(<GraphView />);

      expect(edgeIds()).toContain(
        "edge-inferred-conn-merge_branches-select_fields-success-success",
      );
      // ...and the graph is one connected component: the sink is fed THROUGH
      // select_fields, not by an orphaned fragment.
      expect(inboundEdgeIds("select_fields")).toEqual([
        "edge-inferred-conn-merge_branches-select_fields-success-success",
      ]);

      // This list is the diagram's accessible topology authority. Assert all
      // three fan-in-adjacent connections exactly once: the self-published
      // coalesce output plus the two alias-labelled inbound arms. A generic
      // `input` fallback would either omit the outbound or duplicate the first
      // inbound arm as an unlabelled success edge.
      const connections = within(screen.getByRole("list", {
        name: "Pipeline branch connections",
      }));
      for (const label of [
        "recommend_pairing to merge_branches: branch_a (success)",
        "get_hex to merge_branches: branch_b (success)",
        "merge_branches to select_fields: success (success)",
      ]) {
        expect(connections.getAllByText(label)).toHaveLength(1);
      }
      expect(
        connections.queryByText(
          "recommend_pairing to merge_branches: success (success)",
        ),
      ).not.toBeInTheDocument();
    });

    it("draws the outbound edge of an aggregation that omits on_success", () => {
        // Same rule as the coalesce above, and missed on the first pass here
        // AND in the Python: `AggregationSettings.on_success` is
        // `str | None = None`, and core/dag/builder.py registers
        // `agg_settings.name` when it is omitted. Excluding aggregation left
        // its consumer drawn as an orphan, exactly as a non-terminal coalesce
        // was.
      const state = coalesceState();
      const merge = state.nodes.find((node) => node.id === "merge_branches")!;
      merge.on_success = "rolled_up";
      state.nodes.push({
        id: "roll_up",
        node_type: "aggregation",
        plugin: "row_batcher",
        input: "rolled_up",
        on_success: null,
        on_error: null,
        options: {},
        condition: null,
        routes: null,
        fork_to: null,
        branches: null,
        policy: null,
        merge: null,
      } as unknown as NodeSpec);
      state.nodes.push(
        makeNode({
          id: "select_fields",
          plugin: "field_mapper",
          input: "roll_up",
          on_success: "final_out",
        }),
      );
      useSessionStore.setState({ compositionState: state });
      render(<GraphView />);

      expect(edgeIds()).toContain("edge-inferred-conn-roll_up-select_fields-success-success");
      expect(inboundEdgeIds("select_fields")).toEqual([
        "edge-inferred-conn-roll_up-select_fields-success-success",
      ]);
      const connections = within(screen.getByRole("list", {
        name: "Pipeline branch connections",
      }));
      expect(
        connections.getAllByText(
          "roll_up to select_fields: success (success)",
        ),
      ).toHaveLength(1);
    });

    it("does not invent an implicit outbound connection for a TERMINAL coalesce", () => {
      // The mirror of the rule: a declared on_success always wins, so a
      // terminal coalesce must not ALSO publish under its own id. A node
      // whose input happens to name it gets no edge, because the runtime
      // resolves no such connection either.
      const state = coalesceState();
      state.nodes.push(
        makeNode({
          id: "select_fields",
          plugin: "field_mapper",
          input: "merge_branches",
          on_success: "final_out",
        }),
      );
      useSessionStore.setState({ compositionState: state });
      render(<GraphView />);

      expect(edgeIds()).not.toContain(
        "edge-inferred-conn-merge_branches-select_fields-success-success",
      );
    });

    it("claims and relabels unlabelled explicit branch edges rather than duplicating or pruning them", () => {
      // Every one of the 20 corpus states that materialises inbound coalesce
      // edges writes them with label: null. Phase 1 must claim each as its
      // alias hint; phase 1b must then find nothing unclaimed to prune.
      const state = coalesceState();
      state.edges = [
        makeEdge({
          id: "e_a_merge",
          from_node: "recommend_pairing",
          to_node: "merge_branches",
          label: null,
        }),
        makeEdge({
          id: "e_b_merge",
          from_node: "get_hex",
          to_node: "merge_branches",
          label: null,
        }),
      ];
      useSessionStore.setState({ compositionState: state });
      render(<GraphView />);

      const inbound = inboundEdgeIds("merge_branches");
      expect(inbound).toHaveLength(2);
      const labels = inbound
        .map((id) => screen.getByTestId(id).textContent ?? "")
        .sort();
      expect(labels[0]).toContain("branch_a");
      expect(labels[1]).toContain("branch_b");
      expect(
        inbound.some((id) => id.startsWith("edge-inferred-fan-in-")),
      ).toBe(false);
    });

    it("applies the runtime's identity-mapping rule to LIST-form branches", () => {
      // elspeth-625e85c59b follow-up. `branches` is legally a LIST as well as
      // a map, and the two are NOT equivalent on the wire: the composer
      // normalises list -> identity mapping ONLY for row_union
      // (composer/state.py `_row_union_normalized_branches`), while
      // `_serialize_branches` "preserves list-vs-mapping semantics" for a
      // coalesce. So a coalesce reaches the frontend still holding a list.
      //
      // The runtime's rule for that list is not ambiguous and not ours to
      // invent: CoalesceSettings.normalize_branches (core/config.py:991-1005)
      // returns `{b: b for b in v}`. Bailing out on Array.isArray silently
      // declined that rule and reproduced the ORIGINAL defect — one arm drawn
      // from the `input` placeholder — on a composition that validates green.
      const state = coalesceState();
      const coalesce = state.nodes.find((node) => node.id === "merge_branches");
      expect(coalesce).toBeDefined();
      // Identity form: each entry names a connection AND is its own alias.
      coalesce!.branches = ["pairing_done", "hex_done"];
      coalesce!.input = "pairing_done";
      useSessionStore.setState({ compositionState: state });
      render(<GraphView />);

      expect(inboundEdgeIds("merge_branches")).toEqual([
        "edge-inferred-fan-in-get_hex-merge_branches-hex_done-success",
        "edge-inferred-fan-in-recommend_pairing-merge_branches-pairing_done-success",
      ]);
      expect(
        screen.getByTestId(
          "edge-inferred-fan-in-get_hex-merge_branches-hex_done-success",
        ),
      ).toHaveTextContent("hex_done");
    });

    it("keeps a row_union's explicit outbound edge when a fan-in node consumes it", () => {
      // Regression guard for the interaction between the two claim ledgers.
      // Phase 1 claims an explicit edge as an INBOUND branch arm and rewrites
      // it in place, keeping its id — so it stays in explicitRfEdgeIds. The
      // OUTBOUND drop loop then judges that same edge by its own ledger,
      // finds it unclaimed, and splices it. One edge, two ledgers, and the
      // inbound claim has to count.
      const state = coalesceState();
      state.nodes = [
        makeNode({ id: "p_a", input: "start", on_success: "a1" }),
        makeNode({ id: "p_b", input: "start", on_success: "b1" }),
        {
          id: "u",
          node_type: "row_union",
          plugin: null,
          input: "a1",
          on_success: "u_out",
          on_error: null,
          options: {},
          branches: { a: "a1", b: "b1" },
        },
        {
          id: "c",
          node_type: "coalesce",
          plugin: null,
          input: "u_out",
          on_success: "final_out",
          on_error: null,
          options: {},
          branches: { left: "u_out", right: "r_out" },
        },
        makeNode({ id: "p_r", input: "start", on_success: "r_out" }),
      ];
      state.edges = [
        makeEdge({ id: "e_u_c", from_node: "u", to_node: "c", label: null }),
      ];
      useSessionStore.setState({ compositionState: state });
      render(<GraphView />);

      // The row_union's arm into the coalesce must survive, labelled by the
      // alias the coalesce declares for it.
      const inbound = inboundEdgeIds("c");
      expect(inbound).toHaveLength(2);
      expect(
        inbound.some((id) => id.includes("u") && id.includes("-c")),
      ).toBe(true);
    });

    it("redraws a direct node-id producer after phase 1b prunes its stale explicit edge", () => {
      // Phase 1b's comment claimed `branches` is the ONLY route into an
      // alias-mapped fan-in node, and that leaving the pruned connection in
      // `existingConnections` is harmless because it "only ever suppresses
      // duplicates". Both were false: the direct-sink blocks push into ANY
      // node id, and after a prune the retained key suppresses a NON-
      // duplicate. Net effect — the edge is deleted and never redrawn.
      const state = coalesceState();
      state.nodes = [
        makeNode({ id: "p_a", input: "start", on_success: "a1" }),
        makeNode({ id: "p_b", input: "start", on_success: "b1" }),
        // Names the coalesce by NODE ID rather than by a connection.
        makeNode({ id: "direct", input: "start", on_success: "c" }),
        {
          id: "c",
          node_type: "coalesce",
          plugin: null,
          input: "a1",
          on_success: "final_out",
          on_error: null,
          options: {},
          branches: { a: "a1", b: "b1" },
        },
      ];
      state.edges = [
        makeEdge({ id: "e_direct_c", from_node: "direct", to_node: "c", label: null }),
      ];
      useSessionStore.setState({ compositionState: state });
      render(<GraphView />);

      const inbound = inboundEdgeIds("c");
      // Both declared arms, plus the direct reference — none silently lost.
      expect(inbound).toHaveLength(3);
      expect(inbound.some((id) => id.includes("direct"))).toBe(true);
    });

    it("drops a stale-label explicit edge into an alias-mapped coalesce", () => {
      // Phase 1b's reason to exist: `with_node` replaces a node in place and
      // never reconciles `edges`, and validation only checks that endpoints
      // resolve — never that a label names a LIVE alias. Renaming branch_b to
      // branch_c leaves a validation-VALID composition whose edge list still
      // describes the old wiring. No saved state has drifted this way yet
      // (every corpus edge is label: null, which the unlabelled fallback
      // claims), so this arm went live for coalesce with this fix and is
      // pinned here rather than inferred from the row_union cases.
      const state = coalesceState();
      const coalesce = state.nodes.find((node) => node.id === "merge_branches");
      expect(coalesce).toBeDefined();
      coalesce!.branches = {
        branch_a: "pairing_done",
        branch_c: "hex_done",
      };
      state.edges = [
        makeEdge({
          id: "e_stale",
          from_node: "get_hex",
          to_node: "merge_branches",
          label: "branch_b",
        }),
      ];
      useSessionStore.setState({ compositionState: state });
      render(<GraphView />);

      // The stale hint is gone; the live alias is drawn from authority.
      expect(edgeIds()).not.toContain("edge-e-get_hex-merge_branches-0");
      expect(inboundEdgeIds("merge_branches")).toEqual([
        "edge-inferred-fan-in-get_hex-merge_branches-branch_c-success",
        "edge-inferred-fan-in-recommend_pairing-merge_branches-branch_a-success",
      ]);
    });

    it("keeps a coalesce's explicit outbound edge when the node declares no outbound authority", () => {
      // The corpus holds `merge_branches -> tidy_columns` on a coalesce whose
      // on_success, on_error and routes are ALL null. Nothing can register an
      // authoritative outbound semantic for it, so the row_union outbound
      // rewrite — which drops every unclaimed hint whose source is a row union
      // — would erase a working connection. That rewrite is therefore
      // deliberately NOT extended to coalesce, and this test is the guard on
      // that exclusion.
      const state = coalesceState();
      const coalesce = state.nodes.find((node) => node.id === "merge_branches");
      expect(coalesce).toBeDefined();
      coalesce!.on_success = null;
      state.nodes.push(
        makeNode({ id: "tidy_columns", input: "nothing", on_success: null }),
      );
      state.edges = [
        makeEdge({
          id: "e_merge_tidy",
          from_node: "merge_branches",
          to_node: "tidy_columns",
          label: null,
        }),
      ];
      useSessionStore.setState({ compositionState: state });
      render(<GraphView />);

      expect(edgeIds()).toContain("edge-e-merge_branches-tidy_columns-0");
    });
  });

  // Regression: bug elspeth-0e2d449d82.
  // The `fitView` boolean prop on @xyflow/react v12 re-fires on every
  // `nodesInitialized` flip, which destroys the operator's pan/zoom whenever
  // the LLM mutates the DAG. The component must mount-fit imperatively via
  // `onInit` and never re-fit on topology change. This is a structural
  // contract test — jsdom cannot exercise viewport behaviour, so we pin the
  // prop shape that produces it.
  describe("viewport stability (regression elspeth-0e2d449d82)", () => {
    beforeEach(() => {
      useSessionStore.setState({
        compositionState: makeState({ nodes: [makeNode()], edges: [] }),
      });
    });

    it("does not pass `fitView` boolean prop to ReactFlow", () => {
      render(<GraphView />);
      const flow = screen.getByTestId("react-flow");
      expect(flow.dataset.fitViewProp).toBe("absent");
    });

    it("provides an onInit callback for one-shot mount fit", () => {
      render(<GraphView />);
      const flow = screen.getByTestId("react-flow");
      expect(flow.dataset.hasOnInit).toBe("true");
    });

    it("supplies fitViewOptions so the Controls fit-view button shares the same constraints", () => {
      render(<GraphView />);
      const flow = screen.getByTestId("react-flow");
      expect(flow.dataset.fitViewOptions).not.toBe("");
      const opts = JSON.parse(flow.dataset.fitViewOptions ?? "{}");
      expect(opts).toEqual({ padding: 0.15, maxZoom: 1.5, minZoom: 0.15 });
      expect(flow.dataset.minZoom).toBe("0.15");
    });

    // The test above pins the <ReactFlow> prop, which the fit-view BUTTON never
    // reads: ControlsComponent calls fitView(its own fitViewOptions prop)
    // (@xyflow/react dist/esm/index.js:4558,4571), and fitView(undefined)
    // writes undefined into the store, so fitViewport falls through to the
    // library default maxZoom 2 / padding 0.1. That is what zoomed the canvas
    // to 2.0x on every click and then disabled the zoom-in button
    // (elspeth-a8074a3a7b). The Controls prop is a SEPARATE surface and needs
    // its own assertion.
    // GraphModal renders this same component with no handler, so the control
    // that OPENS the modal must not appear inside it.
    it("adds a Fullscreen control to the canvas controls only when given a handler", async () => {
      const onFullscreen = vi.fn();
      const { unmount } = render(<GraphView onFullscreen={onFullscreen} />);
      const control = within(screen.getByTestId("react-flow-controls")).getByRole("button", { name: "Fullscreen" });
      expect(control).toHaveAttribute("title", "Fullscreen");
      expect(control.querySelector('[data-icon="maximise"]')).not.toBeNull();
      await userEvent.click(control);
      expect(onFullscreen).toHaveBeenCalledTimes(1);
      unmount();

      render(<GraphView />);
      expect(screen.queryByRole("button", { name: "Fullscreen" })).not.toBeInTheDocument();
    });

    it("gives the Controls fit-view button its own copy of the options", () => {
      render(<GraphView />);
      const controls = screen.getByTestId("react-flow-controls");
      expect(controls.dataset.fitViewOptions).not.toBe("");
      expect(JSON.parse(controls.dataset.fitViewOptions ?? "{}")).toEqual({
        padding: 0.15,
        maxZoom: 1.5,
        minZoom: 0.15,
      });
    });

    it("hands both fit-view surfaces the identical options", () => {
      render(<GraphView />);
      expect(
        screen.getByTestId("react-flow-controls").dataset.fitViewOptions,
      ).toBe(screen.getByTestId("react-flow").dataset.fitViewOptions);
    });
  });

  // Node state must never be carried in border WIDTH: the card is a fixed
  // NODE_WIDTH x NODE_HEIGHT box, so 1px -> 2px reflows its contents 1px down
  // and 1px right and the canvas appears to shiver the instant validation
  // completes (elspeth-003794d55c).
  describe("node state rings cost no layout (elspeth-003794d55c)", () => {
    const styleOf = (nodeId: string) =>
      JSON.parse(
        screen.getByTestId(`node-${nodeId}`).getAttribute("data-node-style") ??
          "null",
      );

    const validatedState = () => {
      useSessionStore.setState({
        selectedNodeId: null,
        compositionState: makeState({
          nodes: [
            makeNode({ id: "plain", input: "", on_success: null }),
            makeNode({ id: "needs_fix", input: "", on_success: null }),
            makeNode({ id: "needs_review", input: "", on_success: null }),
          ],
        }),
      } as never);
      useExecutionStore.setState({
        validationResult: {
          is_valid: false,
          checks: [],
          errors: [
            {
              component_id: "needs_fix",
              component_type: "transform",
              message: "Missing source plugin",
              suggestion: null,
            },
          ],
          warnings: [
            {
              component_id: "needs_review",
              component_type: "transform",
              message: "Review optional mapping",
              suggestion: null,
            },
          ],
        },
      } as never);
    };

    it("keeps the border 1px in the unvalidated, error and warning states", () => {
      validatedState();
      render(<GraphView />);

      // ARGOnite: the resting edge reads the node-border role (3:1 on the
      // well, design doc "Colour and boundary fixes"), not border-strong.
      expect(styleOf("plain").border).toBe(
        "1px solid var(--color-node-border)",
      );
      expect(styleOf("needs_fix").border).toBe("1px solid var(--color-error)");
      expect(styleOf("needs_review").border).toBe(
        "1px solid var(--color-warning)",
      );
    });

    it("carries the validation emphasis in a box-shadow ring instead", () => {
      validatedState();
      render(<GraphView />);

      // ARGOnite: every node card is raised on --shadow-card; the state ring
      // is the FIRST shadow layer so it paints over the soft drop shadow.
      expect(styleOf("plain").boxShadow).toBe("var(--shadow-card)");
      expect(styleOf("needs_fix").boxShadow).toBe(
        "0 0 0 1px var(--color-error), var(--shadow-card)",
      );
      expect(styleOf("needs_review").boxShadow).toBe(
        "0 0 0 1px var(--color-warning), var(--shadow-card)",
      );
    });

    it("keeps selection on the same 1px border as every other state", () => {
      useSessionStore.setState({
        selectedNodeId: "classify",
        compositionState: makeState({
          nodes: [
            makeNode({ id: "classify", input: "", on_success: null }),
            makeNode({ id: "other", input: "", on_success: null }),
          ],
        }),
      } as never);
      render(<GraphView />);

      expect(styleOf("classify").border).toBe(
        "1px solid var(--color-selected-ring)",
      );
      // ARGOnite: a solid 2px selected ring set off by a 2px gap in the well
      // colour (final review I5). Selected and valid greens are close in
      // tone, so the gap and the 4px reach, not hue, mark selection.
      expect(styleOf("classify").boxShadow).toBe(
        "0 0 0 2px var(--color-well), 0 0 0 4px var(--color-selected-ring), var(--shadow-card)",
      );
      expect(styleOf("other").boxShadow).toBe("var(--shadow-card)");
      // ARGOnite: forced colours drops the ring, so selection also carries a
      // class that themes.css turns into a Highlight outline.
      expect(screen.getByTestId("node-classify")).toHaveClass(
        "graph-node--selected",
      );
      expect(screen.getByTestId("node-other")).not.toHaveClass(
        "graph-node--selected",
      );
      expect(styleOf("classify").borderRadius).toBe("var(--radius-node)");
      // The whole point: selecting a node cannot move anything inside it, so
      // its border is byte-identical in width to its unselected neighbour's.
      expect(styleOf("classify").border.split(" ")[0]).toBe(
        styleOf("other").border.split(" ")[0],
      );
    });

    it("keeps the validation colour on a selected node's border", () => {
      // The selected green is close to the valid green, so a selected error
      // node whose border took the selection colour would read as valid.
      // Selection is the gap ring; the border goes on saying what validation
      // found.
      validatedState();
      useSessionStore.setState({ selectedNodeId: "needs_fix" } as never);
      const { unmount } = render(<GraphView />);

      expect(styleOf("needs_fix").border).toBe("1px solid var(--color-error)");
      expect(styleOf("needs_fix").boxShadow).toBe(
        "0 0 0 2px var(--color-well), 0 0 0 4px var(--color-selected-ring), var(--shadow-card)",
      );
      unmount();

      useSessionStore.setState({ selectedNodeId: "needs_review" } as never);
      render(<GraphView />);
      expect(styleOf("needs_review").border).toBe(
        "1px solid var(--color-warning)",
      );
      // The unselected sibling is back on its own 1px validation ring.
      expect(styleOf("needs_fix").boxShadow).toBe(
        "0 0 0 1px var(--color-error), var(--shadow-card)",
      );
    });
  });

  // A lowercase Latin letter standing in for the close glyph reads as text
  // rather than as an affordance, and sits at a different optical weight and
  // cap height from the nine other closes in the product. GraphModal.test.tsx
  // already names the standard (elspeth-51cbcf1664).
  describe("node config close glyph (elspeth-51cbcf1664)", () => {
    it("uses the standard × close glyph (not a lowercase 'x')", () => {
      useSessionStore.setState({
        selectedNodeId: "classify",
        compositionState: makeState({
          nodes: [makeNode({ id: "classify", input: "", on_success: null })],
        }),
      } as never);
      render(<GraphView />);

      const closeBtn = screen.getByRole("button", {
        name: /close node configuration/i,
      });
      expect(closeBtn.textContent?.trim()).toBe("×");
      expect(closeBtn.textContent).not.toContain("x");
    });
  });

  // Direction is the single most important thing this diagram states, so it
  // belongs to EVERY connector. markerEnd used to be written only inside
  // assignParallelEdgeLanes, whose lane pass short-circuits for endpoint groups
  // of fewer than 2 edges — so one branching pipeline drew directed and
  // undirected connectors side by side (elspeth-ddae27dff1).
  describe("edge direction markers (elspeth-ddae27dff1)", () => {
    // a -> b twice (a parallel-lane group) alongside a lone b -> c edge: the
    // exact mix the lane pass used to split into directed and undirected.
    const mixedLaneState = () =>
      makeState({
        nodes: [
          makeNode({ id: "a", input: "", on_success: null }),
          makeNode({ id: "b", input: "", on_success: null }),
          makeNode({ id: "c", input: "", on_success: null }),
        ],
        edges: [
          makeEdge({
            id: "e1",
            from_node: "a",
            to_node: "b",
            edge_type: "on_success",
            label: "one",
          }),
          makeEdge({
            id: "e2",
            from_node: "a",
            to_node: "b",
            edge_type: "on_error",
            label: "two",
          }),
          makeEdge({
            id: "e3",
            from_node: "b",
            to_node: "c",
            edge_type: "on_success",
            label: "solo",
          }),
        ],
      });

    const markerOf = (edge: Element) =>
      JSON.parse(edge.getAttribute("data-marker-end") ?? "null");

    it("gives an arrowhead to the lone edge as well as the lane group", () => {
      useSessionStore.setState({ compositionState: mixedLaneState() });
      const { container } = render(<GraphView />);

      const laneEdges = container.querySelectorAll(
        '[data-edge-source="a"][data-edge-target="b"]',
      );
      const loneEdges = container.querySelectorAll(
        '[data-edge-source="b"][data-edge-target="c"]',
      );
      expect(laneEdges).toHaveLength(2);
      expect(loneEdges).toHaveLength(1);

      for (const edge of [...laneEdges, ...loneEdges]) {
        expect(markerOf(edge)).toMatchObject({ type: "arrowclosed" });
      }
    });

    // Every edge here is INFERRED, and each comes from a different construction
    // site: source -> transform (conn), transform -> queue (queue-in),
    // queue -> transform (queue-out), transform -> sink on success and on
    // error (sink). None of them forms a parallel lane group, so before the fix
    // not one of them carried an arrowhead.
    it("leaves no inferred edge undirected, whichever site built it", () => {
      useSessionStore.setState({
        compositionState: makeState({
          sources: {
            source: { plugin: "text", options: {}, on_success: "raw" },
          },
          nodes: [
            makeNode({ id: "clean", input: "raw", on_success: "queued" }),
            makeNode({
              id: "queued",
              node_type: "queue",
              input: "",
              on_success: null,
            }),
            makeNode({
              id: "score",
              input: "queued",
              on_success: "results",
              on_error: "rejects",
            }),
          ],
          outputs: [
            { name: "results", plugin: "csv", options: {} },
            { name: "rejects", plugin: "csv", options: {} },
          ],
        }),
      });
      const { container } = render(<GraphView />);

      const edges = [...container.querySelectorAll("[data-marker-end]")];
      // conn + queue-in + queue-out + sink(success) + sink(error).
      expect(edges).toHaveLength(5);
      for (const edge of edges) {
        expect(markerOf(edge)).toMatchObject({ type: "arrowclosed" });
      }
    });

    it("points the arrowhead in the colour of the line it terminates", () => {
      useSessionStore.setState({ compositionState: mixedLaneState() });
      const { container } = render(<GraphView />);

      // e1 (on_success) and e2 (on_error) share endpoints, so they are the same
      // lane group: the arrowhead colour must still follow each edge's own
      // flow type, not the group's.
      const laneMarkerColors = [
        ...container.querySelectorAll(
          '[data-edge-source="a"][data-edge-target="b"]',
        ),
      ]
        .map((edge) => markerOf(edge).color)
        .sort();
      // ARGOnite: ordinary edges and their arrowheads read --color-graph-edge.
      expect(laneMarkerColors).toEqual(
        ["var(--color-error)", "var(--color-graph-edge)"].sort(),
      );

      const lone = container.querySelector(
        '[data-edge-source="b"][data-edge-target="c"]',
      );
      expect(markerOf(lone!).color).toBe("var(--color-graph-edge)");
    });
  });

  // Two floating panels on one canvas must rest on one baseline. An inline
  // bottom/right on the MiniMap does not replace .react-flow__panel's own 15px
  // margin, it STACKS on it — which put the MiniMap 23px off the canvas floor
  // against the Controls' 15px (elspeth-a7ce6e6a4c).
  describe("floating panel insets (elspeth-a7ce6e6a4c)", () => {
    beforeEach(() => {
      const nodes = Array.from({ length: 9 }, (_, i) =>
        makeNode({ id: `n${i}`, node_type: "transform", plugin: "p" }),
      );
      useSessionStore.setState({ compositionState: makeState({ nodes }) });
    });

    it("gives the MiniMap no inline inset of its own", () => {
      render(<GraphView />);
      const style = JSON.parse(
        screen.getByTestId("minimap").dataset.style ?? "null",
      );
      expect(style).not.toBeNull();
      expect(style).not.toHaveProperty("bottom");
      expect(style).not.toHaveProperty("right");
      expect(style).not.toHaveProperty("top");
      expect(style).not.toHaveProperty("left");
    });

    it("keeps the MiniMap's own dimensions, which MiniMapComponent scales by", () => {
      render(<GraphView />);
      const style = JSON.parse(
        screen.getByTestId("minimap").dataset.style ?? "null",
      );
      expect(style).toEqual({ width: 120, height: 80 });
    });
  });

  // Canvas nodes AND edges live inside the role="img" children-presentational
  // diagram wrapper: focusable, they would be invisible tab stops with no
  // usable announcement. The a11y node list and the "Pipeline branch
  // connections" list are the keyboard/AT equivalents (elspeth-437caadef3).
  describe("canvas focusability (elspeth-437caadef3)", () => {
    it("removes canvas nodes and edges from the tab order", () => {
      useSessionStore.setState({
        compositionState: makeState({ nodes: [makeNode({ id: "classify" })] }),
      });
      render(<GraphView />);
      const flow = screen.getByTestId("react-flow");
      expect(flow.dataset.nodesFocusable).toBe("false");
      expect(flow.dataset.edgesFocusable).toBe("false");
    });
  });

  describe("accessible node list (C2/C3, elspeth-ef897110dd / elspeth-d37b7217c9)", () => {
    it("exposes every component as a keyboard-operable item with type + validity", () => {
      useSessionStore.setState({
        compositionState: makeState({
          sources: { in: { plugin: "csv", on_success: "t1", options: {} } } as never,
          nodes: [
            makeNode({
              id: "classify",
              node_type: "transform",
              plugin: "llm_transform",
              input: "t1",
              on_success: "out",
            }),
          ],
          outputs: [{ name: "out", plugin: "jsonl", options: {} }] as never,
        }),
      });
      render(<GraphView />);
      const list = screen.getByRole("list", {
        name: /pipeline components in source-to-sink order/i,
      });
      const items = within(list).getAllByRole("button");
      // source + 1 transform + sink = 3 accessible entries.
      expect(items).toHaveLength(3);
      const text = items.map((b) => b.textContent ?? "");
      expect(text.some((t) => /source:.*csv/i.test(t))).toBe(true);
      expect(text.some((t) => /transform: classify \(llm_transform\)/i.test(t))).toBe(true);
      expect(text.some((t) => /sink:.*jsonl/i.test(t))).toBe(true);
      // Validity is announced, not colour-only.
      expect(text.every((t) => /valid|warning|error|not yet validated/i.test(t))).toBe(true);
    });

    it("selects a node via keyboard activation (drives the inspector path)", async () => {
      const selectNode = vi.fn();
      useSessionStore.setState({
        selectNode,
        compositionState: makeState({ nodes: [makeNode({ id: "classify" })] }),
      } as never);
      render(<GraphView />);
      const list = screen.getByRole("list", { name: /pipeline components/i });
      await userEvent.click(within(list).getByRole("button", { name: /classify/i }));
      expect(selectNode).toHaveBeenCalledWith("classify");
    });

    it("moves focus to the NodeConfigPanel when a node is selected from the keyboard list (elspeth-37f6f13132)", async () => {
      // Real selection semantics: selectNode drives selectedNodeId so the
      // panel actually opens (previous tests stub selectNode as a spy).
      useSessionStore.setState({
        selectedNodeId: null,
        selectNode: (nodeId: string | null) =>
          useSessionStore.setState({ selectedNodeId: nodeId } as never),
        compositionState: makeState({ nodes: [makeNode({ id: "classify" })] }),
      } as never);
      render(<GraphView />);
      const list = screen.getByRole("list", { name: /pipeline components/i });
      await userEvent.click(
        within(list).getByRole("button", { name: /classify/i }),
      );
      const panel = screen.getByRole("complementary", {
        name: /classify configuration/i,
      });
      expect(panel).toHaveFocus();
    });
  });

  // Truth tests (not declaration tests) for the per-node validity the a11y
  // list announces. A passing validation attributes no per-node findings, so
  // 'valid' is derived from is_valid === true — gated honestly: a failing
  // result with only unattributed (component_id: null) errors must never
  // claim per-node validity (elspeth-b5b7c5a6ad).
  describe("per-node validity announcement (elspeth-b5b7c5a6ad)", () => {
    const passingShapeState = () =>
      makeState({
        sources: { in: { plugin: "csv", on_success: "t1", options: {} } } as never,
        nodes: [
          makeNode({
            id: "classify",
            node_type: "transform",
            plugin: "llm_transform",
            input: "t1",
            on_success: "out",
          }),
        ],
        outputs: [{ name: "out", plugin: "jsonl", options: {} }] as never,
      });

    const a11yButtonText = () => {
      const list = screen.getByRole("list", {
        name: /pipeline components in source-to-sink order/i,
      });
      return within(list)
        .getAllByRole("button")
        .map((b) => b.textContent ?? "");
    };

    it("announces every component as valid on a passing result", () => {
      useSessionStore.setState({ compositionState: passingShapeState() });
      useExecutionStore.setState({
        validationResult: { is_valid: true, checks: [], errors: [], warnings: [] },
      } as never);
      render(<GraphView />);
      const text = a11yButtonText();
      expect(text).toHaveLength(3);
      expect(text.every((t) => /— passed validation\./.test(t))).toBe(true);
      expect(text.some((t) => t.includes("not yet validated"))).toBe(false);
    });

    // The graph's own summary counts components; the singular case had no
    // oracle, so "1 components" could ship unnoticed.
    it("names a one-component graph in the singular", () => {
      useSessionStore.setState({
        compositionState: makeState({
          sources: { in: { plugin: "csv", on_success: null, options: {} } } as never,
        }),
      });
      render(<GraphView />);
      expect(
        screen.getByRole("img", { name: /^Pipeline graph with 1 component \(/ }),
      ).toBeInTheDocument();
    });

    // Vocabulary parity, pinned as a relation rather than as two literals:
    // the node's passing phrase must be built from the same word the
    // validation status chip shows, so an operator cross-checking chip
    // against node never meets two names for one fact. Reworded on either
    // side without the other, this goes red.
    it("announces the passing state with the status chip's own word", () => {
      useSessionStore.setState({ compositionState: passingShapeState() });
      const passing = { is_valid: true, checks: [], errors: [], warnings: [] };
      useExecutionStore.setState({ validationResult: passing } as never);
      render(<GraphView />);
      const chip = projectValidationWorkspaceStatus(passing as never);
      expect(chip.text).toBe("Passed");
      const phrase = `— ${chip.text.toLowerCase()} validation.`;
      expect(a11yButtonText().every((t) => t.includes(phrase))).toBe(true);
    });

    // Verb-phrase parallelism across the four states: the passing arm must
    // not drift back to a bare adjective while its siblings stay verbs.
    it("keeps the passing phrase a verb phrase, not the bare adjective", () => {
      useSessionStore.setState({ compositionState: passingShapeState() });
      useExecutionStore.setState({
        validationResult: { is_valid: true, checks: [], errors: [], warnings: [] },
      } as never);
      render(<GraphView />);
      const text = a11yButtonText();
      expect(text).toHaveLength(3);
      expect(text.some((t) => /— valid\./.test(t))).toBe(false);
    });

    it("announces the warned node as warning and the rest as valid on a warnings-only pass", () => {
      useSessionStore.setState({ compositionState: passingShapeState() });
      useExecutionStore.setState({
        validationResult: {
          is_valid: true,
          checks: [],
          errors: [],
          warnings: [
            {
              component_id: "classify",
              component_type: "transform",
              message: "Review optional mapping",
              suggestion: null,
            },
          ],
        },
      } as never);
      render(<GraphView />);
      const text = a11yButtonText();
      const warned = text.filter((t) => t.includes("classify"));
      expect(warned).toHaveLength(1);
      expect(warned[0]).toMatch(/has warnings/);
      const others = text.filter((t) => !t.includes("classify"));
      expect(others).toHaveLength(2);
      expect(others.every((t) => /— passed validation\./.test(t))).toBe(true);
    });

    it("keeps every component 'not yet validated' when no validation has run", () => {
      useSessionStore.setState({ compositionState: passingShapeState() });
      // beforeEach leaves validationResult: null — the honest-unknown arm.
      render(<GraphView />);
      const text = a11yButtonText();
      expect(text).toHaveLength(3);
      expect(text.every((t) => t.includes("not yet validated"))).toBe(true);
      expect(text.some((t) => /— passed validation\./.test(t))).toBe(false);
    });

    it("never claims validity when a global (unattributed) error failed the pipeline", () => {
      useSessionStore.setState({ compositionState: passingShapeState() });
      useExecutionStore.setState({
        validationResult: {
          is_valid: false,
          checks: [],
          errors: [
            {
              component_id: null,
              component_type: null,
              message: "Pipeline is structurally incomplete",
              suggestion: null,
            },
          ],
          warnings: [],
        },
      } as never);
      render(<GraphView />);
      const text = a11yButtonText();
      expect(text).toHaveLength(3);
      expect(text.every((t) => t.includes("not yet validated"))).toBe(true);
      expect(text.some((t) => /— passed validation\./.test(t))).toBe(false);
    });
  });

  // role="img" is children-presentational: descendants are pruned from the
  // accessibility tree. It must therefore scope the diagram ONLY; the live
  // "pending #N" pill and the interactive zoom Controls (and MiniMap) are
  // siblings (WCAG 4.1.3 / 1.3.1, elspeth-37f6f13132).
  describe("role=img scoping (elspeth-37f6f13132)", () => {
    it("scopes role='img' to the diagram element with the pipeline label", () => {
      useSessionStore.setState({
        compositionState: makeState({ nodes: [makeNode({ id: "classify" })] }),
        compositionProposals: [makeProposal()],
      });
      render(<GraphView />);
      const img = screen.getByRole("img", { name: /pipeline graph with/i });
      expect(img).toHaveClass("graph-view-diagram");
      // The diagram itself lives inside the img scope.
      expect(within(img).getByTestId("react-flow")).toBeInTheDocument();
    });

    it("keeps the live pending pill and Controls OUTSIDE the img scope", () => {
      useSessionStore.setState({
        compositionState: makeState({ nodes: [makeNode({ id: "classify" })] }),
        compositionProposals: [makeProposal()],
      });
      render(<GraphView />);
      const img = screen.getByRole("img", { name: /pipeline graph with/i });
      const pill = screen.getByRole("status", { name: /pending graph proposal/i });
      const controls = screen.getByTestId("react-flow-controls");
      expect(img.contains(pill)).toBe(false);
      expect(img.contains(controls)).toBe(false);
    });

    it("keeps the MiniMap outside the img scope on large graphs", () => {
      const nodes = Array.from({ length: 9 }, (_, i) =>
        makeNode({ id: `n${i}`, node_type: "transform", plugin: "p" }),
      );
      useSessionStore.setState({ compositionState: makeState({ nodes }) });
      render(<GraphView />);
      const img = screen.getByRole("img", { name: /pipeline graph with/i });
      expect(img.contains(screen.getByTestId("minimap"))).toBe(false);
    });
  });

});

describe("measured node sizes survive node rebuilds", () => {
  // React Flow drops a controlled node's measured size and handle bounds when it
  // receives a node object without `measured`, hiding that node's edges until it
  // re-measures; the graph rebuilds every node object on validation, selection
  // and route toggles, so the edge layer blanked and redrew (0.8.15).
  function parallelPairState(): CompositionState {
    return makeState({
      sources: { source: { plugin: "csv", options: {}, on_success: "rows", on_validation_failure: "quarantine" } },
      nodes: [makeNode({ id: "step", input: "rows", on_success: "shared", on_error: "shared" })],
      outputs: [
        { name: "shared", plugin: "json", options: {}, on_write_failure: "discard" },
        { name: "quarantine", plugin: "json", options: {}, on_write_failure: "discard" },
      ],
    });
  }

  beforeEach(() => {
    resetStore(useSessionStore);
    resetStore(useExecutionStore);
    flowProbe.onNodesChange = undefined;
    flowProbe.updateNodeInternals.mockClear();
  });

  it("carries the size React Flow measured onto every rebuilt node object", async () => {
    useSessionStore.setState({ compositionState: parallelPairState() });
    const user = userEvent.setup();
    render(<GraphView />);
    expect(flowProbe.onNodesChange).toBeTypeOf("function");
    act(() => {
      flowProbe.onNodesChange!([
        { type: "dimensions", id: "step", dimensions: { width: 180, height: 64 } },
        { type: "position", id: "step", position: { x: 5, y: 5 } },
      ]);
    });
    expect(JSON.parse(screen.getByTestId("node-step").getAttribute("data-measured")!)).toEqual({ width: 180, height: 64 });
    expect(JSON.parse(screen.getByTestId("node-shared").getAttribute("data-measured")!)).toBeNull();

    await user.click(screen.getByTestId("node-step"));
    await user.click(screen.getByRole("switch", { name: "Show quarantine and discard routes" }));
    expect(JSON.parse(screen.getByTestId("node-step").getAttribute("data-measured")!)).toEqual({ width: 180, height: 64 });
  });

  it("re-reads a node's handles when its parallel handle set changes, and only then", async () => {
    useSessionStore.setState({ compositionState: parallelPairState() });
    const user = userEvent.setup();
    render(<GraphView />);
    expect(screen.getByTestId("node-step").querySelectorAll("[data-handle-id^='parallel-source-']")).toHaveLength(2);
    flowProbe.updateNodeInternals.mockClear();

    await user.click(screen.getByTestId("node-step"));
    expect(flowProbe.updateNodeInternals).not.toHaveBeenCalled();

    await user.click(screen.getByRole("switch", { name: "Show quarantine and discard routes" }));
    expect(screen.getByTestId("node-step").querySelectorAll("[data-handle-id^='parallel-source-']")).toHaveLength(0);
    expect(flowProbe.updateNodeInternals).toHaveBeenCalledWith("step");
    expect(flowProbe.updateNodeInternals).toHaveBeenCalledWith("shared");
    expect(flowProbe.updateNodeInternals).not.toHaveBeenCalledWith("source");
  });
});
