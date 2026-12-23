// Two pages of one browser, each signed in to its own account: every page acts
// with the account it shows. The pages share the browser's storage, which only
// a real browser context provides.

import { expect, test, type Browser, type BrowserContext, type Page } from "@playwright/test";

import { authedContext, deleteSession, type SessionSummary } from "./helpers/api";
import { RECIPIENT_USER, TEST_USER, type E2EUser } from "./setup/global-setup";

async function signIn(page: Page, user: E2EUser): Promise<string> {
  await page.getByLabel("Username").fill(user.username);
  await page.getByLabel("Password", { exact: true }).fill(user.password);
  const answered = page.waitForResponse((response) => new URL(response.url()).pathname === "/api/auth/login");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  const { access_token } = (await (await answered).json()) as { access_token: string };
  await expect(page.getByRole("button", { name: /session switcher/i })).toBeVisible();
  return access_token;
}

/** Both pages show the sign-in form; the second then signs in after the first.
 *  The tokens are this test's own, so ending them affects no other spec. */
async function openTwoAccounts(browser: Browser): Promise<{ context: BrowserContext; first: Page; second: Page; firstToken: string; secondToken: string }> {
  const context = await browser.newContext({ storageState: { cookies: [], origins: [] } });
  const first = await context.newPage();
  const second = await context.newPage();
  await first.goto("/");
  await second.goto("/");
  await expect(second.getByLabel("Username")).toBeVisible();
  const firstToken = await signIn(first, TEST_USER);
  const secondToken = await signIn(second, RECIPIENT_USER);
  return { context, first, second, firstToken, secondToken };
}

test.describe("two pages of one browser, two accounts", () => {
  test("a new session belongs to the account the page shows", async ({ browser }) => {
    const { context, first, firstToken, secondToken } = await openTwoAccounts(browser);
    const owner = await authedContext(firstToken);
    const other = await authedContext(secondToken);
    try {
      const created = first.waitForResponse((response) =>
        new URL(response.url()).pathname === "/api/sessions" && response.request().method() === "POST");
      await first.getByRole("button", { name: /session switcher/i }).click();
      await first.getByRole("menuitem", { name: "+ New session" }).click();
      const { id } = (await (await created).json()) as SessionSummary;
      try {
        expect((await owner.get(`/api/sessions/${id}`)).status()).toBe(200);
        expect((await other.get(`/api/sessions/${id}`)).status()).toBe(404);
      } finally {
        await deleteSession(owner, id);
        await deleteSession(other, id);
      }
    } finally {
      await owner.dispose();
      await other.dispose();
      await context.close();
    }
  });

  test("signing out ends the sign-in of that page, and of the other account on request", async ({ browser }) => {
    const { context, first, second, firstToken, secondToken } = await openTwoAccounts(browser);
    const signedOut = await authedContext(firstToken);
    const stillSignedIn = await authedContext(secondToken);
    try {
      const revoked = first.waitForResponse((response) => new URL(response.url()).pathname === "/api/auth/logout");
      await first.getByRole("button", { name: /account menu/i }).click();
      await first.getByRole("button", { name: /sign out/i }).click();
      expect((await revoked).status()).toBe(204);
      await expect(first.getByLabel("Username")).toBeVisible();
      expect((await signedOut.get("/api/auth/me")).status()).toBe(401);
      expect((await stillSignedIn.get("/api/auth/me")).status()).toBe(200);
      await second.reload();
      await expect(second.getByRole("button", { name: /session switcher/i })).toBeVisible();

      // The sign-in page names the other account and ends its sign-in on request.
      await expect(first.getByText(`This browser is still signed in as ${RECIPIENT_USER.username}.`)).toBeVisible();
      await first.getByRole("button", { name: `Sign out ${RECIPIENT_USER.username}` }).click();
      await expect(first.getByText("Signed out.", { exact: true })).toBeVisible();
      expect((await stillSignedIn.get("/api/auth/me")).status()).toBe(401);
      await second.reload();
      await expect(second.getByLabel("Username")).toBeVisible();
    } finally {
      await signedOut.dispose();
      await stillSignedIn.dispose();
      await context.close();
    }
  });
});
