import path from "node:path";
import { fileURLToPath } from "node:url";
import { expect, test, type Page, type Route } from "@playwright/test";
import type { ReportsResponse, ThreadIdentityFacet, ThreadIdentityResponse } from "../src/features/reports/schemas";
import en from "../src/i18n/locales/en.json" with { type: "json" };
import ja from "../src/i18n/locales/ja.json" with { type: "json" };

import {
  accounts,
  accountTrends,
  apiKeys,
  authSession,
  createRequestLogsResponse,
  filterOptions,
  models,
  overview,
  requestLogs,
  resetCreditSnapshots,
  settings,
  telemetryConsent,
  telemetryConsentNotice,
  telemetryConsentUndecided,
  upstreamProxyAdmin,
  unauthenticatedSession,
} from "./fixtures";
import {
  ASSIGNABLE_ROLE_IDS,
  createAccountSummary,
  createAccessSummary,
  createConversationDetails,
  createConversationEntry,
  createConversationsResponse,
  createDashboardAuthSession,
  createDefaultDashboardRoles,
  createDefaultDashboardUsers,
  createOidcAuthProvider,
  createPendingInvite,
  createPermissionDescriptors,
  createSessionUser,
} from "../src/test/mocks/factories";
import type { TelemetryConsent } from "../src/features/settings/schemas";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SCREENSHOT_DIR = path.resolve(__dirname, "../../docs/screenshots");
const SCREENSHOT_PORT = process.env.SCREENSHOT_PORT ?? "4173";
const BASE_URL = process.env.SCREENSHOT_BASE_URL ?? `http://localhost:${SCREENSHOT_PORT}`;
const THEME_KEY = "codex-lb-theme";
const SETTLE_MS = 1500;

// CSS injected before page load to skip all animations/transitions instantly.
const DISABLE_ANIMATIONS_CSS = `
*, *::before, *::after {
  animation-duration: 0s !important;
  animation-delay: 0s !important;
  transition-duration: 0s !important;
  transition-delay: 0s !important;
}
`;

type Theme = "light" | "dark";
type SessionOverride = typeof authSession | typeof unauthenticatedSession;

// ── Route interception ──

function fulfill(route: Route, data: unknown) {
  return route.fulfill({
    contentType: "application/json",
    body: JSON.stringify(data),
  });
}

async function interceptApi(
  page: Page,
  session: SessionOverride = authSession,
  accountList = accounts,
  consent: TelemetryConsent = telemetryConsent,
) {
  await page.route("**/api/**", (route) => {
    const url = new URL(route.request().url());
    const p = url.pathname;

    if (p === "/api/dashboard-auth/session") return fulfill(route, session);
    if (p === "/api/dashboard-users") return fulfill(route, createDefaultDashboardUsers());
    if (p === "/api/dashboard-users/invites") return fulfill(route, [createPendingInvite()]);
    if (p === "/api/dashboard-roles") return fulfill(route, createDefaultDashboardRoles());
    if (p === "/api/dashboard-roles/permissions") return fulfill(route, createPermissionDescriptors());
    if (p === "/api/auth-providers") {
      return fulfill(route, [createOidcAuthProvider({ label: "Single sign-on", config: {} })]);
    }
    if (p === "/api/role-mappings/assignable-roles") return fulfill(route, createDefaultDashboardRoles());
    if (p === "/api/role-mappings") return fulfill(route, []);
    if (p === "/api/dashboard/overview") return fulfill(route, overview);
    if (p === "/api/request-logs/options") return fulfill(route, filterOptions);
    if (p === "/api/request-logs") {
      const limit = Math.max(1, Number(url.searchParams.get("limit") ?? 50));
      const offset = Math.max(0, Number(url.searchParams.get("offset") ?? 0));
      const slice = requestLogs.slice(offset, offset + limit);
      return fulfill(route, createRequestLogsResponse(slice, requestLogs.length, offset + limit < requestLogs.length));
    }
    if (p === "/api/conversations") {
      return fulfill(
        route,
        createConversationsResponse([createConversationEntry({ conversationId: "conv_abc" })], 1, false),
      );
    }
    if (p === "/api/conversations/conv_abc") {
      return fulfill(route, createConversationDetails({ conversationId: "conv_abc" }));
    }
    if (p === "/api/accounts") return fulfill(route, { accounts: accountList });
    if (p === "/api/model-sources/") return fulfill(route, { sources: [] });
    const observationMatch = p.match(/^\/api\/accounts\/([^/]+)\/routing-observation$/);
    if (observationMatch) return fulfill(route, {
      accountId: observationMatch[1], scope: "replica_local", healthTier: 0, recentErrors: 0,
      inflightStreams: 0, inflightResponseCreates: 0, lastSelectedAt: new Date().toISOString(),
      cooldownUntil: null, overloadBackoffUntil: null, burstBackoffUntil: null,
    });
    const probeMatch = p.match(/^\/api\/accounts\/([^/]+)\/probe$/);
    if (probeMatch) return fulfill(route, {
      status: "probed", accountId: probeMatch[1], probeStatusCode: 200, model: "gpt-6-astra",
      outcome: "completed", latencyMs: 890, errorCode: null, errorMessage: null,
      primaryUsedPercentBefore: 5, primaryUsedPercentAfter: 5,
      secondaryUsedPercentBefore: 20, secondaryUsedPercentAfter: 20,
      accountStatusBefore: "active", accountStatusAfter: "active",
    });
    if (p === "/api/sticky-sessions") return fulfill(route, {
      entries: [{ key: "demo-thread-soft-cache", accountId: accountList[0].accountId,
        displayName: accountList[0].displayName, kind: "prompt_cache", isStale: false,
        createdAt: new Date().toISOString(), updatedAt: new Date().toISOString(), expiresAt: null }],
      total: 1, hasMore: false, stalePromptCacheCount: 0,
    });
    const trendsMatch = p.match(/^\/api\/accounts\/([^/]+)\/trends$/);
    if (trendsMatch) {
      const trends = accountTrends[trendsMatch[1]];
      if (trends) return fulfill(route, trends);
      return route.fulfill({ status: 404, contentType: "application/json", body: JSON.stringify({ error: { code: "account_not_found", message: "Account not found" } }) });
    }
    if (p === "/api/settings") return fulfill(route, settings);
    if (p === "/api/settings/model-context-window-overrides") return fulfill(route, { overrides: [] });
    if (p === "/api/settings/telemetry") return fulfill(route, consent);
    if (p === "/api/diagnostics/cache-isolation-probe") return fulfill(route, {
      model: "gpt-6-astra", seedAccount: null, availableOtherAccounts: [], seedRepetitions: 1,
      totalCalls: 0, estimatedInputTokensPerCall: 28000, estimatedTotalInputTokens: 0,
      maxSeedRepetitions: 3, maxOtherAccounts: 8,
      pressure: { underPressure: false, selectableAccountCount: accountList.length,
        eligibleAccountCount: accountList.length, pressuredAccountCount: 0 },
    });
    if (p === "/api/settings/upstream-proxy") return fulfill(route, upstreamProxyAdmin);
    const usageResetCreditsMatch = p.match(/^\/api\/accounts\/([^/]+)\/usage-reset-credits$/);
    if (usageResetCreditsMatch) {
      const accountId = decodeURIComponent(usageResetCreditsMatch[1]);
      const snapshot = resetCreditSnapshots[accountId];
      return fulfill(route, {
        accountId,
        rateLimitResetCredits: { availableCount: snapshot?.availableCount ?? 0 },
      });
    }
    const resetCreditsMatch = p.match(/^\/api\/accounts\/([^/]+)\/rate-limit-reset-credits$/);
    if (resetCreditsMatch) {
      return fulfill(route, resetCreditSnapshots[decodeURIComponent(resetCreditsMatch[1])] ?? null);
    }
    if (p === "/api/models") return fulfill(route, { models });
    if (p === "/api/api-keys" || p === "/api/api-keys/") return fulfill(route, apiKeys);

    return route.abort();
  });

  await page.route("**/health", (route) => fulfill(route, { status: "ok" }));
  await page.route("**/health/ready", (route) => fulfill(route, { status: "ok" }));
}

// ── Theme ──

async function applyTheme(page: Page, theme: Theme) {
  await page.addInitScript(
    ({ key, value }: { key: string; value: string }) => {
      window.localStorage.setItem(key, value);
    },
    { key: THEME_KEY, value: theme },
  );
}

// ── Capture helper ──

async function capture(
  page: Page,
  opts: {
    file: string;
    directory?: string;
    theme: Theme;
    route: string;
    fullPage?: boolean;
    dialogName?: string;
    session?: SessionOverride;
    telemetryConsent?: TelemetryConsent;
    waitFor?: string;
    beforeScreenshot?: (page: Page) => Promise<void>;
  },
) {
  await applyTheme(page, opts.theme);
  await interceptApi(page, opts.session, undefined, opts.telemetryConsent);

  // Trigger prefers-reduced-motion so the existing CSS media query kicks in.
  await page.emulateMedia({ reducedMotion: "reduce" });
  // Inject blanket CSS before page scripts run to kill CSS animations instantly.
  // (addInitScript survives navigation; addStyleTag on about:blank does not.)
  await page.addInitScript((css: string) => {
    const style = document.createElement("style");
    style.textContent = css;
    (document.head ?? document.documentElement).appendChild(style);
  }, DISABLE_ANIMATIONS_CSS);

  await page.goto(`${BASE_URL}${opts.route}`, { waitUntil: "networkidle" });

  if (opts.waitFor) {
    await page.waitForSelector(opts.waitFor, { timeout: 10_000 });
  }

  // Short settle for JS-driven rendering (Recharts SVG mutations etc.)
  await page.waitForTimeout(SETTLE_MS);

  if (opts.beforeScreenshot) {
    await opts.beforeScreenshot(page);
  }

  // For fullPage captures, un-fix the sticky footer so it flows at the document bottom
  // instead of floating at the original viewport boundary.
  if (opts.fullPage) {
    await page.evaluate(() => {
      const footer = document.querySelector("footer");
      if (footer) footer.style.position = "relative";
      // Remove the bottom padding that was reserving space for the fixed footer
      const layout = document.querySelector("main")?.parentElement;
      if (layout) layout.style.paddingBottom = "0";
    });
  }

  if (opts.dialogName) {
    await page.getByRole("dialog", { name: opts.dialogName }).screenshot({
      path: path.join(SCREENSHOT_DIR, opts.file), type: "jpeg", quality: 90,
    });
    return;
  }
  await page.screenshot({
    path: path.join(opts.directory ?? SCREENSHOT_DIR, opts.file),
    type: "jpeg",
    quality: 90,
    fullPage: opts.fullPage ?? false,
  });
}

// ── Scenes ──

test("dashboard — light", async ({ page }) => {
  await capture(page, { file: "dashboard.jpg", theme: "light", route: "/dashboard" });
});

test("dashboard — dark", async ({ page }) => {
  await capture(page, { file: "dashboard-dark.jpg", theme: "dark", route: "/dashboard" });
});

test("dashboard conversations — desktop", async ({ page }) => {
  await capture(page, {
    file: "dashboard-conversations.jpg",
    theme: "light",
    route: "/dashboard?view=conversations",
    waitFor: '[data-slot="table"]',
  });
});

test("dashboard conversations — narrow", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await capture(page, {
    file: "dashboard-conversations-narrow.jpg",
    theme: "light",
    route: "/dashboard?view=conversations",
    waitFor: '[data-slot="table"]',
  });
});

test("dashboard conversation details dialog", async ({ page }) => {
  await capture(page, {
    file: "dashboard-conversation-details.jpg",
    theme: "light",
    route: "/dashboard?view=conversations",
    waitFor: '[data-slot="table"]',
    beforeScreenshot: async (currentPage) => {
      await currentPage.getByRole("button", { name: /view details/i }).click();
      await currentPage.getByRole("dialog").waitFor();
      await currentPage.getByTestId("conversation-details-information").waitFor();
    },
  });
});

test("accounts — light", async ({ page }) => {
  await capture(page, { file: "accounts.jpg", theme: "light", route: "/accounts" });
});

test("accounts — dark", async ({ page }) => {
  await capture(page, { file: "accounts-dark.jpg", theme: "dark", route: "/accounts" });
});

test("routing account completion test", async ({ page }) => {
  await capture(page, {
    file: "routing-account-test.jpg", theme: "light", route: "/accounts", dialogName: "Test account",
    beforeScreenshot: async (current) => {
      await current.getByRole("button", { name: "Test account" }).click();
      await current.getByRole("textbox", { name: "Model (optional)" }).fill("gpt-6-astra");
      await current.getByRole("button", { name: "Run test" }).click();
      await expect(current.getByRole("status").filter({ hasText: "Response completed" })).toBeVisible();
    },
  });
});

test("routing soft account switch", async ({ page }) => {
  await capture(page, {
    file: "routing-account-switch.jpg", theme: "light", route: "/settings", dialogName: "Switch account",
    beforeScreenshot: async (current) => {
      await current.getByRole("button", { name: "Show advanced settings" }).click();
      await current.getByRole("button", { name: "Switch account", exact: true }).click();
      await expect(current.getByRole("dialog", { name: "Switch account" })).toBeVisible();
      await current.getByRole("combobox", { name: "Target account" }).click();
      await current.getByRole("option").first().click();
      await expect(current.getByRole("listbox")).toBeHidden();
    },
  });
});

test("accounts list keeps many rows in an internal scroll region", async ({ page }) => {
  const manyAccounts = Array.from({ length: 40 }, (_, index) =>
    createAccountSummary({
      accountId: `acc_overflow_${index}`,
      email: `overflow-${index}@example.com`,
      displayName: `Overflow Account ${index}`,
      planType: "plus",
      status: "active",
    }),
  );

  await applyTheme(page, "light");
  await interceptApi(page, authSession, manyAccounts);
  await page.emulateMedia({ reducedMotion: "reduce" });
  await page.addInitScript((css: string) => {
    const style = document.createElement("style");
    style.textContent = css;
    (document.head ?? document.documentElement).appendChild(style);
  }, DISABLE_ANIMATIONS_CSS);
  await page.setViewportSize({ width: 1440, height: 1200 });
  await page.goto(`${BASE_URL}/accounts`, { waitUntil: "networkidle" });
  await page.waitForSelector('[data-testid="account-list-scroll-region"]', { timeout: 10_000 });

  const scrollRegion = page.getByTestId("account-list-scroll-region");
  const listCard = page.getByTestId("accounts-list-card");
  const addAccountButton = page.getByRole("button", { name: "Add account" });
  const statusBar = page.locator("footer");

  await expect(addAccountButton).toBeVisible();
  const initialDimensions = await scrollRegion.evaluate((element) => ({
    clientHeight: element.clientHeight,
    scrollHeight: element.scrollHeight,
  }));
  expect(initialDimensions.clientHeight).toBeGreaterThan(512);
  expect(initialDimensions.scrollHeight).toBeGreaterThan(initialDimensions.clientHeight);
  const listCardBox = await listCard.boundingBox();
  const scrollRegionBox = await scrollRegion.boundingBox();
  const statusBarBox = await statusBar.boundingBox();
  if (!listCardBox || !scrollRegionBox || !statusBarBox) {
    throw new Error("Accounts list card, scroll region, or status bar is not measurable");
  }
  const bottomGap = listCardBox.y + listCardBox.height - (scrollRegionBox.y + scrollRegionBox.height);
  expect(bottomGap).toBeLessThanOrEqual(18);
  expect(scrollRegionBox.y + scrollRegionBox.height).toBeLessThanOrEqual(statusBarBox.y - 8);
  expect(await scrollRegion.evaluate((element) => element.scrollTop)).toBe(0);

  const reachedBottom = await scrollRegion.evaluate((element) => {
    element.scrollTop = element.scrollHeight;
    const lastRow = element.lastElementChild;
    if (!lastRow) {
      return { scrollTop: element.scrollTop, lastRowVisible: false };
    }
    const rowRect = lastRow.getBoundingClientRect();
    const regionRect = element.getBoundingClientRect();
    return {
      scrollTop: element.scrollTop,
      lastRowVisible: rowRect.top >= regionRect.top && rowRect.bottom <= regionRect.bottom,
    };
  });
  expect(reachedBottom.scrollTop).toBeGreaterThan(0);
  expect(reachedBottom.lastRowVisible).toBe(true);
  await expect(addAccountButton).toBeVisible();

  await scrollRegion.evaluate((element) => {
    element.scrollTop = 0;
  });
  await page.getByRole("button", { name: "Need help?" }).click();
  await expect(page.getByText("Windows OAuth Help")).toBeVisible();

  const helpOpenDimensions = await scrollRegion.evaluate((element) => ({
    clientHeight: element.clientHeight,
    scrollHeight: element.scrollHeight,
  }));
  expect(helpOpenDimensions.clientHeight).toBeLessThan(initialDimensions.clientHeight);
  expect(helpOpenDimensions.scrollHeight).toBeGreaterThan(helpOpenDimensions.clientHeight);

  const helpOpenScrollRegionBox = await scrollRegion.boundingBox();
  const helpOpenStatusBarBox = await statusBar.boundingBox();
  if (!helpOpenScrollRegionBox || !helpOpenStatusBarBox) {
    throw new Error("Help-open account scroll region or status bar is not measurable");
  }
  expect(helpOpenScrollRegionBox.y + helpOpenScrollRegionBox.height).toBeLessThanOrEqual(
    helpOpenStatusBarBox.y - 8,
  );
  await expect(page.getByRole("button", { name: "Need help?" })).toBeVisible();
  await expect(addAccountButton).toBeVisible();

  const helpOpenReachedBottom = await scrollRegion.evaluate((element) => {
    element.scrollTop = element.scrollHeight;
    const lastRow = element.lastElementChild;
    if (!lastRow) {
      return { scrollTop: element.scrollTop, lastRowVisible: false };
    }
    const rowRect = lastRow.getBoundingClientRect();
    const regionRect = element.getBoundingClientRect();
    return {
      scrollTop: element.scrollTop,
      lastRowVisible: rowRect.top >= regionRect.top && rowRect.bottom <= regionRect.bottom,
    };
  });
  expect(helpOpenReachedBottom.scrollTop).toBeGreaterThan(0);
  expect(helpOpenReachedBottom.lastRowVisible).toBe(true);
});

test("accounts list card ends after the final row when all accounts fit", async ({ page }) => {
  await applyTheme(page, "light");
  await interceptApi(page, authSession, accounts.slice(0, 4));
  await page.emulateMedia({ reducedMotion: "reduce" });
  await page.addInitScript((css: string) => {
    const style = document.createElement("style");
    style.textContent = css;
    (document.head ?? document.documentElement).appendChild(style);
  }, DISABLE_ANIMATIONS_CSS);
  await page.setViewportSize({ width: 1440, height: 1200 });
  await page.goto(`${BASE_URL}/accounts`, { waitUntil: "networkidle" });

  const scrollRegion = page.getByTestId("account-list-scroll-region");
  const listCard = page.getByTestId("accounts-list-card");
  const dimensions = await scrollRegion.evaluate((element) => ({
    clientHeight: element.clientHeight,
    scrollHeight: element.scrollHeight,
  }));
  expect(dimensions.scrollHeight).toBeLessThanOrEqual(dimensions.clientHeight);

  const listCardBox = await listCard.boundingBox();
  const scrollRegionBox = await scrollRegion.boundingBox();
  if (!listCardBox || !scrollRegionBox) {
    throw new Error("Accounts list card or scroll region is not measurable");
  }
  const bottomGap =
    listCardBox.y + listCardBox.height -
    (scrollRegionBox.y + scrollRegionBox.height);
  expect(bottomGap).toBeLessThanOrEqual(18);
  await expect(page.getByRole("button", { name: "Add account" })).toBeVisible();
});

test("settings — light", async ({ page }) => {
  await capture(page, { file: "settings.jpg", theme: "light", route: "/settings", fullPage: true });
});

test("settings — dark", async ({ page }) => {
  await capture(page, { file: "settings-dark.jpg", theme: "dark", route: "/settings", fullPage: true });
});

test("telemetry consent dialog — undecided", async ({ page }) => {
  await capture(page, {
    file: "telemetry-consent.jpg",
    theme: "light",
    route: "/dashboard",
    telemetryConsent: telemetryConsentUndecided,
    waitFor: '[role="dialog"]',
  });
});

test("telemetry consent dialog — notice re-display", async ({ page }) => {
  await capture(page, {
    file: "telemetry-consent-notice.jpg",
    theme: "light",
    route: "/dashboard",
    telemetryConsent: telemetryConsentNotice,
    waitFor: '[role="dialog"]',
  });
});

test("login", async ({ page }) => {
  await capture(page, {
    file: "login.jpg",
    theme: "light",
    route: "/",
    session: unauthenticatedSession,
    waitFor: 'input[type="password"]',
  });
});

test.describe("Japanese locale screenshots", () => {
  const directory = path.resolve(
    __dirname,
    "../../openspec/changes/archive/2026-09-06-add-japanese-dashboard-locale/screenshots",
  );
  const session = createDashboardAuthSession({
    ...authSession,
    user: createSessionUser(),
    authMethod: "password",
    localPasswordConfigured: true,
    passwordSessionActive: true,
    accessSummary: createAccessSummary({
      usersTotal: 3,
      usersActive: 2,
      usersInvited: 1,
      pendingInvites: 1,
      nonAdminUsers: 2,
    }),
    assignableRoleIds: ASSIGNABLE_ROLE_IDS,
  });

  for (const screen of ["dashboard", "settings"] as const) {
    for (const viewport of [
      { device: "desktop", width: 1440, height: 1000 },
      { device: "mobile", width: 390, height: 844 },
    ]) {
      for (const language of ["en", "ja"] as const) {
        test(`${screen} ${viewport.device} ${language}`, async ({ page }) => {
          await page.setViewportSize({ width: viewport.width, height: viewport.height });
          await capture(page, {
            file: `${language === "en" ? "before" : "after"}-${screen}-${viewport.device}.jpg`,
            directory,
            theme: "light",
            route: `/${screen}?lang=${language}`,
            session,
            fullPage: screen === "settings",
            beforeScreenshot: async () => {
              await expect(page.locator("html")).toHaveAttribute("lang", language);
              if (screen === "settings") {
                await expect(
                  page.getByRole("tab", { name: language === "ja" ? "ユーザー" : "People", exact: true }),
                ).toBeVisible();
                await expect(page.getByText("Sarah Kim", { exact: true })).toBeVisible();
                await expect(
                  page.getByRole("button", {
                    name: language === "ja" ? "組織設定を表示" : "Show organisation settings",
                    exact: true,
                  }),
                ).toBeVisible();
              }
              expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(viewport.width);
            },
          });
        });
      }
    }
  }
});

test.describe("Japanese locale review regressions", () => {
  test.use({ locale: "en-US", timezoneId: "Asia/Tokyo", viewport: { width: 1440, height: 1000 } });

  test.beforeEach(async ({ page }) => {
    await interceptApi(page);
    await applyTheme(page, "light");
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.addInitScript(() => {
      localStorage.setItem("codex-lb-language", "ja");
      localStorage.setItem("codex-lb-date-display-format", "default");
      localStorage.setItem("codex-lb-time-format", "12h");
    });
  });

  test("formats the Reports generation timestamp in the selected language", async ({ page }, testInfo) => {
    const report: ReportsResponse = {
      generatedAt: "2026-09-06T05:30:45Z",
      summary: {
        totalCostUsd: 0,
        totalInputTokens: 0,
        totalOutputTokens: 0,
        totalReasoningTokens: 0,
        reasoningUsageKnownRequests: 0,
        totalCachedTokens: 0,
        totalRequests: 0,
        totalCancelled: 0,
        totalErrors: 0,
        totalConversations: 0,
        activeAccounts: 0,
        avgCostPerDay: 0,
        avgRequestsPerDay: 0,
      },
      comparison: { canCompare: false, previous: { totalCostUsd: 0, totalTokens: 0, totalRequests: 0 } },
      daily: [],
      byModel: [],
      byUseragent: [],
      byAccount: [],
    };
    const emptyFacet: ThreadIdentityFacet = {
      requests: 0,
      requestShare: 0,
      unattributedRequestShare: 0,
      conversations: 0,
      meanAccountsPerConversation: 0,
      singleAccountConversationShare: 0,
      turns: 0,
      accountSwitchRate: 0,
      cacheHitRatio: 0,
      cacheSampleInputTokens: 0,
      threadGroupingApproximate: false,
    };
    const threadIdentity: ThreadIdentityResponse = {
      generatedAt: report.generatedAt,
      available: true,
      maxDays: 7,
      windowDays: 7,
      conversationMinRequests: 3,
      switchMaxGapSeconds: 600,
      cacheMinInputTokens: 5000,
      totalRequests: 0,
      unkeyedRequestShare: 0,
      keyed: emptyFacet,
      unkeyed: { ...emptyFacet, threadGroupingApproximate: true },
    };
    await page.route(/\/api\/reports(?:\?|$)/, (route) => fulfill(route, report));
    await page.route(/\/api\/reports\/options(?:\?|$)/, (route) => fulfill(route, { models: [], useragents: [] }));
    await page.route(/\/api\/reports\/thread-identity(?:\?|$)/, (route) => fulfill(route, threadIdentity));
    await page.goto(`${BASE_URL}/reports`);
    const timestamp = page.getByText(/ 時点$/);
    await expect(timestamp).toBeVisible();
    await page.screenshot({ path: testInfo.outputPath("reports.jpg"), type: "jpeg", quality: 85, animations: "disabled" });
    await expect(timestamp).toHaveText("午後02:30:45 2026/09/06 時点");
    const identityCard = page.getByTestId("thread-identity-card");
    await expect(identityCard.getByText("スレッド識別とキャッシュ局所性", { exact: true })).toBeVisible();
    await identityCard.screenshot({ path: testInfo.outputPath("thread-identity.jpg"), type: "jpeg", quality: 85, animations: "disabled" });
  });

  test("translates existing limits in the API-key edit dialog", async ({ page }, testInfo) => {
    // Enter through the router because Vite's /api proxy also matches /apis.
    await page.goto(`${BASE_URL}/settings`);
    await page.getByRole("link", { name: "API", exact: true }).click();
    await expect(page.getByRole("heading", { name: "Production", exact: true })).toBeVisible();
    await page.getByRole("button", { name: "操作", exact: true }).click();
    await page.getByRole("menuitem", { name: "編集", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "API キーを編集", exact: true });
    await dialog.getByText("現在の使用量", { exact: true }).scrollIntoViewIfNeeded();
    await dialog.screenshot({ path: testInfo.outputPath("api-key-edit.jpg"), type: "jpeg", quality: 85, animations: "disabled" });
    await expect(dialog.getByText("トークン (週次, すべてのモデル)", { exact: true })).toBeVisible();
    await expect(dialog.getByText("コスト (月次, すべてのモデル)", { exact: true })).toBeVisible();
  });
});

test.describe("Japanese locale main parity", () => {
  test.use({ locale: "en-US", timezoneId: "Asia/Tokyo", viewport: { width: 1440, height: 1000 } });

  type Language = "en" | "ja";

  const messages: Record<Language, Record<string, string>> = {
    en: en as Record<string, string>,
    ja: ja as Record<string, string>,
  };
  const companyProvider = {
    kind: "oidc",
    providerKey: "default",
    label: "Okta",
    loginUrl: "/api/dashboard-auth/oidc/login/start",
  } as const;
  const localProvider = {
    kind: "password",
    providerKey: "default",
    label: "Password",
    loginUrl: null,
  } as const;
  const adminSession = createDashboardAuthSession({
    user: createSessionUser(),
    authMethod: "password",
    localPasswordConfigured: true,
    passwordSessionActive: true,
    accessSummary: createAccessSummary({
      usersTotal: 3,
      usersActive: 2,
      usersInvited: 1,
      pendingInvites: 1,
      nonAdminUsers: 2,
    }),
    assignableRoleIds: ASSIGNABLE_ROLE_IDS,
  });
  const companyLoginSession = createDashboardAuthSession({
    authenticated: false,
    passwordRequired: true,
    localPasswordConfigured: true,
    totpConfigured: false,
    role: "guest",
    permissions: [],
    login: {
      usernameField: "shown",
      providers: [localProvider, companyProvider],
      localLogin: "admins_only",
      pendingIdentity: false,
      pendingArrival: null,
    },
  });
  const pendingApprovalSession = createDashboardAuthSession({
    authenticated: false,
    passwordRequired: true,
    localPasswordConfigured: false,
    totpConfigured: false,
    role: "guest",
    permissions: [],
    login: {
      usernameField: "shown",
      providers: [companyProvider],
      localLogin: "break_glass_only",
      pendingIdentity: true,
      pendingArrival: { provider: "Okta", reference: "s***@example.com" },
    },
  });

  const text = (language: Language, key: string, values: Record<string, string | number> = {}) => {
    const template = messages[language][key];
    if (template === undefined) {
      throw new Error(`Missing ${language} screenshot message: ${key}`);
    }
    return Object.entries(values).reduce(
      (message, [name, value]) => message.replaceAll(`{{${name}}}`, String(value)),
      template,
    );
  };
  const artifactPrefix = (language: Language) => (language === "en" ? "before" : "after");

  test.beforeEach(async ({ page }) => {
    await applyTheme(page, "light");
    await page.emulateMedia({ reducedMotion: "reduce" });
  });

  test("captures the new company sign-in connection wizard", async ({ page }, testInfo) => {
    await interceptApi(page, adminSession);

    for (const language of ["en", "ja"] as const) {
      await page.goto(`${BASE_URL}/settings?lang=${language}#oidc`, { waitUntil: "networkidle" });
      await expect(page.locator("html")).toHaveAttribute("lang", language);
      await page.getByRole("button", { name: text(language, "organisation.oidc.actions.connect"), exact: true }).click();

      const dialog = page.getByRole("dialog", {
        name: text(language, "organisation.oidc.dialog.title"),
        exact: true,
      });
      await expect(dialog).toContainText(
        text(language, "organisation.oidc.dialog.stepOf", {
          current: 1,
          total: 3,
          name: text(language, "organisation.oidc.steps.connection"),
        }),
      );
      await expect(dialog.getByLabel(text(language, "organisation.oidc.fields.issuer"), { exact: true })).toBeVisible();
      await expect(dialog.getByLabel(text(language, "organisation.oidc.fields.clientSecret"), { exact: true })).toBeVisible();
      await dialog.screenshot({
        path: testInfo.outputPath(`${artifactPrefix(language)}-oidc-connection.jpg`),
        type: "jpeg",
        quality: 85,
        animations: "disabled",
      });

      await dialog.getByRole("button", { name: text(language, "organisation.oidc.actions.next"), exact: true }).click();
      await expect(dialog).toContainText(
        text(language, "organisation.oidc.dialog.stepOf", {
          current: 2,
          total: 3,
          name: text(language, "organisation.oidc.steps.claims"),
        }),
      );
      await expect(dialog.getByLabel(text(language, "organisation.oidc.fields.groupsClaim"), { exact: false })).toBeVisible();
      await dialog.screenshot({
        path: testInfo.outputPath(`${artifactPrefix(language)}-oidc-claims.jpg`),
        type: "jpeg",
        quality: 85,
        animations: "disabled",
      });
    }
  });

  test("captures company sign-in and its neutral failure message", async ({ page }, testInfo) => {
    await interceptApi(page, companyLoginSession);

    for (const language of ["en", "ja"] as const) {
      await page.goto(`${BASE_URL}/login?sso=failed&lang=${language}`, { waitUntil: "networkidle" });
      await expect(page.locator("html")).toHaveAttribute("lang", language);
      await expect(page.getByText(text(language, "auth.login.signInFailed"), { exact: true })).toBeVisible();
      await expect(
        page.getByRole("link", {
          name: text(language, "auth.login.continueWith", { provider: companyProvider.label }),
          exact: true,
        }),
      ).toBeVisible();
      await page.screenshot({
        path: testInfo.outputPath(`${artifactPrefix(language)}-company-sign-in.jpg`),
        type: "jpeg",
        quality: 85,
        animations: "disabled",
      });
    }
  });

  test("captures company sign-in pending approval", async ({ page }, testInfo) => {
    await interceptApi(page, pendingApprovalSession);

    for (const language of ["en", "ja"] as const) {
      await page.goto(`${BASE_URL}/auth/pending?lang=${language}`, { waitUntil: "networkidle" });
      await expect(page.locator("html")).toHaveAttribute("lang", language);
      await expect(page.getByRole("heading", { name: text(language, "auth.pending.title"), exact: true })).toBeVisible();
      await expect(page.getByText(text(language, "auth.pending.subtitleProvider", { provider: "Okta" }), { exact: true })).toBeVisible();
      await expect(page.getByText(text(language, "auth.pending.referenceLabel"), { exact: true })).toBeVisible();
      await expect(page.getByTestId("pending-reference")).toHaveText("s***@example.com");
      await page.screenshot({
        path: testInfo.outputPath(`${artifactPrefix(language)}-pending-approval.jpg`),
        type: "jpeg",
        quality: 85,
        animations: "disabled",
      });
    }
  });

  test("captures the account rename dialog", async ({ page }, testInfo) => {
    await interceptApi(page, adminSession);

    for (const language of ["en", "ja"] as const) {
      await page.goto(`${BASE_URL}/settings?lang=${language}`, { waitUntil: "networkidle" });
      await expect(page.locator("html")).toHaveAttribute("lang", language);
      const row = page.getByTestId("people-row-ops");
      await expect(row).toContainText("Sarah Kim");
      await row.getByRole("button").click();
      await page.getByRole("menuitem", { name: text(language, "access.people.actions.rename"), exact: true }).click();

      const dialog = page.getByRole("dialog", {
        name: text(language, "access.people.rename.title"),
        exact: true,
      });
      await expect(dialog).toContainText(
        text(language, "access.people.rename.description", { name: "Sarah Kim" }),
      );
      await expect(dialog.getByRole("textbox", { name: text(language, "access.people.rename.label"), exact: true })).toHaveValue("ops");
      await dialog.screenshot({
        path: testInfo.outputPath(`${artifactPrefix(language)}-account-rename.jpg`),
        type: "jpeg",
        quality: 85,
        animations: "disabled",
      });
    }
  });
});

test.describe("Japanese locale", () => {
  test.use({ locale: "ja-JP" });

  test("detects Japanese and respects saved preferences and URL overrides", async ({ page }) => {
    await interceptApi(page);
    await page.goto(`${BASE_URL}/settings`);
    await expect(page.getByRole("heading", { name: "設定", exact: true })).toBeVisible();
    await expect(page.locator("html")).toHaveAttribute("lang", "ja");
    expect(await page.evaluate(() => localStorage.getItem("codex-lb-language"))).toBe("ja");

    await page.reload();
    await expect(page.getByRole("heading", { name: "設定", exact: true })).toBeVisible();

    await page.getByRole("button", { name: "言語", exact: true }).click();
    await page.getByRole("menuitem", { name: "English", exact: true }).click();
    await expect(page.getByRole("heading", { name: "Settings", exact: true })).toBeVisible();
    await page.reload();
    await expect(page.getByRole("heading", { name: "Settings", exact: true })).toBeVisible();
    expect(await page.evaluate(() => localStorage.getItem("codex-lb-language"))).toBe("en");

    await page.goto(`${BASE_URL}/settings?lang=ja-JP`);
    await expect(page.getByRole("heading", { name: "設定", exact: true })).toBeVisible();
    expect(await page.evaluate(() => localStorage.getItem("codex-lb-language"))).toBe("ja");

    await page.goto(`${BASE_URL}/settings?lang=fr-FR`);
    await expect(page.getByRole("heading", { name: "Settings", exact: true })).toBeVisible();
    await expect(page.locator("html")).toHaveAttribute("lang", "en");
  });

  for (const width of [1440, 390]) {
    test(`switches without reloading and renders at ${width}px`, async ({ page }, testInfo) => {
      await page.setViewportSize({ width, height: 900 });
      await page.emulateMedia({ reducedMotion: "reduce" });
      await interceptApi(page);
      await page.goto(`${BASE_URL}/dashboard`);
      await expect(page.getByRole("heading", { name: "ダッシュボード", exact: true })).toBeVisible();
      await expect(page.getByRole("heading", { name: "リクエストログ", exact: true })).toBeVisible();

      let documentNavigations = 0;
      page.on("framenavigated", (frame) => {
        if (frame === page.mainFrame()) documentNavigations += 1;
      });

      if (width < 640) {
        await page.getByRole("button", { name: "メニューを開く" }).click();
        const menu = page.getByRole("dialog", { name: "Codex LB" });
        await menu.getByRole("button", { name: "English", exact: true }).click();
        await expect(menu.getByRole("link", { name: "Settings", exact: true })).toBeVisible();
        await menu.getByRole("button", { name: "日本語", exact: true }).click();
        await expect(menu.getByRole("link", { name: "設定", exact: true })).toBeVisible();
        await page.screenshot({ path: testInfo.outputPath("japanese-mobile-menu.png") });
        await menu.getByRole("button", { name: "閉じる", exact: true }).click();
      } else {
        await page.getByRole("button", { name: "言語", exact: true }).click();
        await page.getByRole("menuitem", { name: "English", exact: true }).click();
        await expect(page.getByRole("heading", { name: "Dashboard", exact: true })).toBeVisible();
        await page.getByRole("button", { name: "Language", exact: true }).click();
        await page.getByRole("menuitem", { name: "日本語", exact: true }).click();
      }

      await expect(page.getByRole("heading", { name: "ダッシュボード", exact: true })).toBeVisible();
      await expect(page.locator("html")).toHaveAttribute("lang", "ja");
      expect(await page.evaluate(() => localStorage.getItem("codex-lb-language"))).toBe("ja");
      expect(documentNavigations).toBe(0);
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
      await page.screenshot({ path: testInfo.outputPath("japanese-dashboard.png") });

      await page.goto(`${BASE_URL}/settings`);
      await expect(page.getByRole("heading", { name: "設定", exact: true })).toBeVisible();
      await expect(page.getByRole("heading", { name: "表示", exact: true })).toBeVisible();
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
      await page.screenshot({ path: testInfo.outputPath("japanese-settings.png"), fullPage: true });
    });
  }

  test("renders Japanese form errors, inline markup, and expiry calendar", async ({ page }, testInfo) => {
    await interceptApi(page);
    // Vite's /api proxy also matches direct /apis navigations; enter via the app router.
    await page.goto(`${BASE_URL}/settings`);
    await page.getByRole("link", { name: "API", exact: true }).click();
    await expect(page.getByText("合計トークン (週次, すべて)", { exact: true })).toBeVisible();
    await expect(page.getByText("コスト（USD） (月次, すべて)", { exact: true })).toBeVisible();
    await page.getByTestId("api-key-info").screenshot({ path: testInfo.outputPath("japanese-api-key-details.png") });
    await page.getByRole("button", { name: "API キーを作成", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "API キーを作成", exact: true });
    await dialog.getByRole("button", { name: "作成", exact: true }).click();
    await expect(dialog.getByText("名前を入力してください", { exact: true })).toBeVisible();

    await dialog.getByRole("button", { name: "有効期限なし", exact: true }).click();
    await page.getByRole("button", { name: "日付を指定...", exact: true }).click();
    await expect(page.getByLabel("日曜日", { exact: true })).toBeVisible();
    await page.getByRole("button", { name: "次の月へ", exact: true }).click();
    const day = page.getByRole("button", { name: /年\d+月15日/ });
    await expect(day).toBeVisible();
    await page.screenshot({ path: testInfo.outputPath("japanese-expiry-calendar.png") });
    await day.click();
    await expect(page.getByRole("button", { name: "次の月へ", exact: true })).toBeHidden();
    await dialog.getByRole("button", { name: "閉じる", exact: true }).click();

    await page.goto(`${BASE_URL}/settings`);
    await page.getByRole("spinbutton", { name: "ダッシュボードのセッション有効期間" }).fill("1.5");
    await expect(page.getByText("小数は指定できません。", { exact: false })).toBeVisible();
    await expect(page.locator("code").filter({ hasText: "1.5" })).toBeVisible();
    await expect(page.getByRole("button", { name: "有効期間を保存", exact: true })).toBeDisabled();
  });

  test("localizes the unauthenticated login screen", async ({ page }) => {
    await interceptApi(page, unauthenticatedSession);
    await page.goto(`${BASE_URL}/dashboard`);
    await expect(page.getByRole("heading", { name: "ログイン", exact: true })).toBeVisible();
    await expect(page.getByLabel("パスワード", { exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: "ログイン", exact: true })).toBeVisible();
    await expect(page.locator("html")).toHaveAttribute("lang", "ja");
  });
});
