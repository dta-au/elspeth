import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import {
  ArgumentFields,
  PROJECTED_TOOL_NAMES,
  TOOL_PROJECTORS,
  buildProposalDiff as projectProposal,
  ProposalChanges,
} from "./ProposalDiff";
import type { DiffEntry } from "@/components/recovery/RecoveryDiff";
import type { CompositionState } from "@/types/api";
import { compositionStateAuthorityFields, fixtureOrder } from "@/test/composerFixtures";
import { redactedArguments } from "@/test/redactedArgumentFixture";
import { isReordered } from "@/utils/declaredOrder";

function buildProposalDiff(tool: string, args: Record<string, unknown>, state: CompositionState | null) {
  return projectProposal(tool, args, state, fixtureOrder(args));
}

function makeState(overrides: Partial<CompositionState> = {}): CompositionState {
  return {
    id: "state-1",
    ...compositionStateAuthorityFields,
    declared_order: fixtureOrder({ sources: { source: {} }, ...overrides }),
    version: 3,
    sources: {
      source: {
        plugin: "csv",
        options: { path: "input.csv" },
        on_success: "rows",
        on_validation_failure: "discard",
      },
    },
    nodes: [
      {
        id: "extract",
        node_type: "transform",
        plugin: "field_mapper",
        input: "rows",
        on_success: "mapped",
        on_error: "discard",
        options: { mappings: { a: "b" } },
      },
    ],
    edges: [
      {
        id: "e1",
        from_node: "source",
        to_node: "extract",
        edge_type: "on_success",
        label: null,
      },
    ],
    outputs: [{ name: "results", plugin: "json", options: { path: "out.json" }, on_write_failure: "discard" }],
    metadata: { name: "My pipeline", description: null },
    ...overrides,
  };
}

/**
 * Entries only, for the assertions that do not care about the caveat flag.
 * `null` still means "no projection" — `entries` is always an array when a
 * projection exists, so the coalesce cannot hide an empty result.
 */
function projectEntries(
  ...args: Parameters<typeof buildProposalDiff>
): DiffEntry[] | null {
  return buildProposalDiff(...args)?.entries ?? null;
}

describe("buildProposalDiff", () => {
  it.each(["source", "orders"])("compares a replacement file with the known binding of %s", (name) => {
    const state = makeState({
      sources: { [name]: { plugin: "csv", options: { blob_ref: "current" } } },
      nodes: [], edges: [], outputs: [],
    });
    function diff(blob_id: string) {
      const spec = { plugin: "csv", blob_id };
      const roots = name === "source" ? { source: spec } : { sources: { [name]: spec } };
      return projectEntries("set_pipeline", { ...roots, nodes: [], edges: [], outputs: [] }, state);
    }
    expect(diff("current")).toEqual([]);
    expect(diff("replacement")).toMatchObject([{ kind: "changed", identity: name }]);
  });
  it("summarizes exact prompt edits without showing fragments or target text", () => {
    const diff = buildProposalDiff(
      "change_substring",
      { target: { kind: "node_option", node_id: "classifier", option: "prompt_template" }, edits: [{ old: "<text length=7>", replacement: "<text length=8>" }] },
      makeState(),
    );
    expect(diff?.entries).toHaveLength(1);
    expect(JSON.stringify(diff?.entries)).not.toContain("<text length");
    expect(diff?.entries[0].afterSummary).toContain("1 exact edit");
  });
  it("uses the generic proposal view for unrecognized substring targets", () => {
    const edits = [{ old: "<inline-blob:1-bytes>", replacement: "<inline-blob:1-bytes>" }];
    expect(buildProposalDiff("change_substring", { target: { kind: "blob", blob_id: "old-file" }, edits }, makeState())).toBeNull();
    expect(buildProposalDiff("change_substring", { target: { kind: "unknown", node_id: "classifier" }, edits }, makeState())).toBeNull();
  });
  it.each([
    ["set_pipeline", { source: { plugin: "csv" }, nodes: [], edges: [], outputs: [] }, "pipeline"],
    ["set_source", { plugin: "csv" }, "component"],
    ["set_output", { sink_name: "results", plugin: "json" }, "component"],
    ["upsert_node", { id: "extract", node_type: "transform" }, "component"],
    ["upsert_edge", { id: "e1", from_node: "source", to_node: "extract", edge_type: "on_success" }, "component"],
    ["clear_source", {}, null],
    ["remove_node", { id: "extract" }, null],
    ["remove_edge", { id: "e1" }, null],
    ["remove_output", { sink_name: "results" }, null],
    ["set_metadata", { patch: "<metadata-patch:empty>" }, null],
  ] as const)("records the replacement scope for %s", (tool, args, scope) => {
    const diff = buildProposalDiff(tool, args, makeState());
    expect(diff).not.toBeNull();
    expect(diff?.replacementScope).toBe(scope);
  });

  it("returns null with no current state — no honest before side exists", () => {
    expect(projectEntries("upsert_node", { id: "x", node_type: "transform" }, null)).toBeNull();
  });

  it.each([false, true])("compares producer-supplied null without inventing omitted values (null=%s)", (explicitNull) => {
    // The same populated current state faces paired real producer payloads;
    // omitted optional keys must not become fabricated null comparisons.
    const base = makeState();
    const current = makeState({
      sources: { source: { ...base.sources.source, description: "Current source" } },
      nodes: base.nodes.map((node) => ({ ...node, timeout_seconds: 45 })),
      outputs: base.outputs.map((output) => ({ ...output, description: "Current output" })),
    });
    const diff = buildProposalDiff(
      "set_pipeline",
      redactedArguments(explicitNull ? "set_pipeline_presence_null" : "set_pipeline_presence_omitted"),
      current,
    );
    expect(diff?.entries.map(({ kind, section }) => ({ kind, section }))).toEqual(
      explicitNull ? [
        { kind: "changed", section: "source" },
        { kind: "changed", section: "node" },
        { kind: "changed", section: "output" },
      ] : [],
    );
    render(<ProposalChanges diff={diff!} />);
    expect(screen.getByTestId("proposal-diff-replacement-caveat")).toBeInTheDocument();
    expect(screen.getByTestId("proposal-diff-caveat")).toBeInTheDocument();
    if (!explicitNull) {
      expect(screen.getByText("No difference in the supplied arguments this view can compare.")).toBeInTheDocument();
    }
  });

  it("discloses replacement even when the producer summarized empty options", () => {
    const base = makeState();
    const diff = buildProposalDiff(
      "set_pipeline",
      redactedArguments("set_pipeline_empty_options_replaying_current_state"),
      makeState({
        sources: { source: { ...base.sources.source, options: {} } },
        nodes: base.nodes.map((node) => ({ ...node, options: {} })),
        outputs: base.outputs.map((output) => ({ ...output, options: {} })),
      }),
    );
    expect(diff?.entries).toEqual([]);
    render(<ProposalChanges diff={diff!} />);
    expect(screen.getByText("No difference in the supplied arguments this view can compare.")).toBeInTheDocument();
    expect(screen.getByTestId("proposal-diff-replacement-caveat")).toBeInTheDocument();
    // Empty options still arrive as a summary, so the existing ledger stays
    // authoritative; the replacement notice is independent of that fact.
    expect(screen.getByTestId("proposal-diff-caveat")).toBeInTheDocument();
  });

  it("returns null for tools with no state-fragment projection", () => {
    expect(projectEntries("save_session", { name: "s" }, makeState())).toBeNull();
    expect(projectEntries("create_blob", { filename: "f" }, makeState())).toBeNull();
  });

  it("projects upsert_node on an existing id as a changed node", () => {
    const entries = projectEntries(
      "upsert_node",
      { id: "extract", node_type: "transform", plugin: "html_extract", input: "rows" },
      makeState(),
    );
    expect(entries).toEqual([
      expect.objectContaining({
        kind: "changed",
        section: "node",
        identity: "extract",
        beforeSummary: "transform field_mapper",
        afterSummary: "transform html_extract",
      }),
    ]);
  });

  it("projects a routing-only upsert_node as the stored node with only its routes changed", () => {
    const state = makeState();
    const stored = state.nodes[0];
    // The producer's redacted payload (scripts/cicd/bootstrap_proposal_diff_fixture.py).
    const entries = projectEntries("upsert_node", redactedArguments("upsert_node_routing_only"), state);
    expect(entries).toEqual([
      {
        kind: "changed",
        section: "node",
        identity: "extract",
        before: stored,
        after: { ...stored, on_error: "results" },
        beforeSummary: "transform field_mapper",
        afterSummary: "transform field_mapper",
      },
    ]);
    // Control: the same arguments without the flag read as a replacement that drops the plugin.
    const replacing = projectEntries(
      "upsert_node",
      { id: "extract", node_type: "transform", input: "rows", on_error: "results" },
      state,
    );
    expect(replacing?.[0].afterSummary).not.toBe("transform field_mapper");
    expect(
      projectEntries("upsert_node", { id: "ghost", node_type: "transform", input: "rows", routing_only: true }, state),
    ).toBeNull();
  });

  it("projects upsert_node on a new id as an added node", () => {
    const entries = projectEntries(
      "upsert_node",
      { id: "score", node_type: "transform", plugin: "llm_judge", input: "mapped" },
      makeState(),
    );
    expect(entries).toEqual([
      expect.objectContaining({
        kind: "added",
        section: "node",
        identity: "score",
        afterSummary: "transform llm_judge",
      }),
    ]);
  });

  it("projects remove_node against the current fragment", () => {
    const entries = projectEntries("remove_node", { id: "extract" }, makeState());
    expect(entries).toEqual([
      expect.objectContaining({
        kind: "removed",
        section: "node",
        identity: "extract",
        beforeSummary: "transform field_mapper",
      }),
    ]);
  });

  it("projects set_source over the existing source as changed", () => {
    const entries = projectEntries(
      "set_source",
      { plugin: "json", on_success: "rows", options: {}, on_validation_failure: "discard" },
      makeState(),
    );
    expect(entries).toEqual([
      expect.objectContaining({
        kind: "changed",
        section: "source",
        identity: "source",
        beforeSummary: "csv",
        afterSummary: "json",
      }),
    ]);
  });

  it("projects set_output and remove_output by sink name", () => {
    const setEntries = projectEntries(
      "set_output",
      { sink_name: "errors", plugin: "csv", options: {} },
      makeState(),
    );
    expect(setEntries).toEqual([
      expect.objectContaining({ kind: "added", section: "output", identity: "errors" }),
    ]);

    const removeEntries = projectEntries(
      "remove_output",
      { sink_name: "results" },
      makeState(),
    );
    expect(removeEntries).toEqual([
      expect.objectContaining({
        kind: "removed",
        section: "output",
        identity: "results",
        beforeSummary: "results (json)",
      }),
    ]);
  });

  // ---------------------------------------------------------------------
  // patch_*_options and set_metadata.
  //
  // Every case below feeds `redactedArguments(...)` — the payload the Python
  // redactor really produced, read from the committed fixture. These arms
  // previously had tests that hand-built `patch` as a plain object and all
  // four passed while the arms were DEAD on the live path (elspeth-b1c14dd3c2):
  // the producer ships a summary string, so `asRecord` returned null and every
  // projection bailed. Do not "simplify" these back to inline objects — an
  // input the producer cannot emit certifies nothing about the producer.
  // ---------------------------------------------------------------------

  it("projects patch_node_options as one row: real current options vs the patch's measured size", () => {
    const entries = projectEntries(
      "patch_node_options",
      redactedArguments("patch_node_options_mixed_shapes"),
      makeState(),
    );

    // The patch carried four entries (a mapping, a sequence, a scalar and a
    // null). Per-key rows are impossible — the summary names no keys — so the
    // row states the size of the patch and nothing it cannot know.
    expect(entries).toEqual([
      expect.objectContaining({
        kind: "changed",
        section: "option",
        identity: "extract.options",
        beforeSummary: "1 option set",
        afterSummary: "patch of 4 entries, keys and values redacted",
      }),
    ]);
  });

  it("projects patch_source_options and patch_output_options through the same row", () => {
    expect(
      projectEntries(
        "patch_source_options",
        redactedArguments("patch_source_options_two_scalars"),
        makeState(),
      ),
    ).toEqual([
      expect.objectContaining({
        section: "option",
        identity: "source.options",
        beforeSummary: "1 option set",
        afterSummary: "patch of 2 entries, keys and values redacted",
      }),
    ]);

    expect(
      projectEntries(
        "patch_output_options",
        redactedArguments("patch_output_options_one_scalar"),
        makeState(),
      ),
    ).toEqual([
      expect.objectContaining({
        section: "option",
        identity: "results.options",
        afterSummary: "patch of 1 entry, keys and values redacted",
      }),
    ]);
  });

  it("returns an empty projection (not null) for an empty patch, which merges to a no-op", () => {
    expect(
      projectEntries(
        "patch_node_options",
        redactedArguments("patch_node_options_empty_patch"),
        makeState(),
      ),
    ).toEqual([]);
  });

  it("returns null for a patch summary whose root is not a mapping (defensive)", () => {
    // DEFENSIVE, not live-path: the patch_*_options argument models require a
    // dict, so pydantic rejects a non-mapping patch before redaction runs and
    // no proposal is created. The guard exists so that if a future producer
    // change ever routes a sequence or scalar payload through this argument,
    // it renders nothing rather than "patch of 2 entries" — a count that would
    // describe a list's elements as if they were option keys. Without this
    // test the guard is a mutation survivor: deleting the rootShape clause
    // keeps the whole suite green.
    const sequenceRootPatch = JSON.stringify({
      _option_shape: "sequence",
      entry_count: 2,
      value_shape_counts: { mapping: 0, scalar: 2, sequence: 0, set: 0 },
    });

    expect(
      projectEntries(
        "patch_node_options",
        { node_id: "extract", patch: sequenceRootPatch },
        makeState(),
      ),
    ).toBeNull();
  });

  it("returns null when a patch targets a node missing from the current state", () => {
    expect(
      projectEntries(
        "patch_node_options",
        redactedArguments("patch_node_options_missing_node"),
        makeState(),
      ),
    ).toBeNull();
  });

  it("projects set_metadata per named key, claiming only that the field is written", () => {
    const entries = projectEntries(
      "set_metadata",
      redactedArguments("set_metadata_name_and_description"),
      makeState(),
    );

    // "changed", not "added", even for the unset description: the sentinel
    // names the key but not the value, and a patch that clears a field to
    // null is indistinguishable from one that sets it. For the same reason
    // the row says the field is WRITTEN rather than promising a new value
    // sits behind the redaction.
    expect(entries).toEqual([
      expect.objectContaining({
        kind: "changed",
        section: "metadata",
        identity: "description",
        beforeSummary: "(not set)",
        afterSummary: "written, value redacted",
      }),
      expect.objectContaining({
        kind: "changed",
        section: "metadata",
        identity: "name",
        beforeSummary: '"My pipeline"',
        afterSummary: "written, value redacted",
      }),
    ]);
  });

  it("surfaces a metadata patch's unrecognised field instead of dropping it", () => {
    const entries = projectEntries(
      "set_metadata",
      redactedArguments("set_metadata_unknown_key"),
      makeState(),
    );

    // This is an approval surface: an operator must not be shown a partial
    // account of what they are approving. The field cannot be named because
    // the producer collapses every unrecognised key to one token — and for
    // the same reason the row must stay CARDINALITY-NEUTRAL: that one token
    // is emitted for a three-unknown-key patch exactly as for a one-key one,
    // so "(unrecognised field)" would claim a count the payload cannot carry.
    expect(entries).toEqual([
      expect.objectContaining({ section: "metadata", identity: "name" }),
      expect.objectContaining({
        section: "metadata",
        identity: "(one or more unrecognised fields)",
        afterSummary: "written, names and values redacted",
      }),
    ]);
  });

  it("renders the unrecognised-field row alone when it is the patch's only key", () => {
    // Producible: a patch whose every key is outside {name, description}
    // collapses to the bare `unknown` token, so there is no named key to
    // pair it with. The proposal must not render as empty — it writes
    // something, and the operator is being asked to approve it.
    const entries = projectEntries(
      "set_metadata",
      redactedArguments("set_metadata_only_unknown_key"),
      makeState(),
    );

    expect(entries).toEqual([
      expect.objectContaining({
        kind: "changed",
        section: "metadata",
        identity: "(one or more unrecognised fields)",
      }),
    ]);
  });

  it("returns null when set_metadata carries no patch argument at all", () => {
    // `patch` is ABSENT from this redacted payload, not summarised — a third
    // state beside "mapping" and "summary string". No projection is derivable,
    // so the caller falls back to the argument fields rather than rendering an
    // empty diff that would read as "changes nothing".
    expect(
      projectEntries(
        "set_metadata",
        redactedArguments("set_metadata_no_arguments"),
        makeState(),
      ),
    ).toBeNull();
  });

  it("separates an empty metadata patch from an unreadable one", () => {
    // empty → the projection ran and found nothing to report.
    expect(
      projectEntries("set_metadata", redactedArguments("set_metadata_empty"), makeState()),
    ).toEqual([]);
    // invalid → no honest projection; ToolCallCard falls back to the raw
    // argument fields. "No projection" is not "no change".
    expect(
      projectEntries("set_metadata", redactedArguments("set_metadata_invalid"), makeState()),
    ).toBeNull();
  });

  it("reports nothing when set_pipeline replays the current state verbatim", () => {
    // The live-shape regression for the spurious-"Changed" defect. The
    // redactor summarises every `options` mapping into a string, which can
    // never equal the unredacted mapping in state — before providedKeysDiffer
    // learned to skip those, this proposal reported source, node AND output
    // as changed while proposing no change at all.
    const entries = projectEntries(
      "set_pipeline",
      redactedArguments("set_pipeline_replaying_current_state"),
      makeState(),
    );

    expect(entries).toEqual([]);
  });

  it("keeps the identity-bearing arms working on the real redacted payload", () => {
    // upsert_node's projection reads id / node_type / plugin, which survive
    // redaction while `options` does not. Pinned on the live payload so a
    // future redaction change that starts summarising them fails here rather
    // than silently emptying the proposal card.
    const entries = projectEntries(
      "upsert_node",
      redactedArguments("upsert_node_with_options"),
      makeState(),
    );

    expect(entries).toEqual([
      expect.objectContaining({
        kind: "changed",
        section: "node",
        identity: "extract",
        beforeSummary: "transform field_mapper",
        afterSummary: "transform html_extract",
      }),
    ]);
  });

  it("projects set_pipeline as added/removed/changed rows across collections", () => {
    // SYNTHETIC payload, deliberately: this exercises the collection-matching
    // logic (added / removed / changed / identity alignment) across a spread
    // of differences that one recorded proposal does not contain. The
    // identity keys it feeds — id, plugin, sink_name, edge endpoints — are
    // the ones that DO survive redaction unchanged, which the live-shape
    // tests above pin. Do not add option or metadata assertions here; those
    // arrive summarised and belong on a fixture-driven test.
    const entries = projectEntries(
      "set_pipeline",
      {
        source: { plugin: "json", on_success: "rows" },
        nodes: [
          // extract kept but plugin changed
          { id: "extract", node_type: "transform", plugin: "html_extract", input: "rows" },
          // score added
          { id: "score", node_type: "transform", plugin: "llm_judge", input: "mapped" },
        ],
        edges: [
          { id: "e1", from_node: "source", to_node: "extract", edge_type: "on_success" },
        ],
        outputs: [
          // results dropped, errors added
          { sink_name: "errors", plugin: "csv", options: {} },
        ],
      },
      makeState(),
    );

    expect(entries).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ kind: "changed", section: "source", identity: "source" }),
        expect.objectContaining({ kind: "changed", section: "node", identity: "extract" }),
        expect.objectContaining({ kind: "added", section: "node", identity: "score" }),
        expect.objectContaining({ kind: "added", section: "output", identity: "errors" }),
        expect.objectContaining({ kind: "removed", section: "output", identity: "results" }),
      ]),
    );
    // e1's provided keys match the current edge — must NOT be flagged.
    expect(entries?.some((entry) => entry.section === "edge")).toBe(false);
  });

  it("reports that option values were never compared, so an empty result cannot claim 'no difference'", () => {
    // The redacted set_pipeline payload carries `options` as a shape summary
    // on the source, the node AND the output. Those three keys are skipped,
    // not compared — a set_pipeline whose ONLY change is plugin options is
    // byte-identical on the wire to one that changes nothing, so an empty
    // result here means "nothing comparable differs", never "nothing differs".
    const diff = buildProposalDiff(
      "set_pipeline",
      redactedArguments("set_pipeline_replaying_current_state"),
      makeState(),
    );

    expect(diff).not.toBeNull();
    expect(diff?.entries).toEqual([]);
    expect(diff?.optionValuesNotCompared).toBe(true);
  });

  it("records the skip even when a differing key comes BEFORE options on the wire", () => {
    // The ledger must not depend on iteration order. providedKeysDiffer stops
    // at the first differing key, and on the wire `plugin` precedes `options`
    // (index 0 vs 2 on a source, 1 vs 2 on an output), so a changed plugin
    // short-circuits before `options` is ever examined. This payload has no
    // nodes on purpose: a node carries `options` at index 1, immediately after
    // `id`, so any overlapping node would record the skip and mask the bug.
    //
    // Driven from the fixture, which now preserves the producer's key ORDER —
    // sorted, `options` would precede `plugin` and this path would never run.
    const diff = buildProposalDiff(
      "set_pipeline",
      redactedArguments("set_pipeline_plugin_changed_no_nodes"),
      makeState({ nodes: [], edges: [] }),
    );

    // Rows ARE produced, so this is the rows-present caveat path: without the
    // ledger write the card would show a partial diff with no caveat at all.
    expect(diff?.entries.length).toBeGreaterThan(0);
    expect(diff?.optionValuesNotCompared).toBe(true);
  });

  it("CONTROL: the same shape with matching keys still records the skip", () => {
    // Pairs with the test above. Here no key differs, so the comparison runs
    // to the end either way — which is exactly why this case stayed green
    // while the G2 shape was broken, and why it cannot stand alone as
    // evidence that the ledger works.
    const diff = buildProposalDiff(
      "set_pipeline",
      redactedArguments("set_pipeline_replaying_current_state"),
      makeState(),
    );

    expect(diff?.entries).toEqual([]);
    expect(diff?.optionValuesNotCompared).toBe(true);
  });

  it("RENDERS the caveat for a payload whose differing key precedes options", () => {
    // The ledger flag is an internal; what protects the operator is the
    // rendered note. A ledger that silently under-reports produces the same
    // false affirmative one indirection later, so this asserts the caveat is
    // actually on screen BESIDE the rows — not merely that a boolean is true.
    const diff = buildProposalDiff(
      "set_pipeline",
      redactedArguments("set_pipeline_plugin_changed_no_nodes"),
      makeState({ nodes: [], edges: [] }),
    );
    render(<ProposalChanges diff={diff!} />);

    expect(screen.getAllByText(/^Changed /).length).toBeGreaterThan(0);
    expect(screen.getByTestId("proposal-diff-caveat")).toHaveTextContent(
      "Option values are not compared, so a change to them would not appear here.",
    );
    expect(screen.getByTestId("proposal-diff-replacement-caveat")).toHaveTextContent(
      "when the pipeline is replaced.",
    );
  });

  it("does not raise the caveat for a projection that compared everything it was given", () => {
    // upsert_node's arm never calls providedKeysDiffer, so nothing is skipped
    // — the flag must not be set merely because the payload CONTAINS a
    // redacted summary. This is what keeps the honest empty-state sentence
    // reachable.
    const diff = buildProposalDiff(
      "upsert_node",
      redactedArguments("upsert_node_with_options"),
      makeState(),
    );

    expect(diff?.optionValuesNotCompared).toBe(false);
  });
});

describe("the declared order in a proposal", () => {
  const source = (plugin = "csv") => ({
    plugin, options: {}, on_success: "rows", on_validation_failure: "discard" as const,
  });
  const merge = (branches: Record<string, string> | string[]) => ({
    id: "join", node_type: "coalesce" as const, plugin: null, input: "", on_success: "out", on_error: null, options: {}, branches,
  });
  const map = { a: "a_in", b: "b_in" };
  const mapReversed = { b: "b_in", a: "a_in" };
  const rows = (args: Record<string, unknown>, state: CompositionState, tool = "set_pipeline") =>
    projectEntries(tool, args, state)?.map((entry) =>
      [entry.kind, entry.section, entry.identity, entry.orderChange?.before.join(", ") ?? entry.beforeSummary,
        entry.orderChange?.after.join(", ") ?? entry.afterSummary].join(" | "));
  const same = { nodes: [], edges: [], outputs: [] };

  it("uses distinct names and Python code point order", () => {
    expect(isReordered(["a", "b"], ["a", "b", "a"])).toBe(false);
    expect(isReordered(["a"], ["a", "\uE000", "\u{10000}"])).toBe(false);
  });

  it("orders additions by the same rule as the order check", () => {
    expect(rows({ ...same, sources: { first: source(), "a-b": source(), a_b: source() } },
      makeState({ ...same, sources: { first: source() } }))).toEqual([
      "added | source | a-b |  | a-b (csv)",
      "added | source | a_b |  | a_b (csv)",
    ]);
  });

  it("does not describe branch order on a transform", () => {
    const node = { ...merge(map), node_type: "transform" as const, plugin: "passthrough" };
    const state = makeState({ ...same, nodes: [node], sources: {} });
    const edit = { ...node, branches: mapReversed, on_success: "other" };
    const expected = ["changed | node | join | transform passthrough | transform passthrough"];
    expect(rows({ ...same, nodes: [edit], sources: {} }, state)).toEqual(expected);
    expect(rows(edit, state, "upsert_node")).toEqual(expected);
  });

  it("names the old and the new order when only the order of the sources changes", () => {
    const state = makeState({ ...same, sources: { first: source(), second: source() } });
    expect(rows({ ...same, sources: { second: source(), first: source() } }, state)).toEqual([
      "changed | source order | sources | first, second | second, first",
    ]);
  });

  it.each([
    ["map", map, mapReversed],
    ["list", ["a", "b"], ["b", "a"]],
  ])("names the old and the new order when only the branches of a merge change places (%s)", (_kind, before, after) => {
    const row = "changed | node | join | a, b | b, a";
    const state = makeState({ ...same, sources: { source: source() }, nodes: [merge(before)] });
    expect(rows({ ...same, sources: { source: source() }, nodes: [merge(after)] }, state)).toEqual([row]);
    expect(rows(merge(after), state, "upsert_node")).toEqual([row]);
  });

  it.each(["upsert_node", "set_pipeline"])("shows a changed policy alongside the new order in %s", (tool) => {
    const state = makeState({ ...same, sources: {}, nodes: [{ ...merge(map), policy: "require_all" }] });
    const edit = { ...merge(mapReversed), policy: "first" };
    const args = tool === "set_pipeline" ? { ...same, sources: {}, nodes: [edit] } : edit;
    const diff = buildProposalDiff(tool, args, state);
    render(<ProposalChanges diff={diff!} />);
    expect(screen.getByText("Order and settings changed")).toBeVisible();
    expect(screen.getByText("Before: a, b")).toBeVisible();
    expect(screen.getByText("After: b, a")).toBeVisible();
  });

  it("shows no row for the same order", () => {
    const parts = { ...same, sources: { first: source(), second: source() }, nodes: [merge(map)] };
    expect(rows(parts, makeState(parts))).toEqual([]);
  });

  it("does not show an order that the added and removed names already tell", () => {
    const state = makeState({ ...same, sources: { first: source(), second: source() } });
    expect(rows({ ...same, sources: { first: source(), third: source() } }, state)).toEqual([
      "removed | source | second | second (csv) | ",
      "added | source | third |  | third (csv)",
    ]);
    expect(rows({ ...same, sources: { second: source(), added: source(), first: source() } }, state)).toEqual([
      "added | source | added |  | added (csv)",
      "changed | source order | sources | first, second | second, added, first",
    ]);
  });

  it("shows the order of several added names only when it is not the one of the names", () => {
    const state = makeState({ ...same, sources: { first: source() } });
    const orderRows = (...names: string[]) =>
      rows({ ...same, sources: Object.fromEntries(names.map((name) => [name, source()])) }, state)
        ?.filter((row) => row.includes("source order"));
    expect(orderRows("first", "a", "b")).toEqual([]);
    expect(orderRows("first", "b", "a")).toEqual(["changed | source order | sources | first | first, b, a"]);
  });

  it("does not call the first sources and the first branches a change of order", () => {
    const state = makeState({ ...same, sources: {}, nodes: [merge([])] });
    expect(rows({ ...same, sources: { b: source(), a: source() }, nodes: [merge(["b", "a"])] }, state)).toEqual([
      "added | source | a |  | a (csv)",
      "added | source | b |  | b (csv)",
      "changed | node | join | coalesce no plugin | coalesce no plugin",
    ]);
  });

  it("keeps another change of a node free of an order that did not change", () => {
    const state = makeState({ ...same, sources: { source: source() }, nodes: [merge(map)] });
    const changed = { ...merge(map), on_success: "elsewhere" };
    expect(rows({ ...same, sources: { source: source() }, nodes: [changed] }, state)).toEqual([
      "changed | node | join | coalesce no plugin | coalesce no plugin",
    ]);
  });
});

describe("ProposalChanges", () => {
  it.each([false, true])("discloses empty pipeline replacement with options skipped=%s", (skipped) => {
    render(<ProposalChanges diff={{ entries: [], optionValuesNotCompared: skipped, replacementScope: "pipeline" }} />);
    expect(screen.getByText("No difference in the supplied arguments this view can compare.")).toBeInTheDocument();
    expect(screen.getByTestId("proposal-diff-replacement-caveat")).toHaveTextContent(
      "This view compares supplied arguments. Omitted settings may be reset to defaults when the pipeline is replaced.",
    );
    expect(screen.queryByTestId("proposal-diff-caveat") !== null).toBe(skipped);
  });

  it("discloses component replacement beside rows without an option caveat", () => {
    const diff = buildProposalDiff("set_source", { plugin: "json" }, makeState());
    render(<ProposalChanges diff={diff!} />);
    expect(screen.getByText("Changed source")).toBeInTheDocument();
    expect(screen.getByTestId("proposal-diff-replacement-caveat")).toHaveTextContent(
      "This view compares supplied arguments. Omitted settings may be reset to defaults when the component is replaced.",
    );
    expect(screen.queryByTestId("proposal-diff-caveat")).not.toBeInTheDocument();
  });

  it("does not disclose replacement for a genuine option patch", () => {
    const diff = buildProposalDiff("patch_node_options", redactedArguments("patch_node_options_one_mapping"), makeState());
    render(<ProposalChanges diff={diff!} />);
    expect(diff?.replacementScope).toBeNull();
    expect(screen.getByText("Writes option")).toBeInTheDocument();
    expect(screen.queryByTestId("proposal-diff-replacement-caveat")).not.toBeInTheDocument();
  });

  it("renders diff rows through the shared recovery-diff row rendering", () => {
    const entries = projectEntries(
      "upsert_node",
      { id: "extract", node_type: "transform", plugin: "html_extract", input: "rows" },
      makeState(),
    );
    render(
      <ProposalChanges diff={{ entries: entries ?? [], optionValuesNotCompared: false, replacementScope: "component" }} />,
    );

    expect(screen.getByText("Proposed changes")).toBeInTheDocument();
    expect(screen.getByText("Changed node")).toBeInTheDocument();
    expect(screen.getByText("extract")).toBeInTheDocument();
    expect(screen.getByText("transform field_mapper")).toBeInTheDocument();
    expect(screen.getByText("transform html_extract")).toBeInTheDocument();
  });

  it("says so plainly when the projection finds no difference", () => {
    render(<ProposalChanges diff={{ entries: [], optionValuesNotCompared: false, replacementScope: null }} />);
    expect(
      screen.getByText("No difference from the current pipeline."),
    ).toBeInTheDocument();
  });

  it("never claims 'no difference' when option values were not compared", () => {
    // The same empty list, a different fact about it. Claiming "No difference
    // from the current pipeline." here would be an affirmative false statement
    // on a human approval gate — worse than the false "Changed" rows it
    // replaced, because it positively asserts safety.
    render(<ProposalChanges diff={{ entries: [], optionValuesNotCompared: true, replacementScope: null }} />);

    expect(
      screen.queryByText("No difference from the current pipeline."),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText("No difference in what this view can compare."),
    ).toBeInTheDocument();
    expect(screen.getByTestId("proposal-diff-caveat")).toBeInTheDocument();
  });

  it("carries the caveat when rows ARE present, because the list is not exhaustive either", () => {
    // A reviewer who sees rows reasonably infers that is the complete set and
    // approves. Option values were never compared, so there may be
    // differences this list cannot show — the same over-claim of completeness
    // as the empty state, on the same gate, so it gets the same correction.
    render(
      <ProposalChanges
        diff={{
          entries: [
            {
              kind: "changed",
              section: "node",
              identity: "extract",
              before: undefined,
              after: undefined,
              beforeSummary: "transform field_mapper",
              afterSummary: "transform html_extract",
            },
          ],
          optionValuesNotCompared: true,
          replacementScope: "pipeline",
        }}
      />,
    );

    expect(screen.getByText("Changed node")).toBeInTheDocument();
    expect(screen.getByTestId("proposal-diff-caveat")).toHaveTextContent(
      "Option values are not compared, so a change to them would not appear here.",
    );
    // The rows render normally; the caveat qualifies the list, it does not
    // replace it, and the empty-state sentence must not appear beside rows.
    expect(
      screen.queryByText("No difference from the current pipeline."),
    ).not.toBeInTheDocument();
  });

  it("shows no caveat when the projection compared everything it was given", () => {
    // Gated on the ledger, not on a constant: a future change that stops
    // skipping removes the note automatically rather than stranding a caveat
    // that is no longer true.
    render(
      <ProposalChanges
        diff={{
          entries: [
            {
              kind: "changed",
              section: "node",
              identity: "extract",
              before: undefined,
              after: undefined,
              beforeSummary: "a",
              afterSummary: "b",
            },
          ],
          optionValuesNotCompared: false,
          replacementScope: null,
        }}
      />,
    );

    expect(screen.queryByTestId("proposal-diff-caveat")).not.toBeInTheDocument();
  });

  it("labels redaction-limited rows 'Writes', not 'Changed'", () => {
    // "Changed option" asserts a delta this projection cannot measure: a patch
    // setting an option to the value it already holds is byte-identical, on
    // the wire, to one that changes it. The pre-redaction code could suppress
    // that no-op; this code cannot, so the label must not imply it did.
    const optionDiff = buildProposalDiff(
      "patch_node_options",
      redactedArguments("patch_node_options_one_mapping"),
      makeState(),
    );
    const { unmount } = render(<ProposalChanges diff={optionDiff!} />);

    expect(screen.getByText("Writes option")).toBeInTheDocument();
    expect(screen.queryByText("Changed option")).not.toBeInTheDocument();
    unmount();

    const metadataDiff = buildProposalDiff(
      "set_metadata",
      redactedArguments("set_metadata_name_only"),
      makeState(),
    );
    render(<ProposalChanges diff={metadataDiff!} />);

    expect(screen.getByText("Writes metadata")).toBeInTheDocument();
    expect(screen.queryByText("Changed metadata")).not.toBeInTheDocument();
  });

  it("keeps the kind-derived label on rows built from values it can actually see", () => {
    // The override is scoped to the two redaction-limited sections. A node row
    // is compared against unredacted state, so "Changed node" is a measured
    // claim and must survive.
    const diff = buildProposalDiff(
      "upsert_node",
      redactedArguments("upsert_node_with_options"),
      makeState(),
    );
    render(<ProposalChanges diff={diff!} />);

    expect(screen.getByText("Changed node")).toBeInTheDocument();
  });

});

describe("ArgumentFields", () => {
  it("renders one labelled row per top-level argument", () => {
    render(
      <ArgumentFields
        args={{ sink_name: "results", plugin: "json", options: { path: "out.json" } }}
      />,
    );

    expect(screen.getByTestId("proposal-arg-fields")).toBeInTheDocument();
    expect(screen.getByText("sink_name")).toBeInTheDocument();
    expect(screen.getByText('"results"')).toBeInTheDocument();
    expect(screen.getByText("plugin")).toBeInTheDocument();
    // Nested objects render as formatted JSON, not a flat stringify of the
    // whole argument payload.
    expect(screen.getByText(/"path": "out\.json"/)).toBeInTheDocument();
  });

  it("handles zero-argument tools without rendering an empty list", () => {
    render(<ArgumentFields args={{}} />);
    expect(screen.getByText("No settings change in this step.")).toBeInTheDocument();
  });
});

describe("projector registry ownership", () => {
  it("derives exported and fixture tools from the actual dispatch registry", () => {
    const fixture = JSON.parse(readFileSync("src/test/fixtures/redacted-tool-arguments.json", "utf8"));
    // Frontend CI provisions TypeScript; Python's producer gate does not.
    const bridgeNames = JSON.parse(execFileSync(
      process.execPath,
      ["scripts/projected-tool-names.mjs"],
      { encoding: "utf8" },
    ));
    expect(bridgeNames).toEqual(Object.keys(TOOL_PROJECTORS));
    expect(PROJECTED_TOOL_NAMES).toEqual(Object.keys(TOOL_PROJECTORS));
    expect(fixture.projected_tools).toEqual(Object.keys(TOOL_PROJECTORS));
  });

  it.each(["toString", "constructor", "__proto__", "unknown_tool"])(
    "does not dispatch inherited or unknown tool %s",
    (tool) => expect(buildProposalDiff(tool, {}, makeState())).toBeNull(),
  );
});
