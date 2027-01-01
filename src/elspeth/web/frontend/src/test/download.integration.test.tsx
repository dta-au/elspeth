import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import * as api from "@/api/client";
import * as workflow from "@/api/workflow";
import { BlobManager } from "@/components/blobs/BlobManager";
import { useBlobStore } from "@/stores/blobStore";
import { useSessionStore } from "@/stores/sessionStore";
import { makeSessionBlobs } from "./blobListRouteDouble";

const refusal = "Nothing was saved because the response had no file name — sign in again and try again.";
const page = "<html>Sign in</html>";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  useBlobStore.getState().reset();
  useSessionStore.setState({ activeSessionId: null });
});

describe.each([
  { source: "uploaded file", download: api.downloadBlobContent },
  { source: "run result", download: api.downloadRunOutputContent },
])("$source", ({ download }) => {
  it.each([
    ['attachment; filename="out.csv"', "out.csv"],
    ["attachment; filename*=UTF-8''orders.csv", "orders.csv"],
    ["attachment; filename*=utf-8''my%20results.csv", "my results.csv"],
    ["attachment; filename*=utf-8''K%C3%B6ln%20100%25.csv", "Köln 100%.csv"],
    ["attachment; filename*=UTF-8''a%22b.csv", 'a"b.csv'],
    [`attachment; filename="out.csv"; filename*=UTF-8''K%C3%B6ln.csv`, "Köln.csv"],
  ])("uses the name in %s and preserves the bytes", async (header, expected) => {
    const bytes = "a,b\n1,2\n";
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(new Response(bytes, {
      headers: { "Content-Disposition": header },
    }));
    const { data, filename } = await download("owner", "file");
    expect(filename).toBe(expected);
    expect(await data.text()).toBe(bytes);
  });

  it("accepts a named HTML file", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(new Response(page, {
      headers: { "Content-Type": "text/html", "Content-Disposition": 'attachment; filename="report.html"' },
    }));
    const { data, filename } = await download("owner", "file");
    expect(filename).toBe("report.html");
    expect(await data.text()).toBe(page);
  });

  it.each([
    null, "attachment", 'attachment; filename=""', 'attachment; otherfilename="out.csv"',
    "attachment; note=\"example; filename*=UTF-8''other.csv; example\"",
  ])(
    "refuses a response without a file name before reading its body (%s)",
    async (disposition) => {
      const response = new Response(page, { headers: { "Content-Type": "text/html" } });
      if (disposition !== null) response.headers.set("Content-Disposition", disposition);
      vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(response);
      await expect(download("owner", "file")).rejects.toThrow(refusal);
      expect(response.bodyUsed).toBe(false);
    },
  );
});

it("shows the refusal in the file list without starting a save", async () => {
  const files = makeSessionBlobs("session", 1);
  useSessionStore.setState({ activeSessionId: "session" });
  vi.spyOn(workflow, "fetchMyQuota").mockRejectedValue(new Error("Quota unavailable"));
  vi.spyOn(api, "listBlobs").mockResolvedValue(files);
  const save = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(new Response(page, { headers: { "Content-Type": "text/html" } }));
  render(<BlobManager onUseAsInput={vi.fn()} />);
  fireEvent.click(await screen.findByRole("button", { name: `Download ${files[0].filename}` }));
  expect(await screen.findByRole("alert")).toHaveTextContent(refusal);
  expect(save).not.toHaveBeenCalled();

  vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:file");
  vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
  vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(new Response("a", {
    headers: { "Content-Disposition": "attachment; filename*=UTF-8''a.csv" },
  }));
  fireEvent.click(screen.getByRole("button", { name: `Download ${files[0].filename}` }));
  await waitFor(() => expect(save).toHaveBeenCalledOnce());
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});
