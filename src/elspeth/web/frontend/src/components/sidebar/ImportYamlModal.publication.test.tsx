import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ImportYamlModal } from "./ImportYamlModal";
import { useSessionStore } from "@/stores/sessionStore";
import { useExecutionStore } from "@/stores/executionStore";
import { _resetSubscriptionsForTesting } from "@/stores/subscriptions";
import { advanceAuthGeneration } from "@/api/authSession";
import { compositionStateAuthorityFields } from "@/test/composerFixtures";
vi.mock("@/api/client", () => ({ importCompositionYaml: vi.fn(), listFilesMissingFromImport: vi.fn(), listBlobs: vi.fn(), uploadBlob: vi.fn(), getPluginSchema: vi.fn() }));
import * as api from "@/api/client";
const sid = "11111111-1111-4111-8111-111111111111", other = "22222222-2222-4222-8222-222222222222";
const select = vi.fn(), validate = vi.fn();
const result = { ...compositionStateAuthorityFields, id: other, session_id: sid, version: 2, sources: {}, nodes: [], edges: [], outputs: [], metadata: { name: null, description: null } };
const yaml = "sources:\n  source:\n    plugin: csv\n    on_success: result\nsinks:\n  result:\n    plugin: json\n    on_write_failure: fail\n";
beforeEach(() => { vi.resetAllMocks(); _resetSubscriptionsForTesting(); useSessionStore.getState().reset(); useSessionStore.setState({ activeSessionId: sid, compositionState: null, compositionStateLoaded: true, selectSession: select }); useExecutionStore.setState({ validate }); vi.mocked(api.listBlobs).mockResolvedValue([]); vi.mocked(api.listFilesMissingFromImport).mockResolvedValue({ sources: [], prompts: [], outputs: [], steps_without_names: [] }); });
afterEach(cleanup);
async function submit(): Promise<void> {
  render(<ImportYamlModal onClose={vi.fn()} />);
  fireEvent.change(screen.getByLabelText(/pipeline yaml/i), { target: { value: yaml } });
  await waitFor(() => expect(screen.getByRole("button", { name: /^import$/i })).toBeEnabled());
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: /^import$/i })); });
  await waitFor(() => expect(api.importCompositionYaml).toHaveBeenCalledWith(sid, yaml));
}
it("same-session import refreshes its current session and validation", async () => {
  vi.mocked(api.importCompositionYaml).mockResolvedValue(result);
  // The refetch publishes the imported head; validation then runs through the
  // auto-validation queue for that version, not as a direct validate() call.
  const head = { ...result, sources: { source: { plugin: "csv", options: {} } } };
  select.mockImplementation(async () => { useSessionStore.setState({ compositionState: head as never }); });
  validate.mockResolvedValue(true);
  await submit(); expect(select).toHaveBeenCalledWith(sid);
  await waitFor(() => expect(validate).toHaveBeenCalledWith(sid, { expectedVersion: 2 }));
  expect(validate).toHaveBeenCalledTimes(1);
});
it("can be used again when the check answers after the sign-in changed, and imports nothing", async () => {
  let release!: (value: api.ImportMissingFiles) => void;
  vi.mocked(api.listFilesMissingFromImport).mockReturnValue(new Promise((resolve) => { release = resolve; }));
  render(<ImportYamlModal onClose={vi.fn()} />);
  fireEvent.change(screen.getByLabelText(/pipeline yaml/i), { target: { value: yaml } });
  await waitFor(() => expect(screen.getByRole("button", { name: /^import$/i })).toBeEnabled());
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: /^import$/i })); });
  expect(screen.queryByRole("button", { name: /^import$/i })).not.toBeInTheDocument();
  await act(async () => { advanceAuthGeneration(); release({ sources: [], prompts: [], outputs: [], steps_without_names: [] }); });
  expect(screen.getByRole("button", { name: /^import$/i })).toBeEnabled();
  expect(api.importCompositionYaml).not.toHaveBeenCalled();
});
it("allows Cancel if the Composer starts working during the file check", async () => {
  const onClose = vi.fn();
  let release!: (value: api.ImportMissingFiles) => void;
  vi.mocked(api.listFilesMissingFromImport).mockReturnValue(new Promise((resolve) => { release = resolve; }));
  render(<ImportYamlModal onClose={onClose} />);
  fireEvent.change(screen.getByLabelText(/pipeline yaml/i), { target: { value: yaml } });
  await waitFor(() => expect(screen.getByRole("button", { name: /^import$/i })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: /^import$/i }));
  const cancel = screen.getByRole("button", { name: "Cancel" });
  expect(cancel).toBeDisabled();
  await act(async () => {
    useSessionStore.setState({ isComposing: true });
    release({ sources: [], prompts: [], outputs: [], steps_without_names: [] });
  });
  expect(api.importCompositionYaml).not.toHaveBeenCalled();
  expect(cancel).toBeEnabled();
  fireEvent.click(cancel);
  expect(onClose).toHaveBeenCalledOnce();
});
it.each(["session", "auth"])("a held import cannot publish or reselect after %s ownership changes", async (change) => {
  let release!: (value: typeof result) => void;
  vi.mocked(api.importCompositionYaml).mockReturnValue(new Promise((resolve) => { release = resolve; }));
  await submit();
  await act(async () => { if (change === "session") useSessionStore.getState().resetForTutorialSession(other); else advanceAuthGeneration(); release(result); });
  expect(select).not.toHaveBeenCalled(); expect(validate).not.toHaveBeenCalled();
  expect(screen.queryByText("Imported as version 2.")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();
});
