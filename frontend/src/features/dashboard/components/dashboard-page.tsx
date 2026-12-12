import { Fragment, useCallback, useEffect, useMemo, useReducer, useState } from "react";
import { ReadSnapshotStatus } from "@/components/read-snapshot-status";
import { isSnapshotWarming } from "@/schemas/read-snapshot";
import { Trans, useTranslation } from "react-i18next";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { Columns3, RefreshCw, RotateCcw } from "lucide-react";

import { AlertMessage } from "@/components/alert-message";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuCheckboxItem,
  DropdownMenuContent,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { SpinnerBlock } from "@/components/ui/spinner";
import { useDialogState } from "@/hooks/use-dialog-state";
import { useAccountMutations } from "@/features/accounts/hooks/use-accounts";
import { ResetCreditConfirmDialog } from "@/features/accounts/components/reset-credit-confirm-dialog";
import { AccountCards } from "@/features/dashboard/components/account-cards";
import { AccountList } from "@/features/dashboard/components/account-list";
import { AccountScrollArea } from "@/features/dashboard/components/account-scroll-area";
import { AccountSummaryLine } from "@/features/dashboard/components/account-summary-line";
import { AccountViewModeToggle } from "@/features/dashboard/components/account-view-mode-toggle";
import { DashboardSkeleton } from "@/features/dashboard/components/dashboard-skeleton";
import { ConversationsView } from "@/features/dashboard/components/conversations-view";
import { ConversationTimeframeSelect } from "@/features/dashboard/components/filters/conversation-timeframe-select";
import { DashboardViewSelector } from "@/features/dashboard/components/filters/dashboard-view-selector";
import { OverviewTimeframeSelect } from "@/features/dashboard/components/filters/overview-timeframe-select";
import { RequestFilters } from "@/features/dashboard/components/filters/request-filters";
import { RecentRequestsTable } from "@/features/dashboard/components/recent-requests-table";
import { RequestActivityHeatmap } from "@/features/dashboard/components/request-activity-heatmap";
import { StatsGrid } from "@/features/dashboard/components/stats-grid";
import { UsageDonuts } from "@/features/dashboard/components/usage-donuts";
import { WeeklyCreditsPaceCard } from "@/features/dashboard/components/weekly-credits-pace-card";
import { useAuthStore, usePermission } from "@/features/auth/hooks/use-auth";
import {
  useDashboard,
  useDashboardProjections,
  useDashboardRequestActivity,
} from "@/features/dashboard/hooks/use-dashboard";
import { useConversations } from "@/features/dashboard/hooks/use-conversations";
import { useRequestLogTablePreferences } from "@/features/dashboard/hooks/use-request-log-table-preferences";
import { useRequestLogs } from "@/features/dashboard/hooks/use-request-logs";
import { REQUEST_LOG_COLUMN_OPTIONS } from "@/features/dashboard/request-log-columns";
import { buildUpstreamOptions } from "@/features/dashboard/upstream-options";
import { buildDashboardView } from "@/features/dashboard/utils";
import {
  DEFAULT_OVERVIEW_TIMEFRAME,
  parseDashboardView,
  parseConversationTimeframe,
  parseOverviewTimeframe,
  type AccountSummary,
  type ConversationTimeframe,
  type OverviewTimeframe,
} from "@/features/dashboard/schemas";
import { useDashboardPreferencesStore } from "@/hooks/use-dashboard-preferences";
import { useThemeStore } from "@/hooks/use-theme";
import { REQUEST_STATUS_LABELS } from "@/utils/constants";
import { getErrorMessageOrNull } from "@/utils/errors";
import { formatModelLabel, formatCurrency, formatSlug } from "@/utils/formatters";
import { usePrivacyStore } from "@/hooks/use-privacy";
import { cn } from "@/lib/utils";
import { getBrowserReportsTimeZone } from "@/features/reports/date";
import {
  getTimeZoneDateKey,
  msUntilNextTimeZoneDay,
} from "@/features/dashboard/components/request-activity-heatmap-utils";

const MODEL_OPTION_DELIMITER = ":::";

type RetainedDashboardLoadError = {
  timeframe: OverviewTimeframe;
  message: string;
};

export function DashboardPage() {
  const { t, i18n } = useTranslation();
  const {
    visibleColumns,
    columnWidths,
    toggleColumn,
    setColumnWidth,
    restoreDefaultLayout,
  } = useRequestLogTablePreferences();
  const resolvedLanguage = i18n.resolvedLanguage;
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const queryClient = useQueryClient();
  const isDark = useThemeStore((s) => s.theme === "dark");
  const showAccountBurnrate = useDashboardPreferencesStore((s) => s.accountBurnrateEnabled);
  const accountViewMode = useDashboardPreferencesStore((s) => s.accountViewMode);
  const fullscreenAccounts = searchParams.get("accountsFullscreen") === "1";
  const accountListSort = useDashboardPreferencesStore((s) => s.accountListSort);
  const dashboardDisplayMode = useDashboardPreferencesStore((s) => s.dashboardDisplayMode);
  const setAccountViewMode = useDashboardPreferencesStore((s) => s.setAccountViewMode);
  const setAccountListSort = useDashboardPreferencesStore((s) => s.setAccountListSort);
  // Each surface follows the permission its backend route demands, not the
  // coarse `write` alias: conversations and archives need `conversations:read`,
  // account actions `accounts:write`, the API-key filter `api_keys:read`.
  const canWriteAccounts = usePermission("accounts:write");
  const canReadApiKeys = usePermission("api_keys:read");
  const initialized = useAuthStore((state) => state.initialized);
  const hasConversationsRead = usePermission("conversations:read");
  const canReadConversations = initialized && hasConversationsRead;
  const overviewTimeframe = useMemo(
    () => parseOverviewTimeframe(searchParams.get("overviewTimeframe")),
    [searchParams],
  );
  const conversationTimeframe = useMemo(
    () => parseConversationTimeframe(searchParams.get("conversationTimeframe")),
    [searchParams],
  );
  const requestedDashboardView = useMemo(
    () => parseDashboardView(searchParams.get("view")),
    [searchParams],
  );
  const dashboardView = canReadConversations ? requestedDashboardView : "request-logs";
  useEffect(() => {
    if (!initialized || canReadConversations || searchParams.get("view") !== "conversations") {
      return;
    }
    const next = new URLSearchParams(searchParams);
    next.delete("view");
    setSearchParams(next, { replace: true });
  }, [initialized, canReadConversations, searchParams, setSearchParams]);
  // Conversation stats must follow the timeframe restored for the active
  // view, including when that state came from a bookmarked URL.
  const dashboardTimeframe =
    dashboardView === "conversations" ? conversationTimeframe : overviewTimeframe;
  const dashboardQuery = useDashboard(dashboardTimeframe);
  const requestActivityTimeZone = getBrowserReportsTimeZone() ?? "UTC";
  const requestActivityQuery = useDashboardRequestActivity(
    !fullscreenAccounts && dashboardDisplayMode === "requestHeatmap",
    requestActivityTimeZone,
  );
  const [, triggerRequestActivityDayRollover] = useReducer((tick: number) => tick + 1, 0);
  const requestActivityDate = getTimeZoneDateKey(new Date(), requestActivityTimeZone);

  useEffect(() => {
    if (fullscreenAccounts || dashboardDisplayMode !== "requestHeatmap") {
      return;
    }
    let timeoutId: number | undefined;
    const scheduleNextDayCheck = () => {
      const delayMs = msUntilNextTimeZoneDay(new Date(), requestActivityTimeZone);
      timeoutId = window.setTimeout(() => {
        triggerRequestActivityDayRollover();
        scheduleNextDayCheck();
      }, delayMs);
    };
    scheduleNextDayCheck();
    return () => {
      if (timeoutId !== undefined) {
        window.clearTimeout(timeoutId);
      }
    };
  }, [fullscreenAccounts, dashboardDisplayMode, requestActivityTimeZone]);
  const [retainedDashboardLoadError, setRetainedDashboardLoadError] =
    useState<RetainedDashboardLoadError | null>(null);
  const [overviewRetryTimeframe, setOverviewRetryTimeframe] =
    useState<OverviewTimeframe | null>(null);
  const projectionsQuery = useDashboardProjections();
  const conversationsState = useConversations({
    enabled: !fullscreenAccounts && canReadConversations && dashboardView === "conversations",
  });
  const { conversationsQuery } = conversationsState;
  // Read-only sessions never see the API-key filter control, so they must not
  // query with one either (URL-carried `apiKeyId` is dropped).
  const { filters, emptyStateFiltersApplied, logsQuery, optionsQuery, updateFilters } = useRequestLogs({
    enabled: !fullscreenAccounts && dashboardView === "request-logs",
    allowApiKeyFilters: canReadApiKeys,
  });
  const { resumeMutation, limitWarmupMutation } = useAccountMutations();
  type ResetCreditDialogTarget = { accountId: string; availableResetCredits: number };
  const resetCreditDialog = useDialogState<ResetCreditDialogTarget>();

  const activeListIsFetching = dashboardView === "request-logs"
    ? logsQuery.isFetching
    : conversationsQuery.isFetching;
  const isRefreshing =
    dashboardQuery.isFetching ||
    projectionsQuery.isFetching ||
    requestActivityQuery.isFetching ||
    activeListIsFetching;

  const handleRefresh = useCallback(() => {
    triggerRequestActivityDayRollover();
    void queryClient.invalidateQueries({ queryKey: ["dashboard"] });
  }, [queryClient]);

  const handleFullscreenChange = (fullscreen: boolean) => {
    setSearchParams((current) => {
      const next = new URLSearchParams(current);
      if (fullscreen) {
        next.set("accountsFullscreen", "1");
      } else {
        next.delete("accountsFullscreen");
      }
      return next;
    });
  };

  const handleOverviewTimeframeChange = useCallback(
    (timeframe: OverviewTimeframe) => {
      const next = new URLSearchParams(searchParams);
      if (timeframe === DEFAULT_OVERVIEW_TIMEFRAME) {
        next.delete("overviewTimeframe");
      } else {
        next.set("overviewTimeframe", timeframe);
      }
      setSearchParams(next);
    },
    [searchParams, setSearchParams],
  );

  const handleConversationTimeframeChange = useCallback(
    (timeframe: ConversationTimeframe) => {
      conversationsState.updateFilters({ timeframe, offset: 0 });
    },
    [conversationsState],
  );

  const handleDashboardViewChange = useCallback(
    (nextView: "request-logs" | "conversations") => {
      if (nextView === "conversations" && !canReadConversations) {
        return;
      }
      const next = new URLSearchParams(searchParams);
      if (nextView === "request-logs") {
        next.delete("view");
      } else {
        next.set("view", nextView);
      }
      setSearchParams(next);
    },
    [canReadConversations, searchParams, setSearchParams],
  );

  const handleAccountAction = useCallback(
    (account: AccountSummary, action: string) => {
      switch (action) {
        case "details":
          navigate(`/accounts?selected=${account.accountId}`);
          break;
        case "resume":
          if (canWriteAccounts) {
            void resumeMutation.mutateAsync(account.accountId);
          }
          break;
        case "reauth":
          navigate(`/accounts?selected=${account.accountId}`);
          break;
        case "warmup-toggle":
          if (canWriteAccounts) {
            void limitWarmupMutation.mutateAsync({
              accountId: account.accountId,
              enabled: !account.limitWarmupEnabled,
            });
          }
          break;
        case "reset-credit":
          resetCreditDialog.show({
            accountId: account.accountId,
            availableResetCredits: account.availableResetCredits ?? 0,
          });
          break;
      }
    },
    [canWriteAccounts, limitWarmupMutation, navigate, resetCreditDialog, resumeMutation],
  );

  const handleConversationClick = useCallback(
    (conversationId: string) => {
      updateFilters({ conversationId, offset: 0 });
    },
    [updateFilters],
  );

  const handleConversationDismiss = useCallback(() => {
    updateFilters({ conversationId: null, offset: 0 });
  }, [updateFilters]);

  const overview = dashboardQuery.data;
  const logPage = logsQuery.data;

  const view = useMemo(() => {
    void resolvedLanguage;
    if (!overview) {
      return null;
    }
    return buildDashboardView(
      overview,
      logPage?.requests ?? [],
      {
        isDark,
        showAccountBurnrate,
      },
      projectionsQuery.data,
    );
  }, [overview, logPage, isDark, showAccountBurnrate, projectionsQuery.data, resolvedLanguage]);

  const accountOptions = useMemo(() => {
    const entries = new Map<string, { label: string; isEmail: boolean }>();
    for (const account of overview?.accounts ?? []) {
      const raw = account.displayName || account.email || account.accountId;
      const isEmail = !!account.email && raw === account.email;
      entries.set(account.accountId, { label: raw, isEmail });
    }
    return (optionsQuery.data?.accountIds ?? []).map((accountId) => {
      const entry = entries.get(accountId);
      return {
        value: accountId,
        label: entry?.label ?? accountId,
        isEmail: entry?.isEmail ?? false,
      };
    });
  }, [optionsQuery.data?.accountIds, overview?.accounts]);

  const apiKeyOptions = useMemo(
    () =>
      (optionsQuery.data?.apiKeys ?? []).map((option) => ({
        value: option.id,
        label: option.keyPrefix ? `${option.name} · ${option.keyPrefix}` : option.name,
      })),
    [optionsQuery.data?.apiKeys],
  );

  const modelOptions = useMemo(
    () =>
      (optionsQuery.data?.modelOptions ?? []).map((option) => ({
        value: `${option.model}${MODEL_OPTION_DELIMITER}${option.reasoningEffort ?? ""}`,
        label: formatModelLabel(option.model, option.reasoningEffort),
      })),
    [optionsQuery.data?.modelOptions],
  );

  const upstreamOptions = useMemo(
    () => buildUpstreamOptions(optionsQuery.data?.upstreams ?? [], t),
    [optionsQuery.data?.upstreams, t],
  );
  const modelSourceLabels = useMemo(
    () => new Map(upstreamOptions.map((option) => [option.value, option.label])),
    [upstreamOptions],
  );

  const blurred = usePrivacyStore((s) => s.blurred);

  const conversationSummary = useMemo(() => {
    const conv = logPage?.conversation;
    if (!conv || !filters.conversationId) {
      return null;
    }
    const cost = formatCurrency(conv.aggregatedCostUsd);
    const count = conv.requestCount;
    const suffixParts: string[] = [];

    if (filters.timeframe !== "all") {
      suffixParts.push(filters.timeframe);
    }
    if (filters.statuses.length > 0) {
      const labels = filters.statuses.map(
        (s) => t(`dashboard.requestStatus.${s}`, { defaultValue: REQUEST_STATUS_LABELS[s] ?? s }),
      );
      suffixParts.push(labels.join(", "));
    }
    if (filters.modelOptions.length > 0) {
      const labels = filters.modelOptions.map((raw) => {
        const decoded = modelOptions.find((o) => o.value === raw);
        if (decoded) return decoded.label;
        // Decode from the filter value itself when options are stale/missing
        const [model, ...rest] = raw.split(MODEL_OPTION_DELIMITER);
        const effort = rest.join(MODEL_OPTION_DELIMITER);
        return formatModelLabel(model, effort || null);
      });
      suffixParts.push(labels.join(", "));
    }
    if (filters.accountIds.length > 0) {
      const labels = filters.accountIds.map((id) => {
        const opt = accountOptions.find((o) => o.value === id);
        if (!opt) return t("dashboard.filters.accounts"); // safe fallback: localized label
        const raw = opt.label;
        if (blurred && opt.isEmail) {
          return id.slice(0, 8);
        }
        return raw;
      });
      suffixParts.push(labels.join(", "));
    }
    if (filters.apiKeyIds.length > 0) {
      const labels = filters.apiKeyIds.map((id) => {
        const opt = apiKeyOptions.find((o) => o.value === id);
        return opt?.label ?? t("dashboard.filters.apiKeys"); // safe fallback
      });
      suffixParts.push(labels.join(", "));
    }
    if (filters.upstreams.length > 0) {
      // Fall back to the stable id when the options have not loaded or no longer list it.
      const labels = filters.upstreams.map((id) => upstreamOptions.find((o) => o.value === id)?.label ?? id);
      suffixParts.push(labels.join(", "));
    }
    if (filters.search) {
      suffixParts.push(`"${filters.search}"`);
    }

    const codeClass = "rounded bg-muted px-1 py-0.5 text-xs font-mono";

    if (suffixParts.length > 0) {
      return (
        <Trans
          i18nKey="dashboard.conversation.summaryWithFilters"
          values={{ id: filters.conversationId, count, cost }}
          components={[
            <code key="id" className={codeClass} />,
            <code key="count" className={codeClass} />,
            <code key="cost" className={codeClass} />,
            // Pass filter text as React text children in a component slot so
            // operator-named sources like "{{cost}}" or "<0>...</0>" stay literal.
            <Fragment key="filters">{suffixParts.join(", ")}</Fragment>,
          ]}
        />
      );
    }
    return (
      <Trans
        i18nKey="dashboard.conversation.summary"
        values={{ id: filters.conversationId, count, cost }}
        components={[
          <code key="id" className={codeClass} />,
          <code key="count" className={codeClass} />,
          <code key="cost" className={codeClass} />,
        ]}
      />
    );
  }, [logPage?.conversation, filters, t, accountOptions, apiKeyOptions, modelOptions, upstreamOptions, blurred]);

  const statusOptions = useMemo(
    () =>
      (optionsQuery.data?.statuses ?? []).map((status) => ({
        value: status,
        label: t(`dashboard.requestStatus.${status}`, { defaultValue: REQUEST_STATUS_LABELS[status] ?? formatSlug(status) }),
      })),
    [optionsQuery.data?.statuses, t],
  );

  const dashboardLoadError = isSnapshotWarming(dashboardQuery.error) ? null : getErrorMessageOrNull(dashboardQuery.error);
  if (
    retainedDashboardLoadError !== null &&
    (overview || retainedDashboardLoadError.timeframe !== dashboardTimeframe)
  ) {
    setRetainedDashboardLoadError(null);
  } else if (
    !overview &&
    dashboardLoadError !== null &&
    (retainedDashboardLoadError === null ||
      retainedDashboardLoadError.message !== dashboardLoadError)
  ) {
    setRetainedDashboardLoadError({
      timeframe: dashboardTimeframe,
      message: dashboardLoadError,
    });
  }
  const displayedDashboardLoadError =
    dashboardLoadError ??
    (retainedDashboardLoadError?.timeframe === dashboardTimeframe
      ? retainedDashboardLoadError.message
      : null);
  const overviewRetryBusy =
    dashboardQuery.isFetching || overviewRetryTimeframe === dashboardTimeframe;
  const errorMessage =
    (overview ? dashboardLoadError : null) ||
    (!fullscreenAccounts && dashboardView === "request-logs" && optionsQuery.error instanceof Error && optionsQuery.error.message) ||
    null;

  return (
    <div className={fullscreenAccounts ? "flex min-h-0 flex-1 flex-col gap-4" : "animate-fade-in-up space-y-8"}>
      {/* Page header */}
      <div className={cn("flex-wrap items-start justify-between gap-3", fullscreenAccounts && view ? "hidden" : "flex shrink-0")}>
        <div>
          <h1 className="text-2xl font-semibold tracking-tight">{t("dashboard.page.title")}</h1>
          <p className="mt-1 text-sm text-muted-foreground">
            {t("dashboard.page.subtitle")}
          </p>
        </div>
        <div className="flex items-center gap-2">
          {fullscreenAccounts && !view ? (
            <AccountViewModeToggle
              value={accountViewMode}
              onChange={setAccountViewMode}
              fullscreen={fullscreenAccounts}
              onFullscreenChange={handleFullscreenChange}
            />
          ) : null}
          {dashboardView === "request-logs" ? (
            <OverviewTimeframeSelect
              value={overviewTimeframe}
              onChange={handleOverviewTimeframeChange}
            />
          ) : null}
          {dashboardView === "conversations" ? (
            <ConversationTimeframeSelect
              value={conversationTimeframe}
              onChange={handleConversationTimeframeChange}
            />
          ) : null}
          <button
            type="button"
            onClick={handleRefresh}
            disabled={isRefreshing}
            className="inline-flex h-8 w-8 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent hover:text-accent-foreground disabled:pointer-events-none disabled:opacity-50"
            aria-label={t("dashboard.page.refresh")}
            title={t("dashboard.page.refresh")}
          >
            <RefreshCw className={`h-4 w-4${isRefreshing ? " animate-spin" : ""}`} aria-hidden="true" />
          </button>
        </div>
      </div>

      {errorMessage ? <AlertMessage variant="error">{errorMessage}</AlertMessage> : null}

      {(dashboardQuery.isPending || dashboardQuery.isFetching || isSnapshotWarming(dashboardQuery.error)) &&
      !view &&
      displayedDashboardLoadError === null ? (
        <DashboardSkeleton />
      ) : !view ? (
        <div className="space-y-3 rounded-xl border bg-card p-4">
          <div role="alert">
            <AlertMessage variant="error">{displayedDashboardLoadError ?? "Request failed"}</AlertMessage>
          </div>
          <Button
            type="button"
            variant="outline"
            size="sm"
            aria-busy={overviewRetryBusy}
            disabled={overviewRetryBusy}
            onClick={() => {
              const retryTimeframe = dashboardTimeframe;
              setRetainedDashboardLoadError({
                timeframe: retryTimeframe,
                message: displayedDashboardLoadError ?? "Request failed",
              });
              setOverviewRetryTimeframe(retryTimeframe);
              void dashboardQuery.refetch().finally(() => {
                setOverviewRetryTimeframe((current) =>
                  current === retryTimeframe ? null : current,
                );
              });
            }}
          >
            {t("common.actions.retry")}
          </Button>
        </div>
      ) : (
        <>
          {!fullscreenAccounts ? (
            <>
              <StatsGrid stats={view.stats} />

              {view.weeklyCreditPace || dashboardDisplayMode === "requestHeatmap" ? (
                <div className="grid gap-4 xl:grid-cols-[minmax(0,2fr)_minmax(18rem,1fr)]">
                  <UsageDonuts
                    primaryItems={view.primaryUsageItems}
                    secondaryItems={view.secondaryUsageItems}
                    primaryTotal={overview?.summary.primaryWindow.capacityCredits ?? 0}
                    secondaryTotal={overview?.summary.secondaryWindow?.capacityCredits ?? 0}
                    primaryCenterValue={view.primaryTotal}
                    secondaryCenterValue={view.secondaryTotal}
                    safeLinePrimary={view.safeLinePrimary}
                    safeLineSecondary={view.safeLineSecondary}
                  />
                  {dashboardDisplayMode === "requestHeatmap" ? (
                    <RequestActivityHeatmap
                      days={requestActivityQuery.data?.days}
                      timeZone={requestActivityTimeZone}
                      currentDate={requestActivityDate}
                      error={requestActivityQuery.error}
                      isLoading={requestActivityQuery.isPending || requestActivityQuery.isFetching}
                    />
                  ) : (
                    <WeeklyCreditsPaceCard pace={view.weeklyCreditPace} />
                  )}
                </div>
              ) : (
                <UsageDonuts
                  primaryItems={view.primaryUsageItems}
                  secondaryItems={view.secondaryUsageItems}
                  primaryTotal={overview?.summary.primaryWindow.capacityCredits ?? 0}
                  secondaryTotal={overview?.summary.secondaryWindow?.capacityCredits ?? 0}
                  primaryCenterValue={view.primaryTotal}
                  secondaryCenterValue={view.secondaryTotal}
                  safeLinePrimary={view.safeLinePrimary}
                  safeLineSecondary={view.safeLineSecondary}
                />
              )}
            </>
          ) : null}
          <ReadSnapshotStatus snapshot={overview?.snapshot} warming={isSnapshotWarming(dashboardQuery.error)} />

          <section aria-label={t("accounts.page.title")} className={fullscreenAccounts ? "flex min-h-0 flex-1 flex-col" : "space-y-4"}>
            <div className={cn(
              "flex shrink-0 flex-wrap items-center gap-3",
              fullscreenAccounts && "py-6",
            )}>
              <div className="flex min-w-0 flex-wrap items-center gap-3">
                <h2 className="text-[13px] font-medium uppercase tracking-wider text-muted-foreground">{t("accounts.page.title")}</h2>
                <AccountSummaryLine accounts={overview?.accounts ?? []} />
              </div>
              <div className="h-px min-w-8 flex-1 bg-border" />
              <AccountViewModeToggle
                value={accountViewMode}
                onChange={setAccountViewMode}
                fullscreen={fullscreenAccounts}
                onFullscreenChange={handleFullscreenChange}
              />
            </div>
            <AccountScrollArea
              fullscreen={fullscreenAccounts}
              bordered={accountViewMode === "list" && (overview?.accounts.length ?? 0) > 0}
            >
              {accountViewMode !== "cards" ? (
                <AccountList
                  compact={accountViewMode === "compact"}
                  expanded={fullscreenAccounts}
                  accounts={overview?.accounts ?? []}
                  readOnly={!canWriteAccounts}
                  sort={accountListSort}
                  onSortChange={setAccountListSort}
                  onAction={handleAccountAction}
                />
              ) : (
                <AccountCards accounts={overview?.accounts ?? []} expanded={fullscreenAccounts} readOnly={!canWriteAccounts} onAction={handleAccountAction} />
              )}
            </AccountScrollArea>
          </section>

          {!fullscreenAccounts ? (
            <section className="space-y-4">
              <div className="flex flex-wrap items-center gap-3">
                <DashboardViewSelector
                  value={dashboardView}
                  onChange={handleDashboardViewChange}
                  showConversations={canReadConversations}
                />
                <div className="h-px min-w-8 flex-1 bg-border" />
                {dashboardView === "request-logs" ? (
                  <>
                    <DropdownMenu>
                      <DropdownMenuTrigger asChild>
                        <Button type="button" variant="outline" size="sm">
                          <Columns3 className="mr-2 h-4 w-4" />
                          {t("dashboard.requests.columnLayout.columns", {
                            count: visibleColumns.length,
                          })}
                        </Button>
                      </DropdownMenuTrigger>
                      <DropdownMenuContent align="end" className="w-52">
                        <DropdownMenuLabel>
                          {t("dashboard.requests.columnLayout.visibleColumns")}
                        </DropdownMenuLabel>
                        <DropdownMenuSeparator />
                        {REQUEST_LOG_COLUMN_OPTIONS.map((column) => {
                          const isVisible = visibleColumns.includes(column.id);
                          return (
                            <DropdownMenuCheckboxItem
                              key={column.id}
                              checked={isVisible}
                              disabled={isVisible && visibleColumns.length === 1}
                              onCheckedChange={() => toggleColumn(column.id)}
                              onSelect={(event) => event.preventDefault()}
                            >
                              {t(column.translationKey)}
                            </DropdownMenuCheckboxItem>
                          );
                        })}
                      </DropdownMenuContent>
                    </DropdownMenu>
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon"
                      aria-label={t("dashboard.requests.columnLayout.restoreDefault")}
                      title={t("dashboard.requests.columnLayout.restoreDefault")}
                      onClick={restoreDefaultLayout}
                    >
                      <RotateCcw className="h-4 w-4" />
                    </Button>
                  </>
                ) : null}
              </div>
              {canReadConversations && dashboardView === "conversations" ? (
                <ConversationsView state={conversationsState} accounts={overview?.accounts ?? []} />
              ) : (
                <>
                  {logsQuery.error ? (
                    <div className="space-y-3 rounded-xl border bg-card p-4">
                      <div role="alert">
                        <AlertMessage variant="error">{logsQuery.error.message}</AlertMessage>
                      </div>
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        onClick={() => {
                          void logsQuery.refetch();
                        }}
                        disabled={logsQuery.isFetching}
                      >
                        {t("common.actions.retry")}
                      </Button>
                    </div>
                  ) : null}
                  {logsQuery.isPending && !logPage ? (
                    <div className="rounded-xl border bg-card py-8">
                      <SpinnerBlock />
                    </div>
                  ) : logPage ? (
                    <>
                      <RequestFilters
                        filters={filters}
                        accountOptions={accountOptions}
                        apiKeyOptions={apiKeyOptions}
                        modelOptions={modelOptions}
                        statusOptions={statusOptions}
                        upstreamOptions={upstreamOptions}
                        showApiKeyFilter={canReadApiKeys}
                        onSearchChange={(search) => updateFilters({ search, offset: 0 })}
                        onTimeframeChange={(timeframe) => updateFilters({ timeframe, offset: 0 })}
                        onAccountChange={(accountIds) => updateFilters({ accountIds, offset: 0 })}
                        onApiKeyChange={(apiKeyIds) => updateFilters({ apiKeyIds, offset: 0 })}
                        onModelChange={(modelOptionsSelected) =>
                          updateFilters({ modelOptions: modelOptionsSelected, offset: 0 })
                        }
                        onStatusChange={(statuses) => updateFilters({ statuses, offset: 0 })}
                        onUpstreamChange={(upstreams) => updateFilters({ upstreams, offset: 0 })}
                        onConversationDismiss={handleConversationDismiss}
                        onReset={() =>
                          updateFilters({
                            search: "",
                            timeframe: "all",
                            accountIds: [],
                            apiKeyIds: [],
                            modelOptions: [],
                            statuses: [],
                            upstreams: [],
                            conversationId: null,
                            offset: 0,
                          })
                        }
                      />
                      {conversationSummary ? (
                        <div className="rounded-xl border bg-card p-4">
                          <p className="text-sm text-muted-foreground">{conversationSummary}</p>
                        </div>
                      ) : null}
                      <div className="transition-opacity duration-200">
                        <RecentRequestsTable
                          requests={view.requestLogs}
                          accounts={overview?.accounts ?? []}
                          modelSourceLabels={modelSourceLabels}
                          total={logPage.total}
                          visibleColumns={visibleColumns}
                          columnWidths={columnWidths}
                          onColumnWidthChange={setColumnWidth}
                          limit={filters.limit}
                          offset={filters.offset}
                          hasMore={logPage.hasMore}
                          filtersApplied={emptyStateFiltersApplied}
                          onLimitChange={(limit) => updateFilters({ limit, offset: 0 })}
                          onOffsetChange={(offset) => updateFilters({ offset })}
                          onConversationClick={handleConversationClick}
                        />
                      </div>
                    </>
                  ) : null}
                </>
              )}
            </section>
          ) : null}
        </>
      )}

      {resetCreditDialog.data ? (
        <ResetCreditConfirmDialog
          open={resetCreditDialog.open}
          accountId={resetCreditDialog.data.accountId}
          summaryAvailableCount={resetCreditDialog.data.availableResetCredits}
          onOpenChange={resetCreditDialog.onOpenChange}
        />
      ) : null}

    </div>
  );
}
