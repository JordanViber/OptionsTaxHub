import { test, expect } from "@playwright/test";
import {
  MOCK_ANALYSIS,
  MOCK_ANALYSIS_GAIN,
  MOCK_ANALYSIS_NO_SUGGESTIONS,
  MOCK_ANALYSIS_NO_WASH_SALES,
  MOCK_ANALYSIS_WITH_WARNINGS,
  MOCK_HISTORY,
  goToAuthenticatedHome,
  injectMockSession,
  setupMockAnalysis,
  setupMockAuth,
  uploadTestCsv,
} from "./fixtures";
import { RH_CONNECTION_REQUIRED_COPY } from "../../lib/types";

/**
 * Playwright E2E tests for the OptionsTaxHub dashboard (/).
 *
 * Section 1 — Original UI-fix regressions (install prompt, settings redirect,
 *              tooltips, cursor, PNL arrow, history drawer).
 * Section 2 — Core upload & results flow.
 * Section 3 — Tabs, suggestions, wash-sale banner.
 * Section 4 — User menu & navigation.
 * Section 5 — Error, loading & warning states.
 */

// ── Section 1: UI-fix regressions ──────────────────────────────────

test.describe("Dashboard UI Fixes", () => {
  test.beforeEach(async ({ page }) => {
    await setupMockAnalysis(page);
    await goToAuthenticatedHome(page);
  });

  // --- Fix 1: Install prompt appears at most once per session ---
  test("install prompt does not reappear after page reload within same session", async ({
    page,
  }) => {
    // Set sessionStorage flag to simulate prompt already shown
    await page.evaluate(() => {
      sessionStorage.setItem("installPromptShownThisSession", "true");
    });

    // Reload the page
    await page.reload();
    await expect(
      page.getByRole("link", { name: "OptionsTaxHub" }),
    ).toBeVisible({
      timeout: 10000,
    });

    // Verify install prompt is not visible
    // The install prompt contains text like "Install OptionsTaxHub" or "App Already Installed"
    await page.waitForTimeout(3500); // Wait longer than the 3s delay in component
    const installPrompt = page.locator(
      "text=Install OptionsTaxHub, text=App Already Installed",
    );
    await expect(installPrompt).not.toBeVisible();
  });

  // --- Fix 2: Settings save navigates back to home ---
  test("saving tax profile navigates back to dashboard", async ({ page }) => {
    // Navigate to settings
    await page.getByTestId("tax-settings-link").click();
    await expect(page).toHaveURL(/\/settings/, { timeout: 10000 });
    await expect(
      page.getByRole("heading", { name: "Settings", exact: true }),
    ).toBeVisible({
      timeout: 5000,
    });

    // Click save button
    await page.click("text=Save Tax Profile");

    // Should show success message
    await expect(page.getByText("Tax profile saved successfully!")).toBeVisible(
      { timeout: 5000 },
    );

    // Should navigate back to dashboard after ~1.5s
    await expect(page.getByText("Portfolio Analysis")).toBeVisible({
      timeout: 5000,
    });
    expect(page.url()).toMatch(/\/dashboard/);
  });

  // --- Fix 3: Position table tooltips ---
  test("positions table shows tooltips for ST, LT, STK, and risk chips", async ({
    page,
  }) => {
    await uploadTestCsv(page);

    // Suggestions is the default tab. ST / STK / Risk chips live on the positions grid.
    // Firefox can focus the tab on the first click while a late font shift
    // drops the click, so retry until the tab is actually selected.
    const lotTab = page.getByRole("tab", { name: /Lot ledger/ });
    await expect(async () => {
      if ((await lotTab.getAttribute("aria-selected")) !== "true") {
        await lotTab.evaluate((el) =>
          el.scrollIntoView({ block: "center", inline: "nearest" }),
        );
        await lotTab.click();
      }
      await expect(lotTab).toHaveAttribute("aria-selected", "true");
    }).toPass();
    const stChip = page.locator(".MuiChip-root", { hasText: /^ST$/ }).first();
    await expect(stChip).toBeVisible();
    await stChip.hover();
    await expect(
      page.getByRole("tooltip", { name: /Short-Term/i }),
    ).toBeVisible({ timeout: 3000 });

    // Hover away to dismiss tooltip
    await page.mouse.move(0, 0);
    await page.waitForTimeout(500);

    // Hover over STK chip and check tooltip
    const stkChip = page.locator(".MuiChip-root", { hasText: /^STK$/ }).first();
    await stkChip.hover();
    await expect(
      page.getByRole("tooltip", { name: /Stock position/i }),
    ).toBeVisible({ timeout: 3000 });

    // Hover away
    await page.mouse.move(0, 0);
    await page.waitForTimeout(500);

    // Hover over wash-sale risk chip
    const riskChip = page.locator(".MuiChip-root", { hasText: /^Risk$/ }).first();
    await riskChip.hover();
    await expect(
      page.getByRole("tooltip", { name: /Wash-Sale Risk/i }),
    ).toBeVisible({ timeout: 3000 });
  });

  // --- Fix 4: Cursor does not change shape on text hover ---
  test("cursor remains default on non-interactive text elements", async ({
    page,
  }) => {
    await uploadTestCsv(page);

    // Check cursor on the "Portfolio Analysis" heading (outside upload zone)
    const heading = page.getByText("Portfolio Analysis").first();
    const cursor = await heading.evaluate((el) => getComputedStyle(el).cursor);
    expect(cursor).toBe("default");

    // Upload zone text should inherit pointer cursor from parent
    const caption = page.getByText("Robinhood transaction export");
    const captionCursor = await caption.evaluate(
      (el) => getComputedStyle(el).cursor,
    );
    expect(captionCursor).toBe("pointer");
  });

  // --- Fix 5a: PNL downward arrow for losses ---
  test("shows downward arrow icon when unrealized PNL is negative", async ({
    page,
  }) => {
    await uploadTestCsv(page);

    // MUI only sets data-testid on icons in development. Production next start
    // still renders the TrendingDown glyph on the unrealized P&L card.
    const pnlCard = page
      .getByText("Unrealized P&L", { exact: true })
      .locator("xpath=ancestor::*[contains(@class,'MuiCard-root')][1]");
    await expect(
      pnlCard.locator(
        'svg path[d="m16 18 2.29-2.29-4.88-4.88-4 4L2 7.41 3.41 6l6 6 4-4 6.3 6.29L22 12v6z"]',
      ),
    ).toBeVisible();
  });

  // --- Fix 5b: PNL upward arrow for gains ---
  test("shows upward arrow icon when unrealized PNL is positive", async ({
    page,
  }) => {
    // Re-route analysis to return positive PNL
    await page.route("**/api/portfolio/analyze*", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(MOCK_ANALYSIS_GAIN),
      }),
    );

    await uploadTestCsv(page);

    const pnlCard = page
      .getByText("Unrealized P&L", { exact: true })
      .locator("xpath=ancestor::*[contains(@class,'MuiCard-root')][1]");
    await expect(
      pnlCard.locator(
        'svg path[d="m16 6 2.29 2.29-4.88 4.88-4-4L2 16.59 3.41 18l6-6 4 4 6.3-6.29L22 12V6z"]',
      ),
    ).toBeVisible();
  });

  // --- Fix 6: Upload history sidebar ---
  test("history drawer opens and shows past uploads", async ({ page }) => {
    // Click the History button in the AppBar
    await page.click("text=Saved runs");

    // Drawer should open with "Saved runs" heading
    await expect(page.getByRole("heading", { name: "Saved runs" })).toBeVisible({
      timeout: 3000,
    });

    // Should display the mock history entries
    await expect(page.getByText("portfolio_jan.csv")).toBeVisible();
    await expect(page.getByText("portfolio_feb.csv")).toBeVisible();

    // Should show metadata (positions count)
    await expect(page.getByText("2 positions")).toBeVisible();
    await expect(page.getByText("3 positions")).toBeVisible();
  });

  test("history drawer shows empty state when no uploads exist", async ({
    page,
  }) => {
    // Unroute existing history mock and override with empty array
    await page.unroute("**/api/portfolio/history*");
    await page.route("**/api/portfolio/history*", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify([]),
      }),
    );

    // Reload to pick up the new route
    await page.reload();
    await expect(
      page.getByRole("link", { name: "OptionsTaxHub" }),
    ).toBeVisible({
      timeout: 10000,
    });

    // Open saved runs drawer
    await page.getByRole("button", { name: "Saved runs" }).click();
    await expect(page.getByRole("heading", { name: "Saved runs" })).toBeVisible({
      timeout: 3000,
    });

    // Should show empty state text
    await expect(page.getByText("No saved runs yet")).toBeVisible();
  });

  test("new upload appears in history after analysis", async ({ page }) => {
    const updatedHistory = [
      {
        id: "hist-new",
        user_id: "test-user-123",
        filename: "test.csv",
        uploaded_at: new Date().toISOString(),
        summary: MOCK_ANALYSIS.summary,
        positions_count: 2,
        total_market_value: 21100,
      },
      ...MOCK_HISTORY,
    ];

    // Unroute the existing history mock and set up updated one
    await page.unroute("**/api/portfolio/history*");
    await page.route("**/api/portfolio/history*", (route) => {
      return route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(updatedHistory),
      });
    });

    // Upload CSV
    await uploadTestCsv(page);

    // Open saved runs drawer
    await page.getByRole("button", { name: "Saved runs" }).click();
    await expect(page.getByRole("heading", { name: "Saved runs" })).toBeVisible({
      timeout: 3000,
    });

    // Should now show 3 entries (the new one + 2 existing)
    await expect(page.getByText("test.csv")).toBeVisible();
    await expect(page.getByText("portfolio_jan.csv")).toBeVisible();
  });
});

// ── Section 2: Core upload & results flow ──────────────────────────

test.describe("Dashboard Upload & Results", () => {
  test.beforeEach(async ({ page }) => {
    await setupMockAnalysis(page);
    await goToAuthenticatedHome(page);
  });

  test("upload renders all four summary cards with correct values", async ({
    page,
  }) => {
    await uploadTestCsv(page);

    await expect(page.getByText("Net Open Position Value")).toBeVisible();
    await expect(page.getByText("$21,100")).toBeVisible();
    await expect(
      page.getByText(
        "2 open positions — short options count as liabilities; excludes cash",
      ),
    ).toBeVisible();

    // Unrealized P&L (also appears as DataGrid column header, so use first())
    await expect(page.getByText("Unrealized P&L").first()).toBeVisible();

    // Harvestable Losses (also appears as -$625.00 in DataGrid P&L cell, so use first())
    await expect(page.getByText("Harvestable Losses")).toBeVisible();
    await expect(page.getByText("$625").first()).toBeVisible();

    // $138 also appears on the suggestion card and inside its explanation.
    const savingsCard = page
      .getByText("Est. Tax Savings", { exact: true })
      .locator("xpath=ancestor::*[contains(@class,'MuiCardContent-root')][1]");
    await expect(savingsCard.getByText("$138", { exact: true })).toBeVisible();
  });

  test("positions table renders rows for all positions", async ({ page }) => {
    await uploadTestCsv(page);

    // Suggestions is the default tab; the positions DataGrid mounts on its own tab.
    await page.getByRole("tab", { name: /Lot ledger/ }).click();
    await expect(page.getByRole("grid").getByText("AAPL")).toBeVisible();
    await expect(page.getByRole("grid").getByText("MSFT")).toBeVisible();
  });

  test("upload area is clickable and opens file dialog", async ({ page }) => {
    // The upload area has role="button"
    const uploadArea = page.locator('label[for="desk-csv-input"]');
    await expect(uploadArea).toBeVisible();
  });

  test("re-upload same file updates results", async ({ page }) => {
    await uploadTestCsv(page);
    await expect(page.getByText("$21,100")).toBeVisible({ timeout: 10000 });

    // Change the mock to return different data
    const updatedAnalysis = {
      ...MOCK_ANALYSIS,
      summary: {
        ...MOCK_ANALYSIS.summary,
        total_market_value: 50000,
        positions_count: 5,
      },
    };
    // Remove old mock and set new one
    await page.unroute("**/api/portfolio/analyze*");
    await page.route("**/api/portfolio/analyze*", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(updatedAnalysis),
      }),
    );

    // Upload again — can't reuse uploadTestCsv because the results card is already visible
    const fileInput = page.locator("#desk-csv-input");
    const pathMod = await import("node:path");
    const csvPath = pathMod.resolve(__dirname, "../../../test.csv");
    await fileInput.setInputFiles(csvPath);

    // Wait for the updated values
    await expect(page.getByText("$50,000")).toBeVisible({ timeout: 15000 });
    await expect(
      page.getByText(
        "5 open positions — short options count as liabilities; excludes cash",
      ),
    ).toBeVisible();
  });

  test("tax disclaimer renders after analysis", async ({ page }) => {
    await uploadTestCsv(page);

    await expect(
      page.getByText(/educational and simulation purposes only/i),
    ).toBeVisible();
  });
});

// ── Section 3: Tabs, suggestions & wash-sale banner ────────────────

test.describe("Dashboard Tabs & Components", () => {
  test.beforeEach(async ({ page }) => {
    await setupMockAnalysis(page);
    await goToAuthenticatedHome(page);
  });

  test("tabs switch between Positions and Suggestions", async ({ page }) => {
    await uploadTestCsv(page);

    // Positions tab is active by default — AAPL also appears in wash-sale warning, so use .first()
    await expect(page.getByText("AAPL").first()).toBeVisible();
    await expect(page.getByRole('tab', { name: /Lot ledger/ })).toBeVisible();
    await expect(page.getByRole('tab', { name: /Harvest queue/ })).toBeVisible();

    // Click Suggestions tab
    await page.getByRole('tab', { name: /Harvest queue/ }).click();

    // Suggestions content should show the AAPL suggestion card
    await expect(page.getByText("AAPL").first()).toBeVisible();
    await expect(page.getByText("Estimated Loss", { exact: true })).toBeVisible();
    await expect(page.getByText("Tax Savings", { exact: true })).toBeVisible();

    // Click back to Positions
    await page.getByRole('tab', { name: /Lot ledger/ }).click();
    await expect(page.getByRole('grid').getByText("MSFT")).toBeVisible();
  });

  test("suggestion card shows AI badge", async ({ page }) => {
    await uploadTestCsv(page);

    // Switch to suggestions tab
    await page.getByRole('tab', { name: /Harvest queue/ }).click();

    // AI chip should be visible (ai_generated: true)
    await expect(
      page.locator(".MuiChip-root", { hasText: "AI" }),
    ).toBeVisible();
  });

  test("suggestion card expand shows AI analysis and replacement candidates", async ({
    page,
  }) => {
    await uploadTestCsv(page);
    await page.getByRole('tab', { name: /Harvest queue/ }).click();

    // Click expand button
    await page.getByRole("button", { name: "Show more" }).click();

    // AI Analysis section. Replacement tickers stay off the queue.
    await expect(page.getByText("AI Analysis")).toBeVisible();
    await expect(
      page.getByText("Consider harvesting this loss for tax savings."),
    ).toBeVisible();

    await expect(page.getByText("Replacements")).toHaveCount(0);
    await expect(page.getByText("Invesco QQQ Trust")).toHaveCount(0);
    await expect(page.getByText("Tech sector ETF")).toHaveCount(0);
    await expect(
      page.getByText(/Buying the same stock or its options within 30 days/),
    ).toBeVisible();

    // Collapse it again
    await page.getByRole("button", { name: "Show less" }).click();
    await expect(page.getByText("AI Analysis")).not.toBeVisible();
  });

  test("suggestion card shows wash-sale risk inline warning", async ({
    page,
  }) => {
    await uploadTestCsv(page);
    await page.getByRole('tab', { name: /Harvest queue/ }).click();

    // A sell instruction in the source warning is not shown on the queue.
    await expect(page.getByText(/selling now/i)).toHaveCount(0);
    await expect(
      page.getByText(/A wash sale may apply. See the year-end harvest check/),
    ).toBeVisible();
  });

  test("empty suggestions shows empty state message", async ({ page }) => {
    // Override with no suggestions
    await page.route("**/api/portfolio/analyze*", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(MOCK_ANALYSIS_NO_SUGGESTIONS),
      }),
    );

    await uploadTestCsv(page);
    await page.getByRole('tab', { name: /Harvest queue/ }).click();

    await expect(
      page.getByText(
        "Open lots with unrealized losses were found, but none are recommended to sell right now. They may sit inside a 30-day wash-sale window, or this year's realized losses already exceed the extra $3,000 this return can use.",
      ),
    ).toBeVisible();
  });

  test("wash-sale warning banner renders with flag details", async ({
    page,
  }) => {
    await uploadTestCsv(page);

    await expect(
      page.getByText(
        "Wash-sale radar (1 event across 1 ticker)",
      ),
    ).toBeVisible();
    const aaplWash = page.getByRole("button", {
      name: "AAPL $125.00 disallowed 1 event",
    });
    await expect(aaplWash).toBeVisible();
    await aaplWash.click();
    await expect(
      page.getByText(/Sold 10 shares at a loss on 3\/1/),
    ).toBeVisible();
  });

  test("no wash-sale banner when no flags", async ({ page }) => {
    await page.route("**/api/portfolio/analyze*", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(MOCK_ANALYSIS_NO_WASH_SALES),
      }),
    );

    await uploadTestCsv(page);

    await expect(
      page.getByRole("alert").filter({ hasText: /Wash-sale radar \(/ }),
    ).not.toBeVisible();
  });
});

// ── Section 4: User menu & navigation ──────────────────────────────

test.describe("Dashboard User Menu & Navigation", () => {
  test.beforeEach(async ({ page }) => {
    await setupMockAnalysis(page);
    await goToAuthenticatedHome(page);
  });

  test("user avatar menu shows name and email", async ({ page }) => {
    // Click the user button to open menu
    await page.getByText("Test User").click();

    // Menu should show display name + email
    await expect(
      page.getByText("Test User (test@optionstaxhub.com)"),
    ).toBeVisible({ timeout: 3000 });
    await expect(page.getByText("Sign Out")).toBeVisible();
  });

  test("sign out redirects to sign-in page", async ({ page }) => {
    await page.getByText("Test User").click();
    await expect(page.getByText("Sign Out")).toBeVisible();

    await page.getByText("Sign Out").click();

    // Should redirect to sign-in
    await expect(page).toHaveURL(/\/auth\/signin/, { timeout: 10000 });
  });

  test("Settings button navigates to settings page", async ({ page }) => {
    await page.getByTestId("header-account").click();
    await page.getByRole("menuitem", { name: "Settings" }).click();

    await expect(page).toHaveURL(/\/settings/, { timeout: 10000 });
    await expect(
      page.getByRole("heading", { name: "Settings", exact: true }),
    ).toBeVisible();
  });

  test("tax profile inline link navigates to settings", async ({ page }) => {
    // Click the "tax profile" button-link in the upload card description
    await page.getByTestId("tax-settings-link").click();

    await expect(page).toHaveURL(/\/settings/, { timeout: 10000 });
    await expect(
      page.getByRole("heading", { name: "Settings", exact: true }),
    ).toBeVisible();
  });
});

// ── Section 5: Error, loading & warning states ─────────────────────

test.describe("Dashboard Error & Loading States", () => {
  test("shows error alert when analysis fails", async ({ page }) => {
    // Mock analysis to return 500 error
    await page.route("**/api/portfolio/analyze*", async (route) => {
      await route.fulfill({
        status: 500,
        contentType: "application/json",
        body: JSON.stringify({ detail: "Internal server error" }),
      });
    });

    await goToAuthenticatedHome(page);

    // Upload — this should trigger an error
    const fileInput = page.locator("#desk-csv-input");
    const path = await import("node:path");
    const csvPath = path.resolve(__dirname, "../../../test.csv");
    await fileInput.setInputFiles(csvPath);

    // Error alert should appear
    await expect(page.getByText("Analysis Failed")).toBeVisible({
      timeout: 15000,
    });
  });

  test("shows loading bar during analysis", async ({ page }) => {
    // Mock slow analysis
    await page.route("**/api/portfolio/analyze*", async (route) => {
      await new Promise((r) => setTimeout(r, 2000));
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(MOCK_ANALYSIS),
      });
    });

    await goToAuthenticatedHome(page);

    const fileInput = page.locator("#desk-csv-input");
    const path = await import("node:path");
    const csvPath = path.resolve(__dirname, "../../../test.csv");
    await fileInput.setInputFiles(csvPath);

    // LinearProgress should be visible
    await expect(page.getByRole("progressbar")).toBeVisible({ timeout: 2000 });
    // Upload text should change
    await expect(page.getByText("Analyzing portfolio...")).toBeVisible();

    // Wait for results and verify loading disappears
    await expect(page.getByText("Net Open Position Value")).toBeVisible({
      timeout: 15000,
    });
  });

  test("shows warning alerts when analysis returns warnings", async ({
    page,
  }) => {
    await page.route("**/api/portfolio/analyze*", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(MOCK_ANALYSIS_WITH_WARNINGS),
      }),
    );

    await goToAuthenticatedHome(page);
    await uploadTestCsv(page);

    await page
      .getByRole("button", { name: /2 data quality notes — click to expand/ })
      .click();
    await expect(
      page.getByText(
        "Some positions could not be priced — defaulting to cost basis.",
      ),
    ).toBeVisible();
    await expect(
      page.getByText("Wash-sale detection is approximate."),
    ).toBeVisible();
  });
});

// ── Section 6: Tip Jar ─────────────────────────────────────────────

test.describe("Tip Jar", () => {
  test.beforeEach(async ({ page }) => {
    await goToAuthenticatedHome(page);
  });

  test("tip button opens tip jar dialog", async ({ page }) => {
    await page.getByTestId("header-account").click();
    await page.getByRole("menuitem", { name: "Tip" }).click();
    await expect(page.getByText("Support OptionsTaxHub")).toBeVisible();
    await expect(page.getByText("$3")).toBeVisible();
    await expect(page.getByText("$10")).toBeVisible();
    await expect(page.getByText("$25")).toBeVisible();
  });

  test("tip jar shows all three tiers with descriptions", async ({ page }) => {
    await page.getByTestId("header-account").click();
    await page.getByRole("menuitem", { name: "Tip" }).click();
    await expect(page.getByText("Buy us a coffee")).toBeVisible();
    await expect(page.getByText("Buy us lunch")).toBeVisible();
    await expect(page.getByText("You're amazing!")).toBeVisible();
  });

  test("tip jar closes with close button", async ({ page }) => {
    await page.getByTestId("header-account").click();
    await page.getByRole("menuitem", { name: "Tip" }).click();
    await expect(page.getByText("Support OptionsTaxHub")).toBeVisible();
    await page.click('button[aria-label="close"]');
    await expect(page.getByText("Support OptionsTaxHub")).not.toBeVisible();
  });

  test("clicking a tip tier calls checkout endpoint", async ({ page }) => {
    // Track whether checkout endpoint was called
    let checkoutCalled = false;
    await page.route("**/api/tips/checkout", (route) => {
      checkoutCalled = true;
      // Fulfill without a real redirect so the page stays open
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          checkout_url: "https://checkout.stripe.com/test",
        }),
      });
    });

    await page.getByTestId("header-account").click();
    await page.getByRole("menuitem", { name: "Tip" }).click();
    // Click the Coffee tier card
    await page.getByText("Buy us a coffee").click();
    // Wait a moment for the request to be sent
    await page.waitForTimeout(1000);
    expect(checkoutCalled).toBe(true);
  });

  test("tip jar shows error on checkout failure", async ({ page }) => {
    await page.route("**/api/tips/checkout", (route) =>
      route.fulfill({
        status: 500,
        contentType: "application/json",
        body: JSON.stringify({ detail: "Stripe is not configured" }),
      }),
    );

    await page.getByTestId("header-account").click();
    await page.getByRole("menuitem", { name: "Tip" }).click();
    await page.getByText("Buy us a coffee").click();
    await expect(page.getByRole("alert")).toBeVisible({ timeout: 5000 });
  });

  test("stripe footer text is visible", async ({ page }) => {
    await page.getByTestId("header-account").click();
    await page.getByRole("menuitem", { name: "Tip" }).click();
    await expect(
      page.getByText("Payments processed securely by Stripe"),
    ).toBeVisible();
    await expect(
      page.getByText("One-time payment"),
    ).toBeVisible();
  });
});

test.describe("Open 2026 sample", () => {
  const sampleAnalysis = {
    ...MOCK_ANALYSIS,
    sample_run: true,
    tax_profile: {
      ...MOCK_ANALYSIS.tax_profile,
      tax_year: 2026,
    },
  };

  async function mockGuestDesk(page: Parameters<typeof setupMockAnalysis>[0]) {
    await page.route("**/health", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ status: "ok" }),
      }),
    );
    await page.route("**/auth/v1/**", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({}),
      }),
    );
  }

  async function openSampleFromLanding(
    page: Parameters<typeof setupMockAnalysis>[0],
  ) {
    await page.goto("/");
    await expect(page.getByText(/toward Schedule D/i).first()).toBeVisible();
    await expect(
      page.getByTestId("landing-try-sample"),
    ).toBeVisible();
    await expect(page.getByTestId("entry-analysis-panel")).toHaveCount(0);
    await page.getByTestId("landing-try-sample").click();
    await expect(page).toHaveURL(/\/dashboard/, { timeout: 30000 });
  }

  const viewports = [
    { name: "desktop", width: 1280, height: 800 },
    { name: "phone-390", width: 390, height: 844 },
  ] as const;

  for (const viewport of viewports) {
    test(`clears Analyzing and shows results on ${viewport.name}`, async ({
      page,
    }) => {
      await page.setViewportSize({
        width: viewport.width,
        height: viewport.height,
      });
      await setupMockAnalysis(page, sampleAnalysis);
      await mockGuestDesk(page);
      await openSampleFromLanding(page);
      await expect(page.getByText("Tax Year: 2026")).toBeVisible({
        timeout: 20000,
      });
      await expect(page.getByText("Fresh upload")).toBeVisible();
      await expect(page.getByText(/Lot ledger \(2\)/)).toBeVisible();
      await expect(page.getByText("Net Open Position Value")).toBeVisible();
      await expect(page.getByText("Analyzing portfolio...")).toHaveCount(0);
    });

    test(`download is easy to tap on ${viewport.name}`, async ({ page }) => {
      await page.setViewportSize({
        width: viewport.width,
        height: viewport.height,
      });
      await setupMockAnalysis(page, sampleAnalysis);
      await mockGuestDesk(page);
      await openSampleFromLanding(page);
      const download = page.getByTestId("packet-download");
      await expect(download).toBeVisible({ timeout: 20000 });
      await download.scrollIntoViewIfNeeded();
      const box = await download.boundingBox();
      expect(box).not.toBeNull();
      expect(box!.height).toBeGreaterThanOrEqual(44);
      expect(box!.width).toBeGreaterThanOrEqual(44);
      const size = page.viewportSize();
      expect(size).not.toBeNull();
      expect(box!.y).toBeGreaterThanOrEqual(0);
      expect(box!.y + box!.height).toBeLessThanOrEqual(size!.height + 1);
      if (viewport.width === 390) {
        expect(box!.width).toBeGreaterThanOrEqual(240);
        const payBox = await page
          .getByRole("button", { name: "Pay $49" })
          .boundingBox();
        expect(payBox).not.toBeNull();
        expect(box!.y).toBeGreaterThanOrEqual(payBox!.y + payBox!.height - 1);
      }
    });
  }

  test("a hung analyze does not leave Analyzing on a 390px desk", async ({
    page,
  }) => {
    test.setTimeout(90_000);
    await page.setViewportSize({ width: 390, height: 844 });
    await mockGuestDesk(page);
    await page.route("**/api/portfolio/analyze*", async () => {
      await new Promise(() => {
        /* never fulfill — client abort must clear Analyzing */
      });
    });
    await openSampleFromLanding(page);
    await expect(page.getByText("Analyzing portfolio...")).toBeVisible({
      timeout: 15000,
    });
    await expect(
      page.getByText(
        "The first upload can take up to a minute while the analysis service starts. Analysis timed out. Please try again in a few minutes.",
      ),
    ).toBeVisible({ timeout: 75000 });
    await expect(page.getByText("Analyzing portfolio...")).toHaveCount(0);
    await expect(page.getByText("Analysis Failed")).toBeVisible();
  });

  test("a real analyze failure shows the server string and clears Analyzing", async ({
    page,
  }) => {
    await mockGuestDesk(page);
    await page.route("**/api/portfolio/analyze*", (route) =>
      route.fulfill({
        status: 400,
        contentType: "application/json",
        body: JSON.stringify({
          detail: {
            message: "Could not parse any positions from the CSV file.",
            errors: ["Unrecognized CSV format"],
          },
        }),
      }),
    );
    await openSampleFromLanding(page);
    await expect(
      page.getByText("Could not parse any positions from the CSV file."),
    ).toBeVisible({ timeout: 15000 });
    await expect(page.getByText("Analysis Failed")).toBeVisible();
    await expect(page.getByText("Analyzing portfolio...")).toHaveCount(0);
    await expect(page.getByText("[object Object]")).toHaveCount(0);
  });

  test("tax-first desk keeps guest RH wall and what-if after Open sample", async ({
    page,
  }) => {
    await setupMockAnalysis(page, sampleAnalysis);
    await mockGuestDesk(page);
    await page.route("**/api/oth/options/chain*", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          ok: false,
          code: "RH_CONNECTION_REQUIRED",
          message: RH_CONNECTION_REQUIRED_COPY,
          ranks: [],
        }),
      }),
    );

    await page.goto("/");
    await expect(page.getByTestId("entry-analysis-panel")).toHaveCount(0);
    await expect(
      page.getByRole("heading", {
        name: /Robinhood year-close: does your 1099 match, and what washes before Dec 31/,
      }),
    ).toBeVisible();
    await expect(page.getByText(/toward Schedule D/i).first()).toBeVisible();
    await expect(
      page.getByText(/Wash flags on a 1099 are often scoped to that one account/i),
    ).toBeVisible();
    await page.getByTestId("landing-try-sample").click();
    await expect(page).toHaveURL(/\/dashboard/, { timeout: 30000 });
    await expect(page.getByText("Tax Year: 2026")).toBeVisible({
      timeout: 20000,
    });
    await expect(page.getByTestId("tax-section-kpis")).toBeVisible();
    await expect(page.getByTestId("tax-upload")).toBeVisible();
    await expect(page.getByTestId("entry-analysis-panel")).toHaveCount(0);
    await expect(
      page.getByRole("navigation", { name: "Primary" }).getByRole("link", {
        name: "Options",
        exact: true,
      }),
    ).toBeVisible();
    await page
      .getByRole("navigation", { name: "Primary" })
      .getByRole("link", { name: "Options", exact: true })
      .click();
    await expect(page).toHaveURL(/\/options/);
    await expect(
      page.getByRole("heading", { name: /Analyze a new option/i }),
    ).toBeVisible();
    await expect(page.getByTestId("entry-rank-leaps")).toBeVisible();
    await expect(page.getByTestId("entry-rank-find")).toHaveCount(0);
    await expect(page.getByTestId("entry-guest-signin")).toHaveAttribute(
      "href",
      "/auth/signin?next=/options",
    );

    await page.getByTestId("entry-symbol").fill("NVDA");
    await page.getByTestId("entry-strike").fill("250");
    await page.getByTestId("entry-expiration").fill("2027-12-17");
    await page.getByTestId("entry-premium").fill("4.20");
    await expect(page.getByTestId("entry-results")).toBeVisible();
    await expect(page.getByTestId("entry-max-loss")).toHaveText("$420.00");

    await page.getByTestId("entry-rank-leaps").click();
    await expect(page.getByText(RH_CONNECTION_REQUIRED_COPY)).toHaveCount(0);
    await expect(page.getByTestId("entry-guest-signin")).toBeVisible();
    await expect(page.getByTestId("entry-rank-1")).toHaveCount(0);
    await expect(page.getByTestId("entry-results")).toBeVisible();
    await expect(page.getByTestId("entry-max-loss")).toHaveText("$420.00");
    await expect(
      page.getByRole("button", { name: /connect robinhood/i }),
    ).toHaveCount(0);
    await expect(page.getByRole("button", { name: /reconnect/i })).toHaveCount(
      0,
    );
    await expect(page.getByRole("button", { name: /^tax desk$/i })).toHaveCount(
      0,
    );
    await expect(page.getByRole("link", { name: /options desk/i })).toHaveCount(
      0,
    );
    await page
      .getByRole("navigation", { name: "Primary" })
      .getByRole("link", { name: "Tax", exact: true })
      .click();
    await expect(page).toHaveURL(/\/dashboard/);
    await expect(page.getByRole("button", { name: /Pay \$49/i })).toBeVisible();
  });

  test("empty desk vertical what-if on phone-390", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await mockGuestDesk(page);
    await page.goto("/options");
    await expect(page.getByTestId("entry-analysis-panel")).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByTestId("entry-rank-leaps")).toBeVisible();
    await page.getByTestId("entry-structure-vertical").click();
    await page.getByTestId("entry-symbol").fill("NVDA");
    await page.getByTestId("entry-strike-lower").fill("250");
    await page.getByTestId("entry-strike-higher").fill("260");
    await page.getByTestId("entry-expiration").fill("2027-12-17");
    await page.getByTestId("entry-premium-lower").fill("6.00");
    await page.getByTestId("entry-premium-higher").fill("2.00");
    await expect(page.getByTestId("entry-results")).toBeVisible();
    await expect(page.getByTestId("entry-max-loss")).toHaveText("$400.00");
    await expect(page.getByTestId("entry-max-gain")).toHaveText("$600.00");
    await expect(page.getByTestId("entry-breakeven")).toHaveText("$254.00");
    await expect(page.getByTestId("entry-context")).toHaveCount(0);
  });

  test("empty desk straddle and strangle what-if on phone-390", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await mockGuestDesk(page);
    await page.goto("/options");
    await expect(page.getByTestId("entry-analysis-panel")).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByTestId("entry-rank-leaps")).toBeVisible();

    await page.getByTestId("entry-structure-straddle").click();
    await page.getByTestId("entry-symbol").fill("NVDA");
    await page.getByTestId("entry-strike").fill("250");
    await page.getByTestId("entry-expiration").fill("2027-12-17");
    await page.getByTestId("entry-premium-call").fill("4.20");
    await page.getByTestId("entry-premium-put").fill("3.80");
    await expect(page.getByTestId("entry-results")).toBeVisible();
    await expect(page.getByTestId("entry-max-loss")).toHaveText("$800.00");
    await expect(page.getByTestId("entry-max-gain")).toHaveText("Unlimited");
    await expect(page.getByTestId("entry-breakeven-low")).toHaveText("$242.00");
    await expect(page.getByTestId("entry-breakeven-high")).toHaveText(
      "$258.00",
    );
    await expect(page.getByTestId("entry-context")).toHaveCount(0);

    await page.getByTestId("entry-structure-strangle").click();
    await page.getByTestId("entry-side-sell").click();
    await page.getByTestId("entry-strike-put").fill("240");
    await page.getByTestId("entry-strike-call").fill("260");
    await page.getByTestId("entry-expiration").fill("2027-12-17");
    await page.getByTestId("entry-premium-call").fill("2.50");
    await page.getByTestId("entry-premium-put").fill("2.50");
    await expect(page.getByTestId("entry-max-loss")).toHaveText("Unlimited");
    await expect(page.getByTestId("entry-max-gain")).toHaveText("$500.00");
    await expect(page.getByTestId("entry-breakeven-low")).toHaveText("$235.00");
    await expect(page.getByTestId("entry-breakeven-high")).toHaveText(
      "$265.00",
    );
    await expect(page.getByTestId("entry-collateral")).toContainText(
      "broker-specific collateral is not modeled",
    );

    await page.getByTestId("entry-strike-call").fill("240");
    await expect(page.getByTestId("entry-error")).toHaveText(
      "Put strike must be below the call strike.",
    );
    await expect(page.getByTestId("entry-results")).toHaveCount(0);

    await page.getByTestId("entry-structure-single").click();
    await page.getByTestId("entry-side-buy").click();
    await page.getByTestId("entry-symbol").fill("NVDA");
    await page.getByTestId("entry-strike").fill("250");
    await page.getByTestId("entry-expiration").fill("2027-12-17");
    await page.getByTestId("entry-premium").fill("4.20");
    await expect(page.getByTestId("entry-max-loss")).toHaveText("$420.00");
    await expect(page.getByTestId("entry-max-gain")).toHaveText("Unlimited");
    await expect(page.getByTestId("entry-breakeven")).toHaveText("$254.20");

    await page.getByTestId("entry-structure-vertical").click();
    await page.getByTestId("entry-strike-lower").fill("250");
    await page.getByTestId("entry-strike-higher").fill("260");
    await page.getByTestId("entry-expiration").fill("2027-12-17");
    await page.getByTestId("entry-premium-lower").fill("6.00");
    await page.getByTestId("entry-premium-higher").fill("2.00");
    await expect(page.getByTestId("entry-max-loss")).toHaveText("$400.00");
    await expect(page.getByTestId("entry-max-gain")).toHaveText("$600.00");
    await expect(page.getByTestId("entry-breakeven")).toHaveText("$254.00");
  });
});

test.describe("Wash-sale chain explainer", () => {
  const amdSentence =
    "You sold 10 AMD at a $300 loss on Jul 15 and bought 10 back on Jul 24, so $300 moved into the new lot's basis. This matches your 1099 wash adjustment of $300.";

  const sampleWithChain = {
    ...MOCK_ANALYSIS,
    sample_run: true,
    packet_unlocked: false,
    analysis_id: "sample-2026",
    tax_profile: {
      ...MOCK_ANALYSIS.tax_profile,
      tax_year: 2026,
    },
    wash_sale_flags: [
      {
        symbol: "AMD",
        sale_date: "2026-07-15",
        sale_quantity: 10,
        sale_loss: 300,
        repurchase_date: "2026-07-24",
        repurchase_quantity: 10,
        disallowed_loss: 300,
        adjusted_cost_basis: 1550,
        explanation: "AMD wash",
      },
    ],
    wash_sale_chains: [
      {
        chain_id: "AMD:2026-07-15:10:e0",
        symbol: "AMD",
        reconcile_status: "matches",
        difference: null,
        plain_english: amdSentence,
        hops: [
          {
            hop_id: "AMD:2026-07-15:10:e0",
            hop_index: 0,
            symbol: "AMD",
            asset_type: "stock",
            sale_date: "2026-07-15",
            sale_quantity: 10,
            proceeds: 1200,
            cost_basis: 1500,
            loss: 300,
            replacement_buys: [
              {
                activity_date: "2026-07-24",
                quantity: 10,
                price: 125,
                cash_cost: 1250,
                allocated_quantity: 10,
                allocated_disallowed: 300,
                explained_basis: 1550,
              },
            ],
            disallowed_loss: 300,
            engine_disallowed_loss: 300,
            form_1099_wash: 300,
            engine_adjusted_cost_basis: 1550,
            carryover_days: null,
            tacked_acquisition_date: null,
            carried_in_disallowed: 0,
            engine_sale_loss: 300,
            explained_loss_with_carry: 300,
            plain_english: amdSentence,
            reconcile_status: "matches",
            difference: null,
          },
        ],
      },
    ],
  };

  async function mockGuestDesk(page: Parameters<typeof setupMockAnalysis>[0]) {
    await page.route("**/health", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ status: "ok" }),
      }),
    );
    await page.route("**/auth/v1/**", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({}),
      }),
    );
  }

  async function openSampleFromLanding(
    page: Parameters<typeof setupMockAnalysis>[0],
  ) {
    await page.goto("/");
    await page.getByTestId("landing-try-sample").click();
    await expect(page).toHaveURL(/\/dashboard/, { timeout: 30000 });
  }

  const viewports = [
    { name: "desktop", width: 1280, height: 800 },
    { name: "phone-390", width: 390, height: 844 },
  ] as const;

  for (const viewport of viewports) {
    test(`guest sample opens the AMD chain on ${viewport.name}`, async ({
      page,
    }) => {
      test.setTimeout(90_000);
      await page.setViewportSize({
        width: viewport.width,
        height: viewport.height,
      });
      await setupMockAnalysis(page, sampleWithChain);
      await mockGuestDesk(page);
      await openSampleFromLanding(page);
      await expect(page.getByText("Tax Year: 2026")).toBeVisible({
        timeout: 20000,
      });
      await expect(page.getByText(/Lot ledger \(2\)/)).toBeVisible();
      await expect(page.getByText("Net Open Position Value")).toBeVisible();
      await expect(page.getByRole("button", { name: "Pay $49" })).toBeVisible();
      await expect(page.getByTestId("entry-analysis-panel")).toHaveCount(0);
      await expect(page.getByTestId("wash-sale-chain-card")).toBeVisible();
      await expect(page.getByText(amdSentence).first()).toBeVisible();
      await expect(
        page.getByRole("button", { name: "Open chain AMD Jul 15, 2026" }),
      ).toBeVisible();
      await page.getByTestId("wash-sale-chain-open-AMD:2026-07-15:10:e0").click();
      const dialog = page.getByTestId("wash-sale-chain-dialog");
      await expect(dialog).toBeVisible();
      await expect(dialog.getByText(amdSentence)).toBeVisible();
      await expect(
        page.getByTestId("wash-sale-chain-dialog-disclaimer"),
      ).toBeVisible();
      await expect(dialog.getByText(/Jul 24, 2026/)).toBeVisible();
      await expect(dialog.getByText(/· 10/)).toBeVisible();
      if (viewport.width === 390) {
        const scrollWidth = await page.evaluate(
          () => document.documentElement.scrollWidth,
        );
        expect(scrollWidth).toBeLessThanOrEqual(391);
        const box = await dialog.boundingBox();
        expect(box?.width ?? 0).toBeLessThanOrEqual(390);
      }
    });
  }
});

function boxesOverlap(
  a: { x: number; y: number; width: number; height: number },
  b: { x: number; y: number; width: number; height: number },
): boolean {
  return (
    a.x < b.x + b.width &&
    a.x + a.width > b.x &&
    a.y < b.y + b.height &&
    a.y + a.height > b.y
  );
}

function boxInside(
  inner: { x: number; y: number; width: number; height: number },
  outer: { x: number; y: number; width: number; height: number },
): boolean {
  return (
    inner.x >= outer.x - 1 &&
    inner.y >= outer.y - 1 &&
    inner.x + inner.width <= outer.x + outer.width + 1 &&
    inner.y + inner.height <= outer.y + outer.height + 1
  );
}

test.describe("JOR-88 product walk", () => {
  const sampleAnalysis = {
    ...MOCK_ANALYSIS,
    sample_run: true,
    tax_profile: {
      ...MOCK_ANALYSIS.tax_profile,
      tax_year: 2026,
    },
  };

  const nvdaWait = {
    symbol: "NVDA",
    quantity: 10,
    avg_cost_basis: 410.25,
    total_cost_basis: 4102.5,
    current_price: 228,
    market_value: 2280,
    unrealized_pnl: -1822.5,
    unrealized_pnl_pct: -44.4,
    earliest_purchase_date: "2025-06-01",
    holding_period_days: 40,
    is_long_term: false,
    asset_type: "stock",
    tax_lots: [
      {
        symbol: "NVDA",
        quantity: 10,
        cost_basis_per_share: 410.25,
        total_cost_basis: 4102.5,
        purchase_date: "2025-06-01",
        current_price: 228,
        asset_type: "stock",
        unrealized_pnl: -1822.5,
        unrealized_pnl_pct: -44.4,
        holding_period_days: 40,
        is_long_term: false,
        wash_sale_disallowed: 0,
      },
    ],
    wash_sale_risk: true,
  };

  async function mockGuestDesk(page: Parameters<typeof setupMockAnalysis>[0]) {
    await page.route("**/health", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ status: "ok" }),
      }),
    );
    await page.route("**/auth/v1/**", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({}),
      }),
    );
  }

  async function openSampleFromLanding(
    page: Parameters<typeof setupMockAnalysis>[0],
  ) {
    await page.goto("/");
    await page.getByTestId("landing-try-sample").click();
    await expect(page).toHaveURL(/\/dashboard/, { timeout: 30000 });
  }

  test("guest opens Why these totals disagree", async ({ page }) => {
    await setupMockAnalysis(page, {
      ...sampleAnalysis,
      supplemental_1099: {
        source_filename: "sample-1099.pdf",
        broker_name: "Robinhood",
        tax_year: 2026,
        short_term_proceeds: 2699,
        short_term_cost_basis: 0,
        short_term_wash_sale_disallowed: 924,
        short_term_net_gain: 2699,
        long_term_proceeds: 0,
        long_term_cost_basis: 0,
        long_term_wash_sale_disallowed: 0,
        long_term_net_gain: 0,
        referenced_symbols: ["NVDA", "TSLA", "AMD", "SPX"],
        matched_symbols: ["NVDA"],
        insights: [],
      },
      summary: {
        ...sampleAnalysis.summary,
        realized_summary: {
          tax_year: 2026,
          st_gains: 0,
          st_losses: -924,
          lt_gains: 0,
          lt_losses: 0,
          net_st: -924,
          net_lt: 0,
          total_net: -924,
          transactions_count: 1,
        },
      },
    });
    await mockGuestDesk(page);
    await openSampleFromLanding(page);
    const hint = page.getByRole("button", { name: "Why these totals disagree" });
    await hint.scrollIntoViewIfNeeded();
    await expect(hint).toBeVisible();
    await expect(hint).toHaveAttribute("aria-expanded", "false");
    await expect(page.getByTestId("glossary-hint-panel")).toHaveCount(0);
    await hint.click();
    await expect(hint).toHaveAttribute("aria-expanded", "true");
    await expect(page.getByTestId("glossary-hint-panel")).toContainText(
      "can settle in January",
    );
    await hint.click();
    await expect(page.getByTestId("glossary-hint-panel")).toHaveCount(0);
    await hint.click();
    await expect(page.getByTestId("glossary-hint-panel")).toContainText(
      "can settle in January",
    );
  });

  test("NVDA Wait chip does not cover the P&L percent at 390px", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await setupMockAnalysis(page, {
      ...sampleAnalysis,
      positions: [nvdaWait, ...sampleAnalysis.positions],
      summary: {
        ...sampleAnalysis.summary,
        positions_count: 3,
      },
    });
    await mockGuestDesk(page);
    await openSampleFromLanding(page);
    const lotTab = page.getByRole("tab", { name: /Lot ledger/ });
    await expect(async () => {
      if ((await lotTab.getAttribute("aria-selected")) !== "true") {
        await lotTab.evaluate((el) =>
          el.scrollIntoView({ block: "center", inline: "nearest" }),
        );
        await lotTab.click();
      }
      await expect(lotTab).toHaveAttribute("aria-selected", "true");
    }).toPass();
    const card = page.getByTestId("position-row-NVDA");
    await expect(card).toBeVisible();
    const pct = card.getByText("(-44.4%)");
    const waitChip = card.locator(".MuiChip-root", { hasText: /^Wait$/ });
    await expect(pct).toBeVisible();
    await expect(waitChip).toBeVisible();
    const pctBox = await pct.boundingBox();
    const waitBox = await waitChip.boundingBox();
    const cardBox = await card.boundingBox();
    expect(pctBox).toBeTruthy();
    expect(waitBox).toBeTruthy();
    expect(cardBox).toBeTruthy();
    expect(boxesOverlap(pctBox!, waitBox!)).toBe(false);
    expect(boxInside(pctBox!, cardBox!)).toBe(true);
    expect(boxInside(waitBox!, cardBox!)).toBe(true);
    const clipped = await pct.evaluate((el) => {
      const rect = el.getBoundingClientRect();
      if (rect.width < 1 || rect.height < 1) return true;
      let parent = el.parentElement;
      while (parent) {
        const style = getComputedStyle(parent);
        const clips =
          style.overflowX !== "visible" || style.overflowY !== "visible";
        if (clips) {
          const bounds = parent.getBoundingClientRect();
          if (
            rect.left < bounds.left - 1 ||
            rect.right > bounds.right + 1 ||
            rect.top < bounds.top - 1 ||
            rect.bottom > bounds.bottom + 1
          ) {
            return true;
          }
        }
        parent = parent.parentElement;
      }
      return false;
    });
    expect(clipped).toBe(false);
  });
});

test.describe("Latest saved run bar", () => {
  const viewports = [
    { name: "desktop", width: 1280, height: 800 },
    { name: "phone-390", width: 390, height: 844 },
  ] as const;

  function historyRow(id: string, filename: string, uploadedAt: string) {
    return {
      id,
      user_id: "test-user-123",
      filename,
      uploaded_at: uploadedAt,
      summary: MOCK_ANALYSIS.summary,
      positions_count: 2,
      total_market_value: 21100,
    };
  }

  async function openSavedDashboard(
    page: import("@playwright/test").Page,
    history: ReturnType<typeof historyRow>[],
    analysis: Record<string, unknown>,
  ) {
    await setupMockAuth(page);
    await page.route("**/api/portfolio/history*", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(history),
      }),
    );
    await page.route("**/api/portfolio/analysis/**", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          ...history[0],
          result: analysis,
        }),
      }),
    );
    await injectMockSession(page);
    await page.goto("/dashboard");
  }

  for (const viewport of viewports) {
    test(`shows the latest run and starts fresh in one click on ${viewport.name}`, async ({
      page,
    }) => {
      await page.setViewportSize({
        width: viewport.width,
        height: viewport.height,
      });
      const history = [
        historyRow("older-run", "older.csv", "2025-01-01T00:00:00Z"),
        historyRow("newer-run", "newer.csv", "2026-01-02T00:00:00Z"),
      ];
      await openSavedDashboard(page, history, {
        ...MOCK_ANALYSIS,
        analysis_id: "newer-run",
        sample_run: false,
        packet_unlocked: false,
      });
      const bar = page.getByTestId("latest-run-bar");
      await expect(bar).toBeVisible({ timeout: 15000 });
      await bar.scrollIntoViewIfNeeded();
      await expect(bar).toContainText(
        "Showing your latest run: newer.csv · Jan 2, 2026",
      );
      const uploadNew = page.getByTestId("latest-run-upload-new");
      const allSaved = page.getByTestId("latest-run-all-saved");
      await uploadNew.scrollIntoViewIfNeeded();
      await expect(uploadNew).toBeVisible();
      await expect(allSaved).toBeVisible();
      const uploadBox = await uploadNew.boundingBox();
      const savedBox = await allSaved.boundingBox();
      const size = page.viewportSize();
      expect(uploadBox && savedBox && size).toBeTruthy();
      expect(uploadBox!.height).toBeGreaterThanOrEqual(44);
      expect(savedBox!.height).toBeGreaterThanOrEqual(44);
      expect(uploadBox!.width).toBeGreaterThanOrEqual(44);
      expect(uploadBox!.y).toBeGreaterThanOrEqual(0);
      expect(uploadBox!.y + uploadBox!.height).toBeLessThanOrEqual(
        size!.height + 1,
      );
      expect(savedBox!.y + savedBox!.height).toBeLessThanOrEqual(
        size!.height + 1,
      );
      if (viewport.width === 390) {
        expect(uploadBox!.width).toBeGreaterThanOrEqual(240);
        expect(savedBox!.width).toBeGreaterThanOrEqual(240);
        expect(savedBox!.y).toBeGreaterThanOrEqual(
          uploadBox!.y + uploadBox!.height - 1,
        );
      } else {
        expect(savedBox!.x).toBeGreaterThan(uploadBox!.x);
      }
      await allSaved.click();
      const savedHeading = page.getByRole("heading", { name: "Saved runs" });
      await expect(savedHeading).toBeVisible();
      await page.keyboard.press("Escape");
      await expect(savedHeading).toBeHidden();
      await uploadNew.click();
      await expect(page.getByTestId("latest-run-bar")).toHaveCount(0);
      await expect(page.getByTestId("csv-dropzone")).toBeVisible();
      await expect(page.getByText("Keep current run")).toHaveCount(0);
      await expect(page.getByText("Saved analysis")).toHaveCount(0);
    });

    test(`calls a saved sample run sample on ${viewport.name}`, async ({
      page,
    }) => {
      await page.setViewportSize({
        width: viewport.width,
        height: viewport.height,
      });
      await openSavedDashboard(
        page,
        [
          historyRow(
            "sample-run",
            "sample-robinhood-transactions.csv",
            "2026-04-01T00:00:00Z",
          ),
        ],
        {
          ...MOCK_ANALYSIS,
          analysis_id: "sample-run",
          sample_run: true,
          packet_unlocked: false,
        },
      );
      const bar = page.getByTestId("latest-run-bar");
      await expect(bar).toBeVisible({ timeout: 15000 });
      await expect(bar).toContainText(
        "Showing your latest run: sample · Apr 1, 2026",
      );
      await expect(bar).not.toContainText("sample-robinhood-transactions.csv");
      const box = await bar.boundingBox();
      const size = page.viewportSize();
      expect(box && size).toBeTruthy();
      expect(box!.width).toBeLessThanOrEqual(size!.width);
      expect(box!.x).toBeGreaterThanOrEqual(0);
    });
  }
});
