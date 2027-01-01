import type { JSX } from "react";
import type { CompositionProposal } from "@/types/api";
import { BlobFileName, useSessionFileList } from "@/components/blobs/BlobFileName";
import { useSessionStore } from "@/stores/sessionStore";
import { pipelineSources } from "./ProposalDiff";

/**
 * The server stores a proposal's text as one sentence, then one line per
 * setting that accepting would change. Values are JSON-quoted there, so a line
 * break inside a value never starts a line of its own.
 */
export function proposalSentence(summary: string): string {
  return summary.split("\n")[0];
}

/** The sentence and its list of changes, wherever a proposal is shown. */
export function ProposalSummaryText({ proposal, className }: {
  proposal: CompositionProposal;
  className?: string;
}): JSX.Element {
  const [sentence, ...changes] = proposal.summary.split("\n");
  const active = useSessionStore((state) => state.activeSessionId === proposal.session_id);
  const sources = pipelineSources(proposal.arguments_redacted_json);
  const files = proposal.tool_name === "set_pipeline" ? proposal.declared_order.sources.flatMap((name) => {
    const id = sources.get(name)?.blob_id;
    return typeof id === "string" ? [{ name, id }] : [];
  }) : [];
  useSessionFileList(active && files.length > 0);
  return (
    <>
      <p className={className}>{sentence}</p>
      {files.length > 0 && (
        <ul className="proposal-change-list" aria-label="Input files" tabIndex={0}>
          {files.map(({ name, id }) => (
            <li key={name}><code>{name}</code> reads <code>{active ? <BlobFileName blobId={id} bare fallback={id} /> : id}</code></li>
          ))}
        </ul>
      )}
      {changes.length > 0 && (
        <ul className="proposal-change-list" aria-label="Changes if you accept" tabIndex={0}>
          {changes.map((change, index) => <li key={index}>{change}</li>)}
        </ul>
      )}
    </>
  );
}
