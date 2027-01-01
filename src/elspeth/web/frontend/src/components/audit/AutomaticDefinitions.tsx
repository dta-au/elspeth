import { useId, useState } from "react";
import { fetchInterpretationHistory } from "@/api/interpretationHistory";
import { Button } from "@/components/ui";
import { historicalValue } from "@/components/chat/DecisionMatterBody";
import { interpretationHistory } from "@/stores/interpretationEventsStore";
import type { InterpretationEvent } from "@/types/interpretation";

export function AutomaticDefinitions({ events }: { events: InterpretationEvent[] }) {
  return <dl>{events.map(event => (
    <div key={event.id}>
      <dt>{event.user_term ?? "Automatic decision"}{event.affected_node_id && <> for <code>{event.affected_node_id}</code></>}</dt>
      <dd className="graph-approvals-value">{historicalValue(event)}</dd>
    </div>
  ))}</dl>;
}

/** Refresh the automatic decisions on demand, independently of the open cards. */
export function AutomaticSummary({ sessionId }: { sessionId: string }) {
  const id = useId();
  const [summary, setSummary] = useState<{ events: InterpretationEvent[]; omitted: number } | "loading" | "failed" | null>(null);
  async function toggle() {
    if (summary === "loading") return;
    if (summary && summary !== "failed") return setSummary(null);
    setSummary("loading");
    try {
      const { events, omitted_ids } = await fetchInterpretationHistory(sessionId, "/opt_out_summary");
      const { automatic, damaged } = interpretationHistory(events);
      setSummary({ events: automatic, omitted: omitted_ids.length + damaged });
    } catch {
      setSummary("failed");
    }
  }
  return (
    <div>
      <Button aria-expanded={summary !== null} aria-controls={id} aria-disabled={summary === "loading"} onClick={() => void toggle()}>
        {summary === "failed" ? "Retry loading automatic decisions" : "Automatic decisions"}
      </Button>
      <div id={id}>
        <div role="status">
          {summary === "loading" && "Loading automatic decisions…"}
          {summary === "failed" && "Could not load automatic decisions."}
          {summary && typeof summary === "object" && <>
            {summary.omitted > 0 && <p>Incomplete history. Unreadable records omitted: {summary.omitted}.</p>}
            {!summary.omitted && !summary.events.length && "No automatic decisions recorded."}
          </>}
        </div>
        {summary && typeof summary === "object" && <AutomaticDefinitions events={summary.events} />}
      </div>
    </div>
  );
}
