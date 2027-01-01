import type { BlobMetadata } from "@/types/api";

const UPLOAD_TIME_FORMATTER = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });

export function blobTime(blob: BlobMetadata): string {
  const created = new Date(blob.created_at);
  // One unreadable date must not take the file list down.
  return Number.isNaN(created.getTime()) ? blob.created_at : UPLOAD_TIME_FORMATTER.format(created);
}

/** From the plain name to the full ID: each says more than the one before. */
function names(blob: BlobMetadata): string[] {
  const dated = `${blob.filename} · ${blobTime(blob)}`;
  return [blob.filename, dated, `${dated} · ${blob.id.slice(0, 8)}`, `${dated} · ${blob.id}`];
}

// Session lists are replaced on refresh. Share the index across rows and selectors.
const owners = new WeakMap<readonly BlobMetadata[], Map<string, string | null>>();

/** The shortest name that no other file in the list has. */
export function blobLabel(blob: BlobMetadata, peers: readonly BlobMetadata[]): string {
  let index = owners.get(peers);
  if (!index) {
    index = new Map();
    for (const file of peers) {
      for (const name of names(file)) index.set(name, index.has(name) ? null : file.id);
    }
    owners.set(peers, index);
  }
  const known = index;
  const own = names(blob);
  return own.find((name) => (known.has(name) ? known.get(name) === blob.id : true)) ?? own[own.length - 1];
}

export function chatFileReference(blob: BlobMetadata): string {
  return `${JSON.stringify(blob.filename)} (blob_id ${blob.id}, created ${blob.created_at})`;
}
