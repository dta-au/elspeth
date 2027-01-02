import { readFileSync } from "node:fs";
import { expect, test } from "@playwright/test";
import { authedContext, createSession, deleteSession, tokenFromStorageState } from "./helpers/api";
import { ComposerPage } from "./page-objects/composer-page";

test("a held run still explains the wait and offers Cancel after reload", async ({ page }) => {
  const path = process.env.HELD_RUN_HISTORY;
  if (!path) throw new Error("Supply the history from test_unanswered_start_waits_for_recovery[full]");
  const [run] = JSON.parse(readFileSync(path, "utf8"));
  expect(run.hold).toBe("storage");
  const ctx = await authedContext(tokenFromStorageState(await page.context().storageState()));
  try {
    const session = await createSession(ctx, "Held run");
    try {
      await page.route(`**/api/sessions/${session.id}/runs`, route =>
        route.fulfill({ json: [{ ...run, session_id: session.id }] }));
      const composer = new ComposerPage(page);
      const message = "Storage is unavailable. Wait, or cancel this run.";
      const check = async () => {
        await composer.waitForChatReady();
        await composer.artifactTab("Run").click();
        const results = page.getByRole("region", { name: "Pipeline run results" });
        await expect(results.getByRole("status").filter({ hasText: message })).toHaveText(message);
        await expect(results.getByRole("button", { name: "Cancel pipeline execution" })).toBeEnabled();
      };
      await composer.goto(session.id);
      await check();
      await page.reload();
      await check();
      await page.getByRole("button", { name: "Runs (1)" }).click();
      await expect(page.getByRole("dialog").getByText(message, { exact: true })).toBeVisible();
    } finally {
      await deleteSession(ctx, session.id);
    }
  } finally {
    await ctx.dispose();
  }
});
