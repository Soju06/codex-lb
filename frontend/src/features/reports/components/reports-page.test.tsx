import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";

import i18n from "@/i18n";
import { useDateDisplayFormatStore } from "@/hooks/use-date-format";
import { useTimeFormatStore } from "@/hooks/use-time-format";
import { renderWithProviders } from "@/test/utils";
import type {
  ReportsResponse,
  ThreadIdentityFacet,
  ThreadIdentityResponse,
} from "@/features/reports/schemas";
import { listAccounts } from "@/features/accounts/api";
import { getRequestLogOptions } from "@/features/dashboard/api";
import { getBrowserReportsTimeZone } from "@/features/reports/date";
import {
  useReports,
  useReportsOptions,
  useThreadIdentity,
} from "@/features/reports/hooks/use-reports";
import {
  REPORT_CHART_DEFINITIONS,
  REPORT_CHART_VISIBILITY_STORAGE_KEY,
} from "@/features/reports/hooks/use-report-chart-visibility";
import { ReportsPage } from "./reports-page";

vi.mock("@/features/accounts/api", () => ({
  listAccounts: vi.fn().mockResolvedValue({ accounts: [] }),
}));

vi.mock("@/features/dashboard/api", () => ({
  getRequestLogOptions: vi.fn().mockResolvedValue({ accountIds: [], apiKeys: [], modelOptions: [], statuses: [] }),
}));

vi.mock("@/features/reports/hooks/use-reports", () => ({
  useReports: vi.fn(),
  useReportsOptions: vi.fn(),
  useThreadIdentity: vi.fn(),
}));

vi.mock("@/features/reports/date", async () => {
  const actual = await vi.importActual<typeof import("@/features/reports/date")>(
    "@/features/reports/date",
  );
  return {
    ...actual,
    getBrowserReportsTimeZone: vi.fn(),
  };
});

vi.mock("recharts", async (importOriginal) => {
  const actual = await importOriginal<typeof import("recharts")>();
  return {
    ...actual,
    ResponsiveContainer: ({ children }: { children: ReactNode }) => (
      <div style={{ width: 400, height: 200 }}>{children}</div>
    ),
  };
});

const EMPTY_REPORT: ReportsResponse = {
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
  comparison: {
    canCompare: false,
    previous: {
      totalCostUsd: 0,
      totalTokens: 0,
      totalRequests: 0,
    },
  },
  daily: [],
  byModel: [],
  byUseragent: [],
  byAccount: [],
};

const EMPTY_THREAD_IDENTITY_FACET: ThreadIdentityFacet = {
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

const useReportsOptionsMock = vi.mocked(useReportsOptions);
const useReportsMock = vi.mocked(useReports);
const useThreadIdentityMock = vi.mocked(useThreadIdentity);
const listAccountsMock = vi.mocked(listAccounts);
const getRequestLogOptionsMock = vi.mocked(getRequestLogOptions);
const getBrowserReportsTimeZoneMock = vi.mocked(getBrowserReportsTimeZone);
type UseReportsMockResult = ReturnType<typeof useReports>;
const REPORTS_TIMEZONE_STORAGE_KEY = "codex-lb-reports-timezone";
// Derived so adding a card to REPORT_CHART_DEFINITIONS does not leave these
// assertions checking a stale count.
const ALL_CHARTS_BUTTON = `Charts (${REPORT_CHART_DEFINITIONS.length})`;
const THREAD_IDENTITY: ThreadIdentityResponse = {
  available: true,
  maxDays: 7,
  windowDays: 7,
  conversationMinRequests: 3,
  switchMaxGapSeconds: 600,
  cacheMinInputTokens: 5000,
  totalRequests: 0,
  unkeyedRequestShare: 0,
  keyed: EMPTY_THREAD_IDENTITY_FACET,
  unkeyed: { ...EMPTY_THREAD_IDENTITY_FACET, threadGroupingApproximate: true },
};

const asUseReportsResult = (
  value: Partial<UseReportsMockResult>,
): UseReportsMockResult => value as unknown as UseReportsMockResult;

describe("ReportsPage", () => {
  beforeEach(() => {
    useReportsMock.mockReset();
    useReportsOptionsMock.mockReset();
    useThreadIdentityMock.mockReset();
    useThreadIdentityMock.mockReturnValue({
      data: THREAD_IDENTITY,
      error: null,
      refetch: vi.fn(),
    } as unknown as ReturnType<typeof useThreadIdentity>);
    useReportsOptionsMock.mockReturnValue({ data: { models: ["gpt-5.1", "gpt-5.2"], useragents: ["CLI", "SDK"] }, isLoading: false, refetch: vi.fn() } as unknown as ReturnType<typeof useReportsOptions>);
    listAccountsMock.mockReset();
    getRequestLogOptionsMock.mockReset();
    getBrowserReportsTimeZoneMock.mockReset();
    window.localStorage.clear();
    listAccountsMock.mockResolvedValue({ accounts: [] });
    getRequestLogOptionsMock.mockResolvedValue({ accountIds: [], apiKeys: [], modelOptions: [], statuses: [], upstreams: [] });
    getBrowserReportsTimeZoneMock.mockReturnValue("America/Los_Angeles");
  });

  afterEach(() => {
    vi.useRealTimers();
    window.localStorage.clear();
  });

  it.each([
    { timeFormat: "12h", time: "午後02:30:45" },
    { timeFormat: "24h", time: "14:30:45" },
  ] as const)("formats the generation timestamp in Japanese with $timeFormat and reacts to ISO selection", async ({ timeFormat, time }) => {
    const previousLanguage = i18n.language;
    const previousDateFormat = useDateDisplayFormatStore.getState().dateDisplayFormat;
    const previousTimeFormat = useTimeFormatStore.getState().timeFormat;
    await i18n.changeLanguage("ja");
    useDateDisplayFormatStore.setState({ dateDisplayFormat: "default" });
    useTimeFormatStore.setState({ timeFormat });

    try {
      useReportsMock.mockReturnValue(
        asUseReportsResult({
          data: { ...EMPTY_REPORT, generatedAt: new Date(2026, 8, 6, 14, 30, 45).toISOString() },
          isLoading: false,
          refetch: vi.fn(),
        }),
      );
      renderWithProviders(<ReportsPage />);

      expect(screen.getByText(`${time} 2026/09/06 時点`)).toBeInTheDocument();

      act(() => {
        useDateDisplayFormatStore.setState({ dateDisplayFormat: "iso8601" });
      });

      expect(screen.getByText("2026-09-06 14:30:45 時点")).toBeInTheDocument();
    } finally {
      await act(async () => {
        useDateDisplayFormatStore.setState({ dateDisplayFormat: previousDateFormat });
        useTimeFormatStore.setState({ timeFormat: previousTimeFormat });
        await i18n.changeLanguage(previousLanguage);
      });
    }
  });

  it("omits the as-of label when the report has no generation timestamp", () => {
    useReportsMock.mockReturnValue(
      asUseReportsResult({ data: EMPTY_REPORT, isLoading: false, refetch: vi.fn() }),
    );

    renderWithProviders(<ReportsPage />);

    expect(screen.queryByText(/^As of /)).not.toBeInTheDocument();
  });

  it("initializes default dates when the reports page mounts", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2030-01-15T12:00:00Z"));
    useReportsMock.mockReturnValue(
      asUseReportsResult({
        data: EMPTY_REPORT,
        isLoading: false,
        isError: false,
        refetch: vi.fn(),
      }),
    );

    renderWithProviders(<ReportsPage />);

    expect(useReportsMock.mock.calls[0]?.[0]).toMatchObject({
      startDate: "2030-01-09",
      endDate: "2030-01-15",
    });
  });

  it("passes the page-managed timezone state into the report and options queries", () => {
    useReportsMock.mockReturnValue(
      asUseReportsResult({
        data: EMPTY_REPORT,
        isLoading: false,
        isError: false,
        refetch: vi.fn(),
      }),
    );

    renderWithProviders(<ReportsPage />);

    expect(useReportsMock).toHaveBeenNthCalledWith(
      1,
      expect.objectContaining({
        startDate: expect.any(String),
        endDate: expect.any(String),
      }),
      "America/Los_Angeles",
    );
    expect(useReportsOptionsMock).toHaveBeenNthCalledWith(
      1,
      expect.objectContaining({
        startDate: expect.any(String),
        endDate: expect.any(String),
        model: "",
        useragent: "",
      }),
      "America/Los_Angeles",
    );
  });

  it("keeps the published as-of time and status while a fresh snapshot refreshes", () => {
    useReportsMock.mockReturnValue(asUseReportsResult({
      data: { ...EMPTY_REPORT, generatedAt: "2026-10-23T00:00:00Z", snapshot: {
        generatedAt: "2026-10-23T00:00:00Z", stale: false, refreshing: true,
        lastError: null, generation: 1, refreshIntervalSeconds: 300,
      } },
      isLoading: false, isError: false, refetch: vi.fn(),
    }));
    renderWithProviders(<ReportsPage />);
    expect(screen.getByText(/As of/)).toBeInTheDocument();
    expect(screen.getByTestId("read-snapshot-status")).toBeInTheDocument();
  });

  it("shows the loading label without duplicating ellipsis punctuation", () => {
    useReportsMock.mockReturnValue(
      asUseReportsResult({
        isLoading: true,
        isError: false,
        refetch: vi.fn(),
      }),
    );

    renderWithProviders(<ReportsPage />);

    expect(screen.getByText("Loading...")).toBeInTheDocument();
    expect(screen.queryByText("Loading......")).not.toBeInTheDocument();
  });

  it("uses the live valid timezone for reports queries even when a cached value exists", async () => {
    window.localStorage.setItem(REPORTS_TIMEZONE_STORAGE_KEY, "UTC");
    getBrowserReportsTimeZoneMock.mockReset();
    const actualDate = await vi.importActual<typeof import("@/features/reports/date")>(
      "@/features/reports/date",
    );
    getBrowserReportsTimeZoneMock.mockImplementation(actualDate.getBrowserReportsTimeZone);
    useReportsMock.mockReturnValue(
      asUseReportsResult({
        data: EMPTY_REPORT,
        isLoading: false,
        isError: false,
        refetch: vi.fn(),
      }),
    );

    vi.spyOn(Intl.DateTimeFormat.prototype, "resolvedOptions").mockReturnValue({
      locale: "en-US",
      calendar: "gregory",
      numberingSystem: "latn",
      timeZone: "America/Los_Angeles",
    });

    renderWithProviders(<ReportsPage />);

    expect(useReportsMock).toHaveBeenNthCalledWith(1, expect.any(Object), "America/Los_Angeles");
    expect(useReportsOptionsMock).toHaveBeenNthCalledWith(1, expect.any(Object), "America/Los_Angeles");
  });

  it("uses the cached valid timezone for reports queries when live detection is unavailable", async () => {
    window.localStorage.setItem(REPORTS_TIMEZONE_STORAGE_KEY, "Europe/Paris");
    getBrowserReportsTimeZoneMock.mockReset();
    const actualDate = await vi.importActual<typeof import("@/features/reports/date")>(
      "@/features/reports/date",
    );
    getBrowserReportsTimeZoneMock.mockImplementation(actualDate.getBrowserReportsTimeZone);
    useReportsMock.mockReturnValue(
      asUseReportsResult({
        data: EMPTY_REPORT,
        isLoading: false,
        isError: false,
        refetch: vi.fn(),
      }),
    );

    vi.spyOn(Intl.DateTimeFormat.prototype, "resolvedOptions").mockReturnValue({
      locale: "en-US",
      calendar: "gregory",
      numberingSystem: "latn",
      timeZone: undefined as unknown as string,
    });

    renderWithProviders(<ReportsPage />);

    expect(useReportsMock).toHaveBeenNthCalledWith(1, expect.any(Object), "Europe/Paris");
    expect(useReportsOptionsMock).toHaveBeenNthCalledWith(1, expect.any(Object), "Europe/Paris");
  });

  it("omits timezone for reports queries only when live and cached timezones are both invalid", async () => {
    window.localStorage.setItem(REPORTS_TIMEZONE_STORAGE_KEY, "Moon/BaseAlpha");
    getBrowserReportsTimeZoneMock.mockReset();
    const actualDate = await vi.importActual<typeof import("@/features/reports/date")>(
      "@/features/reports/date",
    );
    getBrowserReportsTimeZoneMock.mockImplementation(actualDate.getBrowserReportsTimeZone);
    useReportsMock.mockReturnValue(
      asUseReportsResult({
        data: EMPTY_REPORT,
        isLoading: false,
        isError: false,
        refetch: vi.fn(),
      }),
    );

    vi.spyOn(Intl.DateTimeFormat.prototype, "resolvedOptions").mockReturnValue({
      locale: "en-US",
      calendar: "gregory",
      numberingSystem: "latn",
      timeZone: "Mars/Olympus",
    });

    renderWithProviders(<ReportsPage />);

    expect(useReportsMock).toHaveBeenNthCalledWith(1, expect.any(Object), undefined);
    expect(useReportsOptionsMock).toHaveBeenNthCalledWith(1, expect.any(Object), undefined);
  });

  it("refreshes timezone state on focus, visibility changes, and interval ticks", async () => {
    vi.useFakeTimers();
    useReportsMock.mockReturnValue(
      asUseReportsResult({
        data: EMPTY_REPORT,
        isLoading: false,
        isError: false,
        refetch: vi.fn(),
      }),
    );
    getBrowserReportsTimeZoneMock.mockReturnValueOnce("America/Los_Angeles");

    renderWithProviders(<ReportsPage />);

    expect(useReportsMock).toHaveBeenNthCalledWith(
      1,
      expect.any(Object),
      "America/Los_Angeles",
    );
    expect(useReportsOptionsMock).toHaveBeenNthCalledWith(
      1,
      expect.any(Object),
      "America/Los_Angeles",
    );

    getBrowserReportsTimeZoneMock.mockReturnValue("America/New_York");
    await act(async () => {
      window.dispatchEvent(new Event("focus"));
    });

    expect(useReportsMock).toHaveBeenNthCalledWith(
      2,
      expect.any(Object),
      "America/New_York",
    );
    expect(useReportsOptionsMock).toHaveBeenNthCalledWith(
      2,
      expect.any(Object),
      "America/New_York",
    );

    getBrowserReportsTimeZoneMock.mockReturnValue(undefined);
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
    });

    expect(useReportsMock).toHaveBeenNthCalledWith(
      3,
      expect.any(Object),
      undefined,
    );
    expect(useReportsOptionsMock).toHaveBeenNthCalledWith(
      3,
      expect.any(Object),
      undefined,
    );

    getBrowserReportsTimeZoneMock.mockReturnValue("America/Chicago");
    act(() => {
      vi.advanceTimersByTime(60_000);
    });

    expect(useReportsMock).toHaveBeenNthCalledWith(
      4,
      expect.any(Object),
      "America/Chicago",
    );
    expect(useReportsOptionsMock).toHaveBeenNthCalledWith(
      4,
      expect.any(Object),
      "America/Chicago",
    );
  });

  it("keeps model options from the unfiltered model catalog", async () => {
    const user = userEvent.setup();
    useReportsMock.mockImplementation((filters) =>
      asUseReportsResult({
        data: {
          ...EMPTY_REPORT,
          byModel: filters.model
            ? [{ model: "gpt-5.1", costUsd: 1, requests: 1, percentage: 100 }]
              : [
                  { model: "gpt-5.1", costUsd: 1, requests: 1, percentage: 50 },
                  { model: "gpt-5.2", costUsd: 1, requests: 1, percentage: 50 },
                ],
          byUseragent: filters.model
            ? [{ useragent: "CLI", costUsd: 1, requests: 1, percentage: 100 }]
            : [
                { useragent: "CLI", costUsd: 1, requests: 1, percentage: 50 },
                { useragent: "SDK", costUsd: 1, requests: 1, percentage: 50 },
              ],
        },
        isLoading: false,
      }),
    );

    renderWithProviders(<ReportsPage initialFilters={{ model: "gpt-5.1" }} />);

    await user.click(
      screen.getByRole("button", { name: /gpt-5.1/i, expanded: false }),
    );

    expect(
      await screen.findByRole("menuitemcheckbox", { name: /gpt-5.2/i }),
    ).toBeInTheDocument();
  });

  it("keeps user-agent options from the relaxed reports catalog", async () => {
    const user = userEvent.setup();
    useReportsMock.mockImplementation((filters) =>
      asUseReportsResult({
        data: {
          ...EMPTY_REPORT,
          byModel: [
            { model: "gpt-5.1", costUsd: 1, requests: 1, percentage: 100 },
          ],
          byUseragent: filters.useragent
            ? [{ useragent: "CLI", costUsd: 1, requests: 1, percentage: 100 }]
            : [
                { useragent: "CLI", costUsd: 1, requests: 1, percentage: 50 },
                { useragent: "SDK", costUsd: 1, requests: 1, percentage: 50 },
              ],
        },
        isLoading: false,
      }),
    );

    renderWithProviders(<ReportsPage initialFilters={{ useragent: "CLI" }} />);

    await user.click(
      screen.getByRole("button", { name: /^CLI$/i, expanded: false }),
    );

    expect(
      await screen.findByRole("menuitemcheckbox", { name: /^SDK$/i }),
    ).toBeInTheDocument();
  });

  it("clears the last clicked preset highlight after manual date edits", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2030-01-15T12:00:00Z"));

    useReportsMock.mockReturnValue(
      asUseReportsResult({
        data: EMPTY_REPORT,
        isLoading: false,
        isError: false,
        refetch: vi.fn(),
      }),
    );

    const { container } = renderWithProviders(<ReportsPage />);

    const button7d = screen.getByRole("button", { name: "7d" });
    const button30d = screen.getByRole("button", { name: "30d" });

    expect(button7d).toHaveAttribute("aria-pressed", "true");
    expect(button30d).toHaveAttribute("aria-pressed", "false");

    fireEvent.click(button30d);

    expect(button30d).toHaveAttribute("aria-pressed", "true");
    expect(useReportsMock).toHaveBeenLastCalledWith(
      expect.objectContaining({
        startDate: "2029-12-17",
        endDate: "2030-01-15",
      }),
      "America/Los_Angeles",
    );

    const [startDateInput] = container.querySelectorAll<HTMLInputElement>('input[type="date"]');
    fireEvent.change(startDateInput, { target: { value: "2030-01-01" } });

    expect(button30d).toHaveAttribute("aria-pressed", "false");
    expect(useReportsMock).toHaveBeenLastCalledWith(
      expect.objectContaining({
        startDate: "2030-01-01",
        endDate: "2030-01-15",
      }),
      "America/Los_Angeles",
    );
  });

  it("shows an error when report loading fails", async () => {
    useReportsMock.mockImplementation((filters) =>
      filters.model
        ? asUseReportsResult({
            isLoading: false,
            isError: true,
            error: new Error("report API unavailable"),
            refetch: vi.fn(),
            data: null as unknown as ReportsResponse,
          })
        : asUseReportsResult({
            data: EMPTY_REPORT,
            isLoading: false,
            isError: false,
            refetch: vi.fn(),
          }),
    );

    renderWithProviders(<ReportsPage initialFilters={{ model: "gpt-5.1" }} />);

    expect(
      await screen.findByText(
        /Failed to load report data: report API unavailable/i,
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /retry/i })).toBeInTheDocument();
  });

  it("shows one shared catalog failure for model and user-agent options", async () => {
    useReportsOptionsMock.mockReturnValue({ isLoading: false, error: new Error("shared catalog endpoint unavailable"), refetch: vi.fn() } as unknown as ReturnType<typeof useReportsOptions>);
    useReportsMock.mockImplementation((filters) =>
      filters.model || filters.useragent
        ? asUseReportsResult({
            data: {
              ...EMPTY_REPORT,
              byModel: [
                { model: "gpt-5.1", costUsd: 1, requests: 1, percentage: 100 },
              ],
              byUseragent: [
                { useragent: "CLI", costUsd: 1, requests: 1, percentage: 100 },
              ],
            },
            isLoading: false,
            isError: false,
            refetch: vi.fn(),
          })
        : asUseReportsResult({
            isLoading: false,
            isError: true,
            error: new Error("shared catalog endpoint unavailable"),
            refetch: vi.fn(),
            data: undefined,
          }),
    );

    renderWithProviders(
      <ReportsPage initialFilters={{ model: "gpt-5.1", useragent: "CLI" }} />,
    );

    expect(
      await screen.findByText(
        /Failed to load model and user-agent options: shared catalog endpoint unavailable/i,
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /gpt-5.1/i, expanded: false }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /^CLI$/i, expanded: false }),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/Failed to load model options:/i),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(/Failed to load user-agent options:/i),
    ).not.toBeInTheDocument();
  });

  it("renders an independent user-agent distribution card below the model card", async () => {
    useReportsMock.mockImplementation(() =>
      asUseReportsResult({
        data: {
          ...EMPTY_REPORT,
          byModel: [{ model: "gpt-5.1", costUsd: 12, requests: 3, percentage: 100 }],
          byUseragent: [
            { useragent: "CLI", costUsd: 10, requests: 2, percentage: 100 },
          ],
        },
        isLoading: false,
        isError: false,
        refetch: vi.fn(),
      }),
    );

    renderWithProviders(<ReportsPage />);

    const modelCard = await screen.findByText("Distribution by Model");
    const useragentCard = await screen.findByText("Distribution by UserAgent");

    expect(modelCard.compareDocumentPosition(useragentCard)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
  });

  it("renders a saved chart subset without changing reports query inputs", async () => {
    window.localStorage.setItem(
      REPORT_CHART_VISIBILITY_STORAGE_KEY,
      JSON.stringify(["costByDay"]),
    );
    useReportsMock.mockReturnValue(
      asUseReportsResult({
        data: EMPTY_REPORT,
        isLoading: false,
        isError: false,
        refetch: vi.fn(),
      }),
    );

    renderWithProviders(<ReportsPage />);

    expect(
      await screen.findByText("Cost by Day", {
        selector: "div.text-sm.font-semibold.text-foreground",
      }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Tokens by Day")).not.toBeInTheDocument();
    expect(screen.queryByText("Time to First Token")).not.toBeInTheDocument();
    expect(screen.queryByText("Tokens per Second")).not.toBeInTheDocument();
    expect(screen.queryByText("Queue Wait")).not.toBeInTheDocument();
    expect(screen.getByText("Total Cost")).toBeInTheDocument();
    expect(screen.getByText("Distribution by Model")).toBeInTheDocument();
    expect(screen.getByText("Daily Breakdown")).toBeInTheDocument();

    for (const [filters] of useReportsMock.mock.calls) {
      expect(filters).not.toHaveProperty("visibleChartIds");
    }
  });

  it("renders every report chart by default", async () => {
    useReportsMock.mockReturnValue(
      asUseReportsResult({
        data: EMPTY_REPORT,
        isLoading: false,
        isError: false,
        refetch: vi.fn(),
      }),
    );

    renderWithProviders(<ReportsPage />);

    for (const heading of [
      "Cost by Day",
      "Tokens by Day",
      "Time to First Token",
      "Tokens per Second",
      "Queue Wait",
    ]) {
      expect(await screen.findByText(heading)).toBeInTheDocument();
    }
  });

  it("only queries thread identity while its card is visible", async () => {
    const user = userEvent.setup();
    useReportsMock.mockReturnValue(
      asUseReportsResult({
        data: EMPTY_REPORT,
        isLoading: false,
        isError: false,
        refetch: vi.fn(),
      }),
    );

    renderWithProviders(<ReportsPage />);

    expect(await screen.findByTestId("thread-identity-card")).toBeInTheDocument();
    expect(useThreadIdentityMock.mock.calls.at(-1)?.[2]).toBe(true);

    await user.click(screen.getByRole("button", { name: ALL_CHARTS_BUTTON }));
    await user.click(
      screen.getByRole("menuitemcheckbox", { name: "Thread Identity & Cache Locality" }),
    );
    await user.keyboard("{Escape}");

    expect(screen.queryByTestId("thread-identity-card")).not.toBeInTheDocument();
    expect(useThreadIdentityMock.mock.calls.at(-1)?.[2]).toBe(false);
  });

  it("renders the selected Cost by Day and Queue Wait charts", async () => {
    window.localStorage.setItem(
      REPORT_CHART_VISIBILITY_STORAGE_KEY,
      JSON.stringify(["queueWait", "costByDay"]),
    );
    useReportsMock.mockReturnValue(
      asUseReportsResult({
        data: EMPTY_REPORT,
        isLoading: false,
        isError: false,
        refetch: vi.fn(),
      }),
    );

    renderWithProviders(<ReportsPage />);

    expect(await screen.findByText("Cost by Day")).toBeInTheDocument();
    expect(await screen.findByText("Queue Wait")).toBeInTheDocument();
    expect(screen.queryByText("Tokens by Day")).not.toBeInTheDocument();
    expect(screen.queryByText("Time to First Token")).not.toBeInTheDocument();
    expect(screen.queryByText("Tokens per Second")).not.toBeInTheDocument();
  });

  it("keeps summaries and non-line charts when every line chart is hidden", async () => {
    const user = userEvent.setup();
    useReportsMock.mockReturnValue(
      asUseReportsResult({
        data: EMPTY_REPORT,
        isLoading: false,
        isError: false,
        refetch: vi.fn(),
      }),
    );

    renderWithProviders(<ReportsPage />);

    await user.click(screen.getByRole("button", { name: ALL_CHARTS_BUTTON }));
    for (const chartOption of screen.getAllByRole("menuitemcheckbox")) {
      await user.click(chartOption);
    }
    await user.keyboard("{Escape}");

    expect(screen.queryByText("Cost by Day")).not.toBeInTheDocument();
    expect(screen.queryByText("Tokens by Day")).not.toBeInTheDocument();
    expect(screen.queryByText("Time to First Token")).not.toBeInTheDocument();
    expect(screen.queryByText("Tokens per Second")).not.toBeInTheDocument();
    expect(screen.queryByText("Queue Wait")).not.toBeInTheDocument();
    expect(screen.getByText("Total Cost")).toBeInTheDocument();
    expect(screen.getByText("Distribution by Model")).toBeInTheDocument();
    expect(screen.getByText("Distribution by UserAgent")).toBeInTheDocument();
    expect(screen.getByText("Daily Breakdown")).toBeInTheDocument();
    expect(window.localStorage.getItem(REPORT_CHART_VISIBILITY_STORAGE_KEY)).toBe(
      JSON.stringify([]),
    );
  });

  it("does not change reports query calls when chart visibility changes", async () => {
    const user = userEvent.setup();
    useReportsMock.mockReturnValue(
      asUseReportsResult({
        data: EMPTY_REPORT,
        isLoading: false,
        isError: false,
        refetch: vi.fn(),
      }),
    );

    renderWithProviders(
      <ReportsPage initialFilters={{ model: "gpt-5.1", useragent: "CLI" }} />,
    );

    await screen.findByText("Cost by Day");
    const callCountBeforeToggle = useReportsMock.mock.calls.length;
    const callsBeforeToggle = useReportsMock.mock.calls.slice(-1).map(
      ([filters, timeZone]) => [filters, timeZone],
    );
    await user.click(screen.getByRole("button", { name: ALL_CHARTS_BUTTON }));
    await user.click(
      screen.getByRole("menuitemcheckbox", { name: "Queue Wait" }),
    );

    expect(useReportsMock.mock.calls.length).toBeGreaterThan(callCountBeforeToggle);
    expect(useReportsMock.mock.calls.slice(-1)).toEqual(callsBeforeToggle);
  });

  it("keeps the model and user-agent metric toggles independent", async () => {
    const user = userEvent.setup();

    useReportsMock.mockImplementation(() =>
      asUseReportsResult({
        data: {
          ...EMPTY_REPORT,
          byModel: [
            { model: "gpt-5.1", costUsd: 12, requests: 3, percentage: 100 },
          ],
          byUseragent: [
            { useragent: "CLI", costUsd: 10, requests: 2, percentage: 100 },
          ],
        },
        isLoading: false,
        isError: false,
        refetch: vi.fn(),
      }),
    );

    renderWithProviders(<ReportsPage />);

    const modelCard = (await screen.findByText("Distribution by Model")).closest("div.rounded-xl.border.bg-card.p-5");
    const useragentCard = (await screen.findByText("Distribution by UserAgent")).closest("div.rounded-xl.border.bg-card.p-5");

    expect(modelCard).not.toBeNull();
    expect(useragentCard).not.toBeNull();

    await user.click(within(useragentCard as HTMLElement).getByRole("button", { name: /^req$/i }));

    expect(within(modelCard as HTMLElement).getByRole("button", { name: /^cost$/i })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(within(useragentCard as HTMLElement).getByRole("button", { name: /^req$/i })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("shows account option load failures with a retry button and recovers when retried", async () => {
    const user = userEvent.setup();
    useReportsMock.mockImplementation(() =>
      asUseReportsResult({
        data: EMPTY_REPORT,
        isLoading: false,
        isError: false,
        refetch: vi.fn(),
      }),
    );
    listAccountsMock
      .mockRejectedValueOnce(new Error("accounts backend timeout"))
      .mockResolvedValueOnce({ accounts: [] });

    renderWithProviders(<ReportsPage />);

    const accountErrorText = await screen.findByText(
      /Failed to load account options: accounts backend timeout/i,
    );
    expect(accountErrorText).toBeInTheDocument();
    expect(
      screen
        .getAllByRole("button", { name: /accounts/i })
        .find((button) => button.getAttribute("aria-haspopup") === "menu"),
    ).toBeInTheDocument();

    const accountErrorContainer = accountErrorText.parentElement!.parentElement!;
    const retryButton = within(accountErrorContainer).getByRole("button", { name: /retry/i });
    await user.click(retryButton);

    expect(listAccountsMock).toHaveBeenCalledTimes(2);
    await waitFor(() => {
      expect(
        screen.queryByText(/Failed to load account options:/i),
      ).not.toBeInTheDocument();
    });
  });

  it("forwards initial apiKeyId filter to useReports hook calls", () => {
    useReportsMock.mockReturnValue(
      asUseReportsResult({
        data: EMPTY_REPORT,
        isLoading: false,
        isError: false,
        refetch: vi.fn(),
      }),
    );

    renderWithProviders(
      <ReportsPage initialFilters={{ apiKeyId: ["key-123"] }} />,
    );

    expect(useReportsMock).toHaveBeenNthCalledWith(
      1,
      expect.objectContaining({
        apiKeyId: ["key-123"],
      }),
      "America/Los_Angeles",
    );
  });

  it("shows API key option load failures with a retry button and recovers when retried", async () => {
    const user = userEvent.setup();
    useReportsMock.mockImplementation(() =>
      asUseReportsResult({
        data: EMPTY_REPORT,
        isLoading: false,
        isError: false,
        refetch: vi.fn(),
      }),
    );
    getRequestLogOptionsMock
      .mockRejectedValueOnce(new Error("api keys backend timeout"))
      .mockResolvedValueOnce({ accountIds: [], apiKeys: [], modelOptions: [], statuses: [], upstreams: [] });

    renderWithProviders(<ReportsPage />);

    const apiKeyErrorText = await screen.findByText(
      /Failed to load API key options: api keys backend timeout/i,
    );
    expect(apiKeyErrorText).toBeInTheDocument();
    expect(
      screen
        .getAllByRole("button", { name: /api keys/i })
        .find((button) => button.getAttribute("aria-haspopup") === "menu"),
    ).toBeInTheDocument();

    const apiKeyErrorContainer = apiKeyErrorText.parentElement!.parentElement!;
    const retryButton = within(apiKeyErrorContainer).getByRole("button", { name: /retry/i });
    await user.click(retryButton);

    expect(getRequestLogOptionsMock).toHaveBeenCalledTimes(2);
    await waitFor(() => {
      expect(
        screen.queryByText(/Failed to load API key options:/i),
      ).not.toBeInTheDocument();
    });
  });

  it("populates API key options from request log options including deleted keys with ID fallback", async () => {
    const user = userEvent.setup();
    useReportsMock.mockImplementation(() =>
      asUseReportsResult({
        data: EMPTY_REPORT,
        isLoading: false,
        isError: false,
        refetch: vi.fn(),
      }),
    );
    getRequestLogOptionsMock.mockResolvedValue({
      accountIds: [],
      apiKeys: [
        { id: "key_active", name: "Active Key", keyPrefix: "sk-active" },
        { id: "key_deleted", name: "key_deleted", keyPrefix: null },
      ],
      modelOptions: [],
      statuses: [],
      upstreams: [],
    });

    renderWithProviders(<ReportsPage />);

    const trigger = await screen.findByRole("button", { name: /api keys/i });
    await user.click(trigger);

    expect(await screen.findByText(/Active Key/i)).toBeInTheDocument();
    expect(await screen.findByText("key_deleted")).toBeInTheDocument();
  });

  it("exports CSV based on the filtered report dataset when API key filter is active", async () => {
    const user = userEvent.setup();
    const blobText = vi.fn(async () => "");
    const createObjectURL = vi.spyOn(URL, "createObjectURL").mockImplementation((blob) => {
      if (!(blob instanceof Blob)) {
        throw new TypeError("expected Blob export payload");
      }
      blobText.mockImplementation(() => blob.text());
      return "blob:daily-breakdown";
    });
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});

    useReportsMock.mockReturnValue(
      asUseReportsResult({
        data: {
          ...EMPTY_REPORT,
          daily: [
            {
              date: "2030-01-15",
              requests: 42,
              conversations: 2,
              inputTokens: 1000,
              outputTokens: 200,
              reasoningTokens: 0,
              cachedInputTokens: 50,
              costUsd: 0.15,
              activeAccounts: 1,
              cancelledCount: 0,
              errorCount: 0,
              medianTtftMs: 0,
              medianTps: 0,
              medianQueueMs: 0,
            },
          ],
        },
        isLoading: false,
        isError: false,
        refetch: vi.fn(),
      }),
    );

    renderWithProviders(
      <ReportsPage
        initialFilters={{
          startDate: "2030-01-15",
          endDate: "2030-01-15",
          apiKeyId: ["key-filtered"],
        }}
      />,
    );

    await user.click(screen.getByRole("button", { name: /csv/i }));

    expect(createObjectURL).toHaveBeenCalledOnce();
    const csvContent = await blobText();
    expect(csvContent).toContain("2030-01-15,42,2,1000,200,0,50,0.1500,1,0,0");
  });
});


describe("report speed availability", () => {
  it("discloses omitted long-window speed metrics without showing zero speed charts", async () => {
    useReportsMock.mockReturnValue(asUseReportsResult({ data: { ...EMPTY_REPORT, speedMetricsAvailable: false, speedMetricsMaxDays: 7 }, isLoading: false, refetch: vi.fn() }));
    useReportsOptionsMock.mockReturnValue({ data: { models: [], useragents: [] }, refetch: vi.fn() } as unknown as ReturnType<typeof useReportsOptions>);
    renderWithProviders(<ReportsPage />);
    expect(await screen.findByText(/Speed metrics are available for date ranges of 7 days or less/)).toBeInTheDocument();
    expect(screen.queryByText("Time to First Token")).not.toBeInTheDocument();
    expect(screen.queryByText("Tokens per Second")).not.toBeInTheDocument();
    expect(screen.queryByText("Queue Wait")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh" })).toBeInTheDocument();
    expect(screen.getByText("Total Cost")).toBeInTheDocument();
  });
});
