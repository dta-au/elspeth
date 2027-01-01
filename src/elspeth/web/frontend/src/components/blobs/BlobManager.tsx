// src/components/blobs/BlobManager.tsx
import { blobLabel } from "@/lib/blobIdentity";
import { useEffect, useId, useLayoutEffect, useRef, useCallback, useMemo, useState } from "react";
import { blobBannerMessages, canRetryUpload, useBlobStore } from "@/stores/blobStore";
import { UPLOAD_READERS_NOTE } from "@/utils/bytes";
import { useSessionStore } from "@/stores/sessionStore";
import { setComposerBoundDraft } from "@/stores/composerDraftStore";
import { sortedSourceEntries, sourceComponentId } from "@/utils/compositionState";
import { AlertBanner, Button, Icon, Input } from "@/components/ui";
import { ConfirmDialog } from "@/components/common/ConfirmDialog";
import { BlobRow } from "./BlobRow";
import { IdentityStorageTotal } from "./IdentityStorageTotal";
import type { BlobMetadata, BlobCategory } from "@/types/api";
import { componentOptionsById, isPromptTextMimeType, optionBlobReferences, promptFileBindings, promptFileEditability } from "@/lib/blobBindings";
import { useInterpretationEventsStore } from "@/stores/interpretationEventsStore";
import { useComposer } from "@/hooks/useComposer";
import { FileWiringPad } from "./FileWiringPad";
import { COMPOSE_LOADING_SESSION_MESSAGE } from "@/config/composer";

interface BlobManagerProps {
  onUseAsInput: (blob: BlobMetadata) => void;
}

/**
 * Categorize a blob into source/sink/other based on who created it.
 * - User uploads → source files (pipeline inputs)
 * - Pipeline outputs → sink files (results)
 * - Assistant-created → other (prompts, templates, config)
 */
function categorizeBlob(blob: BlobMetadata): BlobCategory {
  if (blob.created_by === "user") return "source";
  if (blob.created_by === "pipeline") return "sink";
  return "other";
}

const CATEGORY_LABELS: Record<BlobCategory, string> = {
  source: "Source files",
  sink: "Output files",
  other: "Other files",
};

const CATEGORY_ORDER: BlobCategory[] = ["source", "sink", "other"];

/**
 * Collapsible blob manager panel with categorized folders.
 * Shows session-scoped files grouped by source/output/other
 * with upload, download, delete, and "use as input" actions.
 */
export function BlobManager({ onUseAsInput }: BlobManagerProps) {
  const activeSessionId = useSessionStore((s) => s.activeSessionId);
  const selectedNodeId = useSessionStore((s) => s.selectedNodeId);
  const compositionState = useSessionStore((s) => s.compositionState);
  // Use-as-input and the wiring pad are compose entry points: disable them
  // while a freeform compose is in flight (elspeth-3f38ebb1b5) or the session
  // has not finished loading, so the manager cannot offer a compose the store
  // admission gate (sessionStore composeRequest) would silently refuse. The
  // chat box gates on the same two flags (ChatInput awaitingComposeTimeout).
  const isComposing = useSessionStore((s) => s.isComposing);
  const composeReady = useSessionStore((s) => s.compositionStateLoaded);
  const requestInFlight = useSessionStore((s) => activeSessionId !== null && s.composeRequests.has(activeSessionId));
  const { sendMessage } = useComposer();
  // The file wiring pad is bound to the session, file and graph state it was
  // opened on; a change to any of them refuses the connection until reopened.
  const [pendingWire, setPendingWire] = useState<{ blob: BlobMetadata; sessionId: string; stateId: string | null } | null>(null);
  // `seq` re-keys the pad's alert so a repeated refusal is announced again.
  const [wireSendRefusal, setWireSendRefusal] = useState<{ message: string; seq: number } | null>(null);
  const pending = useInterpretationEventsStore((s) => activeSessionId ? s.pendingBySession[activeSessionId] : undefined);
  const { blobs, isLoading, error, listError, listLoadFailed, listCurrent, listStale, activeSessionId: blobSessionId, loadBlobs, uploadBlob, deleteBlob, downloadBlob } =
    useBlobStore();
  // Read for this activation: a stale list (a turn since the read) still shows
  // its rows; only a current list can say a file is absent.
  const listRead = listCurrent || listStale;
  const bannerMessages = blobBannerMessages(error, listError);
  const revealRequest = useBlobStore((s) => s.revealRequest);
  const focusedBlobId = useBlobStore((s) => s.focusedBlobId);
  const [revealMissMessage, setRevealMissMessage] = useState<string | null>(null);
  const statusRef = useRef<HTMLParagraphElement>(null);
  const previousSelectedNode = useRef(selectedNodeId);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLDivElement>(null);
  // Narrows the list by file name; in memory, per mount.
  const [fileFilter, setFileFilter] = useState("");
  const filterId = useId();
  const lastScrolledSelection = useRef<string | null>(null);

  const attached = useMemo(() => {
    const fieldsByBlob = new Map<string, string[]>();
    const options = componentOptionsById(compositionState, selectedNodeId);
    if (options === null) return fieldsByBlob;
    for (const { blobId, fieldPath } of optionBlobReferences(options)) {
      const fields = fieldsByBlob.get(blobId) ?? [];
      if (!fields.includes(fieldPath)) fields.push(fieldPath);
      fieldsByBlob.set(blobId, fields);
    }
    return fieldsByBlob;
  }, [compositionState, selectedNodeId]);

  const listBelongsToSession = blobSessionId === activeSessionId;
  const listComplete = !isLoading && listBelongsToSession && listCurrent && listError === null;
  const matchedIds = useMemo(
    () => new Set(blobs.filter((blob) => attached.has(blob.id.toLowerCase())).map((blob) => blob.id.toLowerCase())),
    [attached, blobs],
  );
  const missingCount = listComplete ? attached.size - matchedIds.size : 0;
  const promptBindings = useMemo(() => promptFileBindings(compositionState), [compositionState]);
  const wireFile = pendingWire ? blobs.find((blob) => blob.id === pendingWire.blob.id) : undefined;
  const wiringDisabledReason = !composeReady ? COMPOSE_LOADING_SESSION_MESSAGE
    : isComposing || requestInFlight ? "Wait for Composer to finish before connecting this file."
    : !wireFile || !listBelongsToSession || isLoading || wireFile.status !== "ready" || wireFile.content_hash !== pendingWire?.blob.content_hash
      ? "This file changed or is unavailable. Close the wiring pad and reopen it."
      : (compositionState?.id ?? null) !== pendingWire?.stateId ? "The graph changed. Close the wiring pad and reopen it." : null;

  useEffect(() => {
    // A pad opened in another session never comes back when that session is reopened.
    setPendingWire(null);
  }, [activeSessionId]);

  useEffect(() => {
    if (previousSelectedNode.current !== selectedNodeId) {
      previousSelectedNode.current = selectedNodeId;
      useBlobStore.setState({ focusedBlobId: null });
      setRevealMissMessage(null);
    }
  }, [selectedNodeId]);

  useLayoutEffect(() => {
    if (activeSessionId) void loadBlobs(activeSessionId);
  }, [activeSessionId, loadBlobs]);

  useLayoutEffect(() => {
    if (isLoading && listBelongsToSession) setRevealMissMessage(null);
  }, [isLoading, listBelongsToSession]);

  useLayoutEffect(() => {
    // Read loading from the store, not this render's closure: the mount-time
    // loadBlobs above runs first in this same commit and flips isLoading
    // synchronously. Acting on the stale `false` would focus a cached row the
    // "Loading..." render then unmounts, and consume the request with it.
    // An unread list shows "Loading files…" with no rows: wait for the read
    // instead of consuming the request as a miss.
    if (!revealRequest || revealRequest.sessionId !== activeSessionId || useBlobStore.getState().isLoading || !listBelongsToSession || !listRead) return;
    const hiddenPane = listRef.current?.closest("[hidden], [inert]");
    if (hiddenPane) {
      const observer = new MutationObserver(() => {
        if (!hiddenPane.hasAttribute("hidden") && !hiddenPane.hasAttribute("inert")) {
          observer.disconnect();
          const current = useBlobStore.getState().revealRequest;
          if (current?.seq === revealRequest.seq) useBlobStore.setState({ revealRequest: { ...current } });
        }
      });
      observer.observe(hiddenPane, { attributes: true, attributeFilter: ["hidden", "inert"] });
      return () => observer.disconnect();
    }
    const row = Array.from(listRef.current?.querySelectorAll<HTMLElement>(".blob-row-item") ?? [])
      .find((item) => item.dataset.blobId?.toLowerCase() === revealRequest.blobId.toLowerCase());
    // A file the filter hides is still in the session: clear the filter and
    // reveal it on the next pass instead of reporting it missing.
    if (!row && fileFilter !== "" && blobs.some((blob) => blob.id.toLowerCase() === revealRequest.blobId.toLowerCase())) {
      setFileFilter("");
      return;
    }
    // A stale list (a turn since the read) may lack a file the turn created:
    // keep the request until the list is current rather than report a miss.
    if (!row && !listCurrent) return;
    if (row) {
      setRevealMissMessage(null);
      row.scrollIntoView?.({ block: "nearest" });
      row.focus({ preventScroll: true });
    } else {
      setRevealMissMessage(listComplete ? `${revealRequest.filename} (${revealRequest.blobId}) is no longer in this session` : "File name unavailable");
      useBlobStore.setState({ focusedBlobId: null });
      statusRef.current?.focus({ preventScroll: true });
    }
    useBlobStore.getState().consumeRevealRequest(revealRequest.seq);
  }, [revealRequest, activeSessionId, isLoading, listBelongsToSession, listRead, listCurrent, listComplete, blobs, fileFilter]);

  useEffect(() => {
    if (selectedNodeId === null) {
      lastScrolledSelection.current = null;
      return;
    }
    if (lastScrolledSelection.current === selectedNodeId || isLoading || !listBelongsToSession || !listRead) return;
    const firstRow = Array.from(listRef.current?.querySelectorAll<HTMLElement>(".blob-row-item") ?? [])
      .find((row) => attached.has(row.dataset.blobId?.toLowerCase() ?? ""));
    // A stale list may lack the attached file a turn just created: scroll once current.
    if (!firstRow && !listCurrent) return;
    if (firstRow) firstRow.scrollIntoView?.({ block: "nearest", behavior: "auto" });
    lastScrolledSelection.current = selectedNodeId;
  }, [selectedNodeId, attached, isLoading, listBelongsToSession, listRead, listCurrent, blobs]);
  // Blob queued for deletion, awaiting confirmation. Blobs are pipeline
  // inputs/outputs, so deletion is irreversible data loss (WCAG 3.3.4). We
  // capture the session the blob belongs to alongside the blob: if the active
  // session changes while the dialog is open (e.g. via the global Ctrl/Cmd+N
  // shortcut), the delete must still target the originating session, not
  // whichever session happens to be active at confirmation time.
  const [pendingDelete, setPendingDelete] = useState<{ blob: BlobMetadata; sessionId: string } | null>(null);
  const draftUnavailable = useSessionStore((s) => s.unavailableCompositionHead !== null);
  const focused = focusedBlobId && blobs.find((blob) => blob.id.toLowerCase() === focusedBlobId.toLowerCase());
  const deleteMessage = useMemo(() => {
    if (!pendingDelete) return "";
    const question = `Delete "${blobLabel(pendingDelete.blob, blobs)}"? This cannot be undone.`;
    if (!composeReady || draftUnavailable || !listComplete || pendingDelete.sessionId !== activeSessionId
      || (compositionState && compositionState.session_id !== activeSessionId)) {
      return `${question} We cannot tell whether the pipeline uses this file.`;
    }
    if (!compositionState) return question;
    const id = pendingDelete.blob.id.toLowerCase();
    const usesFile = (options: Record<string, unknown>) => optionBlobReferences(options).some((ref) => ref.blobId === id);
    const steps = [
      ...sortedSourceEntries(compositionState).filter(([, source]) => usesFile(source.options)).map(([name]) => sourceComponentId(name)),
      ...compositionState.nodes.filter((node) => usesFile(node.options)).map((node) => node.id),
      ...compositionState.outputs.filter((output) => usesFile(output.options)).map((output) => output.name),
    ];
    if (!steps.length) return question;
    const names = steps.slice(0, 3).join(", ") + (steps.length > 3 ? ` and ${steps.length - 3} more` : "");
    return `${question} Used by ${names}. If you delete this file, the pipeline cannot run until you connect another file.`;
  }, [pendingDelete, blobs, composeReady, draftUnavailable, listComplete, activeSessionId, compositionState]);
  // The file being uploaded from this panel, while the upload is in flight.
  const [uploadingName, setUploadingName] = useState<string | null>(null);
  const [retry, setRetry] = useState<{session: string; button: React.ReactNode} | null>(null);

  const fileQuery = fileFilter.trim().toLowerCase();
  const visibleBlobs = useMemo(() => fileQuery === "" ? blobs
    : blobs.filter((blob) => blob.filename.toLowerCase().includes(fileQuery)), [blobs, fileQuery]);
  const grouped = useMemo(() => {
    const groups: Record<BlobCategory, BlobMetadata[]> = {
      source: [],
      sink: [],
      other: [],
    };
    for (const blob of visibleBlobs) {
      groups[categorizeBlob(blob)].push(blob);
    }
    return groups;
  }, [visibleBlobs]);

  const handleUpload = useCallback(
    async (e: React.ChangeEvent<HTMLInputElement>, file = e.target.files?.[0]) => {
      if (!file || !activeSessionId) return;
      setRetry(null);
      setUploadingName(file.name);
      try {
        await uploadBlob(activeSessionId, file);
      } catch (err) {
        if (canRetryUpload(err)) setRetry({session: activeSessionId, button: <Button onClick={() => void handleUpload(e, file)}>Retry {file.name}</Button>});
      } finally {
        setUploadingName(null);
        if (fileInputRef.current) {
          fileInputRef.current.value = "";
        }
      }
    },
    [activeSessionId, uploadBlob],
  );

  // Row delete buttons only *request* deletion; the actual delete fires from
  // confirmDelete once the user confirms in the dialog.
  const handleRequestDelete = useCallback(
    (blobId: string) => {
      if (!activeSessionId) return;
      const blob = blobs.find((b) => b.id === blobId);
      if (!blob) return;
      setPendingDelete({ blob, sessionId: activeSessionId });
    },
    [blobs, activeSessionId],
  );

  const confirmDelete = useCallback(() => {
    if (!pendingDelete) return;
    // Use the session captured when deletion was requested, not the current
    // activeSessionId — they can differ if the session changed mid-dialog.
    deleteBlob(pendingDelete.sessionId, pendingDelete.blob.id);
    setPendingDelete(null);
  }, [pendingDelete, deleteBlob]);

  const handleDownload = useCallback(
    (blobId: string) => {
      if (!activeSessionId) return;
      downloadBlob(activeSessionId, blobId);
    },
    [activeSessionId, downloadBlob],
  );

  const close = () => {
    useBlobStore.getState().setFileManagerOpen(false);
    useBlobStore.getState().returnToRevealTrigger();
  };

  if (!activeSessionId) return null;

  return (
    <div
      className="blob-manager blob-manager-container"
      onKeyDown={(event) => { if (event.key === "Escape") { event.stopPropagation(); close(); } }}
    >
      {/* Header */}
      <div className="blob-manager-header">
        {/* No count until the list has been read: "Files (0)" while loading
            or after a failed read would say the session has no files. */}
        <span className="blob-manager-title">
          Files{!isLoading && listCurrent && !listLoadFailed && ` (${blobs.length})`}
        </span>
        <IdentityStorageTotal refreshKey={`${activeSessionId}:${blobs.map((blob) => `${blob.id}:${blob.size_bytes}`).join(",")}`} />
        {/* Label-only, and its accessible name IS its visible text
            (elspeth-29eef452a8). The label used to read "+ Upload" against an
            aria-label of "Upload file": a typed plus sign is a glyph drawn in
            the 12px UI font, so it matched neither the weight nor the optical
            size of the stroked SVGs in the rows directly below it, and the
            accessible name did not contain the visible label, which breaks
            voice-control targeting by visible text (WCAG 2.5.3). Dropping the
            redundant aria-label is what keeps the two in step — do not
            reintroduce one that says something else. */}
        <Button
          onClick={() => fileInputRef.current?.click()}
          className="blob-manager-upload-btn"
          disabled={uploadingName !== null}
        >
          {uploadingName !== null ? "Uploading…" : "Upload"}
        </Button>
        {retry?.session === activeSessionId && retry.button}
        {/* Mounted at rest (empty, visually hidden) so the in-progress text is
            announced. A live region, not a second role=status: the panel's
            status line below stays the one status. */}
        <span aria-live="polite" className="sr-only">
          {uploadingName !== null ? `Uploading ${uploadingName}…` : ""}
        </span>
        {/* The design system's ghost compact button, last in the header like
            every panel's close control. The accessible name starts with the
            visible label (WCAG 2.5.3). */}
        <Button type="button" variant="ghost" compact aria-label="Close file manager" onClick={close}>
          <Icon name="cross" /> Close
        </Button>
        <Input
          ref={fileInputRef}
          type="file"
          onChange={handleUpload}
          style={{ display: "none" }}
          aria-hidden="true"
          tabIndex={-1}
        />
      </div>

      <p className="field-hint">{UPLOAD_READERS_NOTE}</p>
      <p ref={statusRef} tabIndex={-1} className="blob-manager-attached-summary" role="status" aria-live="polite">
        {revealMissMessage ?? (selectedNodeId && attached.size > 0 && listBelongsToSession && listError === null ? <>
          {isLoading ? `Checking files used by ${selectedNodeId}` : `${matchedIds.size} ${matchedIds.size === 1 ? "file" : "files"} used by ${selectedNodeId}`}
          {missingCount > 0 && ` · ${missingCount} attached ${missingCount === 1 ? "file is" : "files are"} not in this session`}
          {focused && ` · Showing ${blobLabel(focused, blobs)}.`}
        </> : "")}
      </p>

      {/* Error */}
      {bannerMessages.length > 0 && (
        <AlertBanner
          className="blob-manager-error"
          action={listLoadFailed && activeSessionId ? (
            // The same list read the panel makes on open, issued again.
            <Button type="button" variant="ghost" compact onClick={() => void loadBlobs(activeSessionId)}>Retry</Button>
          ) : null}
        >
          {bannerMessages.map((message) => <span key={message} style={{ display: "block" }}>{message}</span>)}
        </AlertBanner>
      )}

      {!isLoading && blobs.length > 0 && <div className="blob-manager-filter">
        <label htmlFor={`${filterId}-input`}>Filter files</label>
        <Input id={`${filterId}-input`} type="search" value={fileFilter} onChange={(event) => setFileFilter(event.target.value)}
          autoComplete="off" spellCheck={false} />
        {fileQuery !== "" && <span className="blob-manager-filter-count">{visibleBlobs.length} of {blobs.length}</span>}
      </div>}

      {/* Categorized file list */}
      <div className="blob-manager-list" ref={listRef}>
        {/* A stale empty list cannot say "No files yet": the turn may have added one. */}
        {isLoading || !listRead || (blobs.length === 0 && !listCurrent) ? (
          <div className="blob-manager-loading" role="status">
            Loading files…
          </div>
        ) : blobs.length === 0 ? (
          listError === null && <div className="blob-manager-empty">
            No files yet. Upload a file to get started.
          </div>
        ) : visibleBlobs.length === 0 ? (
          <div className="blob-manager-empty">
            No file name matches this filter.
          </div>
        ) : (
          CATEGORY_ORDER.map((category) => {
            const categoryBlobs = grouped[category];
            if (categoryBlobs.length === 0) return null;
            return (
              <div key={category}>
                <div className="blob-manager-category-header">
                  {CATEGORY_LABELS[category]}
                </div>
                {categoryBlobs.map((blob) => {
                  // Every prompt-bound file gets an Edit prompt control, never a
                  // silently missing one. A file bound more than once opens the
                  // binding on the selected step when there is one, else the first.
                  const bindings = promptBindings.filter((binding) => binding.blobId === blob.id.toLowerCase());
                  const binding = bindings.find((candidate) => candidate.nodeId === selectedNodeId) ?? bindings[0];
                  const editability = binding ? promptFileEditability({ state: compositionState, blobs, pendingEvents: Object.values(pending ?? {}),
                    listIncomplete: listBelongsToSession && listError !== null, nodeId: binding.nodeId, fieldPath: binding.fieldPath, blobId: blob.id }) : null;
                  // A refused save still opens the editor read-only with its
                  // reason; only a file with no prompt text to show stays shut.
                  const opensEditor = editability !== null && (editability.editable || editability.opens);
                  return <BlobRow
                    key={blob.id}
                    blob={blob}
                    label={blobLabel(blob, blobs)}
                    sessionId={activeSessionId}
                    onDownload={handleDownload}
                    onDelete={handleRequestDelete}
                    onUseAsInput={onUseAsInput}
                    useAsInputDisabled={isComposing || !composeReady}
                    attachedFields={listBelongsToSession ? attached.get(blob.id.toLowerCase()) : undefined}
                    selectedNodeLabel={selectedNodeId}
                    focused={focusedBlobId?.toLowerCase() === blob.id.toLowerCase()}
                    onSelect={() => useBlobStore.setState({ focusedBlobId: blob.id })}
                    editRefusal={editability?.editable === false ? editability.reason : undefined}
                    onWire={isPromptTextMimeType(blob.mime_type)
                      ? () => {
                        setWireSendRefusal(null);
                        setPendingWire({ blob, sessionId: activeSessionId, stateId: compositionState?.id ?? null });
                      } : undefined}
                    wiringDisabledReason={!listBelongsToSession || isLoading ? "Wait for the file list to load."
                      : blob.status !== "ready" ? "This file is not ready yet. Wait for it to finish processing." : null}
                    onEditPrompt={binding && opensEditor ? () => {
                      useSessionStore.getState().selectNode(binding.nodeId);
                      useBlobStore.getState().requestPromptEdit(binding.nodeId, binding.fieldPath);
                    } : undefined}
                  />
                })}
              </div>
            );
          })
        )}
      </div>

      {pendingDelete && (
        <ConfirmDialog
          title="Delete file"
          message={deleteMessage}
          confirmLabel="Delete"
          variant="danger"
          onConfirm={confirmDelete}
          onCancel={() => setPendingDelete(null)}
        />
      )}
      {pendingWire?.sessionId === activeSessionId && (
        <FileWiringPad
          key={`${pendingWire.sessionId}:${pendingWire.blob.id}:${pendingWire.stateId}`}
          blob={pendingWire.blob}
          state={compositionState}
          blobs={listBelongsToSession ? blobs : []}
          listComplete={listComplete}
          disabledReason={wiringDisabledReason}
          sendRefusal={wireSendRefusal}
          onClose={() => {
            setComposerBoundDraft("file_wiring", pendingWire.sessionId, pendingWire.blob.id, "");
            setPendingWire(null);
          }}
          onConnect={(request) => {
            // A pad from an earlier session, or one whose last render refused, never sends.
            if (useSessionStore.getState().activeSessionId !== pendingWire.sessionId || wiringDisabledReason !== null) return;
            // composeRequest returns nothing when its admission gate refuses; an
            // accepted request registers its owner before its first await. Close
            // only on that evidence, so a refused send keeps the user's selection
            // and typed text in the pad.
            const prior = useSessionStore.getState().composeRequests.get(pendingWire.sessionId);
            void sendMessage(request);
            const owner = useSessionStore.getState().composeRequests.get(pendingWire.sessionId);
            if (owner !== undefined && owner !== prior) {
              setComposerBoundDraft("file_wiring", pendingWire.sessionId, pendingWire.blob.id, "");
              setPendingWire(null);
            } else {
              setWireSendRefusal((previous) => ({
                message: "Composer did not take this request. Your choices are kept; try again.",
                seq: (previous?.seq ?? 0) + 1,
              }));
            }
          }}
        />
      )}
    </div>
  );
}
