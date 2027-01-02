import type { StorageQuotaRefusal } from "@/types/index";
import { formatQuotaBytes } from "./quota";

/** Human-readable bytes for quota status and admission refusals. */
export function formatBytes(bytes: number | string): string {
  if (typeof bytes === "string") return formatQuotaBytes(bytes);
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  return `${(bytes / (1024 * 1024 * 1024)).toFixed(1)} GB`;
}

/** Stands beside every upload control for data. A small file can be read whole, so it does not promise an excerpt. */
export const UPLOAD_READERS_NOTE = "The AI assistant may read some or all of your files to help you build the pipeline.";

export function storageQuotaMessage(refusal: StorageQuotaRefusal): string {
  const free = BigInt(refusal.limit) - BigInt(refusal.usage);
  const amount = `${formatBytes(refusal.usage)} used of ${formatBytes(refusal.limit)}` +
    (refusal.needed === undefined ? "" : `. ${formatBytes(refusal.needed)} needed, ${formatBytes(String(free > 0n ? free : 0n))} free`);
  if (refusal.scope === "container") {
    return `Shared storage quota reached: ${amount} across this deployment. Free shared storage or ask an administrator to increase the shared limit, then try again.`;
  }
  if (refusal.scope === "session") {
    return `This file does not fit in this session's file storage: ${amount}. Delete files from this session, then try again.`;
  }
  return `Personal storage quota reached: ${amount}. Delete files you no longer need or ask an administrator to increase your limit, then try again.`;
}
