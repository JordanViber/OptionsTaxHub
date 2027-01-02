import { expect, test, type Page } from "@playwright/test";
import fs from "node:fs";
import {
  MOCK_ANALYSIS,
  injectMockSession,
  setupMockAnalysis,
  setupMockAuth,
} from "./fixtures";

const ARTIFACTS = "/opt/cursor/artifacts/nav";

const APP_PAGES = [
  { slug: "dashboard", path: "/dashboard" },
  { slug: "options", path: "/options" },
  { slug: "not-found", path: "/this-route-does-not-exist" },
] as const;

const VIEWPORTS = [
  { name: "1920", width: 1920, height: 1080 },
  { name: "1440", width: 1440, height: 900 },
  { name: "1280", width: 1280, height: 800 },
  { name: "900", width: 900, height: 800 },
  { name: "768", width: 768, height: 800 },
  { name: "390", width: 390, height: 844 },
] as const;

async function assertHeaderOneRow(page: Page) {
  const header = page.getByTestId("app-header");
  const box = await header.boundingBox();
  expect(box?.height ?? 999).toBeLessThanOrEqual(80);
  const actions = page.getByTestId("header-actions");
  const menu = page.getByTestId("header-menu");
  const actionCount = await actions.count();
  const menuCount = await menu.count();
  if (actionCount === 0 && menuCount === 0) {
    return;
  }
  const nav = await page.getByTestId("primary-nav").boundingBox();
  const sibling = actionCount > 0 ? actions : menu;
  const siblingBox = await sibling.boundingBox();
  expect(nav && siblingBox).toBeTruthy();
  expect(Math.abs((nav?.y ?? 0) - (siblingBox?.y ?? 0))).toBeLessThan(12);
}

async function assertInstallDoesNotCover(page: Page) {
  const covers = await page.evaluate(() => {
    const nodes = Array.from(
      document.querySelectorAll("[data-testid='install-prompt'], h3"),
    );
    for (const node of nodes) {
      const element = node instanceof HTMLElement ? node : null;
      if (!element) {
        continue;
      }
      const isPrompt = element.getAttribute("data-testid") === "install-prompt";
      const card = isPrompt
        ? element
        : element.textContent?.includes("Install OptionsTaxHub")
          ? element.closest("div")
          : null;
      if (!card) {
        continue;
      }
      const style = getComputedStyle(card);
      if (style.position === "fixed" || style.position === "absolute") {
        return true;
      }
      const content = document.querySelector("[data-testid='tax-upload']");
      if (!content) {
        continue;
      }
      const promptBox = card.getBoundingClientRect();
      const contentBox = content.getBoundingClientRect();
      const overlaps =
        promptBox.width > 0 &&
        contentBox.width > 0 &&
        promptBox.left < contentBox.right &&
        promptBox.right > contentBox.left &&
        promptBox.top < contentBox.bottom &&
        promptBox.bottom > contentBox.top;
      if (overlaps) {
        return true;
      }
    }
    return false;
  });
  expect(covers).toBe(false);
}

async function mockGuest(page: Page) {
  await page.route("**/health", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ status: "ok" }),
    }),
  );
  await page.route("**/auth/v1/**", (route) => {
    const url = route.request().url();
    if (
      url.includes("/auth/v1/user") ||
      url.includes("/auth/v1/token") ||
      url.includes("/auth/v1/logout")
    ) {
      return route.fallback();
    }
    return route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({}),
    });
  });
  await page.route("**/api/oth/options/rh-status*", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ connected: false }),
    }),
  );
}

async function shoot(page: Page, name: string, height = 180) {
  if (test.info().project.name !== "chromium") {
    return;
  }
  fs.mkdirSync(ARTIFACTS, { recursive: true });
  const width = page.viewportSize()?.width ?? 1280;
  await page.screenshot({
    path: `${ARTIFACTS}/${name}.png`,
    clip: { x: 0, y: 0, width, height: Math.min(height, page.viewportSize()?.height ?? height) },
  });
}

test.describe("nav matrix", () => {
  for (const auth of ["guest", "signed-in"] as const) {
    for (const viewport of VIEWPORTS) {
      test(`${auth} headers match at ${viewport.name}`, async ({ page }) => {
        await page.setViewportSize({
          width: viewport.width,
          height: viewport.height,
        });
        await mockGuest(page);
        if (auth === "signed-in") {
          await setupMockAuth(page);
          await injectMockSession(page);
        }

        const actionSets: string[] = [];
        const compact = viewport.width <= 900;

        for (const entry of APP_PAGES) {
          await page.goto(entry.path);
          const header = page.getByTestId("app-header");
          await expect(header).toBeVisible({ timeout: 15000 });
          await expect(
            header.getByRole("link", { name: "OptionsTaxHub" }),
          ).toHaveAttribute("href", "/");

          const nav = page.getByRole("navigation", { name: "Primary" });
          const tax = nav.getByRole("link", { name: "Tax", exact: true });
          const options = nav.getByRole("link", { name: "Options", exact: true });
          await expect(tax).toBeVisible();
          await expect(options).toBeVisible();
          await expect(tax).toHaveAttribute("href", "/dashboard");
          await expect(options).toHaveAttribute("href", "/options");
          await expect(page.getByText("Open Tax")).toHaveCount(0);
          await expect(page.getByRole("button", { name: /^Settings$/ })).toHaveCount(0);
          if (compact) {
            await expect(header.getByTestId("header-menu")).toBeVisible();
            await expect(header.getByTestId("header-actions")).toHaveCount(0);
          } else {
            await expect(header.getByTestId("header-menu")).toHaveCount(0);
            await expect(header.getByTestId("header-actions")).toBeVisible();
          }
          const headerOverflow = await header.evaluate(
            (el) => el.scrollWidth - el.clientWidth,
          );
          expect(headerOverflow).toBeLessThanOrEqual(1);
          await assertHeaderOneRow(page);

          if (entry.path === "/dashboard") {
            await expect(tax).toHaveAttribute("aria-current", "page");
            if (auth === "signed-in") {
              await assertInstallDoesNotCover(page);
            }
          }
          if (entry.path === "/options") {
            await expect(options).toHaveAttribute("aria-current", "page");
            await expect(page.getByTestId("entry-analysis-panel")).toBeVisible();
          }
          if (entry.slug === "not-found") {
            await expect(page.getByTestId("not-found")).toBeVisible();
            if (auth === "guest") {
              await expect(page.getByTestId("not-found-sign-in")).toHaveAttribute(
                "href",
                "/auth/signin?next=/dashboard",
              );
            } else {
              await expect(page.getByTestId("not-found-sign-in")).toHaveCount(0);
            }
          }

          await shoot(page, `${auth}-${entry.slug}-${viewport.name}-header`);

          if (compact) {
            await header.getByRole("button", { name: "Menu" }).click();
            await expect(page.locator(".MuiMenu-paper")).toHaveCSS("opacity", "1");
            if (entry.path === "/dashboard") {
              await expect(
                page.getByRole("menuitem", { name: "Tax (current)" }),
              ).toBeVisible();
            }
            if (entry.path === "/options") {
              await expect(
                page.getByRole("menuitem", { name: "Options (current)" }),
              ).toBeVisible();
            }
            await shoot(page, `${auth}-${entry.slug}-${viewport.name}-menu`, 520);
          }

          await expect(page.getByTestId("header-upload")).toBeVisible();
          await expect(page.getByTestId("header-saved-runs")).toBeVisible();
          if (auth === "signed-in") {
            await expect(page.getByTestId("header-account")).toBeVisible();
            await expect(page.getByTestId("header-sign-in")).toHaveCount(0);
            if (!compact) {
              await page.getByTestId("header-account").click();
            }
            await expect(
              page.getByRole("menuitem", { name: "Settings", exact: true }),
            ).toBeVisible();
            await expect(page.getByText("Tax settings")).toHaveCount(0);
            actionSets.push("Upload|Saved runs|Account");
          } else {
            await expect(page.getByTestId("header-sign-in")).toBeVisible();
            await expect(page.getByTestId("header-account")).toHaveCount(0);
            const signIn = page.getByTestId("header-sign-in");
            const href = await signIn.getAttribute("href");
            expect(href).toContain("next=");
            actionSets.push("Upload|Saved runs|Sign in");
          }

          if (compact) {
            await page.keyboard.press("Escape");
          }
        }

        expect(new Set(actionSets).size).toBe(1);

        await page.goto("/");
        const header = page.getByTestId("app-header");
        await expect(header.getByRole("link", { name: "OptionsTaxHub" })).toHaveAttribute(
          "href",
          "/",
        );
        await expect(
          page.getByRole("navigation", { name: "Primary" }).getByRole("link", {
            name: "Tax",
            exact: true,
          }),
        ).toBeVisible();
        await expect(
          page.getByRole("navigation", { name: "Primary" }).getByRole("link", {
            name: "Options",
            exact: true,
          }),
        ).toBeVisible();
        if (compact) {
          await header.getByRole("button", { name: "Menu" }).click();
          await expect(page.locator(".MuiMenu-paper")).toHaveCSS("opacity", "1");
        }
        await expect(page.getByTestId("header-try-sample")).toBeVisible();
        if (auth === "guest") {
          await expect(page.getByTestId("header-sign-in")).toHaveAttribute(
            "href",
            "/auth/signin?next=/",
          );
        } else {
          await expect(page.getByTestId("header-account")).toBeVisible();
        }
        await expect(page.getByText("Open Tax")).toHaveCount(0);
        await shoot(
          page,
          `${auth}-landing-${viewport.name}${compact ? "-menu" : "-header"}`,
          compact ? 520 : 180,
        );
        if (compact) {
          await page.keyboard.press("Escape");
        }

        if (auth === "signed-in") {
          await page.goto("/auth/signin?next=/privacy");
          await expect(page).toHaveURL(/\/privacy/, { timeout: 15000 });
          await expect(page.getByRole("link", { name: "Sign in" })).toHaveCount(0);
          if (compact) {
            await page.getByTestId("header-menu").click();
            await expect(
              page.getByRole("menuitem", { name: "Settings", exact: true }),
            ).toBeVisible();
            await page.keyboard.press("Escape");
          } else {
            await expect(page.getByTestId("header-account")).toBeVisible();
          }
        } else {
          await page.goto("/auth/signin");
          await expect(
            page.getByTestId("app-header").getByRole("link", { name: "OptionsTaxHub" }),
          ).toHaveAttribute("href", "/");
          await expect(
            page.getByRole("navigation", { name: "Primary" }).getByRole("link", {
              name: "Tax",
              exact: true,
            }),
          ).toBeVisible();
          await expect(
            page.getByRole("navigation", { name: "Primary" }).getByRole("link", {
              name: "Options",
              exact: true,
            }),
          ).toBeVisible();
          await expect(page.getByTestId("header-menu")).toHaveCount(0);
          await expect(page.getByTestId("header-actions")).toHaveCount(0);
        }
        await assertHeaderOneRow(page);
        await shoot(page, `${auth}-signin-${viewport.name}-header`);
      });

      test(`${auth} shell on the remaining pages at ${viewport.name}`, async ({
        page,
      }) => {
        test.setTimeout(90_000);
        await page.setViewportSize({
          width: viewport.width,
          height: viewport.height,
        });
        await mockGuest(page);
        if (auth === "signed-in") {
          await setupMockAuth(page);
          await injectMockSession(page);
        }
        const compact = viewport.width <= 900;

        const assertChrome = async (kind: "app" | "auth") => {
          const header = page.getByTestId("app-header");
          await expect(header).toBeVisible({ timeout: 15000 });
          await expect(
            header.getByRole("link", { name: "OptionsTaxHub" }),
          ).toHaveAttribute("href", "/");
          const nav = page.getByRole("navigation", { name: "Primary" });
          await expect(nav.getByRole("link", { name: "Tax", exact: true })).toBeVisible();
          await expect(
            nav.getByRole("link", { name: "Options", exact: true }),
          ).toBeVisible();
          await expect(nav.getByRole("link", { name: "Tax", exact: true })).toHaveAttribute(
            "href",
            "/dashboard",
          );
          await expect(
            nav.getByRole("link", { name: "Options", exact: true }),
          ).toHaveAttribute("href", "/options");
          if (kind === "auth") {
            await expect(header.getByTestId("header-menu")).toHaveCount(0);
            await expect(header.getByTestId("header-actions")).toHaveCount(0);
          } else if (compact) {
            await expect(header.getByTestId("header-menu")).toBeVisible();
            await expect(header.getByTestId("header-actions")).toHaveCount(0);
            await header.getByRole("button", { name: "Menu" }).click();
            await expect(page.locator(".MuiMenu-paper")).toHaveCSS("opacity", "1");
          } else {
            await expect(header.getByTestId("header-menu")).toHaveCount(0);
            await expect(header.getByTestId("header-actions")).toBeVisible();
          }
          const headerOverflow = await header.evaluate(
            (el) => el.scrollWidth - el.clientWidth,
          );
          expect(headerOverflow).toBeLessThanOrEqual(1);
          await assertHeaderOneRow(page);
          if (kind === "auth") {
            return;
          }
          await expect(page.getByTestId("header-upload")).toBeVisible();
          await expect(page.getByTestId("header-saved-runs")).toBeVisible();
          if (auth === "signed-in") {
            await expect(page.getByTestId("header-account")).toBeVisible();
          } else {
            await expect(page.getByTestId("header-sign-in")).toBeVisible();
          }
          if (compact) {
            await page.keyboard.press("Escape");
          }
        };

        if (auth === "guest") {
          await page.goto("/settings");
          await expect(page).toHaveURL(/\/auth\/signin\?next=\/settings/, {
            timeout: 15000,
          });
          await assertChrome("auth");
        } else {
          await page.goto("/settings");
          await expect(
            page.getByRole("heading", { name: "Settings", exact: true }),
          ).toBeVisible({ timeout: 15000 });
          await assertChrome("app");
          await expect(page.getByText("Tax settings")).toHaveCount(0);
        }

        await page.goto("/privacy");
        await expect(page.getByRole("heading", { name: "Privacy" })).toBeVisible();
        await assertChrome("app");
        if (auth === "signed-in") {
          await expect(page.getByRole("link", { name: "Sign in" })).toHaveCount(0);
          if (compact) {
            await page.getByTestId("header-menu").click();
            await expect(
              page.getByRole("menuitem", { name: "Settings", exact: true }),
            ).toBeVisible();
            await page.keyboard.press("Escape");
          } else {
            await expect(page.getByTestId("header-account")).toBeVisible();
          }
        }

        if (auth === "signed-in") {
          await page.goto("/auth/signup?next=/options");
          await expect(page).toHaveURL(/\/options/, { timeout: 15000 });
          await assertChrome("app");
        } else {
          await page.goto("/auth/signup");
          await expect(page.getByRole("heading", { name: "Create Account" })).toBeVisible();
          await assertChrome("auth");
        }

        await page.goto("/auth/confirm-email");
        await assertChrome("auth");

        await page.goto("/auth/reset-password");
        await assertChrome("auth");

        await page.goto("/tips/success");
        await expect(page.getByText(/Thank You/)).toBeVisible();
        await assertChrome("app");

        await page.goto("/tips/cancel");
        await expect(page.getByText("No Worries!")).toBeVisible();
        await assertChrome("app");

        await shoot(page, `${auth}-shell-${viewport.name}-header`);
      });
    }
  }

  test("landing CTAs open the sample, upload, and Options", async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 800 });
    await mockGuest(page);
    await page.route("**/api/portfolio/analyze*", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          ...MOCK_ANALYSIS,
          sample_run: true,
          tax_profile: { ...MOCK_ANALYSIS.tax_profile, tax_year: 2026 },
        }),
      }),
    );

    await page.goto("/");
    const header = page.getByTestId("app-header");
    const nav = page.getByRole("navigation", { name: "Primary" });
    await expect(nav.getByRole("link", { name: "Tax", exact: true })).toHaveAttribute(
      "href",
      "/dashboard",
    );
    await expect(
      nav.getByRole("link", { name: "Options", exact: true }),
    ).toHaveAttribute("href", "/options");
    await expect(header.getByTestId("header-sign-in")).toHaveAttribute(
      "href",
      "/auth/signin?next=/",
    );
    await expect(page.getByRole("link", { name: "See what's kept" })).toHaveAttribute(
      "href",
      "/auth/signin?next=/",
    );
    const footer = page.getByRole("contentinfo");
    await expect(footer.getByRole("link", { name: "Sign in" })).toHaveAttribute(
      "href",
      "/auth/signin?next=/",
    );
    await expect(footer.getByRole("link", { name: "Tax", exact: true })).toHaveAttribute(
      "href",
      "/dashboard",
    );
    await expect(footer.getByRole("link", { name: "Privacy" })).toHaveAttribute(
      "href",
      "/privacy",
    );
    const releaseDates = footer.getByRole("link", { name: "1099 release dates" });
    await expect(releaseDates).toHaveAttribute(
      "href",
      "https://forms.optionstaxhub.com/?utm_source=optionstaxhub",
    );
    await expect(releaseDates).not.toHaveAttribute("rel");
    await expect(releaseDates).not.toHaveAttribute("target");
    await expect(
      nav.getByRole("link", { name: "1099 release dates" }),
    ).toHaveCount(0);

    await header.getByTestId("header-try-sample").click();
    await expect(page).toHaveURL(/\/dashboard/, { timeout: 15000 });
    await expect(page.getByText("Tax Year: 2026")).toBeVisible({ timeout: 20000 });

    await page.goto("/");
    await page.getByTestId("landing-try-sample").click();
    await expect(page).toHaveURL(/\/dashboard/, { timeout: 15000 });
    await expect(page.getByText("Tax Year: 2026")).toBeVisible({ timeout: 20000 });

    await page.goto("/");
    await page.getByRole("button", { name: "I have a CSV" }).click();
    await expect(page).toHaveURL(/\/dashboard/);
    await expect(page.getByTestId("csv-dropzone")).toBeVisible();

    await page.goto("/");
    await page.getByRole("navigation", { name: "Primary" }).getByRole("link", {
      name: "Options",
      exact: true,
    }).click();
    await expect(page).toHaveURL(/\/options/);
    await expect(page.getByTestId("entry-guest-signin")).toBeVisible();

    await page.goto("/");
    await page.getByRole("link", { name: "Open Options" }).click();
    await expect(page).toHaveURL(/\/options/);
    await expect(page.getByTestId("entry-guest-signin")).toHaveAttribute(
      "href",
      "/auth/signin?next=/options",
    );
  });

  test("guest prompts keep the page they came from", async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 800 });
    await mockGuest(page);

    await page.goto("/options");
    await expect(page.getByTestId("entry-analysis-panel")).toBeVisible({
      timeout: 15000,
    });
    await page.getByTestId("header-saved-runs").click();
    await expect(page).toHaveURL(/\/auth\/signin\?next=\/options&reason=runs/);
    await expect(page.getByRole("link", { name: "Sign up" })).toHaveAttribute(
      "href",
      "/auth/signup?next=/options",
    );

    await page.goto("/options");
    await page.getByTestId("header-upload").click();
    await expect(page).toHaveURL(/\/dashboard/);
    await expect(page.getByTestId("csv-dropzone")).toBeVisible();

    await page.goto("/dashboard");
    await page.getByTestId("tax-settings-link").click();
    await expect(page).toHaveURL(
      /\/auth\/signin\?next=\/dashboard&reason=profile/,
    );
    await expect(page.getByRole("link", { name: "Sign up" })).toHaveAttribute(
      "href",
      "/auth/signup?next=/dashboard",
    );

    await page.goto("/settings");
    await expect(page).toHaveURL(/\/auth\/signin\?next=\/settings/, {
      timeout: 15000,
    });
    await expect(page.getByRole("link", { name: "Sign up" })).toHaveAttribute(
      "href",
      "/auth/signup?next=/settings",
    );
  });

  test("signed-in saved runs and tax settings leave Options for the right page", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1280, height: 800 });
    await mockGuest(page);
    await setupMockAuth(page);
    await injectMockSession(page);

    await page.goto("/options");
    await expect(page.getByTestId("entry-analysis-panel")).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByRole("button", { name: /^Settings$/ })).toHaveCount(0);
    await page.getByTestId("header-saved-runs").click();
    await expect(page).toHaveURL(/\/dashboard/);
    await expect(page.getByRole("heading", { name: "Saved runs" })).toBeVisible({
      timeout: 15000,
    });

    await page.goto("/options");
    await page.getByTestId("header-account").click();
    await page.getByTestId("account-settings").click();
    await expect(page).toHaveURL(/\/settings/);
    await expect(
      page.getByRole("heading", { name: "Settings", exact: true }),
    ).toBeVisible();
  });

  test("390 menu still reaches the sample in one labeled step", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await mockGuest(page);
    await page.route("**/api/portfolio/analyze*", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          ...MOCK_ANALYSIS,
          sample_run: true,
          tax_profile: { ...MOCK_ANALYSIS.tax_profile, tax_year: 2026 },
        }),
      }),
    );
    await page.goto("/");
    await page.getByRole("button", { name: "Menu" }).click();
    await page.getByTestId("header-try-sample").click();
    await expect(page).toHaveURL(/\/dashboard/, { timeout: 15000 });
    await expect(page.getByText("Tax Year: 2026")).toBeVisible({ timeout: 20000 });
  });

  test("a long account name keeps Settings and Sign Out visible at 1280", async ({
    page,
  }) => {
    const longName = "A".repeat(60);
    await page.setViewportSize({ width: 1280, height: 800 });
    await mockGuest(page);
    await setupMockAuth(page);
    await injectMockSession(page, longName);
    await page.goto("/dashboard");
    const account = page.getByTestId("header-account");
    await expect(account).toBeVisible({ timeout: 15000 });
    await expect(account).toHaveAttribute("aria-label", longName);
    const name = page.getByTestId("header-account-name");
    await expect(name).toHaveCSS("text-overflow", "ellipsis");
    await expect(name).toHaveCSS("max-width", "160px");
    const clipped = await name.evaluate(
      (element) => element.scrollWidth > element.clientWidth + 1,
    );
    expect(clipped).toBe(true);
    await assertHeaderOneRow(page);
    await account.click();
    await expect(
      page.getByRole("menuitem", { name: "Settings", exact: true }),
    ).toBeVisible();
    await expect(page.getByRole("menuitem", { name: "Sign Out" })).toBeVisible();
  });
});

test.describe("install card stays in the first viewport", () => {
  test.use({
    viewport: { width: 390, height: 844 },
    userAgent:
      "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
    hasTouch: true,
  });

  test("shows under the header on the landing page and the dashboard", async ({
    page,
  }) => {
    test.setTimeout(60_000);
    await page.addInitScript(() => {
      localStorage.setItem("appWasInstalled", "true");
      localStorage.removeItem("installedMessageDismissed");
      localStorage.removeItem("installPromptDismissed");
    });
    await mockGuest(page);

    const assertInFirstViewport = async () => {
      const card = page.getByTestId("install-prompt");
      await expect(card).toBeVisible({ timeout: 15000 });
      const box = await card.boundingBox();
      const viewport = page.viewportSize();
      expect(box && viewport).toBeTruthy();
      expect(box!.y).toBeGreaterThanOrEqual(0);
      expect(box!.y).toBeLessThan(viewport!.height);
      expect(box!.y + box!.height).toBeLessThanOrEqual(viewport!.height);
      const position = await card.evaluate(
        (element) => getComputedStyle(element).position,
      );
      expect(position).not.toBe("fixed");
      expect(position).not.toBe("absolute");
    };

    await page.goto("/");
    await expect(page.getByTestId("app-header")).toBeVisible({ timeout: 15000 });
    await assertInFirstViewport();

    await page.evaluate(() => sessionStorage.removeItem("installPromptShown"));
    await page.goto("/dashboard");
    await expect(page.getByTestId("app-header")).toBeVisible({ timeout: 15000 });
    await assertInFirstViewport();
  });
});

const DESTINATIONS = [
  { path: "/", auth: false },
  { path: "/dashboard", auth: false },
  { path: "/options", auth: false },
  { path: "/privacy", auth: false },
  { path: "/tips/cancel", auth: false },
  { path: "/tips/success", auth: false },
  { path: "/no-such-route-jor-221", auth: false },
  { path: "/settings", auth: true },
  { path: "/auth/signin", auth: false },
  { path: "/auth/signup", auth: false },
  { path: "/auth/confirm-email", auth: false },
  { path: "/auth/reset-password", auth: false },
] as const;

async function openActions(page: Page, compact: boolean) {
  if (!compact) return;
  await page.getByTestId("header-menu").click();
  await expect(page.locator(".MuiMenu-paper")).toHaveCSS("opacity", "1");
}

test.describe("every destination is reachable", () => {
  for (const auth of ["guest", "signed-in"] as const) {
    for (const width of [1280, 390] as const) {
      test(`${auth} at ${width}`, async ({ page }) => {
        test.setTimeout(120_000);
        await page.setViewportSize({ width, height: width === 390 ? 844 : 800 });
        await mockGuest(page);
        if (auth === "signed-in") {
          await setupMockAuth(page);
          await injectMockSession(page);
        }
        const compact = width <= 900;
        const pages = DESTINATIONS.filter(
          (entry) => entry.path !== "/settings" || auth === "signed-in",
        ).filter((entry) => entry.path !== "/auth/signin" || auth === "guest");

        for (const entry of pages) {
          const openDestination = async () => {
            await page.goto(entry.path);
            if (auth === "signed-in" && entry.path === "/auth/signup") {
              await expect(page).toHaveURL(/\/dashboard/, { timeout: 15000 });
            }
            await expect(page.getByTestId("app-header")).toBeVisible({
              timeout: 15000,
            });
          };

          await openDestination();
          const nav = page.getByRole("navigation", { name: "Primary" });
          await nav.getByRole("link", { name: "Tax", exact: true }).click();
          await expect(page).toHaveURL(/\/dashboard/);

          await openDestination();
          await page
            .getByRole("navigation", { name: "Primary" })
            .getByRole("link", { name: "Options", exact: true })
            .click();
          await expect(page).toHaveURL(/\/options/);

          await openDestination();
          await page
            .getByTestId("app-header")
            .getByRole("link", { name: "OptionsTaxHub" })
            .click();
          await expect(page).toHaveURL(/\/$/);

          if (entry.path.startsWith("/auth")) {
            await openDestination();
            if (new URL(page.url()).pathname.startsWith("/auth")) {
              await expect(page.getByTestId("header-menu")).toHaveCount(0);
              await expect(page.getByTestId("header-actions")).toHaveCount(0);
              continue;
            }
          }

          await page.goto(entry.path);
          await expect(page.getByTestId("app-header")).toBeVisible();
          await openActions(page, compact);
          if (auth === "guest") {
            await page.getByTestId("header-sign-in").click();
            await expect(page).toHaveURL(/\/auth\/signin/);
          } else if (compact) {
            await page.getByTestId("account-settings").click();
            await expect(page).toHaveURL(/\/settings/);
          } else {
            await page.getByTestId("header-account").click();
            await page.getByTestId("account-settings").click();
            await expect(page).toHaveURL(/\/settings/);
          }
        }
      });
    }
  }
});

test.describe("account switcher at 390", () => {
  test("guest can open Combined, Individual, and the IRA note", async ({ page }) => {
    test.setTimeout(60_000);
    await page.setViewportSize({ width: 390, height: 844 });
    await mockGuest(page);
    const analysis = {
      ...MOCK_ANALYSIS,
      sample_run: true,
      tax_profile: {
        ...MOCK_ANALYSIS.tax_profile,
        tax_year: 2026,
      },
      supplemental_1099: {
        source_filename: "1099.pdf",
        broker_name: "Robinhood",
        tax_year: 2026,
        short_term_proceeds: 0,
        short_term_cost_basis: 0,
        short_term_wash_sale_disallowed: 300,
        short_term_net_gain: 0,
        long_term_proceeds: 0,
        long_term_cost_basis: 0,
        long_term_wash_sale_disallowed: 0,
        long_term_net_gain: 0,
        referenced_symbols: ["AMD"],
        matched_symbols: ["AMD"],
        insights: [],
      },
      account_reconciles: [
        {
          key: "combined",
          account_name: "Combined",
          kind: "combined",
          status: "matches",
          broker_short_term: 0,
          broker_long_term: 0,
          broker_wash: 300,
          export_short_term: 0,
          export_long_term: 0,
          export_wash: 300,
        },
        {
          key: "individual",
          account_label: "individual",
          account_name: "Individual",
          kind: "taxable",
          status: "gap",
          broker_short_term: 0,
          broker_long_term: 0,
          broker_wash: 300,
          export_short_term: 10,
          export_long_term: 0,
          export_wash: 300,
        },
        {
          key: "ira_traditional",
          account_label: "ira_traditional",
          account_name: "IRA (traditional)",
          kind: "ira",
          note: "IRAs don't get a 1099-B",
        },
      ],
      wash_sale_chains: [
        {
          chain_id: "qqq",
          symbol: "QQQ",
          reconcile_status: "not_on_1099",
          plain_english: "QQQ crossed accounts.",
          cross_account: true,
          permanent_disallowance: true,
          code_w_line:
            "Form 8949 may use code W in column (f) and the disallowed amount as a positive adjustment in column (g). This may apply, ask a tax pro.",
          hops: [
            {
              hop_id: "qqq-hop",
              hop_index: 0,
              symbol: "QQQ",
              asset_type: "stock",
              sale_date: "2026-02-10",
              sale_quantity: 4,
              proceeds: 1880,
              cost_basis: 2000,
              loss: 120,
              replacement_buys: [],
              disallowed_loss: 120,
              plain_english: "QQQ crossed accounts.",
              reconcile_status: "not_on_1099",
              account_label: "individual",
              account_name: "Individual",
            },
          ],
        },
      ],
    };
    await setupMockAnalysis(page, analysis);

    await page.goto("/");
    await expect(page.getByTestId("landing-try-sample")).toBeVisible();
    await page.getByTestId("landing-try-sample").click();
    await expect(page).toHaveURL(/\/dashboard/, { timeout: 30000 });
    const switcher = page.getByTestId("account-reconcile-switcher");
    await expect(switcher).toBeVisible({ timeout: 20000 });
    const box = await switcher.boundingBox();
    expect(box && box.width).toBeLessThanOrEqual(390);
    await page.getByTestId("account-reconcile-tab-individual").click();
    await expect(page.getByTestId("account-reconcile-status")).toHaveText("Gap");
    await expect(page.getByTestId("account-cross-wash-qqq")).toContainText(
      "Not on your 1099: cross-account",
    );
    await page.getByTestId("account-reconcile-tab-ira_traditional").click();
    await expect(page.getByTestId("ira-no-1099")).toHaveText(
      "IRAs don't get a 1099-B",
    );
  });
});
