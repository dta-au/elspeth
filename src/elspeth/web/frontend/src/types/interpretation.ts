// ============================================================================
// Interpretation-event protocol types (Phase 5b)
//
// TypeScript mirrors of the pydantic wire schemas for the interpretation
// review surface introduced in Phase 5b.  Source of truth:
//   src/elspeth/web/sessions/schemas.py
//     — InterpretationEventResponse, InterpretationResolveRequest,
//       InterpretationResolveResponse, InterpretationOptOutResponse,
//       ListInterpretationEventsResponse, OptOutSummaryResponse
//   src/elspeth/contracts/composer_interpretation.py
//     — InterpretationChoice, InterpretationSource (StrEnum closed lists)
//
// All field shapes (including nullability) mirror the backend exactly.
// The three structural row shapes (user_approved, auto_interpreted_opt_out,
// auto_interpreted_no_surfaces) are distinguished by `interpretation_source`;
// see InterpretationEventRecord docstring in composer_interpretation.py for
// the per-shape nullability table.  Mirroring the full wire shape here
// (rather than a simplified domain shape) means TS narrows correctly when
// branching on `interpretation_source` and `accepted_value`-vs-null at the
// rendering boundary.
// ============================================================================

import type { CompositionState } from "./index";

// ── Wire constants ──────────────────────────────────────────────────────────

/**
 * Provenance sentinel prefix for backend-auto-surfaced review events.
 *
 * Mirrors `BACKEND_AUTO_SURFACE_TOOL_CALL_PREFIX` in
 * src/elspeth/web/interpretation_state.py. A `tool_call_id` carrying this
 * prefix records that NO LLM tool call produced the event — it is a server
 * obligation (auto-staged prompt-template/model-choice reviews, settlement
 * and repair surfacing) — so it can never match a provider tool call in the
 * transcript and must never be treated as one. Consumers that split server
 * obligations from LLM-authored surfacing key off this prefix (the ratified
 * rule from elspeth-558fa5a321) until provenance gets its own wire field
 * (elspeth-1934652f57).
 */
export const BACKEND_AUTO_SURFACE_TOOL_CALL_PREFIX = "backend_auto_surface:";

// ── Enums (closed lists) ────────────────────────────────────────────────────

/**
 * The user's resolution of an interpretation surface.
 *
 * Mirrors the Python `InterpretationChoice` StrEnum.  CLOSED LIST — adding
 * a value requires (a) amending the Phase 5b plan, (b) extending the
 * Python enum, (c) updating the closed-enum tests, (d) widening this
 * union and the matching backend pydantic Literal.
 *
 *  - pending              — surfaced but not yet resolved (working state).
 *  - accepted_as_drafted  — user accepted the LLM's draft verbatim.
 *  - amended              — user edited the draft and accepted the edit.
 *  - opted_out            — user clicked "stop asking" for this session.
 *  - abandoned            — session ended without resolution (page close,
 *                           timeout).  Phase 11 orphan-cleanup writes this.
 *  - superseded           — a later composition-state commit extinguished
 *                           the reviewed site; the state-commit sweep
 *                           retired the card (never a user action).
 */
export type InterpretationChoice =
  | "pending"
  | "accepted_as_drafted"
  | "amended"
  | "opted_out"
  | "abandoned"
  | "superseded";

/**
 * Structural source of an interpretation event row.
 *
 * Mirrors the Python `InterpretationSource` StrEnum.  CLOSED LIST — adding
 * a value requires the same governance steps as `InterpretationChoice`.
 *
 *  - user_approved                 — LLM surfaced the term; user approved
 *                                    or amended it.  All surface fields
 *                                    (composition_state_id, affected_node_id,
 *                                    tool_call_id, user_term, llm_draft)
 *                                    are populated.
 *  - auto_interpreted_opt_out      — user clicked "stop asking"; the
 *                                    composer-LLM continues to auto-bake.
 *                                    All surface fields are NULL.
 *  - auto_interpreted_no_surfaces  — rate cap exhausted; LLM baked it in
 *                                    without surfacing.  Surface fields
 *                                    NULL; LLM provenance populated.
 */
export type InterpretationSource =
  | "user_approved"
  | "auto_interpreted_opt_out"
  | "auto_interpreted_no_surfaces";

/**
 * What raised a review surface. Mirrors the backend
 * ``InterpretationSurfaceOrigin`` closed enum. Only ``composer_llm`` surfaces
 * carry LLM provenance; the server routes consulted no LLM.
 */
export type InterpretationSurfaceOrigin =
  | "composer_llm"
  | "state_revert"
  | "yaml_import"
  | "e2e_seed";

/**
 * Class of LLM-authored assumption surfaced for review.
 *
 * Mirrors the Python `InterpretationKind` StrEnum.  CLOSED LIST — adding
 * a value requires contract amendment, schema update, closed-enum tests,
 * and writer-path audit.
 */
export const INTERPRETATION_KIND_VALUES = [
  "vague_term",
  "invented_source",
  "llm_prompt_template",
  "pipeline_decision",
  "llm_model_choice",
  "source_data_contract",
] as const;

export type InterpretationKind = (typeof INTERPRETATION_KIND_VALUES)[number];

export function isInterpretationKind(value: unknown): value is InterpretationKind {
  return (
    typeof value === "string" &&
    (INTERPRETATION_KIND_VALUES as readonly string[]).includes(value)
  );
}

// ── Wire-domain shape ────────────────────────────────────────────────────────

/**
 * Wire mirror of `InterpretationEventResponse` (schemas.py).
 *
 * Every field's nullability matches the backend exactly.  The structural
 * row shapes are distinguished by `interpretation_source` — and, for
 * opt-out, by which of two CHECK-permitted shapes the row takes
 * (ck_interpretation_events_opt_out_shape, F-1/F-12):
 *
 *  - user_approved
 *      composition_state_id, affected_node_id, tool_call_id, user_term,
 *      llm_draft are all string.  accepted_value is null until resolved.
 *  - auto_interpreted_opt_out, session-marker shape
 *      The row written when the operator clicks "stop asking":
 *      composition_state_id, affected_node_id, tool_call_id, user_term,
 *      llm_draft are all null.  No LLM was consulted; provenance fields
 *      are also null.
 *  - auto_interpreted_opt_out, surface-specific shape
 *      Written when the composer LLM calls request_interpretation_review
 *      on an opted-out session: born resolved with choice='opted_out' and
 *      REQUIRED non-null surface fields (composition_state_id,
 *      affected_node_id, tool_call_id, user_term, llm_draft,
 *      accepted_value) plus full LLM provenance — the audit trail records
 *      exactly what was baked without review.  A populated user_term on
 *      this shape marks a DECLINED review, not an approval
 *      (elspeth-3a8a843c47).
 *  - auto_interpreted_no_surfaces
 *      Surface fields (composition_state_id, affected_node_id, tool_call_id,
 *      user_term, llm_draft) are all null.  LLM provenance
 *      (model_identifier, model_version, provider, composer_skill_hash)
 *      IS populated — the LLM produced the auto-bake; provenance is
 *      required for audit purposes.
 *
 * Discriminating at the rendering boundary is the right move — and the
 * discriminator for "did the operator approve this?" is `choice`
 * (accepted_as_drafted | amended), owned by
 * `selectApprovedInterpretations` in interpretationEventsStore.  Field
 * presence is never a classification signal: both a user_approved row and
 * a surface-specific opt-out row carry a user_term.  This widened shape
 * preserves the wire contract so narrowing works inside the component
 * switch.
 */
/**
 * One value an open decision is about, as it stands in the draft of its card.
 * Mirrors `DecisionFactResponse` in src/elspeth/web/sessions/schemas.py.
 */
export type DecisionFact = {
  value: string;
  /** Route name, source field, upstream plugin, receiving step, or merge step. */
  label: string | null;
} & (
  | { name: "step_before" | "shield_before"; feeds: string[] }
  | {
      name:
        | "condition"
        | "route"
        | "fork_to"
        | "on_error"
        | "abuse_contact"
        | "scraping_reason"
        | "allowed_hosts"
        | "request"
        | "llm_step"
        | "shield_risk"
        | "whole_row"
        | "model_input"
        | "shield_field"
        | "shield_scope"
        | "source_before"
        | "branch_order"
        | "select_only"
        | "mapping"
        | "removed_field";
      feeds?: [];
    }
);

/**
 * What an open decision card puts before the user. The facts come from the
 * draft, never from the LLM's text. Empty facts on a decision shown by value:
 * the draft does not state the values, and the card offers no acknowledgement.
 */
export interface DecisionMatter {
  /** Whether the card shows the values the decision is about. The server decides it. */
  shown_by_value: boolean;
  facts: DecisionFact[];
  /** Specific reason for a disabled decision, when the server can name the repair. */
  refusal?: string | null;
  /** False when `llm_draft` holds only the marker for a missing text. */
  llm_gave_text: boolean;
}

export interface InterpretationEvent {
  id: string;
  session_id: string;
  // Null for session-marker opt-out and no-surfaces rows; non-null for
  // user_approved AND surface-specific opt-out rows (see shape doc above).
  composition_state_id: string | null;
  // Same nullability split as composition_state_id.
  affected_node_id: string | null;
  tool_call_id: string | null;
  user_term: string | null;
  // Null only for legacy/session-marker rows that do not represent a
  // specific surfaced assumption.
  kind: InterpretationKind | null;
  llm_draft: string | null;
  earlier_answer?: string | null;
  source_summary?: string | null;
  // Every open pipeline_decision from the list response carries it. One
  // without it is a decision the server does not know, and offers no
  // acknowledgement. The server always sends the key; it is optional here
  // because the other kinds never have one.
  decision?: DecisionMatter | null;
  /** Historical file names from a resolved prompt card's verified snapshot. */
  prompt_file_names?: string[];
  // Null until the row is resolved and for session-marker/no-surfaces
  // rows; non-null on surface-specific opt-out rows (= the baked draft).
  accepted_value: string | null;
  choice: InterpretationChoice;
  created_at: string;
  // ISO timestamp; null while pending.
  resolved_at: string | null;
  // Mirrors ProposalEventRecord.actor: originator:role:id or system:{component}.
  actor: string;
  interpretation_source: InterpretationSource;
  // What raised the surface. Null for rows with no surface (session-marker
  // opt-out rows and auto_interpreted_no_surfaces rows). The server always
  // sends the key. A missing origin cannot establish authorship.
  surface_origin?: InterpretationSurfaceOrigin | null;
  // ── LLM provenance bound to the draft author ─────────────────────────────
  // Null when no LLM was consulted: session-marker opt-out rows, and surfaces
  // a server route raised (surface_origin other than "composer_llm").
  // Required for auto_interpreted_no_surfaces rows.
  model_identifier: string | null;
  model_version: string | null;
  provider: string | null;
  // hex SHA-256 of pipeline_composer.md at draft time.
  composer_skill_hash: string | null;
  // hex rfc8785-canonical hash over the active interpretation hash domain.
  // Populated at resolve time; null until then and for opt-out rows.
  arguments_hash: string | null;
  // "v2" once resolved; null until then and for legacy/session opt-out rows.
  hash_domain_version: string | null;
  // F-19: runtime model snapshot at resolve time (may differ from the
  // composer model that produced the draft if a model swap happened
  // between surfacing and resolution).
  runtime_model_identifier_at_resolve: string | null;
  runtime_model_version_at_resolve: string | null;
  // Cross-DB hash anchor: SHA-256 of the versioned effective prompt artifact,
  // including system text and ordered query names/templates.
  approved_prompt_artifact_hash: string | null;
}

// ── Endpoint envelopes ───────────────────────────────────────────────────────

/**
 * Response for GET /api/sessions/{id}/interpretations.
 *
 * Envelope shape (not a bare JSON array) consistent with every other list
 * route on the session surface; future pagination metadata can be added
 * without a breaking wire change.
 */
export interface ListInterpretationEventsResponse {
  events: InterpretationEvent[];
  omitted_ids: string[];
}

/**
 * Request body for POST /api/sessions/{id}/interpretations/{event_id}/resolve.
 *
 * `opted_out` and `abandoned` are NOT valid resolve choices — opt-out goes
 * through a separate route, and abandoned is written by the session-end
 * cleanup job.  `pending` is the pre-resolve state and is also not a valid
 * input.  Hence the request union is narrower than `InterpretationChoice`.
 *
 * `amended_value` is required when `choice === "amended"` and MUST be
 * omitted when `choice === "accepted_as_drafted"`.  The backend
 * model_validator enforces this; the type allows both shapes so the
 * caller can build the request without conditional spreads.
 */
export interface InterpretationResolveRequest {
  choice: "accepted_as_drafted" | "amended";
  amended_value?: string;
  /**
   * The `anchor` of the prompt review snapshot the card displayed. Required
   * for `llm_prompt_template` and refused (422) for every other kind; a
   * different anchor than the event's stored snapshot is 409
   * `prompt_review_stale`.
   */
  reviewed_anchor?: string;
}

/**
 * Response for POST /api/sessions/{id}/interpretations/{event_id}/resolve.
 *
 * Returns the resolved event row PLUS the new composition state produced
 * by patching the affected LLM transform (provenance:
 * `interpretation_resolve`).  Single-envelope shape lets the frontend
 * update its event-list view and composition-state view atomically.
 */
export interface InterpretationResolveResponse {
  event: InterpretationEvent;
  new_state: CompositionState;
}

/**
 * Response for POST /api/sessions/{id}/interpretations/opt_out.
 *
 * `interpretation_review_disabled` is always `true` on success; surfaced
 * explicitly so the caller can re-render the toggle without a follow-up
 * GET.  `opted_out_at` is the persisted timestamp tied to the
 * interpretation_events_table opt-out row written in the same transaction.
 */
export interface InterpretationOptOutResponse {
  session_id: string;
  interpretation_review_disabled: boolean;
  opted_out_at: string;
}

/**
 * Response for GET /api/sessions/{id}/interpretations/opt_out_summary.
 *
 * Per F-22: after a session has opted out of interpretation review, the
 * composer-LLM continues to auto-bake interpretations (now flagged as
 * `auto_interpreted_opt_out`) and may also write
 * `auto_interpreted_no_surfaces` rows when the rate cap is exhausted.
 * This route lets a user retroactively review every auto-baked
 * interpretation produced during the opted-out portion of the session,
 * closing the audit gap of "click opt-out once, dozens of
 * auto-interpretations accumulate invisibly."
 *
 * Returns rows of both `auto_interpreted_opt_out` and
 * `auto_interpreted_no_surfaces` interpretation_source, ordered by
 * created_at.  `user_approved` rows are excluded; the standard list
 * route is the right surface for those.
 *
 * Envelope shape matches `ListInterpretationEventsResponse` so the two
 * list routes have consistent wire ergonomics.
 */
export interface OptOutSummaryResponse {
  events: InterpretationEvent[];
  omitted_ids: string[];
}

/**
 * Immutable review evidence for a prompt card, inline (`bindings: []`) or
 * file-backed. The card renders from it and approves its `anchor`.
 */
export interface PromptReviewSnapshotResponse {
  version: 1;
  session_id: string;
  node_id: string;
  event_id: string;
  authored_surface: Record<string, unknown>;
  bindings: Array<{
    field_path: string;
    blob_id: string;
    content_sha256: string;
    encoding: "utf-8";
    byte_length: number;
    filename: string;
    creation_modality: string;
    created_by: string;
    provenance: Record<string, string | null>;
    text: string;
  }>;
  anchor: string;
  effective_artifact_hash: string | null;
  is_live_review: boolean;
}
