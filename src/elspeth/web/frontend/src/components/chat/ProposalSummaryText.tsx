import type { JSX } from "react";

/**
 * The server stores a proposal's text as one sentence, then one line per
 * setting that accepting would change. Values are JSON-quoted there, so a line
 * break inside a value never starts a line of its own.
 */
export function proposalSentence(summary: string): string {
  return summary.split("\n")[0];
}

/** The sentence and its list of changes, wherever a proposal is shown. */
export function ProposalSummaryText({ summary, className }: {
  summary: string;
  className?: string;
}): JSX.Element {
  const [sentence, ...changes] = summary.split("\n");
  return (
    <>
      <p className={className}>{sentence}</p>
      {changes.length > 0 && (
        <ul className="proposal-change-list" aria-label="Changes if you accept" tabIndex={0}>
          {changes.map((change, index) => <li key={index}>{change}</li>)}
        </ul>
      )}
    </>
  );
}
