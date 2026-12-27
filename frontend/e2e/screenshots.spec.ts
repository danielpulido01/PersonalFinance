/**
 * Documentation screenshots of every main page over the SYNTHETIC demo (WI-24).
 *
 * Skipped unless WI_SCREENSHOTS_DIR is set, so the CI smoke run is unaffected. Generate them with
 * a fresh demo stack (repo root):
 *
 *   UV="python -m uv" WI_SCREENSHOTS_DIR="$PWD/docs/screenshots" \
 *     WI_E2E_SPEC=e2e/screenshots.spec.ts scripts/e2e_stack.sh
 *
 * Every value shown comes from demo/data and demo/public (invented banks, accounts, brokers,
 * issuers and amounts). Run it before the smoke spec mutates the demo (it uploads the
 * overlapping re-export itself, then stops at the review screen without approving).
 */
import { expect, test, type Page } from "@playwright/test";
import path from "node:path";
import { fileURLToPath } from "node:url";

const OUT = process.env.WI_SCREENSHOTS_DIR ?? "";
const here = path.dirname(fileURLToPath(import.meta.url));
const DEMO = path.resolve(here, "..", "..", "demo", "data");
const USERNAME = process.env.WI_E2E_USERNAME ?? "demo";
const PASSWORD = process.env.WI_E2E_PASSWORD ?? "synthetic-demo-passphrase";
const Q1 = "start=2026-01-01&end=2026-03-31";

test.skip(!OUT, "set WI_SCREENSHOTS_DIR to regenerate the documentation screenshots");
test.use({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });

async function shot(page: Page, name: string): Promise<void> {
  await page.waitForLoadState("networkidle");
  // Charts animate in; give them a moment so the capture is stable.
  await page.waitForTimeout(800);
  // Grow the viewport to the page so the sticky rail and approval bar sit where they belong.
  const height = await page.evaluate(() => document.documentElement.scrollHeight);
  await page.setViewportSize({ width: 1440, height: Math.max(900, height) });
  await page.waitForTimeout(300);
  await page.screenshot({ path: path.join(OUT, `${name}.png`), fullPage: true });
  await page.setViewportSize({ width: 1440, height: 900 });
}

test("documentation screenshots (synthetic demo)", async ({ page }) => {
  await page.goto("/login");
  await expect(page.getByRole("heading", { name: "Sign in" })).toBeVisible();
  await shot(page, "01-login");
  await page.getByLabel("Username").fill(USERNAME);
  await page.getByLabel("Password").fill(PASSWORD);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("group", { name: "Report currency" })).toBeVisible();

  await page.goto(`/?currency=USD&${Q1}`);
  await expect(page.getByRole("region", { name: "Balances by account" })).toBeVisible();
  await shot(page, "02-overview-usd");
  await page.goto(`/?currency=CRC&${Q1}`);
  await expect(
    page
      .getByRole("region", { name: "Balances by account" })
      .getByRole("columnheader", {
        name: "In CRC",
      })
      .first(),
  ).toBeVisible();
  await shot(page, "03-overview-crc");

  await page.goto("/transactions");
  await expect(page.getByRole("heading", { name: "Transactions", level: 1 })).toBeVisible();
  await shot(page, "04-transactions");

  await page.goto("/imports");
  await expect(page.getByRole("heading", { name: "Import history" })).toBeVisible();
  await shot(page, "05-imports");
  await page.getByLabel("Account").selectOption({ label: "Demo dollar checking (USD)" });
  const profile = page.getByLabel("Import profile");
  const option = profile.locator("option", { hasText: "Demo USD checking (XLSX)" }).first();
  await profile.selectOption((await option.getAttribute("value")) ?? "");
  await page
    .getByLabel("Statement file")
    .setInputFiles(path.join(DEMO, "checking_usd_2026-03_reexport.xlsx"));
  await page.getByRole("button", { name: "Upload" }).click();
  await expect(page.getByRole("heading", { name: "Import review" })).toBeVisible();
  await expect(page.getByLabel(/^Decision for row \d+$/).first()).toBeVisible({
    timeout: 30_000,
  });
  await shot(page, "06-import-review-duplicates");

  await page.goto("/investments?currency=USD&start=2025-12-31&end=2026-03-31");
  await expect(
    page.getByRole("table", { name: "Holdings" }).getByRole("row", { name: /SYNB/ }),
  ).toContainText("Stale price");
  await shot(page, "07-investments");
  await page.goto("/investments?currency=USD&start=2025-12-31&end=2026-02-27");
  await expect(
    page.getByRole("table", { name: "Holdings" }).getByRole("row", { name: /SYNC/ }),
  ).toContainText("Missing price");
  await shot(page, "08-investments-missing-price");

  await page.goto("/research");
  const form = page.getByRole("form", { name: "Ask form" });
  await form.getByLabel("Research question").fill("What was Synthetic Widgets revenue in 2023?");
  await form.getByLabel("Answer as of").fill("2024-12-31");
  await form.getByRole("button", { name: "Ask" }).click();
  await expect(
    page.getByLabel("Research answer").getByRole("list", { name: "Claims" }),
  ).toContainText("1,150,000,000");
  await shot(page, "09-research-cited-answer");
  await form.getByLabel("Research question").fill("What is my net worth?");
  await form.getByRole("button", { name: "Ask" }).click();
  await expect(page.getByText("No answer.")).toBeVisible();
  await shot(page, "10-research-abstention");

  await page.goto("/settings");
  await expect(page.getByRole("heading", { name: "Settings", level: 1 })).toBeVisible();
  await shot(page, "11-settings");
});
