import { beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "@/api/client";
import { canRetryUpload, useBlobStore } from "./blobStore";
import { createElement } from "react";
import { render, screen } from "@testing-library/react";
import { BlobManager } from "@/components/blobs/BlobManager";
import { useSessionStore } from "./sessionStore";

vi.mock("@/api/client", () => ({ uploadBlob: vi.fn() }));
vi.mock("@/api/workflow", () => ({ fetchMyQuota: vi.fn().mockReturnValue(new Promise(() => {})) }));

describe("retrying the same file", () => {
  it.each([
    ["busy session", { status: 409 }, true],
    ["timeout", { status: 408 }, true],
    ["busy service", { status: 503 }, true],
    ["rate limited", { status: 429 }, true],
    ["server failure", { status: 500 }, true],
    ["gateway failure", { status: 504 }, true],
    ["bad request", { status: 400 }, false],
    ["unauthorized", { status: 401 }, false],
    ["forbidden", { status: 403 }, false],
    ["missing session", { status: 404 }, false],
    ["lost connection", new TypeError("Failed to fetch"), true],
    ["storage full", { status: 413, error_type: "storage_quota_exceeded" }, true],
    ["measured storage", { status: 413, storage_quota: { scope: "session" } }, true],
    ["unknown failure", new Error("unexpected"), true],
    ["unknown value", null, true],
    ["page size check", { error_type: "upload_limit" }, false],
    ["server size check", { status: 413 }, false],
    ["unsupported type", { status: 415 }, false],
    ["refused name", { status: 422 }, false],
  ])("%s", (_reason, failure, retry) => {
    expect(canRetryUpload(failure)).toBe(retry);
  });
});

describe("upload refusal copy", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useBlobStore.getState().reset();
    useBlobStore.getState().activateSession("session");
  });

  it("shows measured identity usage against the binding personal limit", async () => {
    vi.mocked(api.uploadBlob).mockRejectedValue({ status: 413, storage_quota: { scope: "identity", limit: "2048", cap: "2048", ceiling: "4096", usage: "1536" } });
    await expect(useBlobStore.getState().uploadBlob("session", new File(["x"], "data.csv"))).rejects.toBeDefined();
    expect(useBlobStore.getState().error).toBe("Personal storage quota reached: 1.5 KB used of 2.0 KB. Delete files you no longer need or ask an administrator to increase your limit, then try again.");
  });

  it("renders shared exhaustion against the shared limit and offers shared recovery", async () => {
    vi.mocked(api.uploadBlob).mockRejectedValue({ status: 413, storage_quota: {
      scope: "container", limit: "1000", cap: "100", ceiling: "1000", usage: "995",
    } });
    await expect(useBlobStore.getState().uploadBlob("session", new File(["1234567890"], "data.csv"))).rejects.toBeDefined();
    useBlobStore.setState({ loadBlobs: vi.fn().mockResolvedValue(undefined) });
    useSessionStore.setState({ activeSessionId: "session" });
    render(createElement(BlobManager, { onUseAsInput: vi.fn() }));
    expect(screen.getByText("Shared storage quota reached: 995 B used of 1000 B across this deployment. Free shared storage or ask an administrator to increase the shared limit, then try again.")).toBeInTheDocument();
    expect(screen.queryByText(/995 B used of 100 B/)).not.toBeInTheDocument();
  });

  it("reports storage exhaustion without guessing a cap when usage is unavailable", async () => {
    vi.mocked(api.uploadBlob).mockRejectedValue({ status: 413, error_type: "storage_quota_exceeded" });
    await expect(useBlobStore.getState().uploadBlob("session", new File(["x"], "data.csv"))).rejects.toBeDefined();
    expect(useBlobStore.getState().error).toContain("administrator to review the applicable limit");
    expect(useBlobStore.getState().error).not.toContain("maximum upload size");
  });

  it("says the file does not fit and tells the user to delete files from that session", async () => {
    vi.mocked(api.uploadBlob).mockRejectedValue({ status: 413, error_type: "storage_quota_exceeded", storage_quota: {
      scope: "session", limit: "100", cap: null, ceiling: null, usage: "90",
    } });
    await expect(useBlobStore.getState().uploadBlob("session", new File(["x"], "data.csv"))).rejects.toBeDefined();
    expect(useBlobStore.getState().error).toBe("This file does not fit in this session's file storage: 90 B used of 100 B. Delete files from this session, then try again.");
  });

  it("keeps a plain file-size 413 distinct", async () => {
    vi.mocked(api.uploadBlob).mockRejectedValue({ status: 413 });
    await expect(useBlobStore.getState().uploadBlob("session", new File(["x"], "data.csv"))).rejects.toBeDefined();
    expect(useBlobStore.getState().error).toBe("File exceeds the maximum upload size.");
  });
});
