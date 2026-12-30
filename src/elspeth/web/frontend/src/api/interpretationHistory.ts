import type { ListInterpretationEventsResponse } from "@/types/interpretation";
import { authFetch } from "./authSession";
import { authHeaders, parseResponse } from "./client";

/** History needs the whole envelope, including omissions when no readable rows remain. */
export async function fetchInterpretationHistory(
  sessionId: string,
  suffix: "?status=all" | "/opt_out_summary" = "?status=all",
  signal?: AbortSignal,
) {
  const response = await authFetch(`/api/sessions/${sessionId}/interpretations${suffix}`, { method: "GET", headers: authHeaders(), signal });
  const body = await parseResponse<ListInterpretationEventsResponse>(response);
  if (!Array.isArray(body.events) || !Array.isArray(body.omitted_ids) || body.omitted_ids.some(id => typeof id !== "string")) {
    throw new Error("Invalid interpretation history");
  }
  return body;
}
