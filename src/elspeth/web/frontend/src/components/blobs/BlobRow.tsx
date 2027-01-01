// src/components/blobs/BlobRow.tsx
import { blobTime } from "@/lib/blobIdentity";
import { useId, useMemo, useState } from "react";
import { previewBlobContentSnippet } from "@/api/client";
import { Button, Icon, StructuredJsonPreview, type IconName } from "@/components/ui";
import { useShowAdvanced } from "@/stores/preferencesStore";
import { optionLabel } from "@/components/inspector/OptionRows";
import type { BlobMetadata } from "@/types/api";
import { BreakableName } from "./BreakableName";
import {
  describeStructuralSummary,
  normalizeMimeType,
  summarizeContentStructure,
} from "@/utils/contentStructure";

const PREVIEWABLE_MIME_TYPES = new Set([
  "text/plain",
  "text/csv",
  "application/json",
  "application/x-jsonlines",
]);

const MAX_PREVIEW_CHARS = 5000;

interface BlobRowProps {
  blob: BlobMetadata;
  label?: string;
  sessionId: string;
  onDownload: (blobId: string) => void;
  onDelete: (blobId: string) => void;
  onUseAsInput: (blob: BlobMetadata) => void;
  /** Disables the Use-as-input compose entry point while a freeform compose
   *  is in flight (elspeth-3f38ebb1b5) or the session is still loading.
   *  Preview/download/delete stay live. */
  useAsInputDisabled?: boolean;
  attachedFields?: readonly string[];
  selectedNodeLabel?: string | null;
  focused?: boolean;
  /** Opens the prompt editor for this file. Absent with `editRefusal` set: the control shows, disabled. */
  onEditPrompt?: () => void;
  /** Why a save of this prompt file would be refused, or why it cannot be opened at all. */
  editRefusal?: string;
  /** Opens the file wiring pad; absent for a file that cannot hold prompt text. */
  onWire?: () => void;
  /** Why the wiring pad cannot open for this file right now; null or absent when it can. */
  wiringDisabledReason?: string | null;
  onSelect?: () => void;
}

function attachedFieldLabel(fieldPath: string): string {
  const parts = fieldPath.split(".");
  if (parts[0] === "queries" && parts[2] === "template") {
    return `${optionLabel("prompt_template")}, query ${parts[1]}`;
  }
  return optionLabel(parts[0]);
}

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function creatorBadge(createdBy: BlobMetadata["created_by"]): IconName {
  switch (createdBy) {
    case "user":
      return "user";
    case "assistant":
      return "assistant";
    case "pipeline":
      return "pipeline";
  }
}

function creatorBadgeLabel(createdBy: BlobMetadata["created_by"]): string {
  switch (createdBy) {
    case "user":
      return "Created by user";
    case "assistant":
      return "Created by Composer";
    case "pipeline":
      return "Created by pipeline";
  }
}

function statusIndicator(status: string): {
  color: string;
  label: string;
  icon: IconName;
} {
  switch (status) {
    case "ready":
      return { color: "var(--color-success)", label: "Ready", icon: "status-ready" };
    case "pending":
      return { color: "var(--color-warning)", label: "Pending", icon: "status-pending" };
    case "error":
      return { color: "var(--color-error)", label: "Error", icon: "status-error" };
    default:
      return {
        color: "var(--color-text-muted)",
        label: status,
        icon: "status-unknown",
      };
  }
}

export function BlobRow({
  blob,
  label = blob.filename,
  sessionId,
  onDownload,
  onDelete,
  onUseAsInput,
  useAsInputDisabled = false,
  attachedFields,
  selectedNodeLabel,
  focused = false,
  onEditPrompt,
  editRefusal,
  onWire,
  wiringDisabledReason = null,
  onSelect,
}: BlobRowProps) {
  const chipId = useId();
  const editRefusalId = useId();
  const wiringReasonId = useId();
  const attached = selectedNodeLabel !== null && selectedNodeLabel !== undefined && (attachedFields?.length ?? 0) > 0;
  const status = statusIndicator(blob.status);
  const creatorLabel = creatorBadgeLabel(blob.created_by);
  const normalizedMimeType = normalizeMimeType(blob.mime_type);
  const canPreview = PREVIEWABLE_MIME_TYPES.has(normalizedMimeType);

  const [previewOpen, setPreviewOpen] = useState(false);
  const [previewContent, setPreviewContent] = useState<string | null>(null);
  const [previewTruncated, setPreviewTruncated] = useState(false);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState<string | null>(null);

  const handleTogglePreview = async () => {
    if (previewOpen) {
      setPreviewOpen(false);
      return;
    }

    setPreviewOpen(true);

    // Only fetch if we haven't cached the content yet
    if (previewContent !== null) return;

    setPreviewLoading(true);
    setPreviewError(null);
    try {
      const preview = await previewBlobContentSnippet(
        sessionId,
        blob.id,
        MAX_PREVIEW_CHARS,
      );
      setPreviewContent(preview.text);
      setPreviewTruncated(preview.truncated);
    } catch (err: unknown) {
      const message = err instanceof Error ? err.message : "Failed to load preview";
      setPreviewError(message);
    } finally {
      setPreviewLoading(false);
    }
  };

  const truncated =
    previewContent !== null &&
    (previewTruncated || previewContent.length > MAX_PREVIEW_CHARS);
  const displayContent =
    previewContent !== null && truncated
      ? previewContent.slice(0, MAX_PREVIEW_CHARS)
      : previewContent;

  // Structural self-disclosure (T-3): static introspection of the preview
  // content already fetched above — no additional network call. Honest by
  // design: a truncated/ragged/oversized/unparseable body surfaces a plain
  // caveat instead of a guessed row count (see contentStructure.ts).
  const structuralSummary = useMemo(() => {
    if (previewContent === null) return null;
    return summarizeContentStructure(normalizedMimeType, previewContent, { truncated });
  }, [previewContent, truncated, normalizedMimeType]);
  const showAdvanced = useShowAdvanced();
  // The row/column counts are structural introspection — engineer register,
  // gated (elspeth-f1394307e3). structuralSummary.caveat is NOT gated: a
  // ragged/unterminated-quote/oversized/unparseable body must disclose that at
  // every detail level, because nothing else in the row says so. (Truncation
  // is the one case the preview <pre> already covers with its own
  // "... (truncated)" span at :286-290; the rest have no counterpart.)
  const structuralSummaryLine = showAdvanced && structuralSummary
    ? describeStructuralSummary(structuralSummary)
    : null;

  return (
    // The row divider is CSS, not an inline style (elspeth-a1a1b62aa9): the
    // last-row exception — suppressing the border that would otherwise stack
    // on .chat-input's border-top as a doubled seam — cannot be expressed from
    // JSX at all, because a row cannot know it is last. The open/closed state
    // is published as a class so blobs.css can own both cases.
    <div
      className={["blob-row-item", previewOpen && "blob-row-item--preview-open", attached && "blob-row-item--attached", focused && "blob-row-item--focused"].filter(Boolean).join(" ")}
      data-blob-id={blob.id}
      role="group"
      aria-label={label}
      tabIndex={-1}
      onClick={onSelect}
    >
      <div className="blob-row blob-row-container">
        {/* Status indicator: shape icon (non-colour cue) + accessible name. */}
        <span
          className="blob-row-status-dot"
          role="img"
          aria-label={status.label}
          title={status.label}
          style={{
            color: status.color,
          }}
        >
          <Icon name={status.icon} />
        </span>

        {/* Creator badge */}
        <span
          className="blob-row-creator"
          role="img"
          aria-label={creatorLabel}
          title={creatorLabel}
        >
          <Icon name={creatorBadge(blob.created_by)} />
        </span>

        {/* Filename */}
        <span
          className="blob-row-filename"
          title={label}
          aria-describedby={attached ? chipId : undefined}
        >
          <BreakableName name={label} />
        </span>

        {attached && (
          <span className="blob-row-attached-chip" id={chipId} title={editRefusal ?? attachedFields?.join(", ")}>
            {focused && "Selected · "}Used by {selectedNodeLabel}: {attachedFields?.map(attachedFieldLabel).join(", ")}
          </span>
        )}

        {/* Size */}
        <span className="blob-row-size">
          {formatBytes(blob.size_bytes)} · {blobTime(blob)}
        </span>

        {/* Actions, on their own line under the name at every width: the
            text action leads at the start, the icon actions keep the same
            places at the end of every row. */}
        <div className="blob-row-actions">
          {(onEditPrompt || editRefusal) && <>
            <Button type="button" variant="ghost" compact className="blob-row-edit-prompt" onClick={onEditPrompt} aria-disabled={onEditPrompt === undefined} title={editRefusal}
              aria-label={`Edit prompt ${label}`}
              aria-describedby={[attached ? chipId : null, editRefusal ? editRefusalId : null].filter((id) => id !== null).join(" ") || undefined}>Edit prompt</Button>
            {editRefusal && <span className="sr-only" id={editRefusalId}>{editRefusal}</span>}
          </>}
          {onWire && (
            <>
              {/* aria-disabled, not disabled: the control stays focusable and
                  says why it is unavailable, like Edit prompt beside it. */}
              <Button
                variant="bare"
                onClick={() => { if (wiringDisabledReason === null) onWire(); }}
                title={wiringDisabledReason ?? "Open file wiring pad"}
                aria-label={`Wiring ${label}`}
                className="blob-action-btn"
                aria-disabled={wiringDisabledReason !== null}
                aria-describedby={[attached ? chipId : null, wiringDisabledReason !== null ? wiringReasonId : null]
                  .filter((id) => id !== null).join(" ") || undefined}
              >
                <Icon name="pipeline" />
              </Button>
              {wiringDisabledReason !== null && <span className="sr-only" id={wiringReasonId}>{wiringDisabledReason}</span>}
            </>
          )}
          {canPreview && blob.status === "ready" && (
            <Button
              variant="bare"
              onClick={handleTogglePreview}
              title={previewOpen ? "Hide preview" : "Preview content"}
              aria-label={`${previewOpen ? "Hide" : "Preview"} ${label}`}
              aria-expanded={previewOpen}
              className="blob-action-btn"
              aria-describedby={attached ? chipId : undefined}
            >
              <Icon name="eye" />
            </Button>
          )}
          {blob.status === "ready" && (
            <>
              <Button
                variant="bare"
                onClick={() => onUseAsInput(blob)}
                title="Use as pipeline input"
                aria-label={`Use ${label} as input`}
                className="blob-action-btn"
                aria-describedby={attached ? chipId : undefined}
                disabled={useAsInputDisabled}
              >
                <Icon name="play" />
              </Button>
              <Button
                variant="bare"
                onClick={() => onDownload(blob.id)}
                title="Download"
                aria-label={`Download ${label}`}
                className="blob-action-btn"
                aria-describedby={attached ? chipId : undefined}
              >
                <Icon name="download" />
              </Button>
            </>
          )}
          {/* Neutral trigger by recorded decision (elspeth-50fd9b04e0):
              destructive pattern is neutral trigger + red CONFIRM step. The
              red step is the variant="danger" ConfirmDialog BlobManager opens
              for this request — do not repaint this trigger red. */}
          <Button
            variant="bare"
            onClick={() => onDelete(blob.id)}
            title="Delete"
            aria-label={`Delete ${label}`}
            className="blob-action-btn"
            aria-describedby={attached ? chipId : undefined}
          >
            <Icon name="trash" />
          </Button>
        </div>
      </div>

      {editRefusal && previewOpen && <p className="blob-row-edit-refusal">{editRefusal}</p>}

      {/* Preview panel */}
      {previewOpen && (
        <div className="blob-row-preview">
          {previewLoading && (
            <div className="blob-row-preview-loading">
              Loading preview...
            </div>
          )}
          {previewError && (
            <div className="blob-row-preview-error">
              {previewError}
            </div>
          )}
          {structuralSummary &&
            structuralSummary.format !== "unsupported" &&
            !previewLoading &&
            !previewError &&
            (structuralSummary.caveat !== null || structuralSummaryLine !== null) && (
              <div className="blob-row-structure" data-testid="blob-row-structure">
                {structuralSummary.caveat && (
                  <p className="blob-row-structure-caveat">{structuralSummary.caveat}</p>
                )}
                {structuralSummaryLine && (
                  <p className="blob-row-structure-summary">{structuralSummaryLine}</p>
                )}
              </div>
            )}
          {displayContent !== null &&
            !previewLoading &&
            (normalizedMimeType === "application/json" ? (
              <StructuredJsonPreview
                text={displayContent}
                truncated={truncated}
              />
            ) : (
              <pre className="blob-row-preview-pre">
                {displayContent}
                {truncated && (
                  <span className="blob-row-preview-truncated">
                    {"\n... (truncated)"}
                  </span>
                )}
              </pre>
            ))}
        </div>
      )}
    </div>
  );
}
