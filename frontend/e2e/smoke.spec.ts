/**
 * Release E2E smoke over the SYNTHETIC demo (blueprint section 10 "UI E2E").
 *
 * Preconditions (scripts/e2e_stack.sh): a fresh stack with the demo loaded by
 * backend/scripts/ingest_demo.py and the offline public SEC/FRED replay. Every record shown is
 * synthetic. Steps: login, import preview with duplicate decisions, transfer confirmation,
 * reconciliation status, USD/CRC switch, holdings with stale/missing badges, a cited research
 * answer and an abstention.
 */
import { expect, test, type Page } from "@playwright/test";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const DEMO = path.resolve(here, "..", "..", "demo", "data");
const USERNAME = process.env.WI_E2E_USERNAME ?? "demo";
const PASSWORD = process.env.WI_E2E_PASSWORD ?? "synthetic-demo-passphrase";

async function csrfHeaders(page: Page): Promise<Record<string, string>> {
  const cookies = await page.context().cookies();
  const csrf = cookies.find((c) => c.name === "wi_csrf")?.value ?? "";
  const origin = new URL(page.url()).origin;
  return { "X-CSRF-Token": csrf, Origin: origin };
}

test.describe.configure({ mode: "serial" });

test("synthetic demo smoke", async ({ page }) => {
  await test.step("login", async () => {
    await page.goto("/login");
    await page.getByLabel("Username").fill(USERNAME);
    await page.getByLabel("Password").fill(PASSWORD);
    await page.getByRole("button", { name: "Sign in" }).click();
    await expect(page.getByRole("group", { name: "Report currency" })).toBeVisible();
  });

  await test.step("import preview and confirm duplicates", async () => {
    await page.goto("/imports");
    await page.getByLabel("Account").selectOption({ label: "Demo dollar checking (USD)" });
    const profile = page.getByLabel("Import profile");
    const option = profile.locator("option", { hasText: "Demo USD checking (XLSX)" }).first();
    await profile.selectOption((await option.getAttribute("value")) ?? "");
    await page
      .getByLabel("Statement file")
      .setInputFiles(path.join(DEMO, "checking_usd_2026-03_reexport.xlsx"));
    await page.getByRole("button", { name: "Upload" }).click();
    await expect(page.getByRole("heading", { name: "Import review" })).toBeVisible();

    const approved = page.getByText("Approved and posted.");
    const decisions = page.getByLabel(/^Decision for row \d+$/);
    // The re-export overlaps the loaded statement: every row is a duplicate candidate.
    await expect(decisions.first().or(approved)).toBeVisible({ timeout: 30_000 });
    if (!(await approved.isVisible())) {
      const count = await decisions.count();
      expect(count).toBeGreaterThan(0);
      for (let i = 0; i < count; i += 1) {
        await decisions.nth(i).selectOption("skip"); // confirm: it is the existing event
      }
      await page.getByRole("button", { name: /^Approve and post 0 rows$/ }).click();
      await expect(approved).toBeVisible();
    }
  });

  await test.step("source lineage drawer with the keyboard alone", async () => {
    await page.goto("/transactions");
    const opener = page.getByRole("button", { name: "Lineage" }).first();
    await opener.focus();
    await page.keyboard.press("Enter");
    const drawer = page.getByRole("dialog", { name: "Source lineage" });
    await expect(drawer.getByRole("heading", { name: "Journal entries" })).toBeVisible();
    await expect(drawer.getByRole("button", { name: "Close" })).toBeFocused();
    // The page behind a modal dialog cannot be reached.
    await page.keyboard.press("Tab");
    await expect(page.locator("main :focus:not(dialog, dialog *)")).toHaveCount(0);
    await page.keyboard.press("Escape");
    await expect(drawer).toBeHidden();
    await expect(opener).toBeFocused();
  });

  await test.step("confirm a transfer candidate", async () => {
    // TODO(WI-24): drive this through a transfer review screen once one exists; today the
    // confirmation uses the same authenticated API the UI would call (session + CSRF).
    const proposed = await page.request.get("/api/v1/transfers");
    expect(proposed.ok()).toBeTruthy();
    const items = (await proposed.json()) as { id: string; kind: string }[];
    if (items.length > 0) {
      const confirm = await page.request.post(`/api/v1/transfers/${items[0].id}/confirm`, {
        headers: await csrfHeaders(page),
      });
      expect(confirm.status()).toBe(200);
    }
    const confirmed = await page.request.get("/api/v1/transfers?status=confirmed");
    expect(((await confirmed.json()) as unknown[]).length).toBeGreaterThan(0);
  });

  await test.step("reconciliation and USD/CRC switch", async () => {
    await page.goto("/?currency=USD");
    const balances = page.getByRole("region", { name: "Balances by account" });
    const checking = balances.getByRole("row", { name: /Demo dollar checking/ });
    await expect(checking).toContainText("Reconciled");
    await expect(balances.getByRole("columnheader", { name: "In USD" }).first()).toBeVisible();

    const switcher = page.getByRole("group", { name: "Report currency" });
    await switcher.getByRole("button", { name: "CRC" }).click();
    await expect(page).toHaveURL(/currency=CRC/);
    await expect(switcher.getByRole("button", { name: "CRC" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    await expect(balances.getByRole("columnheader", { name: "In CRC" }).first()).toBeVisible();
  });

  await test.step("holdings show stale and missing prices", async () => {
    await page.goto("/investments?currency=USD&start=2025-12-31&end=2026-03-31");
    const holdings = page.getByRole("table", { name: "Holdings" });
    await expect(holdings.getByRole("row", { name: /SYNB/ })).toContainText("Stale price");
    await expect(page.getByText("As of 2026-03-31 in USD · uses old prices")).toBeVisible();
    await page.goto("/investments?currency=USD&start=2025-12-31&end=2026-02-27");
    await expect(
      page.getByRole("table", { name: "Holdings" }).getByRole("row", { name: /SYNC/ }),
    ).toContainText("Missing price");
  });

  await test.step("cited research answer and abstention", async () => {
    await page.goto("/research");
    const form = page.getByRole("form", { name: "Ask form" });
    await form.getByLabel("Research question").fill("What was Synthetic Widgets revenue in 2023?");
    await form.getByLabel("Answer as of").fill("2024-12-31");
    await form.getByRole("button", { name: "Ask" }).click();
    const answer = page.getByLabel("Research answer");
    await expect(answer.getByRole("list", { name: "Claims" })).toContainText("1,150,000,000");
    await expect(answer.getByRole("list", { name: /Citations for/ }).first()).toBeVisible();

    await form.getByLabel("Research question").fill("What is my net worth?");
    await form.getByRole("button", { name: "Ask" }).click();
    await expect(page.getByText("No answer.")).toBeVisible();
  });
});
