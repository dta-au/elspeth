// ============================================================================
// YamlView
//
// Session-store-coupled YAML view for the composer surface.
//
// The YAML is fetched from GET /api/sessions/{id}/state/yaml on version
// change. Once loaded, display is delegated to `YamlDisplay`, which
// owns the syntax-highlight + Copy + Download chrome (Phase 6B FIX-C
// extracted that pure primitive so the SharedInspectView can render a
// frozen YAML blob without the fetch/proposal machinery here).
//
// YamlView retains:
// - the fetch effect (on composition-version change)
// - the empty/loading/error states
// - the read-only pending-YAML-proposal summary
// - the export error alert and explicit retry
//
// SharedInspectView mounts `<YamlDisplay yaml={...} />` directly with
// the wire YAML, bypassing all of the above.
// ============================================================================

import { useState, useEffect, useMemo } from "react";
import { useSessionStore } from "@/stores/sessionStore";
import { Button } from "@/components/ui";
import * as api from "@/api/client";
import type { ApiError } from "@/types/index";
import { proposalSentence } from "@/components/chat/ProposalSummaryText";
import { YamlDisplay } from "./YamlDisplay";
import { hasCompositionContent } from "@/utils/compositionState";

interface YamlFetchError {
  title: string;
  detail: string;
}

interface YamlExport {
  sessionId: string;
  yaml: string;
  version: number | null;
}

const MAX_FILENAME_TITLE_LENGTH = 64;

function describeYamlFetchError(error: unknown): YamlFetchError {
  const apiError = error as Partial<ApiError>;
  const detail =
    typeof apiError.detail === "string" && apiError.detail.trim().length > 0
      ? apiError.detail
      : "Please try again.";

  return {
    title: "Failed to load YAML.",
    detail,
  };
}

export function YamlView() {
  const compositionState = useSessionStore((s) => s.compositionState);
  const activeSessionId = useSessionStore((s) => s.activeSessionId);
  const sessionTitle = useSessionStore(
    (s) => s.sessions.find((session) => session.id === s.activeSessionId)?.title,
  );
  const earlierReleaseConversation = useSessionStore((s) => s.earlierReleaseConversation);
  const setExportedYamlBlobBinding = useSessionStore(
    (s) => s.setExportedYamlBlobBinding,
  );
  const storedBlobBinding = useSessionStore(
    (s) => s.exportedYamlBlobBinding,
  );
  const blobBinding =
    storedBlobBinding !== null &&
    storedBlobBinding.sessionId === activeSessionId
      ? storedBlobBinding
      : null;
  const compositionProposals = useSessionStore((s) => s.compositionProposals);
  const staleProposalIds = useSessionStore((s) => s.staleProposalIds);
  const pendingYamlProposals = useMemo(
    () =>
      compositionProposals.filter(
        (proposal) =>
          proposal.status === "pending" && proposal.affects.includes("yaml"),
      ),
    [compositionProposals],
  );
  const [yamlExport, setYamlExport] = useState<YamlExport | null>(null);
  const activeExport = yamlExport?.sessionId === activeSessionId ? yamlExport : null;
  const [yamlError, setYamlError] = useState<YamlFetchError | null>(null);
  const [isLoading, setIsLoading] = useState(false);
  const [retryAttempt, setRetryAttempt] = useState(0);

  // Fetch YAML from the backend whenever composition state version changes
  const version = compositionState?.version ?? null;
  // A conversation refusal can leave the graph unhydrated. The export
  // endpoint reads the persisted pipeline independently.
  const canFetchYaml = earlierReleaseConversation !== null || hasCompositionContent(compositionState);

  useEffect(() => {
    // The sidecar is valid only for the exact YAML returned by the most recent
    // successful export. Any new export inputs invalidate the prior pair
    // immediately, including while the replacement request is in flight.
    setExportedYamlBlobBinding(null);

    if (!activeSessionId || !canFetchYaml) {
      setYamlExport(null);
      setYamlError(null);
      setIsLoading(false);
      return;
    }

    let cancelled = false;
    setIsLoading(true);
    setYamlExport(null);
    setYamlError(null);

    api
      .fetchYaml(activeSessionId)
      .then(({ yaml, source_blob_ids }) => {
        if (!cancelled) {
          setYamlExport({ sessionId: activeSessionId, yaml, version });
          setYamlError(null);
          setIsLoading(false);
          // Preserve the export's blob-source sidecar so a same-session
          // verbatim re-import can rebind it (ImportYamlModal). Reset to null
          // when this export has no blob-backed source, so a prior binding
          // can't linger and be replayed against a different pipeline.
          setExportedYamlBlobBinding(
            source_blob_ids && Object.keys(source_blob_ids).length > 0
              ? {
                  sessionId: activeSessionId,
                  yaml,
                  sourceBlobIds: source_blob_ids,
                }
              : null,
          );
        }
      })
      .catch((error: unknown) => {
        if (!cancelled) {
          setYamlExport(null);
          setYamlError(describeYamlFetchError(error));
          setIsLoading(false);
          setExportedYamlBlobBinding(null);
        }
      });

    return () => {
      cancelled = true;
    };
  }, [activeSessionId, version, canFetchYaml, setExportedYamlBlobBinding, retryAttempt]);

  const pendingYamlProposal = pendingYamlProposals[0] ?? null;
  const pendingYamlProposalIsStale =
    pendingYamlProposal !== null && staleProposalIds.includes(pendingYamlProposal.id);
  const pendingYamlProposalPanel =
    pendingYamlProposal === null ? null : (
      <div className="yaml-pending-summary" role="note">
        <span>Pending YAML change: {proposalSentence(pendingYamlProposal.summary)}</span>
        {pendingYamlProposalIsStale ? (
          <span className="tool-call-stale">
            Stale proposal. Ask the composer to rebase or revise this proposal.
          </span>
        ) : (
          <span>
            Review this proposal in the Awaiting your decision panel.
          </span>
        )}
      </div>
    );

  // Empty state
  if (!activeSessionId || !canFetchYaml) {
    if (pendingYamlProposal !== null) {
      return (
        <div className="yaml-view">
          {pendingYamlProposalPanel}
          <div className="empty-state">
            This pipeline proposal has not been applied yet. Review and accept
            it to generate the authoritative YAML here.
          </div>
        </div>
      );
    }
    return (
      <div className="empty-state">
        YAML will appear here once your pipeline has components.
      </div>
    );
  }

  // Loading state
  if (isLoading && !activeExport?.yaml) {
    return (
      <div
        role="status"
        aria-live="polite"
        className="yaml-loading"
      >
        Loading YAML...
      </div>
    );
  }

  if (yamlError && !activeExport?.yaml) {
    return (
      <div className="yaml-view">
        {pendingYamlProposalPanel}
        <div
          role="alert"
          className="validation-banner validation-banner-fail"
        >
          <div className="validation-banner-content">
            <div className="validation-banner-summary">{yamlError.title}</div>
            <div>{yamlError.detail}</div>
            <Button onClick={() => setRetryAttempt((attempt) => attempt + 1)}>
              Retry YAML export
            </Button>
          </div>
        </div>
      </div>
    );
  }

  // No YAML returned (unexpected empty response)
  if (!activeExport?.yaml) {
    return (
      <div className="empty-state">
        YAML will appear here once your pipeline has components.
      </div>
    );
  }

  const titleSlug = (sessionTitle ?? "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-/, "")
    .slice(0, MAX_FILENAME_TITLE_LENGTH)
    .replace(/-$/, "");
  const filenameStem = titleSlug || activeSessionId.slice(0, 8).toLowerCase();
  const versionSuffix = activeExport.version === null ? "" : `-v${activeExport.version}`;

  return (
    <div className="yaml-view">
      {pendingYamlProposalPanel}
      <div className="yaml-modal-note" data-testid="yaml-export-scope-note">
        This is the pipeline definition only. Deployment-owned configuration —
        including the <code>landscape</code> audit destination — is supplied by
        the environment at run time and is never written here.
      </div>
      {blobBinding !== null && (
        <div
          className="yaml-modal-note yaml-modal-note--warn"
          data-testid="yaml-export-blob-note"
        >
          Source data is session-bound: this pipeline reads an uploaded file
          held in this session, so the path is not in the YAML. To run it
          elsewhere, bind an uploaded file on import.
        </div>
      )}
      <YamlDisplay
        yaml={activeExport.yaml}
        filename={`${filenameStem}${versionSuffix}.yaml`}
      />
    </div>
  );
}
