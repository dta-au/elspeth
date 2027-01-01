import type { ApiError } from "@/types/index";

export class DownloadError extends Error {}

export function downloadErrorMessage(error: unknown): string {
  if (error instanceof DownloadError) return error.message;
  return (error as ApiError).detail || "Download failed.";
}
