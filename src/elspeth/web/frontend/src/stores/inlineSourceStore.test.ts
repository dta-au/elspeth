import { createHash } from "node:crypto";
import { describe, it, expect, beforeEach, vi } from "vitest";
import {
  deriveInlineSourceRowCount,
  projectInlineSourceSummary,
  useInlineSourceStore,
} from "./inlineSourceStore";
import { resetStore } from "@/test/store-helpers";
import type {
  BlobMetadata,
  BlobCreationModalityWire,
  InlineSourceProvenance,
} from "@/types/api";

const ONE_ROW_TEXT = "url\nhttps://a.gov.au";
const ONE_ROW_HASH =
  "c669ca6b4e11a7f2689ece48b8dc747463832d78833ea5d07c26be7e616d96b9";
const DIFFERENT_HASH =
  "9b8d3393ad3be052da5f25595789f926a161a4f8c0090c61f10a9cbab69a473c";

function makeBlobMetadata(overrides: Partial<BlobMetadata> = {}): BlobMetadata {
  return {
    id: "blob-inline-1",
    session_id: "session-1",
    filename: "inline.csv",
    mime_type: "text/csv",
    size_bytes: ONE_ROW_TEXT.length,
    content_hash: ONE_ROW_HASH,
    created_at: "2026-05-18T00:00:00Z",
    created_by: "assistant",
    source_description: "Inline source",
    status: "ready",
    creation_modality: "verbatim",
    created_from_message_id: "message-1",
    creating_model_identifier: null,
    creating_model_version: null,
    creating_provider: null,
    creating_composer_skill_hash: null,
    creating_arguments_hash: null,
    ...overrides,
  };
}

function toProvenance(wire: BlobCreationModalityWire): InlineSourceProvenance {
  if (wire === "verbatim") return "verbatim";
  if (wire === "llm_generated") return "llm-generated";
  if (wire === "disambiguated") return "disambiguated";
  if (wire === "llm_generated_then_amended")
    return "llm-generated-then-amended";
  const _exhaustive: never = wire;
  throw new Error(`Unhandled modality ${String(_exhaustive)}`);
}

describe("deriveInlineSourceRowCount", () => {
  it("counts quoted multiline CSV values as one logical record", () => {
    expect(
      deriveInlineSourceRowCount(
        "text/csv",
        'id,note\n1,"line one\nline two"\n2,plain\n',
      ),
    ).toBe(2);
  });

  it("keeps quoted commas and escaped quotes within their records", () => {
    expect(
      deriveInlineSourceRowCount(
        "text/csv; charset=utf-8",
        'id,note\n1,"comma, inside"\n2,"escaped ""quote"""\n',
      ),
    ).toBe(2);
  });

  it("returns unknown for an unterminated quoted field", () => {
    expect(
      deriveInlineSourceRowCount(
        "text/csv",
        'id,note\n1,"unfinished\nstill unfinished',
      ),
    ).toBeNull();
  });

  it("counts a final quoted empty record without a terminal newline", () => {
    expect(deriveInlineSourceRowCount("text/csv", 'value\n""')).toBe(1);
  });
});

describe("inlineSourceStore", () => {
  beforeEach(() => resetStore(useInlineSourceStore));

  it("returns an empty collection when no inline source is bound to the session", () => {
    expect(useInlineSourceStore.getState().getSummaries("session-1")).toEqual([]);
  });

  it("stores a verbatim summary and retrieves it by session", () => {
    useInlineSourceStore.getState().setSummary("session-1", {
      blobId: "blob-uuid",
      filename: "chat.csv",
      mimeType: "text/csv",
      contentPreview: "url\nhttps://example.com",
      previewCut: null,
      rowCount: 1,
      contentHash: "abc123",
      provenance: "verbatim",
    });
    const summary = useInlineSourceStore.getState().getSummaries("session-1")[0];
    expect(summary?.provenance).toBe("verbatim");
    expect(summary?.rowCount).toBe(1);
  });

  it("clears the summary when the source is replaced or removed", () => {
    useInlineSourceStore.getState().setSummary("session-1", {
      blobId: "blob-clear-1",
      filename: "clear.csv",
      mimeType: "text/csv",
      contentPreview: "url\nhttps://example.com",
      previewCut: null,
      rowCount: 1,
      contentHash: "deadbeef01",
      provenance: "verbatim",
    });
    useInlineSourceStore.getState().clearSummary("session-1");
    expect(useInlineSourceStore.getState().getSummaries("session-1")[0]).toBeUndefined();
  });

  it("namespaces summaries per session", () => {
    useInlineSourceStore.getState().setSummary("session-1", {
      blobId: "blob-ns-1",
      filename: "verbatim.csv",
      mimeType: "text/csv",
      contentPreview: "url\nhttps://gov.au",
      previewCut: null,
      rowCount: 1,
      contentHash: "aabbcc0011",
      provenance: "verbatim",
    });
    useInlineSourceStore.getState().setSummary("session-2", {
      blobId: "blob-ns-2",
      filename: "llm-gen.csv",
      mimeType: "text/csv",
      contentPreview: "url\nhttps://a.gov\nhttps://b.gov",
      previewCut: null,
      rowCount: 2,
      contentHash: "112233aabb",
      provenance: "llm-generated",
    });
    expect(useInlineSourceStore.getState().getSummaries("session-1")[0]?.provenance).toBe("verbatim");
    expect(useInlineSourceStore.getState().getSummaries("session-2")[0]?.provenance).toBe("llm-generated");
  });
});

describe("projectInlineSourceSummary", () => {
  it.each([
    ["a whole file", "x".repeat(1024), "x".repeat(1024), null],
    ["one character more", "x".repeat(1025), "x".repeat(1024), { shownChars: 1024, totalChars: 1025 }],
    ["an emoji at the end of the part shown", `${"x".repeat(1023)}\u{1F600}y`, `${"x".repeat(1023)}\u{1F600}`,
      { shownChars: 1024, totalChars: 1025 }],
    // get_blob_content counts a leading byte order mark as a character; the page does not show it.
    ["a whole file with a byte order mark", `\uFEFF${"x".repeat(1023)}`, "x".repeat(1023), null],
    ["a cut file with a byte order mark", `\uFEFF${"x".repeat(1024)}`, "x".repeat(1023), { shownChars: 1024, totalChars: 1025 }],
  ])("records what the preview leaves out: %s", async (_case, text, contentPreview, previewCut) => {
    const bytes = new TextEncoder().encode(text);
    const summary = await projectInlineSourceSummary({
      metadata: makeBlobMetadata({ content_hash: createHash("sha256").update(bytes).digest("hex"), size_bytes: bytes.length }),
      contentBytes: await new Response(bytes).arrayBuffer(),
      toProvenance,
    });
    expect(summary).toMatchObject({ contentPreview, previewCut });
  });

  it("counts the rows below a quoted header with a line break after a byte order mark", async () => {
    const bytes = new TextEncoder().encode('\uFEFF"item\nname",units\noak bench,3\n');
    const summary = await projectInlineSourceSummary({
      metadata: makeBlobMetadata({ content_hash: createHash("sha256").update(bytes).digest("hex"), size_bytes: bytes.length }),
      contentBytes: await new Response(bytes).arrayBuffer(),
      toProvenance,
    });
    expect(summary.rowCount).toBe(1);
  });

  it("refuses malformed MIME metadata instead of storing a confident projection", async () => {
    await expect(
      projectInlineSourceSummary({
        metadata: makeBlobMetadata({ mime_type: "text/csv; charset=" }),
        contentBytes: await new Response(ONE_ROW_TEXT).arrayBuffer(),
        toProvenance,
      }),
    ).rejects.toThrow(/invalid MIME metadata/i);
  });

  it("refuses hash drift between metadata and preview bytes", async () => {
    await expect(
      projectInlineSourceSummary({
        metadata: makeBlobMetadata({ content_hash: DIFFERENT_HASH }),
        contentBytes: await new Response(ONE_ROW_TEXT).arrayBuffer(),
        toProvenance,
      }),
    ).rejects.toThrow(/content_hash mismatch/i);
  });

  it("lets unrelated projection dependency exceptions bubble from the bound catch arm", async () => {
    const projectionError = new TypeError("projection dependency failed");
    const throwingMapper = vi.fn(() => {
      throw projectionError;
    });

    await expect(
      projectInlineSourceSummary({
        metadata: makeBlobMetadata(),
        contentBytes: await new Response(ONE_ROW_TEXT).arrayBuffer(),
        toProvenance: throwingMapper,
      }),
    ).rejects.toBe(projectionError);
    expect(throwingMapper).toHaveBeenCalledWith("verbatim");
  });
});
