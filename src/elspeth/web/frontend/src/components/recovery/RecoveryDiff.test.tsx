import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { RecoveryDiff } from "./RecoveryDiff";
import type {
  CompositionState,
  EdgeSpec,
  NodeSpec,
} from "@/types/api";
import type { SourceSpec } from "@/types/index";
import { compositionStateAuthorityFields, fixtureOrder } from "@/test/composerFixtures";

function makeSource(overrides: Partial<SourceSpec> = {}): SourceSpec {
  return {
    plugin: "csv",
    options: { path: "input.csv" },
    on_success: "clean",
    ...overrides,
  };
}

function makeNode(id: string, overrides: Partial<NodeSpec> = {}): NodeSpec {
  return {
    id,
    node_type: "transform",
    plugin: "passthrough",
    input: "source",
    on_success: null,
    on_error: null,
    options: {},
    ...overrides,
  };
}

function makeEdge(
  id: string,
  fromNode: string,
  toNode: string,
  overrides: Partial<EdgeSpec> = {},
): EdgeSpec {
  return {
    id,
    from_node: fromNode,
    to_node: toNode,
    edge_type: "on_success",
    label: null,
    ...overrides,
  };
}

function makeState(overrides: Partial<CompositionState> = {}): CompositionState {
  return {
    id: "state-1",
    ...compositionStateAuthorityFields,
    declared_order: fixtureOrder({ sources: { source: {} }, ...overrides }),
    version: 1,
    sources: { source: makeSource() },
    nodes: [makeNode("clean")],
    edges: [],
    outputs: [],
    metadata: { name: null, description: null },
    ...overrides,
  };
}

const merge = (branches: NodeSpec["branches"]) =>
  makeNode("join", { node_type: "coalesce", plugin: null, branches });
const rowTexts = () => screen.getAllByRole("listitem").map((row) => row.textContent);

describe("RecoveryDiff order", () => {
  const first = makeSource();
  const second = makeSource({ options: { path: "second.csv" } });

  it("sorts additions consistently and leaves transforms free of branch order", () => {
    const node = makeNode("step", { branches: { a: "a", b: "b" } });
    render(<RecoveryDiff
      currentState={makeState({ sources: { first }, nodes: [node] })}
      recoveredState={makeState({ sources: { first, "a-b": first, a_b: second },
        nodes: [{ ...node, branches: { b: "b", a: "a" }, on_success: "other" }] })}
    />);
    expect(rowTexts()).toEqual(["Added sourcea-ba-b (csv)", "Added sourcea_ba_b (csv)",
      "Changed nodesteptransform passthrough -> transform passthrough"]);
  });

  it("names the old and the new order when only the order of the sources changed", () => {
    render(
      <RecoveryDiff
        currentState={makeState({ sources: { first, second } })}
        recoveredState={makeState({ sources: { second, first } })}
      />,
    );
    expect(rowTexts()).toEqual(["Order changedsourcesBefore: first, secondAfter: second, first"]);
  });

  it.each<[string, NodeSpec["branches"], NodeSpec["branches"]]>([
    ["map", { a: "a_in", b: "b_in" }, { b: "b_in", a: "a_in" }],
    ["list", ["a", "b"], ["b", "a"]],
  ])("names the old and the new order when only the branches of a merge changed places (%s)", (_kind, before, after) => {
    render(
      <RecoveryDiff
        currentState={makeState({ nodes: [merge(before)] })}
        recoveredState={makeState({ nodes: [merge(after)] })}
      />,
    );
    expect(rowTexts()).toEqual([
      "Order changedBranches of joinBefore: a, bAfter: b, a",
    ]);
  });

  it("names both order and settings when a merge policy changes with its branches", () => {
    render(<RecoveryDiff
      currentState={makeState({ nodes: [{ ...merge(["a", "b"]), policy: "require_all" }] })}
      recoveredState={makeState({ nodes: [{ ...merge(["b", "a"]), policy: "first" }] })}
    />);
    expect(rowTexts()).toEqual(["Order and settings changedBranches of joinBefore: a, bAfter: b, a"]);
  });

  it("shows no row for the same order, whatever the order of the options", () => {
    render(
      <RecoveryDiff
        currentState={makeState({
          sources: { first, second: makeSource({ options: { path: "x.csv", delimiter: ";" } }) },
          nodes: [merge({ a: "a_in", b: "b_in" })],
        })}
        recoveredState={makeState({
          sources: { first, second: makeSource({ options: { delimiter: ";", path: "x.csv" } }) },
          nodes: [merge({ a: "a_in", b: "b_in" })],
        })}
      />,
    );
    expect(screen.getByText("No changes to pipeline components or connections.")).toBeInTheDocument();
  });

  it("does not call the first sources a change of order", () => {
    render(<RecoveryDiff currentState={null} recoveredState={makeState({ nodes: [], sources: { second, first } })} />);
    expect(rowTexts()).toEqual(["Added sourcefirstfirst (csv)", "Added sourcesecondsecond (csv)"]);
  });

  it("does not call a source added at the end a change of order, but one added before the others", () => {
    const { rerender } = render(
      <RecoveryDiff
        currentState={makeState({ sources: { first } })}
        recoveredState={makeState({ sources: { first, second } })}
      />,
    );
    expect(rowTexts()).toEqual(["Added sourcesecondsecond (csv)"]);
    rerender(
      <RecoveryDiff
        currentState={makeState({ sources: { first } })}
        recoveredState={makeState({ sources: { second, first } })}
      />,
    );
    expect(rowTexts()).toEqual([
      "Added sourcesecondsecond (csv)",
      "Order changedsourcesBefore: firstAfter: second, first",
    ]);
  });
});

describe("RecoveryDiff", () => {
  it("renders added removed and changed source entries", () => {
    render(
      <RecoveryDiff
        currentState={makeState({
          sources: { source: makeSource({ plugin: "csv", options: { path: "old.csv" } }) },
        })}
        recoveredState={makeState({
          sources: { source: makeSource({ plugin: "json", options: { path: "new.json" } }) },
        })}
      />,
    );

    expect(screen.getByText("Changed source")).toBeInTheDocument();
    expect(screen.getByText("source")).toBeInTheDocument();
    expect(screen.getByText("csv")).toBeInTheDocument();
    expect(screen.getByText("json")).toBeInTheDocument();
  });

  it("exposes the summary strip as a named group (WCAG 1.3.1)", () => {
    // aria-label on a role-less div is not exposed to AT; the strip must
    // carry role="group" for the label to associate (elspeth-37293a3b7c).
    render(
      <RecoveryDiff
        currentState={makeState({ sources: {} })}
        recoveredState={makeState({ sources: { source: makeSource() } })}
      />,
    );

    expect(
      screen.getByRole("group", { name: "Recovery diff summary" }),
    ).toBeInTheDocument();
  });

  it("handles null source collections", () => {
    render(
      <RecoveryDiff
        currentState={makeState({ sources: {} })}
        recoveredState={makeState({ sources: { source: makeSource() } })}
      />,
    );

    expect(screen.getByText("Added source")).toBeInTheDocument();
    expect(screen.getByText("csv")).toBeInTheDocument();
  });

  it("renders added removed and changed nodes by id", () => {
    render(
      <RecoveryDiff
        currentState={makeState({
          nodes: [
            makeNode("clean", { plugin: "trim" }),
            makeNode("removed", { plugin: "drop" }),
          ],
        })}
        recoveredState={makeState({
          nodes: [
            makeNode("clean", { plugin: "normalize" }),
            makeNode("added", { plugin: "enrich" }),
          ],
        })}
      />,
    );

    expect(screen.getByText("Changed node")).toBeInTheDocument();
    expect(screen.getByText("clean")).toBeInTheDocument();
    expect(screen.getByText("Removed node")).toBeInTheDocument();
    expect(screen.getByText("removed")).toBeInTheDocument();
    expect(screen.getByText("Added node")).toBeInTheDocument();
    expect(screen.getByText("added")).toBeInTheDocument();
  });

  it("renders added removed and changed edges by stable edge identity", () => {
    render(
      <RecoveryDiff
        currentState={makeState({
          edges: [
            makeEdge("clean->old:on_success", "clean", "old"),
            makeEdge("clean->changed:on_success", "clean", "changed"),
          ],
        })}
        recoveredState={makeState({
          edges: [
            makeEdge("clean->changed:on_success", "clean", "changed", {
              label: "next",
            }),
            makeEdge("clean->new:on_success", "clean", "new"),
          ],
        })}
      />,
    );

    expect(screen.getByText("Changed edge")).toBeInTheDocument();
    expect(screen.getByText("clean->changed:on_success")).toBeInTheDocument();
    expect(screen.getByText("Removed edge")).toBeInTheDocument();
    expect(screen.getByText("clean->old:on_success")).toBeInTheDocument();
    expect(screen.getByText("Added edge")).toBeInTheDocument();
    expect(screen.getByText("clean->new:on_success")).toBeInTheDocument();
  });

  it("shows an empty state when current and partial match", () => {
    const state = makeState();
    render(<RecoveryDiff currentState={state} recoveredState={state} />);

    expect(screen.getByText("No changes to pipeline components or connections.")).toBeInTheDocument();
  });

  it("keeps large diffs compact until details are opened", async () => {
    const user = userEvent.setup();
    const currentState = makeState({ nodes: [] });
    const recoveredState = makeState({
      nodes: Array.from({ length: 1200 }, (_, index) =>
        makeNode(`node-${index}`, { plugin: `plugin-${index}` }),
      ),
    });

    render(
      <RecoveryDiff
        currentState={currentState}
        recoveredState={recoveredState}
      />,
    );

    expect(screen.getAllByText("1200 additions")).not.toHaveLength(0);
    expect(screen.queryByText(/plugin-1199/)).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Show 1200 additions" }));
    expect(screen.getByText(/plugin-1199/)).toBeInTheDocument();
  });
});
