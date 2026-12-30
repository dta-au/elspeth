import { listInterpretationEvents } from "@/api/client";

/** Use the same scripted timeline for pending cards and complete snapshots. */
export async function fetchInterpretationHistory(sessionId: string) {
  return { events: await listInterpretationEvents(sessionId, "all"), omitted_ids: [] };
}
