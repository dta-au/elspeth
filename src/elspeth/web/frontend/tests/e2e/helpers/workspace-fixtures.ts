import { createHash } from "node:crypto";
import { join } from "node:path";

import type { Page, Route } from "@playwright/test";

import type {
  AuditReadinessSnapshot,
  ChatMessage,
  CompositionState,
  Run,
  RunAccounting,
  ValidationResult,
} from "@/types";
import type {
  InterpretationEvent,
  ListInterpretationEventsResponse,
} from "@/types/interpretation";

import {
  authedContext,
  type CompositionStateSeed,
  createSession,
  deleteSession,
  seedCompositionState,
  tokenFromStorageState,
  uploadBlob,
} from "./api";

export const DESKTOP_VIEWPORTS = [
  { width: 1920, height: 900 },
  { width: 1536, height: 760 },
  { width: 1280, height: 720 },
  { width: 2048, height: 1050 },
  { width: 2560, height: 1280 },
] as const;

export const WORKSPACE_SCENARIOS = [
  "empty-freeform",
  "populated-long-transcript",
  "validation-audit-issues",
  "pending-acknowledgement",
  "active-completed-run",
  "multiple-notices",
  "tall-confirmation-dialog",
] as const;

export type WorkspaceScenario = (typeof WORKSPACE_SCENARIOS)[number];

export type RunHistoryRequestPhase =
  | "mount"
  | "activate-run"
  | "poll-tick"
  | "before-next-tick"
  | "inactive";

export interface RunHistoryRequestTelemetry {
  url: string;
  timestamp: string;
  phase: RunHistoryRequestPhase;
}

export interface WorkspaceScenarioTelemetry {
  runHistoryRequests: number;
  runHistoryRequestLog: RunHistoryRequestTelemetry[];
  tallDialogLivePreflightChecked: boolean;
}

interface DeferredSignal {
  promise: Promise<void>;
  release: () => void;
}

interface InstalledScenario {
  sessionId: string;
  pendingAcknowledgement: DeferredSignal | null;
  telemetry: WorkspaceScenarioTelemetry;
  runHistoryRequestPhase: RunHistoryRequestPhase;
  noticeMode: "long-content" | "recoverable-backend";
  noticeBackendRecovered: boolean;
}

interface InstallWorkspaceScenarioOptions {
  noticeMode?: InstalledScenario["noticeMode"];
}

const INSTALLED_SCENARIOS = new WeakMap<Page, InstalledScenario>();
const SOURCE_FILENAME = "workspace-geometry.csv";
const FIXED_TIME = "2026-08-11T08:00:00.000Z";
// The smallest count at which the Run dialog's body overflows by >= 1.2x at
// every viewport the tall scenario runs at (DESKTOP_VIEWPORTS minus
// 2560x1280 and 2048x1050 — see the geometry spec's loop) with in-domain
// (38-character) stage ids. The dialog widens with the viewport and its
// body grows with content up to calc(100dvh - 32px), so the binding case is
// 1920x900, where 80 stages measured 812/705 = 1.15x (2026-09-06). The seed
// route's cost grows roughly quadratically with stages, so the count stays
// as small as the geometry allows (the ratios and the seed time at this
// count are recorded in the commit that set it). Exported so the visual
// spec's graph node count derives from it.
export const TALL_DIALOG_NODE_COUNT = 88;
// Every composer llm node carries BOTH prompt roles (Stage-1
// llm_system_prompt_missing, 2026-09-21); a seed without a system prompt is no
// longer a validated pipeline.
const TALL_DIALOG_SYSTEM_PROMPT =
  "You review product categories. Reply with one concise classification and nothing else.";
const TALL_DIALOG_PROMPT_TEMPLATE =
  "Review category {{ row.category }} and return a concise classification.";
// With a system prompt present the reviewed surface is the labelled pair, and
// so is the anchor: interpretation_state.prompt_review_draft_from_options and
// prompt_review_anchor_hash_from_options (domain
// elspeth.single-prompt-review.v1), both computed in the worktree venv for the
// exact two strings above, 2026-09-21. Control for that derivation: with no
// system prompt it reproduced the previous pin, stable_hash(template) =
// be07c8ba…d2b6. Re-derive BOTH if either prompt changes.
const TALL_DIALOG_PROMPT_REVIEW_DRAFT =
  `System prompt:\n${TALL_DIALOG_SYSTEM_PROMPT}\n\nPrompt template:\n${TALL_DIALOG_PROMPT_TEMPLATE}`;
const TALL_DIALOG_PROMPT_TEMPLATE_HASH =
  "87501a0726a4fb95c5b20f5157a4884bf76ae62539753535dda5aa2faf5082f8";

const TALL_DIALOG_SHIELD_TERM = "prompt_injection_shield_recommendation";
const TALL_DIALOG_SHIELD_DRAFT =
  "Whoever writes the text could steer the model toward a decision that benefits them. You can go on.";

// What the server binds an accepted prompt-shield decision to
// (interpretation_state._prompt_shield_matter): SHA-256 of the canonical JSON,
// so the keys stand in sorted order. Each stage reads the stage before it and
// the first one reads the source. A drift from the server's form leaves the
// decision open, and assertTallDialogLivePreflight fails.
function tallDialogShieldHash(nodeIds: readonly string[], index: number): string {
  const matter = {
    llm_node_id: nodeIds[index]!,
    merge_order: [],
    read_fields: [["Text", "category"]],
    review_kind: "prompt_shield_recommendation",
    shielding_steps: [],
    sources: index === 0 ? [[nodeIds[0]!, "source", "csv"]] : [],
    upstream_paths: [index === 0 ? [] : [[nodeIds[index - 1]!, "llm"]]],
    whole_row: false,
  };
  return createHash("sha256").update(JSON.stringify(matter)).digest("hex");
}

function deferredSignal(): DeferredSignal {
  let release: (() => void) | undefined;
  const promise = new Promise<void>((resolve) => {
    release = resolve;
  });
  if (release === undefined) throw new Error("failed to initialize fixture signal");
  return { promise, release };
}

function sourcePath(sessionId: string, blobId: string): string {
  const dataDir = process.env.PLAYWRIGHT_E2E_DATA_DIR;
  if (!dataDir) {
    throw new Error("PLAYWRIGHT_E2E_DATA_DIR is required for workspace geometry");
  }
  return join(dataDir, "blobs", sessionId, `${blobId}_${SOURCE_FILENAME}`);
}

async function seedCanonicalComposition(
  page: Page,
  sessionId: string,
  scenario: WorkspaceScenario,
): Promise<CompositionState> {
  const token = tokenFromStorageState(await page.context().storageState());
  const ctx = await authedContext(token);
  try {
    const blob = await uploadBlob(
      ctx,
      sessionId,
      SOURCE_FILENAME,
      "id,category\n1,alpha\n2,beta\n",
    );
    // Each id is exactly 38 characters — the longest node name the engine
    // admits (core/config.py _MAX_NODE_NAME_LENGTH, a Landscape column
    // bound). The Run dialog lists every stage id verbatim, so
    // TALL_DIALOG_NODE_COUNT ids at the admitted maximum are what make its
    // body scroll at every desktop viewport. The previous 147-character ids
    // exercised wrapping the
    // product can never reach: settings_load rejects them (name > 38,
    // connection > 64), which the old pending-review pin masked.
    const tallDialogNodeIds = scenario === "tall-confirmation-dialog"
      ? Array.from({ length: TALL_DIALOG_NODE_COUNT }, (_, index) => {
          const stage = String(index + 1).padStart(3, "0");
          return `llm_stage_${stage}_deterministic_llm_review`;
        })
      : [];
    const tallDialogNodes: CompositionStateSeed["nodes"] = tallDialogNodeIds.map((id, index) => ({
      id,
      node_type: "transform",
      plugin: "llm",
      // Connections are named by the producer's on_success (source ->
      // stage 1 below, stage k -> stage k+1 here), and a consumer's input
      // must name that connection: each stage reads the connection that
      // carries its own id. `input: "source"` named no producer.
      input: id,
      on_success:
        index === tallDialogNodeIds.length - 1
          ? "results"
          : tallDialogNodeIds[index + 1]!,
      on_error: "discard",
      options: {
        // The Web Composer's public LLM contract is profile-bound: this
        // operator profile supplies the Bedrock provider and model declared in
        // playwright.config.ts. Authoring provider/model alongside a profile
        // is correctly rejected by live preflight.
        profile: "e2e-bedrock",
        system_prompt: TALL_DIALOG_SYSTEM_PROMPT,
        prompt_template: TALL_DIALOG_PROMPT_TEMPLATE,
        required_input_fields: ["category"],
        // One output field per stage: graph_structure rejects a transform
        // whose output fields an upstream stage already guarantees (it
        // would overwrite row data at run time).
        response_field: `review_${String(index + 1).padStart(3, "0")}`,
        schema: { mode: "observed" },
        // Since b3ca8d7fb (2026-09-01, "surface YAML source review debt") a
        // seeded llm node with a prompt_template must carry its
        // prompt-template review requirement or the seed is rejected as
        // review debt the backend cannot surface. The fixture's intent is a
        // validated pipeline, so the review is RESOLVED against the prompt's
        // own hash rather than left pending (which would gate Run behind
        // TALL_DIALOG_NODE_COUNT interpretation cards). The draft and the
        // anchor hash cover the system/user PAIR — see the constants above;
        // change all three or none.
        interpretation_requirements: [
          {
            id: `prompt-template-review-${String(index + 1).padStart(3, "0")}`,
            kind: "llm_prompt_template",
            user_term: `llm_prompt_template:${id}`,
            status: "resolved",
            draft: TALL_DIALOG_PROMPT_REVIEW_DRAFT,
            accepted_value: TALL_DIALOG_PROMPT_REVIEW_DRAFT,
            accepted_artifact_hash: null,
            resolved_prompt_template_hash: TALL_DIALOG_PROMPT_TEMPLATE_HASH,
            event_id: null,
          },
          // No shield stands before these stages, so each also carries the
          // decision to go on without one.
          {
            id: `${TALL_DIALOG_SHIELD_TERM}:${id}`,
            kind: "pipeline_decision",
            user_term: TALL_DIALOG_SHIELD_TERM,
            status: "resolved",
            draft: TALL_DIALOG_SHIELD_DRAFT,
            accepted_value: TALL_DIALOG_SHIELD_DRAFT,
            accepted_artifact_hash: tallDialogShieldHash(tallDialogNodeIds, index),
            resolved_prompt_template_hash: null,
            event_id: null,
          },
        ],
      },
    }));
    return await seedCompositionState(
      ctx,
      sessionId,
      {
        version: 1,
        metadata: {
          name: "Deterministic workspace pipeline",
          description: "Fixed geometry acceptance composition.",
        },
        sources: {
          source: {
            plugin: "csv",
            on_success:
              tallDialogNodes.length > 0 ? tallDialogNodes[0]!.id : "results",
            options: {
              path: sourcePath(sessionId, blob.id),
              blob_ref: blob.id,
              // The tall-dialog stages demand `category` from this source
              // (required_input_fields below). Since d7ffd7930 (2026-08-27)
              // an observed-mode source that guarantees nothing raises a
              // pending source_data_contract review for such a demand
              // (backtraced_source_demand finds the edge miss), which would
              // leave the live preflight blocked. The sample CSV genuinely
              // carries `category`, so the fixture declares the guarantee and
              // the demand has no miss to backtrace. Scenarios without
              // stages have no demand and keep the bare observed schema.
              schema:
                tallDialogNodes.length > 0
                  ? { mode: "observed", guaranteed_fields: ["category"] }
                  : { mode: "observed" },
            },
            on_validation_failure: "discard",
          },
        },
        nodes: tallDialogNodes,
        edges: [],
        outputs: [
          {
            name: "results",
            plugin: "csv",
            options: {
              path: "outputs/deterministic-workspace.csv",
              schema: { mode: "observed" },
            },
            on_write_failure: "discard",
          },
        ],
      },
      scenario === "tall-confirmation-dialog" ? { timeout: 30_000 } : {},
    );
  } finally {
    await ctx.dispose();
  }
}

function longTranscript(sessionId: string): ChatMessage[] {
  return Array.from({ length: 56 }, (_, index) => {
    const role = index % 2 === 0 ? "user" : "assistant";
    const sequence = index + 1;
    const content = `${role === "user" ? "Operator" : "Composer"} turn ${sequence}: This fixed transcript line is deliberately long enough to exercise the authoring pane scroll owner without relying on timing or generated prose.`;
    return {
      id: `workspace-message-${String(sequence).padStart(2, "0")}`,
      session_id: sessionId,
      role,
      content,
      segments: role === "assistant" ? [{ kind: "text", content }] : undefined,
      tool_calls: null,
      created_at: `2026-08-11T08:00:${String(index).padStart(2, "0")}.000Z`,
      composition_state_id: null,
      tool_call_id: null,
      parent_assistant_id: null,
      sequence_no: sequence,
    } satisfies ChatMessage;
  });
}

function validationIssues(): ValidationResult {
  const errors = Array.from({ length: 24 }, (_, index) => ({
    component_id: "source",
    component_type: "source",
    message: `Deterministic validation issue ${String(index + 1).padStart(2, "0")}: review the fixed source contract before running.`,
    suggestion: "Choose a supported field contract.",
  }));
  return {
    is_valid: false,
    summary: "24 deterministic validation issues require attention.",
    checks: [],
    errors,
    warnings: [],
    semantic_contracts: [],
    readiness: {
      authoring_valid: false,
      execution_ready: false,
      completion_ready: false,
      blockers: errors.map((_, index) => ({
        code: "validation_error",
        component_id: "source",
        component_type: "source",
        detail: `Deterministic validation issue ${index + 1}`,
        suggestion: null,
        note: null,
      })),
    },
  };
}

function tallDialogAcceptedValidation(): ValidationResult {
  return {
    is_valid: true,
    summary:
      "Post-acceptance projection for the deterministic tall-dialog composition.",
    checks: [],
    errors: [],
    warnings: [],
    semantic_contracts: [],
    readiness: {
      authoring_valid: true,
      execution_ready: true,
      completion_ready: true,
      blockers: [],
    },
  };
}

function auditIssues(
  sessionId: string,
  validationResult: ValidationResult,
): AuditReadinessSnapshot {
  const valid = validationResult.is_valid;
  return {
    session_id: sessionId,
    composition_version: 1,
    checked_at: FIXED_TIME,
    rows: [
      { id: "validation", label: "Validation", status: valid ? "ok" : "error", summary: valid ? "Validation passed." : "24 validation issues require attention.", detail: valid ? null : "The deterministic fixture keeps the inspector tall.", component_ids: valid ? [] : ["source"] },
      { id: "plugin_trust", label: "Plugin trust", status: valid ? "ok" : "warning", summary: valid ? "Plugin trust checks passed." : "Review the fixed plugin trust warning.", detail: null, component_ids: valid ? [] : ["source"] },
      { id: "provenance", label: "Provenance", status: "ok", summary: "Source provenance is recorded.", detail: null, component_ids: [] },
      { id: "retention", label: "Retention", status: "not_applicable", summary: "No completed run retention yet.", detail: null, component_ids: [] },
      {
        id: "llm_interpretations",
        label: "LLM interpretations",
        status: valid ? "ok" : "not_applicable",
        summary: valid
          ? `All ${TALL_DIALOG_NODE_COUNT} deterministic prompt reviews are accepted in this dialog projection.`
          : "No interpretation events.",
        detail: null,
        component_ids: [],
      },
      { id: "secrets", label: "Secrets", status: "ok", summary: "No secret bindings are required.", detail: null, component_ids: [] },
    ],
    validation_result: validationResult,
  };
}

function pendingInterpretation(
  sessionId: string,
  compositionStateId: string,
): InterpretationEvent {
  return {
    id: "workspace-interpretation-01",
    session_id: sessionId,
    composition_state_id: compositionStateId,
    affected_node_id: "source",
    tool_call_id: "workspace-tool-call-01",
    user_term: "authoritative category",
    kind: "vague_term",
    llm_draft: "Use the category field as the authoritative classification.",
    accepted_value: null,
    choice: "pending",
    created_at: FIXED_TIME,
    resolved_at: null,
    actor: "system:composer",
    interpretation_source: "user_approved",
    model_identifier: "deterministic-e2e-model",
    model_version: "2026-08-11",
    provider: "playwright-route",
    composer_skill_hash: "b".repeat(64),
    arguments_hash: null,
    hash_domain_version: null,
    runtime_model_identifier_at_resolve: null,
    runtime_model_version_at_resolve: null,
    approved_prompt_artifact_hash: null,
  };
}

function runFixtures(sessionId: string): Run[] {
  const accounting = {
    source: { rows_processed: 2, rows_rejected: 0, rows_read: 2 },
    sources: { source: { rows_processed: 2, rows_rejected: 0, rows_read: 2 } },
    tokens: { emitted: 2, terminal: 2, succeeded: 2, failed: 0, structural: 0, pending: 0, abandoned: 0 },
    routing: { routed_success: 2, routed_failure: 0, quarantined: 0, discarded: 0 },
    collector_groups_failed: 0,
    integrity: { closure: "closed", missing_terminal_outcomes: 0, duplicate_terminal_outcomes: 0 },
  } satisfies RunAccounting;
  return [
    { id: "workspace-run-completed", session_id: sessionId, status: "completed", cancel_requested: false, accounting, accounting_corruption: null, error: null, started_at: "2026-08-11T08:00:00.000Z", finished_at: "2026-08-11T08:00:02.000Z", composition_version: 1, discard_summary: null },
    { id: "workspace-run-active", session_id: sessionId, status: "running", cancel_requested: false, accounting: null, accounting_corruption: null, error: null, started_at: "2026-08-11T08:01:00.000Z", finished_at: null, composition_version: 1, discard_summary: null },
  ];
}

async function fulfillWorkspaceRoute(
  route: Route,
  installed: InstalledScenario,
  scenario: WorkspaceScenario,
  compositionState: CompositionState | null,
): Promise<boolean> {
  const request = route.request();
  const { pathname } = new URL(request.url());
  const method = request.method();
  const { sessionId } = installed;

  if (pathname === `/api/sessions/${sessionId}/messages` && method === "GET") {
    await route.fulfill({ json: scenario === "populated-long-transcript" ? longTranscript(sessionId) : [] });
    return true;
  }
  if (pathname === `/api/sessions/${sessionId}/interpretations` && method === "GET") {
    if (scenario !== "pending-acknowledgement") {
      const response = { events: [], omitted_ids: [] } satisfies ListInterpretationEventsResponse;
      await route.fulfill({ json: response });
      return true;
    }
    const signal = installed.pendingAcknowledgement;
    if (signal === null) throw new Error("pending acknowledgement signal missing");
    await signal.promise;
    const stateId = compositionState?.id;
    if (typeof stateId !== "string") throw new Error("seeded state id missing");
    const response = {
      events: [pendingInterpretation(sessionId, stateId)],
      omitted_ids: [],
    } satisfies ListInterpretationEventsResponse;
    await route.fulfill({ json: response });
    return true;
  }
  if (pathname === `/api/sessions/${sessionId}/runs` && method === "GET") {
    installed.telemetry.runHistoryRequests += 1;
    installed.telemetry.runHistoryRequestLog.push({
      url: request.url(),
      timestamp: new Date().toISOString(),
      phase: installed.runHistoryRequestPhase,
    });
    await route.fulfill({ json: scenario === "active-completed-run" ? runFixtures(sessionId) : [] });
    return true;
  }
  if (pathname === "/api/runs/workspace-run-completed/outputs" && method === "GET") {
    await route.fulfill({ json: { run_id: "workspace-run-completed", landscape_run_id: "workspace-landscape-completed", artifacts: [] } });
    return true;
  }
  if (
    scenario === "validation-audit-issues" ||
    scenario === "tall-confirmation-dialog"
  ) {
    const result = scenario === "validation-audit-issues"
      ? validationIssues()
      : tallDialogAcceptedValidation();
    if (pathname === `/api/sessions/${sessionId}/validate` && method === "POST") {
      await route.fulfill({ json: result });
      return true;
    }
    if (pathname === `/api/sessions/${sessionId}/audit-readiness` && method === "GET") {
      await route.fulfill({ json: auditIssues(sessionId, result) });
      return true;
    }
  }
  if (scenario === "multiple-notices") {
    if (pathname === "/api/system/status" && method === "GET") {
      if (
        installed.noticeMode === "recoverable-backend" &&
        !installed.noticeBackendRecovered
      ) {
        await route.fulfill({
          status: 503,
          contentType: "application/json",
          body: JSON.stringify({ detail: "Temporarily unavailable" }),
        });
        return true;
      }
      await route.fulfill({
        json: {
          composer_available: installed.noticeMode === "recoverable-backend",
          composer_model: "deterministic-e2e-model",
          composer_advisor_model: "deterministic-e2e-advisor",
          composer_provider: "playwright-route",
          composer_reason:
            installed.noticeMode === "long-content"
              ? "The Composer provider is unavailable while its operator checks the configured credentials and deployment policy. ".repeat(70)
              : null,
          composer_missing_keys: [],
          composer_timeout_seconds: 180,
        },
      });
      return true;
    }
    if (pathname === "/api/composer-preferences" && method === "GET") {
      await route.fulfill({
        status: 500,
        contentType: "application/json",
        body: JSON.stringify({
          detail:
            installed.noticeMode === "long-content"
              ? "The preferences service could not load this account's saved Composer settings. ".repeat(40)
              : "Preferences remain unavailable",
        }),
      });
      return true;
    }
  }
  return false;
}

async function assertTallDialogLivePreflight(
  page: Page,
  sessionId: string,
  compositionState: CompositionState,
): Promise<void> {
  const token = tokenFromStorageState(await page.context().storageState());
  const ctx = await authedContext(token);
  try {
    const response = await ctx.post(
      `/api/sessions/${sessionId}/validate?state_id=${encodeURIComponent(compositionState.id)}`,
    );
    if (!response.ok()) {
      throw new Error(
        `tall-dialog live preflight failed (${response.status()}): ${(await response.text()).slice(0, 500)}`,
      );
    }
    const result = (await response.json()) as ValidationResult;
    // Exact pin of a VALIDATED pipeline. The fixture seeds every llm stage
    // with its prompt-template review RESOLVED (see the node options above)
    // and the source with the guarantee its stages demand, so the live
    // preflight must report nothing pending and nothing blocking — the
    // same shape the page-side tallDialogAcceptedValidation() mock shows.
    // Until 2026-09-06 this pinned the pre-b3ca8d7fb truth (one pending
    // prompt review per node); that shape is no longer seedable.
    const expected = {
      is_valid: true,
      errors: [] as ValidationResult["errors"],
      blockers: [] as ValidationResult["readiness"]["blockers"],
      execution_ready: true,
    };
    const actual = {
      is_valid: result.is_valid,
      errors: result.errors,
      blockers: result.readiness.blockers,
      execution_ready: result.readiness.execution_ready,
    };
    if (JSON.stringify(actual) !== JSON.stringify(expected)) {
      throw new Error(
        `tall-dialog live preflight must be a validated pipeline (${compositionState.nodes.length} resolved stages, no pending reviews, no blockers): ${JSON.stringify(result)}`,
      );
    }
  } finally {
    await ctx.dispose();
  }
}

export async function installWorkspaceScenario(
  page: Page,
  scenario: WorkspaceScenario,
  options: InstallWorkspaceScenarioOptions = {},
): Promise<string> {
  const token = tokenFromStorageState(await page.context().storageState());
  const ctx = await authedContext(token);
  let sessionId: string;
  try {
    sessionId = (await createSession(ctx, `workspace ${scenario}`)).id;
  } finally {
    await ctx.dispose();
  }
  try {
    const compositionState = scenario === "empty-freeform"
      ? null
      : await seedCanonicalComposition(page, sessionId, scenario);
    if (scenario === "tall-confirmation-dialog" && compositionState !== null) {
      await assertTallDialogLivePreflight(page, sessionId, compositionState);
    }
    const installed: InstalledScenario = {
      sessionId,
      pendingAcknowledgement: scenario === "pending-acknowledgement" ? deferredSignal() : null,
      telemetry: {
        runHistoryRequests: 0,
        runHistoryRequestLog: [],
        tallDialogLivePreflightChecked: scenario === "tall-confirmation-dialog",
      },
      runHistoryRequestPhase: "mount",
      noticeMode: options.noticeMode ?? "long-content",
      noticeBackendRecovered: false,
    };
    INSTALLED_SCENARIOS.set(page, installed);
    await page.route("**/api/**", async (route) => {
      if (!(await fulfillWorkspaceRoute(route, installed, scenario, compositionState))) {
        await route.continue();
      }
    });
    return sessionId;
  } catch (error) {
    const cleanup = await authedContext(token);
    try {
      await deleteSession(cleanup, sessionId);
    } catch (cleanupError) {
      throw new AggregateError(
        [error, cleanupError],
        `workspace scenario ${scenario} failed to install and clean up`,
      );
    } finally {
      await cleanup.dispose();
      INSTALLED_SCENARIOS.delete(page);
    }
    throw error;
  }
}

export async function deleteWorkspaceScenario(page: Page, sessionId: string): Promise<void> {
  INSTALLED_SCENARIOS.get(page)?.pendingAcknowledgement?.release();
  const token = tokenFromStorageState(await page.context().storageState());
  if (!page.isClosed()) {
    // Stop the mounted Composer before deleting its backing session/blob.
    // Navigation cancels old document fetches; networkidle plus unrouteAll's
    // wait mode proves no route handler can continue into cleanup afterwards.
    await page.goto("about:blank", { waitUntil: "load" });
    await page.waitForLoadState("networkidle");
    await page.unrouteAll({ behavior: "wait" });
  }
  const ctx = await authedContext(token);
  try {
    await deleteSession(ctx, sessionId);
  } finally {
    await ctx.dispose();
    INSTALLED_SCENARIOS.delete(page);
  }
}

export function releasePendingAcknowledgement(page: Page): void {
  const signal = INSTALLED_SCENARIOS.get(page)?.pendingAcknowledgement;
  if (signal === null || signal === undefined) throw new Error("no pending acknowledgement fixture");
  signal.release();
}

export function recoverWorkspaceNoticeBackend(page: Page): void {
  const installed = INSTALLED_SCENARIOS.get(page);
  if (installed?.noticeMode !== "recoverable-backend") {
    throw new Error("no recoverable notice backend fixture is installed");
  }
  installed.noticeBackendRecovered = true;
}

export function workspaceScenarioTelemetry(page: Page): WorkspaceScenarioTelemetry {
  const installed = INSTALLED_SCENARIOS.get(page);
  if (installed === undefined) throw new Error("no workspace scenario is installed");
  return installed.telemetry;
}

export function setRunHistoryRequestPhase(
  page: Page,
  phase: RunHistoryRequestPhase,
): void {
  const installed = INSTALLED_SCENARIOS.get(page);
  if (installed === undefined) throw new Error("no workspace scenario is installed");
  installed.runHistoryRequestPhase = phase;
}

export function resetWorkspaceScenarioTelemetry(page: Page): void {
  const installed = INSTALLED_SCENARIOS.get(page);
  if (installed === undefined) throw new Error("no workspace scenario is installed");
  installed.telemetry.runHistoryRequests = 0;
  installed.telemetry.runHistoryRequestLog.length = 0;
}
