// src/components/chat/ProposalDiff.tsx
//
// Fragment-level before/after projection for mutating composer proposals
// (elspeth-10f76f9250). Mutating tool calls used to render only a raw
// JSON.stringify of their arguments while RecoveryDiff sat one directory over
// with a full added/changed/removed diff UI. This module reuses that diff
// rendering (DiffEntryRow + the recovery-diff row styles, loaded globally via
// styles/index.css) on the standard proposal-approval surface.
//
// Honesty contract: this is a DISPLAY projection, not a client-side replay of
// server mutation semantics.
// - The "after" side of every row is literally what the proposal's arguments
//   say (identity + summary derived from the args), never a client-side
//   simulation of the committed result.
// - Omitted arguments stay omitted; explicitly supplied null is compared.
//   Replacements may reset omitted settings to defaults. Every replacement
//   projection discloses this, even when supplied comparable arguments match.
// - Those arguments are REDACTED. The input is `arguments_redacted_json`, so
//   structural identity (ids, plugin names, sink names) survives while open
//   LLM-authored surfaces — plugin options and metadata values — arrive as
//   summaries. utils/redactedArguments is the single authority for reading
//   them, and a row may only claim what actually survived: see
//   optionPatchEntries and metadataPatchEntries for what each form supports.
// - The "before" side is the matching fragment of the CURRENT composition
//   state. Callers must only render this for pending, non-stale proposals —
//   for stale or already-resolved proposals the current state is no longer
//   the state the proposal targets, and ToolCallCard falls back to the
//   structured argument-field rendering instead.
// - Tools whose arguments do not map onto state fragments (session tools,
//   blob tools, unknown names) return null: "no projection", not "no change".

import type { CompositionState, EdgeSpec, NodeSpec } from "@/types/api";
import type { OutputSpec, SourceSpec } from "@/types/index";
import {
  DiffEntryRow,
  edgeSummary,
  nodeSummary,
  outputSummary,
  sourceEntrySummary,
  sourceOrderEntries,
  stableStringify,
  unorderedBranches,
  type DiffEntry,
  type DiffSection,
} from "@/components/recovery/RecoveryDiff";
import { branchChange, compareNames, type OrderChange } from "@/utils/declaredOrder";
import type { DeclaredOrder } from "@/types/index";
import { plural } from "@/utils/plural";
import {
  decodeMetadataPatchSummary,
  decodeRedactedOptionSummary,
  describeRedactedOptionSummary,
  isRedactedOptionSummary,
} from "@/utils/redactedArguments";

function asRecord(value: unknown): Record<string, unknown> | null {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    return null;
  }
  return value as Record<string, unknown>;
}

function asString(value: unknown): string | null {
  return typeof value === "string" && value.length > 0 ? value : null;
}

/** Bounded single-line rendering of an option/metadata value for row summaries. */
function valueSummary(value: unknown): string {
  const rendered = JSON.stringify(value);
  if (rendered === undefined) return "(not set)";
  return rendered.length > 60 ? `${rendered.slice(0, 57)}...` : rendered;
}

function sourceSummaryFromArgs(name: string, args: Record<string, unknown>): string | null {
  const plugin = asString(args.plugin);
  if (plugin === null) return null;
  return name === "source" ? plugin : `${name} (${plugin})`;
}

function nodeSummaryFromArgs(args: Record<string, unknown>): string | null {
  const nodeType = asString(args.node_type);
  if (nodeType === null) return null;
  return [nodeType, asString(args.plugin) ?? "no plugin"].join(" ");
}

function edgeSummaryFromArgs(args: Record<string, unknown>): string | null {
  const fromNode = asString(args.from_node);
  const toNode = asString(args.to_node);
  const edgeType = asString(args.edge_type);
  if (fromNode === null || toNode === null || edgeType === null) return null;
  return `${fromNode} -> ${toNode} (${edgeType})`;
}

function outputSummaryFromArgs(args: Record<string, unknown>): string | null {
  const name = asString(args.sink_name);
  const plugin = asString(args.plugin);
  if (name === null || plugin === null) return null;
  return `${name} (${plugin})`;
}

/**
 * Records that a projection SKIPPED a comparison rather than performing it.
 *
 * The distinction is load-bearing on an approval surface. An empty entry list
 * can mean two different things:
 *
 *   * every comparable provided key matched; or
 *   * some keys could not be compared at all, because the redactor replaced
 *     their values with shape summaries before this view ever saw them.
 *
 * A `set_pipeline` whose ONLY change is plugin options produces a payload
 * byte-identical to one that changes nothing — only `entry_count` and the
 * value-shape counts survive redaction. Rendering the unconditional sentence
 * "No difference from the current pipeline." for that case is an affirmative
 * false claim, and worse than the false "Changed" rows it replaced, because it
 * positively asserts safety. This ledger is what lets the empty state say
 * which of the two it is — the module's own "no projection, not no change"
 * contract (top of file) applied to the empty-list case.
 */
interface ComparisonLedger {
  order: DeclaredOrder;
  skippedRedactedOptions: boolean;
  replacementScope: ProposalDiffResult["replacementScope"];
}

function upsertEntry(
  section: DiffSection,
  identity: string,
  before: unknown,
  beforeSummary: string | null,
  afterSummary: string,
  after: unknown,
): DiffEntry {
  if (before === undefined) {
    return {
      kind: "added",
      section,
      identity,
      before: undefined,
      after,
      beforeSummary: "",
      afterSummary,
    };
  }
  return {
    kind: "changed",
    section,
    identity,
    before,
    after,
    beforeSummary: beforeSummary ?? "",
    afterSummary,
  };
}

function removeEntry(
  section: DiffSection,
  identity: string,
  before: unknown,
  beforeSummary: string,
): DiffEntry {
  return {
    kind: "removed",
    section,
    identity,
    before,
    after: undefined,
    beforeSummary,
    afterSummary: "",
  };
}

/**
 * The single option row for a patch_*_options proposal.
 *
 * PER-KEY ROWS ARE NOT DERIVABLE HERE (elspeth-b1c14dd3c2). This projection
 * reads `arguments_redacted_json`, and the redactor replaces the patch with a
 * shape summary — entry count and value-shape counts, no key names and no
 * values (`_summarize_set_source_options`). Plugin options carry filesystem
 * paths, connection strings and API keys, so that summarisation is the
 * correct behaviour and the consumer's job is to say honestly what survives
 * it. An earlier version of this function walked `Object.entries(patch)` as
 * though the raw patch arrived; on the live path it never did, `asRecord`
 * returned null for the summary string, and the arm was dead.
 *
 * The BEFORE side is not redacted — it is the frontend's own composition
 * state — so the row still contrasts the real current option set against the
 * measured size of the proposed patch.
 *
 * WHAT THE ROW DOES NOT CLAIM. A row means "the proposal writes options", not
 * "these options change value". The pre-redaction code suppressed no-op keys
 * (`stableStringify(before) !== stableStringify(value)`); that comparison is
 * gone, and a patch setting an option to the value it already holds is
 * byte-identical on the wire to one that changes it. The row is therefore
 * labelled "Writes option" rather than "Changed option" — see
 * redactionLimitedLabel — and metadataPatchEntries carries the same
 * concession for the same reason.
 *
 * Returns null when the patch is not a summary this module recognises ("no
 * projection"), and [] for an empty patch, which merges to a no-op.
 */
function optionPatchEntries(
  target: string,
  currentOptions: Record<string, unknown>,
  patch: unknown,
): DiffEntry[] | null {
  const summary = decodeRedactedOptionSummary(patch);
  // A patch is always a mapping (the tools' argument models require a dict);
  // any other root shape means this is not the payload we think it is.
  if (summary === null || summary.rootShape !== "mapping") return null;
  if (summary.entryCount === 0) return [];
  return [
    {
      kind: "changed",
      section: "option",
      identity: `${target}.options`,
      before: currentOptions,
      // No "after" value exists to hold: the proposed options were redacted
      // before they reached this surface.
      after: undefined,
      beforeSummary: `${plural(Object.keys(currentOptions).length, "option")} set`,
      afterSummary: `patch of ${describeRedactedOptionSummary(summary)}`,
    },
  ];
}

/**
 * Metadata rows for a set_metadata proposal.
 *
 * Unlike options, key IDENTITY survives redaction: the sentinel names which
 * of {name, description} the patch touches (`_summarize_set_metadata_patch`).
 * Values do not survive, which constrains what a row may claim:
 *
 *   * Every row is "changed", never "added". "Added" would assert the patch
 *     sets a non-null value, and a patch that clears a field to null is
 *     indistinguishable from one that sets it.
 *   * No row is suppressed as a no-op. The old code skipped keys whose new
 *     value equalled the current one; that comparison is no longer possible,
 *     so a row means "the proposal writes this field", not "this field
 *     changes value".
 *
 * A patch touching a key outside {name, description} gets its own row rather
 * than being dropped: this is an approval surface, and silently omitting part
 * of what the operator is approving is the failure mode to avoid. The field
 * cannot be named because unrecognised key names are LLM-controlled text and
 * the producer collapses them all to one token.
 *
 * Returns null for `<metadata-patch:invalid>` and any unrecognised form, and
 * [] for `<metadata-patch:empty>` — a projection that found nothing to report.
 */
function metadataPatchEntries(
  current: CompositionState,
  patch: unknown,
): DiffEntry[] | null {
  const summary = decodeMetadataPatchSummary(patch);
  if (summary === null) return null;
  if (summary.kind === "empty") return [];

  const entries: DiffEntry[] = [];
  for (const key of summary.keys) {
    const before = current.metadata[key];
    entries.push({
      kind: "changed",
      section: "metadata",
      identity: key,
      before,
      after: undefined,
      beforeSummary:
        before === null || before === undefined ? "(not set)" : valueSummary(before),
      // "written, value redacted" and not "new value redacted": the sentinel
      // proves the field is in the patch, not that the patch carries a value
      // to show. A patch clearing the field to null looks identical here, so
      // the row must not imply there is a new value behind the redaction.
      afterSummary: "written, value redacted",
    });
  }
  if (summary.touchesUnknownField) {
    entries.push({
      kind: "changed",
      section: "metadata",
      // CARDINALITY-NEUTRAL, deliberately. The producer appends ONE `unknown`
      // token however many unrecognised keys the patch carries, so
      // `touchesUnknownField` is a boolean and the payload supports only "at
      // least one". A singular "(unrecognised field)" told the operator one
      // field was written when three might be.
      identity: "(one or more unrecognised fields)",
      before: undefined,
      after: undefined,
      beforeSummary: "not part of the pipeline's metadata",
      afterSummary: "written, names and values redacted",
    });
  }
  return entries;
}

export function pipelineSources(args: Record<string, unknown>) {
  const sources = new Map<string, Record<string, unknown>>();
  for (const [name, spec] of Object.entries(asRecord(args.sources) ?? {})) {
    const record = asRecord(spec);
    if (record !== null) sources.set(name, record);
  }
  const single = asRecord(args.source);
  if (single !== null) sources.set("source", single);
  return sources;
}

/**
 * set_pipeline replaces the whole pipeline; project the args' collections
 * against the current state by identity. For identities present on both
 * sides, only the keys carried by the args are compared — a key the state
 * fragment does not hold at all is skipped rather than called a change.
 *
 * A "Changed" row reports that a supplied key present on both sides compares
 * unequal. Argument redaction preserves omitted versus explicit null, so an
 * omitted field creates no comparison and a supplied null is compared as-is.
 * This does not predict effective runtime values: replacement may reset an
 * omitted setting, and null does not universally mean clear.
 *
 * Redacted option summaries are excluded from the comparison entirely; see
 * providedKeysDiffer.
 */
function setPipelineEntries(
  current: CompositionState,
  args: Record<string, unknown>,
  ledger: ComparisonLedger,
): DiffEntry[] {
  const entries: DiffEntry[] = [];

  const proposedSources = pipelineSources(args);

  const currentSources = current.sources ?? {};
  const sourceNames = Array.from(
    new Set([...Object.keys(currentSources), ...proposedSources.keys()]),
  ).sort(compareNames);
  for (const name of sourceNames) {
    const before: SourceSpec | undefined = currentSources[name];
    const after = proposedSources.get(name);
    if (after === undefined) {
      if (before !== undefined) {
        entries.push(removeEntry("source", name, before, sourceEntrySummary([name, before])));
      }
      continue;
    }
    const afterSummary = sourceSummaryFromArgs(name, after) ?? name;
    if (before === undefined) {
      entries.push(upsertEntry("source", name, undefined, null, afterSummary, after));
    } else {
      const currentId = asString(before.options.blob_ref);
      const proposedId = asString(after.blob_id);
      const changed = providedKeysDiffer(before as unknown as Record<string, unknown>, after, new Map(), ledger);
      const fileChanged = currentId && proposedId && currentId.toLowerCase() !== proposedId.toLowerCase();
      if (changed || fileChanged) {
        const summary = fileChanged ? `${afterSummary} with a different file` : afterSummary;
        entries.push(upsertEntry("source", name, before, sourceEntrySummary([name, before]), summary, after));
      }
    }
  }

  entries.push(
    ...sourceOrderEntries(current.declared_order.sources, ledger.order.sources),
    ...replaceCollectionEntries<NodeSpec>(
      "node",
      current.nodes,
      (node) => node.id,
      nodeSummary,
      args.nodes,
      (item) => asString(item.id),
      (item) => nodeSummaryFromArgs(item) ?? "node",
      new Map([["id", "id"]]),
      ledger,
      (id, node) => branchChange(current.declared_order, ledger.order, id, node.node_type),
    ),
    ...replaceCollectionEntries<EdgeSpec>(
      "edge",
      current.edges,
      (edge) => edge.id,
      edgeSummary,
      args.edges,
      (item) => asString(item.id),
      (item) => edgeSummaryFromArgs(item) ?? "edge",
      new Map([["id", "id"]]),
      ledger,
    ),
    ...replaceCollectionEntries<OutputSpec>(
      "output",
      current.outputs,
      (output) => output.name,
      outputSummary,
      args.outputs,
      (item) => asString(item.sink_name),
      (item) => outputSummaryFromArgs(item) ?? "output",
      // set_pipeline output args key their identity as sink_name; the state
      // spec calls the same field name.
      new Map([["sink_name", "name"]]),
      ledger,
    ),
  );
  return entries;
}

/**
 * Compare only the keys the proposal actually provides against the current
 * fragment. Keys the fragment does not carry at all (e.g. inline_blob
 * on source args) are skipped — we cannot honestly call them a
 * change to state the state model does not hold.
 *
 * Redacted option summaries are skipped for the same reason, one step
 * further on. The proposal's `options` is a shape-summary STRING while the
 * state's is the real mapping, so they never compare equal: before this skip,
 * every set_pipeline source/node/output row reported "Changed" on every
 * proposal, whether or not the options differed. A skip under-reports a real
 * options change; the alternative asserted a change that may not exist, on
 * the surface an operator uses to approve one.
 *
 * TWO PASSES, and the split is load-bearing rather than style. The ledger
 * must be complete over every key walked BEFORE any difference is examined —
 * not merely complete because the comparison happened to reach the end.
 *
 * The single-pass version returned at the first differing key, which made
 * what the ledger recorded depend on ITERATION ORDER. On the wire `plugin`
 * precedes `options` (index 0 vs 2 on a source, 1 vs 2 on an output), so a
 * changed plugin short-circuited before `options` was ever examined and the
 * skip went unrecorded — rows with no caveat, a partial diff presented as
 * complete. Nodes were immune by accident (their `options` sits at index 1),
 * which is exactly the kind of luck that lets such a bug survive.
 *
 * Splitting the passes makes that class of mistake unreachable rather than
 * merely absent: pass 2 may short-circuit freely, because by then there is
 * nothing left for it to suppress.
 */
function providedKeysDiffer(
  before: Record<string, unknown>,
  provided: Record<string, unknown>,
  keyAliases: Map<string, string>,
  ledger: ComparisonLedger,
  ignoreBranchOrder = false,
): boolean {
  // PASS 1 — record what cannot be compared, and collect what can.
  // This pass completes before any difference is examined, so the ledger is
  // complete over every key walked rather than being a side effect of the
  // comparison happening to run to the end.
  const comparable: Array<[string, unknown]> = [];
  for (const [key, value] of Object.entries(provided)) {
    const beforeKey = keyAliases.get(key) ?? key;
    if (!(beforeKey in before)) continue;
    if (isRedactedOptionSummary(value)) {
      // Record the blind spot. A result must not be reported as complete when
      // a key was never compared — see ComparisonLedger.
      ledger.skippedRedactedOptions = true;
      continue;
    }
    comparable.push([beforeKey, value]);
  }

  // PASS 2 — the ledger is already complete, so short-circuiting here cannot
  // suppress a skip. That safety is the whole reason for the split.
  return comparable.some(([beforeKey, value]) => {
    const compare = (item: unknown) => stableStringify(ignoreBranchOrder && beforeKey === "branches" ? unorderedBranches(item) : item);
    return compare(before[beforeKey]) !== compare(value);
  });
}

function replaceCollectionEntries<T>(
  section: DiffSection,
  currentItems: T[],
  identityOf: (item: T) => string,
  summarize: (item: T) => string,
  proposedRaw: unknown,
  proposedIdentityOf: (item: Record<string, unknown>) => string | null,
  proposedSummarize: (item: Record<string, unknown>) => string,
  keyAliases: Map<string, string>,
  ledger: ComparisonLedger,
  orderFor?: (id: string, node: Record<string, unknown>) => OrderChange | null,
): DiffEntry[] {
  const entries: DiffEntry[] = [];
  const proposedById = new Map<string, Record<string, unknown>>();
  if (Array.isArray(proposedRaw)) {
    for (const raw of proposedRaw) {
      const record = asRecord(raw);
      if (record === null) continue;
      const identity = proposedIdentityOf(record);
      if (identity !== null) proposedById.set(identity, record);
    }
  }
  const currentById = new Map(currentItems.map((item) => [identityOf(item), item]));
  const identities = Array.from(
    new Set([...currentById.keys(), ...proposedById.keys()]),
  ).sort(compareNames);

  for (const identity of identities) {
    const before = currentById.get(identity);
    const after = proposedById.get(identity);
    if (after === undefined) {
      if (before !== undefined) {
        entries.push(removeEntry(section, identity, before, summarize(before)));
      }
      continue;
    }
    if (before === undefined) {
      entries.push(upsertEntry(section, identity, undefined, null, proposedSummarize(after), after));
      continue;
    }
    const orderChange = orderFor?.(identity, after);
    const settingsChanged = providedKeysDiffer(before as Record<string, unknown>, after, keyAliases, ledger, !!orderChange);
    if (settingsChanged || orderChange) {
      entries.push({
        ...upsertEntry(section, identity, before, summarize(before), proposedSummarize(after), after),
        orderChange,
        settingsChanged,
      });
    }
  }
  return entries;
}

/** A projection plus what it could not compare. See ComparisonLedger. */
export interface ProposalDiffResult {
  entries: DiffEntry[];
  /** Replacement semantics from the projection's own dispatch arm. */
  replacementScope: "pipeline" | "component" | null;
  /**
   * At least one key was skipped because its proposed value arrived as a
   * redacted option summary. An empty `entries` with this set means "nothing
   * comparable differs", NOT "nothing differs" — the renderer must not claim
   * the latter.
   */
  optionValuesNotCompared: boolean;
}

/**
 * Project a mutating proposal's arguments onto before/after diff entries
 * against the current composition state.
 *
 * Returns null when no structured projection exists — unknown tool, malformed
 * arguments, or no current state to diff against. Callers fall back to the
 * structured argument-field rendering. Returns an empty `entries` when a
 * projection exists but finds nothing to report (e.g. a patch whose keys are
 * all no-ops). Neither that list nor `optionValuesNotCompared` predicts the
 * effective result of replacing omitted settings; see `replacementScope`.
 */
export function buildProposalDiff(
  toolName: string,
  args: Record<string, unknown>,
  currentState: CompositionState | null,
  order: DeclaredOrder,
): ProposalDiffResult | null {
  const ledger: ComparisonLedger = { order, skippedRedactedOptions: false, replacementScope: null };
  const entries = projectEntries(toolName, args, currentState, ledger);
  if (entries === null) return null;
  return {
    entries,
    optionValuesNotCompared: ledger.skippedRedactedOptions,
    replacementScope: ledger.replacementScope,
  };
}

function projectEntries(
  toolName: string,
  args: Record<string, unknown>,
  currentState: CompositionState | null,
  ledger: ComparisonLedger,
): DiffEntry[] | null {
  if (currentState === null) return null;

  if (!Object.prototype.hasOwnProperty.call(TOOL_PROJECTORS, toolName)) return null;
  return TOOL_PROJECTORS[toolName as keyof typeof TOOL_PROJECTORS](args, currentState, ledger);
}

type ToolProjector = (
  args: Record<string, unknown>,
  currentState: CompositionState,
  ledger: ComparisonLedger,
) => DiffEntry[] | null;

/** Single owner of runtime projection dispatch and fixture coverage. */
export const TOOL_PROJECTORS = {
  set_source: (args, currentState, ledger) => {
    ledger.replacementScope = "component";
    const name = asString(args.source_name) ?? "source";
    const afterSummary = sourceSummaryFromArgs(name, args);
    if (afterSummary === null) return null;
    const before = currentState.sources?.[name];
    return [
      upsertEntry(
        "source",
        name,
        before,
        before === undefined ? null : sourceEntrySummary([name, before]),
        afterSummary,
        args,
      ),
    ];
  },
  clear_source: (args, currentState) => {
    const name = asString(args.source_name) ?? "source";
    const before = currentState.sources?.[name];
    if (before === undefined) return [];
    return [removeEntry("source", name, before, sourceEntrySummary([name, before]))];
  },
  upsert_node: (args, currentState, ledger) => {
    ledger.replacementScope = "component";
    const id = asString(args.id);
    if (args.routing_only === true) {
      // A routing-only edit keeps the stored step and changes only the routes
      // it names; diffing the bare arguments would show the plugin and options
      // being removed, which does not happen.
      if (id === null) return null;
      const stored = currentState.nodes.find((node) => node.id === id);
      if (stored === undefined) return null;
      const rewired = {
        ...stored,
        input: asString(args.input) ?? stored.input,
        ...("on_success" in args ? { on_success: args.on_success } : {}),
        ...("on_error" in args ? { on_error: args.on_error } : {}),
      };
      const summary = nodeSummary(stored);
      return [upsertEntry("node", id, stored, summary, summary, rewired)];
    }
    const afterSummary = nodeSummaryFromArgs(args);
    if (id === null || afterSummary === null) return null;
    const before = currentState.nodes.find((node) => node.id === id);
    if (before === undefined) return [upsertEntry("node", id, undefined, null, afterSummary, args)];
    const orderChange = branchChange(currentState.declared_order, ledger.order, id, args.node_type);
    return [{
      ...upsertEntry("node", id, before, nodeSummary(before), afterSummary, args),
      orderChange,
      settingsChanged: !!orderChange && providedKeysDiffer({ ...before }, args, new Map(), ledger, true),
    }];
  },
  remove_node: (args, currentState) => {
    const id = asString(args.id);
    if (id === null) return null;
    const before = currentState.nodes.find((node) => node.id === id);
    if (before === undefined) return [];
    return [removeEntry("node", id, before, nodeSummary(before))];
  },
  upsert_edge: (args, currentState, ledger) => {
    ledger.replacementScope = "component";
    const id = asString(args.id);
    const afterSummary = edgeSummaryFromArgs(args);
    if (id === null || afterSummary === null) return null;
    const before = currentState.edges.find((edge) => edge.id === id);
    return [
      upsertEntry(
        "edge",
        id,
        before,
        before === undefined ? null : edgeSummary(before),
        afterSummary,
        args,
      ),
    ];
  },
  remove_edge: (args, currentState) => {
    const id = asString(args.id);
    if (id === null) return null;
    const before = currentState.edges.find((edge) => edge.id === id);
    if (before === undefined) return [];
    return [removeEntry("edge", id, before, edgeSummary(before))];
  },
  set_output: (args, currentState, ledger) => {
    ledger.replacementScope = "component";
    const name = asString(args.sink_name);
    const afterSummary = outputSummaryFromArgs(args);
    if (name === null || afterSummary === null) return null;
    const before = currentState.outputs.find((output) => output.name === name);
    return [
      upsertEntry(
        "output",
        name,
        before,
        before === undefined ? null : outputSummary(before),
        afterSummary,
        args,
      ),
    ];
  },
  remove_output: (args, currentState) => {
    const name = asString(args.sink_name);
    if (name === null) return null;
    const before = currentState.outputs.find((output) => output.name === name);
    if (before === undefined) return [];
    return [removeEntry("output", name, before, outputSummary(before))];
  },
  // The four arms below read `args.patch`, which the redactor replaces with
  // a summary before it reaches this surface. They hand it to the shared
  // decoders in utils/redactedArguments rather than to asRecord, which
  // returns null for every string and left all four arms unreachable
  // (elspeth-b1c14dd3c2).
  set_metadata: (args, currentState) => {
    return metadataPatchEntries(currentState, args.patch);
  },
  patch_source_options: (args, currentState) => {
    const name = asString(args.source_name) ?? "source";
    const fragment = currentState.sources?.[name];
    if (fragment === undefined) return null;
    return optionPatchEntries(name, fragment.options, args.patch);
  },
  patch_node_options: (args, currentState) => {
    const nodeId = asString(args.node_id);
    if (nodeId === null) return null;
    const fragment = currentState.nodes.find((node) => node.id === nodeId);
    if (fragment === undefined) return null;
    return optionPatchEntries(nodeId, fragment.options, args.patch);
  },
  change_substring: (args) => {
    const target = asRecord(args.target);
    if (target === null) return null;
    const kind = asString(target.kind);
    const nodeId = asString(target.node_id);
    const edits = Array.isArray(args.edits) ? args.edits : null;
    if (edits === null || nodeId === null) return null;
    const label = kind === "prompt_part"
      ? `${nodeId} prompt part ${String(target.part_index)}`
      : kind === "node_option"
        ? `${nodeId} ${asString(target.option) ?? "prompt"}`
        : null;
    if (label === null) return null;
    return [{
      kind: "changed",
      section: "option",
      identity: label,
      before: undefined,
      after: undefined,
      beforeSummary: "Existing text",
      afterSummary: `${plural(edits.length, "exact edit")} proposed`,
    }];
  },
  patch_output_options: (args, currentState) => {
    const name = asString(args.sink_name);
    if (name === null) return null;
    const fragment = currentState.outputs.find((output) => output.name === name);
    if (fragment === undefined) return null;
    return optionPatchEntries(name, fragment.options, args.patch);
  },
  set_pipeline: (args, currentState, ledger) => {
    ledger.replacementScope = "pipeline";
    return setPipelineEntries(currentState, args, ledger);
  },
} satisfies Record<string, ToolProjector>;

export const PROJECTED_TOOL_NAMES: readonly string[] = Object.freeze(Object.keys(TOOL_PROJECTORS));

/**
 * The sections whose rows are built from REDACTED values, and therefore know
 * only that the proposal writes the field — never that the written value
 * differs from the current one.
 *
 * "option" and "metadata" are exactly the two sections the proposal
 * projection emits and RecoveryDiff's own buildDiff never does (stated at
 * RecoveryDiff.tsx:16-18), so membership here is equivalent to "came from a
 * redaction-limited arm". Every other section is built by comparing values
 * this view can actually see, and keeps the derived Added/Removed/Changed
 * label.
 */
const REDACTION_LIMITED_SECTIONS: ReadonlySet<DiffSection> = new Set<DiffSection>([
  "option",
  "metadata",
]);

/**
 * An honest label for a row whose "after" side was redacted.
 *
 * "Changed option" asserts a delta this projection cannot measure: a patch
 * setting an option to the value it already holds is byte-identical, on the
 * wire, to one that changes it. "Writes option" states exactly what the
 * payload proves. Returns undefined for every other row, leaving the shared
 * kind-derived label in place.
 *
 * Both redaction-limited arms emit only `kind: "changed"`; the guard keeps the
 * override off any future added/removed row in those sections, where "Writes"
 * would be the wrong verb.
 */
function redactionLimitedLabel(entry: DiffEntry): string | undefined {
  if (entry.kind !== "changed" || !REDACTION_LIMITED_SECTIONS.has(entry.section)) {
    return undefined;
  }
  return `Writes ${entry.section}`;
}

interface ProposalChangesProps {
  diff: ProposalDiffResult;
}

/**
 * Renders projected proposal diff entries with the shared recovery-diff row
 * styling. The caller (ToolCallCard) owns the derivability/staleness gate and
 * passes only a projection it already computed.
 *
 * Replacement projections always qualify their empty state and disclose that
 * omitted settings may reset to defaults. The independent option caveat
 * renders whenever the comparison ledger recorded a redacted option skip.
 * Both notices remain visible beside nonempty rows: a list of supplied
 * differences is not a complete prediction of the committed result.
 */
export function ProposalChanges({ diff }: ProposalChangesProps) {
  const { entries, optionValuesNotCompared, replacementScope } = diff;
  return (
    <div className="proposal-diff" data-testid="proposal-diff">
      <div className="proposal-diff-heading">Proposed changes</div>
      {entries.length === 0 ? (
        <p className="proposal-diff-empty">
          {replacementScope !== null
            ? "No difference in the supplied arguments this view can compare."
            : optionValuesNotCompared
              ? "No difference in what this view can compare."
              : "No difference from the current pipeline."}
        </p>
      ) : (
        <ul className="recovery-diff-list proposal-diff-list">
          {entries.map((entry) => (
            <DiffEntryRow
              entry={entry}
              label={redactionLimitedLabel(entry)}
              key={`${entry.kind}:${entry.section}:${entry.identity}`}
            />
          ))}
        </ul>
      )}
      {replacementScope !== null ? (
        <p className="proposal-diff-caveat" data-testid="proposal-diff-replacement-caveat">
          This view compares supplied arguments. Omitted settings may be reset
          to defaults when the {replacementScope} is replaced.
        </p>
      ) : null}
      {optionValuesNotCompared ? (
        <p className="proposal-diff-caveat" data-testid="proposal-diff-caveat">
          Option values are not compared, so a change to them would not appear
          here.
        </p>
      ) : null}
    </div>
  );
}

interface ArgumentFieldsProps {
  args: Record<string, unknown>;
}

/**
 * Structured field-level rendering of a proposal's (redacted) arguments —
 * the fallback surface when no before/after projection is derivable (stale
 * or resolved proposals, unknown tools, missing state). One row per
 * top-level argument; nested objects render as bounded, formatted JSON.
 */
export function ArgumentFields({ args }: ArgumentFieldsProps) {
  const fields = Object.entries(args);
  if (fields.length === 0) {
    return (
      <p className="tool-call-arg-empty" data-testid="proposal-arg-fields">
        No settings change in this step.
      </p>
    );
  }
  return (
    <dl className="tool-call-arg-fields" data-testid="proposal-arg-fields">
      {fields.map(([key, value]) => (
        <div className="tool-call-arg-field" key={key}>
          <dt>
            <code>{key}</code>
          </dt>
          <dd>
            {typeof value === "object" && value !== null ? (
              <pre className="tool-call-arg-nested">
                {JSON.stringify(value, null, 2)}
              </pre>
            ) : (
              <code>{valueSummary(value)}</code>
            )}
          </dd>
        </div>
      ))}
    </dl>
  );
}
