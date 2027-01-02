import type { RunHold, RunProgress, RunStatus } from "@/types/index";

/** A socket event alone cannot say who ended the run. */
export function runEnding(status: RunStatus | null, run?: RunProgress["cancellation"] | null) {
  if (status !== "cancelled") return null;
  if (run?.status !== status || run.awaitingSettlement) {
    return { label: "Run ended", message: "Run ended." };
  }
  if (run.settlement === "not_started") {
    return { label: "Not started", message: run.error ?? "Not started." };
  }
  return null;
}

const messages: Record<RunHold, string> = {
  storage: "Storage is unavailable. Wait, or cancel this run.",
  access: "A key this run needs is not available at the moment. If you removed it, put the same key back under API keys & secrets. Otherwise wait, or cancel this run.",
  waiting: "This run is waiting. Wait, or cancel it.",
  cannot_continue: "This run cannot continue. Cancel it and start again. Rows that were already written stay in the output.",
};

export function isRunHold(value: unknown): value is RunHold {
  return typeof value === "string" && Object.prototype.hasOwnProperty.call(messages, value);
}

export function runHoldMessage(hold: RunHold | null | undefined, cancelling = false): string | null {
  if (!isRunHold(hold)) return null;
  if (cancelling) return hold === "storage" ? "Your cancellation is saved. Wait for it to finish." : null;
  return messages[hold];
}
