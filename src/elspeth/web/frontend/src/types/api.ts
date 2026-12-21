//
// Re-export all types from the hand-written definitions.
// When openapi-typescript generation is available, change this to:
//   export type { ... } from "./api.generated";
//
export type {
  UserProfile,
  Session,
  ChatMessage,
  ChatMessageSegment,
  ToolCall,
  NodeSpec,
  EdgeSpec,
  CompositionState,
  CompositionStateVersion,
  CompositionHistoryEntry,
  PipelineMetadata,
  ComposerDensityDefault,
  ComposerPreferences,
  ComposerProgressSnapshot,
  ComposerProgressPhase,
  ComposerTrustMode,
  CompositionProposal,
  MessageWithStateResponse,
  ProposalLifecycleStatus,
  PluginSummary,
  PluginPolicyFinding,
  PluginPolicyResponse,
  PluginPolicyUnavailableReason,
  ValidationCheck,
  ValidationResult,
  ValidationError,
  ValidationWarning,
  PipelineStatus,
  Run,
  RunEvent,
  RunEventProgress,
  RunEventError,
  RunEventCompleted,
  RunEventCancelled,
  RunProgress,
  ApiError,
  BlobMetadata,
  BlobCategory,
  SecretInventoryItem,
  ReadinessRowId,
  ReadinessStatus,
  ReadinessRow,
  AuditReadinessSnapshot,
  AuditReadinessExplain,
  InlineSourceSummary,
  InlineSourceProvenance,
  BlobCreationModalityWire,
} from "./index";
export type {
  ComposerRecoveryErrorFields,
  ComposerRecoveryError,
  FailedTurn,
  RecoveryTranscriptRow,
} from "./recovery";

// ── Interpretation events (Phase 5b) ───────────────────────────────────────
// Wire shapes for the LLM-interpretation review surface.  See
// ./interpretation.ts for the full per-type docstrings and the closed-enum
// governance.  Re-exported here so consumer code can `import type { ... }
// from "@/types/api"` uniformly with the other session-surface types.

export type {
  InterpretationChoice,
  InterpretationSource,
  InterpretationEvent,
  ListInterpretationEventsResponse,
  InterpretationResolveRequest,
  InterpretationResolveResponse,
  InterpretationOptOutResponse,
  OptOutSummaryResponse,
} from "./interpretation";

// ── Account-level composer preferences (Phase 1B) ──────────────────────────
// Account-scoped row; distinct from the per-session `ComposerPreferences`
// (trust_mode / density_default) re-exported above. The name disambiguator is
// the `User*` prefix — see plan 13 Task 1 review history for the rationale.

// First-run tutorial resume stage (elspeth-918f4434b3). Mirrors the
// backend `TutorialStage` Literal (preferences/models.py) — the frontend
// TutorialStep union minus "welcome" (never persisted; null is the
// no-in-progress-tutorial state).
export type PersistedTutorialStage = "build" | "run" | "audit" | "graduation";

/** Runtime-served sample pages for the ordinary freeform tutorial brief. */
export interface TutorialSampleResponse {
  sample_urls: string[];
}

export interface UserComposerPreferencesPayload {
  freeform_intro_dismissed_at: string | null;
  tutorial_completed_at: string | null;
  // In-progress tutorial resume state; all four null when no tutorial is
  // in progress. run_id/source_data_hash are recorded once the tutorial
  // run completes so the audit step resumes without re-execution.
  tutorial_stage: PersistedTutorialStage | null;
  tutorial_session_id: string | null;
  tutorial_run_id: string | null;
  tutorial_source_data_hash: string | null;
  // Detail level (elspeth-9c11df65f8). false = standard view.
  show_advanced: boolean;
  // Nullable to mirror the backend Panel-U1 contract: when no DB row
  // exists for the user, the GET response represents the in-server
  // default and updated_at is null (no write event has occurred to
  // associate a timestamp with). Every other response carries the real
  // write time. See src/elspeth/web/preferences/models.py.
  updated_at: string | null;
}

export interface UpdateUserComposerPreferencesPayload {
  freeform_intro_dismissed_at?: string | null;
  tutorial_completed_at?: string | null;
  // Absent = unchanged; explicit null = clear. Setting (or clearing)
  // tutorial_completed_at also clears any resume field not supplied in
  // the same PATCH (completion-clears-progress, see backend service).
  tutorial_stage?: PersistedTutorialStage | null;
  tutorial_session_id?: string | null;
  tutorial_run_id?: string | null;
  tutorial_source_data_hash?: string | null;
  show_advanced?: boolean;
  // Request-only completion provenance. A non-null completion requires this
  // discriminator for a non-null completion; never echoed back.
  tutorial_completed_via?: "complete" | "skip" | "exit";
}

// ── First-run tutorial (Phase 4) ───────────────────────────────────────────

export interface TutorialRunRequest {
  session_id: string;
}

/** Read-only admission of the exact saved state that Run will recheck. */
export interface TutorialReadinessResponse {
  state_id: string;
}

/** Response of POST /api/tutorial/cancel. Idempotent best-effort cancel:
 * `cancelled: false` means there was no active run left to stop. */
export interface TutorialCancelResponse {
  cancelled: boolean;
}

export interface TutorialRunOutput {
  rows: Array<Record<string, unknown>>;
  source_data_hash: string;
  // Rows the source discarded at the boundary (on_validation_failure="discard"):
  // recorded for audit but absent from `rows`. Surfaced so dropped rows are visible.
  discarded_row_count: number;
}

export interface TutorialRunResponse {
  run_id: string;
  output: TutorialRunOutput;
}

export interface RunAuditStoryResponse {
  run_id: string;
  session_id: string;
  llm_call_count: number;
  source_data_hash: string;
  started_at: string;
  plugin_versions: Record<string, string>;
  seeded_from_cache: boolean;
  cache_key: string | null;
}

export interface TutorialOrphanCleanupResponse {
  deleted_count: number;
}

// ── Shareable reviews (Phase 6A) ───────────────────────────────────────────
//
// Wire shapes mirroring the strict Pydantic models at
// src/elspeth/web/shareable_reviews/models.py. The frontend treats these as
// Tier-1 inbound (typed parse; shape drift crashes). The audit_readiness
// field on SharedInspectResponse is the Phase 2 AuditReadinessSnapshot
// reused verbatim — the shared inspect view shows the same six-row panel
// the owner saw at mark-time.

import type {
  AuditReadinessSnapshot as _AuditReadinessSnapshot,
  CompositionState as _CompositionState,
  PipelineMetadata as _PipelineMetadata,
} from "./index";

/** Response from POST /api/sessions/{session_id}/mark-ready-for-review. */
export interface MarkReadyForReviewResponse {
  token: string;
  share_url: string;
  expires_at: string;
  payload_digest: string;
}

/** Lifetimes the share dialog offers, in seconds (1 day, 7 days, 30 days). */
export type ShareLifetimeSeconds = 86400 | 604800 | 2592000;

/** Options for POST /api/sessions/{session_id}/mark-ready-for-review. */
export interface MarkReadyOptions {
  allowImport: boolean;
  /** ``null`` sends no lifetime: the server's configured maximum applies. */
  lifetimeSeconds: ShareLifetimeSeconds | null;
  /**
   * The ``manifest_fingerprint`` of the file list the owner was shown. Sent
   * with an importable share, which the server refuses if the files changed
   * since. The share store fills it in from the loaded file list.
   */
  fileManifestFingerprint?: string;
}

/** One file an importable share would carry, as the owner sees it. */
export interface ShareableFile {
  filename: string;
  size_bytes: number;
  used_by: string[];
}

/** Response from GET /api/sessions/{session_id}/shareable-files. */
export interface ShareableFilesResponse {
  files: ShareableFile[];
  importable: boolean;
  not_importable_reason: string | null;
  /** The longest link lifetime this deployment accepts, in seconds. */
  max_lifetime_seconds: number;
  /** Identifies the listed files; ``null`` exactly when they are not importable. */
  manifest_fingerprint: string | null;
}

/** Response from POST /api/sessions/shared/{token}/import. */
export interface SharedImportResponse {
  session_id: string;
  state_id: string;
}

/** A file listed on a shared snapshot (no owner-side usage detail). */
export interface SharedFileSummary {
  filename: string;
  size_bytes: number;
}

/** Response from GET /api/sessions/{session_id}/shareable-link. */
export interface ShareableLinkResponse {
  token: string;
  share_url: string;
  expires_at: string;
  state_id: string;
  payload_digest: string;
}

/** Response from GET /api/sessions/shared/{token}.
 *
 * `pipeline_metadata` and `composition_snapshot` use the canonical
 * front-end shapes (`PipelineMetadata`, `CompositionState`) per plan
 * 19b:100-101 and the FIX-K trust-boundary tightening (Phase 6B
 * gap-analysis). The wire shapes are produced by the strict Pydantic
 * mirrors `PipelineMetadataResponse` / `CompositionStateResponse`
 * (`src/elspeth/web/shareable_reviews/models.py:97-179`).
 *
 * Wire-vs-runtime caveat for `composition_snapshot`: the backend
 * `CompositionState.to_dict()` emits `{version, metadata, sources, nodes,
 * edges, outputs}` — the
 * runtime-only fields on the `CompositionState` interface (`id`,
 * `validation_errors`, `validation_warnings`, `validation_suggestions`)
 * are NOT present on this wire payload. The shared-inspect consumers
 * (notably `GraphMiniView`) read only `.sources`, `.nodes`, `.outputs`,
 * so the absent fields are inert here; treat any downstream consumer
 * that reads `id`/`validation_*` from this surface as a bug.
 */
export interface SharedInspectResponse {
  session_id: string;
  state_id: string;
  pipeline_metadata: _PipelineMetadata;
  composition_snapshot: _CompositionState;
  yaml: string;
  audit_readiness: _AuditReadinessSnapshot;
  /**
   * Opaque identity id of the sharer — what the share token's signature
   * binds. Not human-readable; do not render it as a name.
   */
  created_by_user_id: string;
  /**
   * Human-readable name of the sharer, frozen into the snapshot at
   * mark-time.
   */
  created_by_username: string;
  created_at: string;
  expires_at: string;
  /** Whether the link lets the recipient import a copy of the pipeline. */
  import_allowed: boolean;
  /** Files an import would copy; empty when import is not allowed. */
  files: SharedFileSummary[];
}
