import { expect, test, type Page } from "@playwright/test";
import path from "node:path";
import {
  MOCK_ANALYSIS,
  injectMockSession,
  setupMockAnalysis,
  setupMockAuth,
} from "./fixtures";

const ITEM7_PAGES = [
  "/",
  "/dashboard",
  "/options",
  "/settings",
  "/privacy",
  "/auth/signin",
  "/auth/signup",
  "/auth/confirm-email",
  "/auth/reset-password",
  "/tips/success",
  "/tips/cancel",
  "/this-route-does-not-exist-jor-244",
] as const;

const F1_CSV = path.resolve(
  __dirname,
  "../../../server/tests/fixtures/jor244-f1.csv",
);

async function mockGuest(page: Page) {
  await page.route("**/health", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ status: "ok" }),
    }),
  );
}

async function openPage(page: Page, pathName: string) {
  try {
    await page.goto(pathName, { waitUntil: "domcontentloaded" });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    const redirected =
      /interrupted by another navigation|NS_BINDING_ABORTED|frame was detached|Frame load interrupted/i.test(
        message,
      ) ||
      (pathName.startsWith("/auth/signup") && /<unknown error>/i.test(message));
    if (!redirected) {
      throw error;
    }
  }
  if (pathName.startsWith("/auth/signup")) {
    await page.waitForURL(/\/(dashboard|auth\/signup)/, { timeout: 15000 });
  }
  await page.waitForLoadState("domcontentloaded");
}

async function assertNoHorizontalScroll(page: Page) {
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow).toBeLessThanOrEqual(1);
}

async function headerSignature(page: Page, auth: "guest" | "signed-in") {
  const header = page.getByTestId("app-header");
  await expect(header).toBeVisible({ timeout: 15000 });
  await expect(header.getByRole("link", { name: "OptionsTaxHub" })).toHaveAttribute(
    "href",
    "/",
  );
  const nav = page.getByRole("navigation", { name: "Primary" });
  await expect(nav.getByRole("link", { name: "Tax", exact: true })).toHaveAttribute(
    "href",
    "/dashboard",
  );
  await expect(nav.getByRole("link", { name: "Options", exact: true })).toHaveAttribute(
    "href",
    "/options",
  );
  await expect(page.getByTestId("cost-basis-header-action")).toHaveCount(0);
  const pathName = new URL(page.url()).pathname;
  const authPage = pathName.startsWith("/auth");
  if (authPage) {
    return "auth";
  }
  const compact = (page.viewportSize()?.width ?? 1280) <= 900;
  if (compact) {
    await expect(page.getByTestId("header-menu")).toBeVisible();
    return `${auth}-compact`;
  }
  await expect(page.getByTestId("header-actions")).toBeVisible();
  if (auth === "signed-in") {
    await expect(page.getByTestId("header-account")).toBeVisible();
    return "signed-in-app";
  }
  await expect(page.getByTestId("header-sign-in")).toBeVisible();
  return "guest-app";
}

test.describe("JOR-244 header and entry points", () => {
  for (const auth of ["guest", "signed-in"] as const) {
    for (const width of [1280, 390] as const) {
      test(`${auth} headers stay consistent at ${width}`, async ({ page }) => {
        test.setTimeout(180_000);
        await page.setViewportSize({
          width,
          height: width === 390 ? 844 : 800,
        });
        await mockGuest(page);
        if (auth === "signed-in") {
          await setupMockAuth(page);
          await injectMockSession(page);
        }
        const appSignatures: string[] = [];
        for (const pathName of ITEM7_PAGES) {
          await openPage(page, pathName);
          const signature = await headerSignature(page, auth);
          if (signature !== "auth") {
            appSignatures.push(signature);
          }
          if (width === 390) {
            await assertNoHorizontalScroll(page);
          }
        }
        expect(new Set(appSignatures).size).toBe(1);
      });

      test(`${auth} entry points at ${width}`, async ({ page }) => {
        test.setTimeout(180_000);
        await page.setViewportSize({
          width,
          height: width === 390 ? 844 : 800,
        });
        await mockGuest(page);
        if (auth === "signed-in") {
          await setupMockAuth(page);
          await injectMockSession(page);
          await setupMockAnalysis(page, {
            ...MOCK_ANALYSIS,
            sample_run: true,
            packet_unlocked: false,
            analysis_id: "sample-run",
            tax_profile: { ...MOCK_ANALYSIS.tax_profile, tax_year: 2026 },
            cost_basis_check: {
              flagged_count: 1,
              combined_proceeds: 2699,
              rows: [
                {
                  row_id: "spx",
                  symbol: "SPX",
                  quantity: 1,
                  proceeds: 2699,
                  reason: "Review needed",
                  review_needed: true,
                  reported_basis: 0,
                  reported_basis_blank: false,
                  unresolved: true,
                },
              ],
            },
          });
        }

        await page.goto("/");
        await expect(
          page.getByText("Find sales with missing cost basis on the Tax dashboard."),
        ).toBeVisible();
        await page.getByTestId("landing-try-sample").click();
        await expect(page).toHaveURL(/\/dashboard/, { timeout: 30000 });
        await expect(page.getByTestId("cost-basis-check")).toBeVisible({
          timeout: 30000,
        });
        await expect(page.getByTestId("cost-basis-summary")).toBeVisible();
        await expect(page.getByText("Pay $49")).toHaveCount(0);
        if (width === 390) {
          await assertNoHorizontalScroll(page);
        }

        await page.goto("/");
        await page.getByRole("button", { name: "I have a CSV" }).click();
        await expect(page).toHaveURL(/\/dashboard/);
        await expect(page.getByTestId("csv-dropzone")).toBeVisible();
        await page.unroute("**/api/portfolio/analyze*");
        await setupMockAnalysis(page, {
          ...MOCK_ANALYSIS,
          sample_run: false,
          packet_unlocked: false,
          analysis_id: "f1-run",
          tax_profile: { ...MOCK_ANALYSIS.tax_profile, tax_year: 2026 },
          cost_basis_check: {
            flagged_count: 2,
            combined_proceeds: 116,
            rows: [],
          },
        });
        await page.locator("#desk-csv-input").setInputFiles(F1_CSV);
        await expect(page.getByTestId("cost-basis-check")).toBeVisible({
          timeout: 30000,
        });
        await expect(page.getByTestId("cost-basis-summary")).toContainText(
          "2 flagged sales",
        );
        if (auth === "guest") {
          await expect(page.getByTestId("cost-basis-locked")).toBeVisible();
          await expect(page.getByText("Purchase not in your CSV")).toHaveCount(0);
        }

        await page.goto("/");
        await page.getByRole("link", { name: "Open Options" }).click();
        await expect(page).toHaveURL(/\/options/);

        await page.goto("/");
        await page.getByRole("link", { name: "See what's kept" }).click();
        if (auth === "signed-in") {
          await expect(page).toHaveURL(/\/dashboard/);
        } else {
          await expect(page).toHaveURL(/\/auth\/signin/);
        }

        await page.goto("/");
        const footer = page.getByRole("contentinfo");
        await footer.getByRole("link", { name: "Privacy" }).click();
        await expect(page).toHaveURL(/\/privacy/);
        await page.goto("/");
        if (auth === "guest") {
          await page
            .getByRole("contentinfo")
            .getByRole("link", { name: "Sign in" })
            .click();
          await expect(page).toHaveURL(/\/auth\/signin/);
          await page.goto("/");
        }
        await page
          .getByRole("contentinfo")
          .getByRole("link", { name: "Tax", exact: true })
          .click();
        await expect(page).toHaveURL(/\/dashboard/);
        await page.goto("/");
        await expect(
          page.getByRole("contentinfo").getByRole("link", {
            name: "1099 release dates",
          }),
        ).toHaveAttribute(
          "href",
          "https://forms.optionstaxhub.com/?utm_source=optionstaxhub",
        );
      });
    }
  }

  test("cost basis card at 390 has no horizontal page scroll", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await setupMockAuth(page);
    await injectMockSession(page);
    await setupMockAnalysis(page, {
      ...MOCK_ANALYSIS,
      sample_run: true,
      packet_unlocked: true,
      analysis_id: "sample-run",
      tax_profile: { ...MOCK_ANALYSIS.tax_profile, tax_year: 2026 },
      cost_basis_check: {
        flagged_count: 1,
        combined_proceeds: 100,
        csv_only: true,
        rows: [
          {
            row_id: "bbb",
            symbol: "BBB",
            quantity: 5,
            proceeds: 100,
            reason: "Purchase not in your CSV",
            reported_basis: null,
            reported_basis_blank: true,
            unresolved: true,
            form_8949_box: "A",
            box_assumed: true,
          },
        ],
      },
    });
    await page.goto("/");
    await page.getByTestId("landing-try-sample").click();
    await expect(page).toHaveURL(/\/dashboard/, { timeout: 30000 });
    await expect(page.getByTestId("cost-basis-check")).toBeVisible({
      timeout: 20000,
    });
    await expect(page.getByLabel("Total basis")).toBeVisible();
    await expect(page.getByTestId("cost-basis-download-pdf")).toBeVisible();
    await expect(page.getByTestId("cost-basis-download-csv")).toBeVisible();
    await assertNoHorizontalScroll(page);
  });
});
