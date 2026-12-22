import { ArrowDown, ArrowUp, ArrowUpDown, Clock, ExternalLink, List, Play, RotateCcw, Zap } from "lucide-react";
import { useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";

import { EmptyState } from "@/components/empty-state";
import { StatusBadge } from "@/components/status-badge";
import { Button } from "@/components/ui/button";
import { UsageQuotaBar } from "@/components/usage-quota-bar";
import type { AccountAction } from "@/features/dashboard/components/account-card";
import {
  accountSubscriptionCredits,
  formatCreditValue,
  formatPurchasedCredits,
} from "@/features/dashboard/account-credit-display";
import type { AccountSummary } from "@/features/dashboard/schemas";
import { useDateDisplayFormatStore } from "@/hooks/use-date-format";
import { usePrivacyStore } from "@/hooks/use-privacy";
import { useSmoothPercent } from "@/hooks/use-smooth-percent";
import { cn } from "@/lib/utils";
import { formatCompactAccountId } from "@/utils/account-identifiers";
import { getAccountDisplayStatus, normalizeStatus, quotaBarColor, quotaBarTrack } from "@/utils/account-status";
import {
  formatDateTimeInline,
  formatPercentNullable,
  formatQuotaResetLabel,
  formatSingleUnitRemaining,
  formatSlug,
} from "@/utils/formatters";

const ACCOUNT_LIST_VISIBLE_ROWS = 8;
const ACCOUNT_LIST_ROW_HEIGHT_REM = 4.5;
const ACCOUNT_LIST_COLUMNS = "minmax(13rem,1.3fr) 7.75rem 5rem minmax(14rem,1.2fr) 7.5rem 7.5rem minmax(8rem,0.8fr) 8rem";
const ACCOUNT_COMPACT_COLUMNS = "minmax(8rem,1fr) 7.75rem 4rem 11.5rem";

type AccountListProps = {
  accounts: AccountSummary[];
  expanded?: boolean;
  compact?: boolean;
  readOnly?: boolean;
  sort?: AccountListSort;
  onSortChange?: (sort: AccountListSort) => void;
  onAction?: (account: AccountSummary, action: AccountAction) => void;
};

export type AccountListSortKey = "account" | "status" | "plan" | "quota" | "subscriptionCredits" | "purchasedCredits" | "warmup";
export type SortDirection = "asc" | "desc";
export type AccountListSort = {
  key: AccountListSortKey;
  direction: SortDirection;
} | null;

const SORTABLE_HEADERS: Array<{ key: AccountListSortKey; label: string }> = [
  { key: "account", label: "Account" },
  { key: "status", label: "Status" },
  { key: "plan", label: "Plan" },
  { key: "quota", label: "Quota" },
  { key: "subscriptionCredits", label: "Subscription" },
  { key: "purchasedCredits", label: "Purchased" },
  { key: "warmup", label: "Warm-up" },
];

const SORTABLE_HEADER_KEY: Record<AccountListSortKey, string> = {
  account: "dashboard.accountList.headers.account",
  status: "dashboard.accountList.headers.status",
  plan: "dashboard.accountList.headers.plan",
  quota: "dashboard.accountList.headers.quota",
  subscriptionCredits: "dashboard.accountList.headers.subscriptionCredits",
  purchasedCredits: "dashboard.accountList.headers.purchasedCredits",
  warmup: "dashboard.accountList.headers.warmup",
};

const COMPACT_HEADERS = SORTABLE_HEADERS.filter(({ key }) =>
  key === "account" || key === "status" || key === "plan" || key === "quota",
);

function formatWarmupWindow(window: string): string {
  return window === "primary" || window === "primary_idle" ? "5h" : "weekly";
}

function quotaLabel(label: string, percent: number | null, resetAt: string | null | undefined, cap?: number | null) {
  return {
    label,
    percent,
    cap,
    percentLabel: formatPercentNullable(percent, 1),
    resetLabel: formatQuotaResetLabel(resetAt ?? null),
  };
}

function accountQuotaLabels(account: AccountSummary) {
  const weeklyOnly = account.windowMinutesPrimary == null && account.windowMinutesSecondary != null;
  const monthlyOnly =
    account.windowMinutesMonthly != null &&
    account.windowMinutesPrimary == null &&
    account.windowMinutesSecondary == null;

  if (monthlyOnly) {
    return [
      quotaLabel("Monthly", account.usage?.monthlyRemainingPercent ?? null, account.resetAtMonthly),
    ];
  }

  if (weeklyOnly) {
    return [
      quotaLabel("Weekly", account.usage?.secondaryRemainingPercent ?? null, account.resetAtSecondary),
    ];
  }

  return [
    quotaLabel("5h", account.usage?.primaryRemainingPercent ?? null, account.resetAtPrimary),
    quotaLabel("Weekly", account.usage?.secondaryRemainingPercent ?? null, account.resetAtSecondary),
  ];
}

function localizedQuotaLabel(label: string, t: ReturnType<typeof useTranslation>["t"]): string {
  switch (label) {
    case "Monthly":
      return t("dashboard.quotaLabels.monthly");
    case "Weekly":
      return t("dashboard.quotaLabels.weekly");
    default:
      return label;
  }
}

function accountTitle(account: AccountSummary): string {
  return account.displayName || account.email || account.accountId;
}

function compareText(a: string, b: string): number {
  return a.localeCompare(b, undefined, { sensitivity: "base", numeric: true });
}

function accountQuotaSortValue(account: AccountSummary): number | null {
  const values = accountQuotaLabels(account)
    .map((quota) => quota.percent)
    .filter((percent): percent is number => percent !== null);
  if (values.length === 0) {
    return null;
  }
  return Math.min(...values);
}

function accountPurchasedCreditsSortValue(account: AccountSummary): number | null {
  return account.creditsUnlimited ? Number.POSITIVE_INFINITY : (account.creditsBalance ?? null);
}

function compareNullableNumber(a: number | null, b: number | null, direction: SortDirection): number {
  if (a === null || b === null) {
    if (a === b) {
      return 0;
    }
    return a === null ? 1 : -1;
  }
  if (a === b) {
    return 0;
  }
  const result = a - b;
  return direction === "asc" ? result : -result;
}

function accountWarmupSortValue(account: AccountSummary): string {
  const enabledPrefix = account.limitWarmupEnabled ? "0" : "1";
  const attemptedAt = account.limitWarmup?.completedAt ?? account.limitWarmup?.attemptedAt ?? "";
  return `${enabledPrefix}|${attemptedAt}|${account.accountId}`;
}

function compareAccountsBySort(a: AccountSummary, b: AccountSummary, sort: AccountListSort): number {
  if (!sort) {
    return 0;
  }

  let result = 0;
  switch (sort.key) {
    case "account":
      result = compareText(accountTitle(a), accountTitle(b));
      break;
    case "status":
      result = compareText(
        getAccountDisplayStatus(a.status, a.usageLimitState),
        getAccountDisplayStatus(b.status, b.usageLimitState),
      );
      break;
    case "plan":
      result = compareText(formatSlug(a.planType), formatSlug(b.planType));
      break;
    case "quota":
      result = compareNullableNumber(accountQuotaSortValue(a), accountQuotaSortValue(b), sort.direction);
      break;
    case "subscriptionCredits":
      result = compareNullableNumber(accountSubscriptionCredits(a), accountSubscriptionCredits(b), sort.direction);
      break;
    case "purchasedCredits":
      result = compareNullableNumber(accountPurchasedCreditsSortValue(a), accountPurchasedCreditsSortValue(b), sort.direction);
      break;
    case "warmup":
      result = compareText(accountWarmupSortValue(a), accountWarmupSortValue(b));
      break;
  }

  if (result === 0) {
    result = compareText(accountTitle(a), accountTitle(b));
    return sort.direction === "asc" ? result : -result;
  }
  if (sort.key === "quota" || sort.key === "subscriptionCredits" || sort.key === "purchasedCredits") {
    return result;
  }
  return sort.direction === "asc" ? result : -result;
}

function SortHeader({
  label,
  sortKey,
  activeSort,
  onSort,
}: {
  label: string;
  sortKey: AccountListSortKey;
  activeSort: AccountListSort;
  onSort: (key: AccountListSortKey) => void;
}) {
  const { t } = useTranslation();
  const active = activeSort?.key === sortKey;
  const Icon = active ? (activeSort.direction === "asc" ? ArrowUp : ArrowDown) : ArrowUpDown;
  const sortLabel = active
    ? t("dashboard.accountList.sortedAria", {
        label,
        direction: activeSort.direction === "asc" ? t("dashboard.accountList.ascending") : t("dashboard.accountList.descending"),
      })
    : label;
  return (
    <button
      type="button"
      className={cn(
        "inline-flex min-w-0 items-center gap-1 text-left uppercase tracking-wider transition-colors hover:text-foreground",
        active ? "text-foreground" : "text-muted-foreground",
      )}
      aria-label={sortLabel}
      onClick={() => onSort(sortKey)}
    >
      <span className="truncate">{label}</span>
      <Icon className="h-3 w-3 shrink-0" aria-hidden="true" />
    </button>
  );
}

function AccountQuotaCells({ account, compact = false }: { account: AccountSummary; compact?: boolean }) {
  const { t } = useTranslation();
  const primaryState = useSmoothPercent(account.usage?.primaryRemainingPercent ?? null);
  const secondaryState = useSmoothPercent(account.usage?.secondaryRemainingPercent ?? null);
  const monthlyState = useSmoothPercent(account.usage?.monthlyRemainingPercent ?? null);
  const hasPrimaryWindow = account.windowMinutesPrimary != null || primaryState.everKnown;
  const hasSecondaryWindow = account.windowMinutesSecondary != null || secondaryState.everKnown;
  const hasMonthlyWindow = account.windowMinutesMonthly != null || monthlyState.everKnown;
  const monthlyOnly = hasMonthlyWindow && !hasPrimaryWindow && !hasSecondaryWindow;
  const weeklyOnly = !hasPrimaryWindow && hasSecondaryWindow;
  const quotas = monthlyOnly
    ? [quotaLabel("Monthly", monthlyState.percent, account.resetAtMonthly, account.effectiveLimitMonthly)]
    : weeklyOnly
      ? [quotaLabel("Weekly", secondaryState.percent, account.resetAtSecondary, account.effectiveLimitSecondary)]
      : [
          quotaLabel("5h", primaryState.percent, account.resetAtPrimary, account.effectiveLimitPrimary),
          quotaLabel("Weekly", secondaryState.percent, account.resetAtSecondary, account.effectiveLimitSecondary),
        ];
  if (compact) {
    return (
      <div className="grid gap-1 whitespace-nowrap text-xs tabular-nums">
        {quotas.map((quota) => (
          <span key={quota.label}>
            <span className="text-muted-foreground">{localizedQuotaLabel(quota.label, t)} </span>
            <span className="font-medium">{quota.percentLabel}</span>
          </span>
        ))}
      </div>
    );
  }
  return (
    <div className="grid gap-1.5 text-xs">
      {quotas.map((quota) => (
        <div key={quota.label} className="grid grid-cols-[2.75rem_minmax(3rem,auto)_minmax(2.75rem,0.45fr)_minmax(0,1fr)] items-center gap-2">
          <span className="text-muted-foreground">{localizedQuotaLabel(quota.label, t)}</span>
          <span className="font-medium tabular-nums text-foreground">{quota.percentLabel}</span>
          <QuotaMeter label={localizedQuotaLabel(quota.label, t)} percent={quota.percent} cap={quota.cap} />
          <span className="inline-flex min-w-0 items-center gap-1 text-[11px] text-muted-foreground">
            <Clock className="h-3 w-3 shrink-0" aria-hidden="true" />
            <span className="truncate">{quota.resetLabel}</span>
          </span>
        </div>
      ))}
    </div>
  );
}

function QuotaMeter({ percent, cap, label }: { percent: number | null; cap?: number | null; label: string }) {
  if (cap != null) return <UsageQuotaBar percent={percent} cap={cap} testId="account-list-quota-meter" aria-label={label} />;
  const clamped = percent === null ? 0 : Math.max(0, Math.min(100, percent));
  return (
    <div
      className={cn("h-1.5 overflow-hidden rounded-full", quotaBarTrack(clamped))}
      aria-hidden="true"
      data-testid="account-list-quota-meter"
    >
      <div
        className={cn("h-full rounded-full transition-colors duration-500 ease-out", quotaBarColor(clamped))}
        style={{ width: `${clamped}%` }}
      />
    </div>
  );
}

export function AccountList({
  accounts,
  expanded = false,
  compact = false,
  readOnly = false,
  sort: controlledSort,
  onSortChange,
  onAction,
}: AccountListProps) {
  const { t } = useTranslation();
  const dateDisplayFormat = useDateDisplayFormatStore((state) => state.dateDisplayFormat);
  const blurred = usePrivacyStore((s) => s.blurred);
  const [uncontrolledSort, setUncontrolledSort] = useState<AccountListSort>(null);
  const selectedSort = controlledSort === undefined ? uncontrolledSort : controlledSort;
  const sort = compact && !COMPACT_HEADERS.some(({ key }) => key === selectedSort?.key)
    ? null
    : selectedSort;
  const sortedAccounts = useMemo(() => {
    if (!sort) {
      return accounts;
    }
    return accounts
      .map((account, index) => ({ account, index }))
      .sort((a, b) => compareAccountsBySort(a.account, b.account, sort) || a.index - b.index)
      .map((entry) => entry.account);
  }, [accounts, sort]);

  const handleSort = (key: AccountListSortKey) => {
    const nextSort: AccountListSort = sort?.key === key
      ? { key, direction: sort.direction === "asc" ? "desc" : "asc" }
      : { key, direction: "asc" };
    if (controlledSort === undefined) {
      setUncontrolledSort(nextSort);
    }
    onSortChange?.(nextSort);
  };

  if (accounts.length === 0) {
    return (
      <EmptyState
        icon={List}
        title={t("dashboard.accountList.emptyTitle")}
        description={t("dashboard.accountList.emptyDescription")}
        action={
          <Button asChild size="sm">
            <Link to="/accounts">{t("dashboard.accountList.emptyAction")}</Link>
          </Button>
        }
      />
    );
  }

  if (compact) {
    const midpoint = Math.ceil(sortedAccounts.length / 2);
    const columns = [sortedAccounts.slice(0, midpoint), sortedAccounts.slice(midpoint)]
      .filter((column) => column.length > 0);

    return (
      <div
        data-testid="dashboard-account-compact"
        className={expanded ? undefined : "overflow-x-auto"}
      >
        <div
          className={cn("grid min-w-[36rem] items-start gap-4 xl:grid-cols-2", !expanded && "max-h-[36rem] overflow-y-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden")}
        >
          {columns.map((column, columnIndex) => (
            <div key={columnIndex} className="min-w-0">
              <div
                className="sticky top-0 z-10 grid gap-3 rounded-t-lg border bg-card px-4 py-3 text-[11px] font-medium uppercase tracking-wider"
                style={{ gridTemplateColumns: ACCOUNT_COMPACT_COLUMNS }}
              >
                {COMPACT_HEADERS.map(({ key, label }) => (
                  <SortHeader
                    key={key}
                    label={t(SORTABLE_HEADER_KEY[key], { defaultValue: label })}
                    sortKey={key}
                    activeSort={sort}
                    onSort={handleSort}
                  />
                ))}
              </div>
              <div className="rounded-b-lg border-x border-b bg-card">
                {column.map((account) => (
                  <div
                    key={account.accountId}
                    data-testid="account-compact-row"
                    className="grid h-14 items-center gap-3 border-b px-4 text-xs last:border-b-0"
                    style={{ gridTemplateColumns: ACCOUNT_COMPACT_COLUMNS }}
                  >
                    <button
                      type="button"
                      className="min-w-0 text-left hover:underline"
                      onClick={() => onAction?.(account, "details")}
                    >
                      <span className={cn("block truncate font-medium", blurred && "privacy-blur")}>
                        {accountTitle(account)}
                      </span>
                      <span className="mt-1 block truncate text-[11px] text-muted-foreground">
                        {account.displayName && account.displayName !== account.email ? (
                          <>
                            <span className={blurred ? "privacy-blur" : undefined}>{account.email}</span>
                            {account.isEmailDuplicate ? ` | ${formatCompactAccountId(account.accountId)}` : ""}
                          </>
                        ) : (
                          t("dashboard.accountList.idShort", { id: formatCompactAccountId(account.accountId) })
                        )}
                      </span>
                    </button>
                    <StatusBadge status={normalizeStatus(account.status)} />
                    <span className="truncate text-muted-foreground">{formatSlug(account.planType)}</span>
                    <AccountQuotaCells account={account} compact />
                  </div>
                ))}
              </div>
            </div>
          ))}
        </div>
      </div>
    );
  }

  return (
    <div
      data-testid="dashboard-account-list"
      className={cn("bg-card", expanded ? "min-w-[76rem]" : "overflow-x-auto rounded-lg border")}
    >
      <div
        className={cn("min-w-[76rem] divide-y", !expanded && "overflow-y-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden")}
        style={expanded ? undefined : { maxHeight: `${ACCOUNT_LIST_VISIBLE_ROWS * ACCOUNT_LIST_ROW_HEIGHT_REM}rem` }}
      >
        <div
          className="sticky top-0 z-10 grid gap-3 border-b bg-card/95 px-3 py-2 text-[11px] font-medium uppercase tracking-wider text-muted-foreground backdrop-blur supports-[backdrop-filter]:bg-card/85"
          style={{ gridTemplateColumns: ACCOUNT_LIST_COLUMNS }}
        >
	          {SORTABLE_HEADERS.map((header) => (
	            <SortHeader
	              key={header.key}
	              label={t(SORTABLE_HEADER_KEY[header.key], { defaultValue: header.label })}
	              sortKey={header.key}
	              activeSort={sort}
	              onSort={handleSort}
	            />
	          ))}
	          <span className="text-right">{t("apiKeys.table.actions")}</span>
        </div>
        {sortedAccounts.map((account, index) => {
          const status = normalizeStatus(account.status);
          const displayStatus = getAccountDisplayStatus(account.status, account.usageLimitState);
          const title = accountTitle(account);
          const emailSubtitle =
            account.displayName && account.displayName !== account.email
              ? account.email
              : null;
          const compactId = formatCompactAccountId(account.accountId);
          const showAccountId = account.isEmailDuplicate === true;
	          const warmupDetail = account.limitWarmup
	            ? `${formatSlug(account.limitWarmup.status)} | ${formatWarmupWindow(account.limitWarmup.window)} | ${formatDateTimeInline(account.limitWarmup.completedAt ?? account.limitWarmup.attemptedAt, dateDisplayFormat)}`
	            : t("accounts.listItem.noAttempts");
          const availableResetCredits = account.availableResetCredits ?? 0;
          const hasResetCredits = availableResetCredits > 0;
          const resetBadgeLabel = availableResetCredits > 99 ? "99+" : String(availableResetCredits);
          const resetCreditDisabled =
            readOnly || status === "paused" || status === "reauth" || status === "deactivated";
          const resetCountdown = account.resetCreditNearestExpiresAt
            ? formatSingleUnitRemaining(account.resetCreditNearestExpiresAt)
            : null;
	          const resetButtonTitle = resetCreditDisabled
	            ? status === "paused"
	              ? t("dashboard.accountList.resumeToRedeem")
	              : status === "reauth" || status === "deactivated"
	                ? t("dashboard.accountList.reauthToRedeem")
	                : t("dashboard.accountList.resetCreditsUnavailable")
	            : resetCountdown
	              ? t("dashboard.accountList.resetWithCountdown", { count: availableResetCredits, time: resetCountdown.label })
	              : t("accounts.actions.resetWithCount", { count: availableResetCredits });
          return (
            <div
              key={account.accountId}
              data-testid="account-list-row"
              className="grid min-h-[4.5rem] items-center gap-3 px-3 py-2 text-sm"
              style={{ animationDelay: `${index * 50}ms`, gridTemplateColumns: ACCOUNT_LIST_COLUMNS }}
            >
              <div className="min-w-0">
                <p className="truncate font-medium leading-tight">
                  <span className={blurred ? "privacy-blur" : undefined}>{title}</span>
                </p>
                <p className="mt-1 truncate text-xs text-muted-foreground">
	                  {emailSubtitle ? (
	                    <span className={blurred ? "privacy-blur" : undefined}>{emailSubtitle}</span>
	                  ) : (
	                    t("dashboard.accountList.idShort", { id: compactId })
	                  )}
	                  {showAccountId && emailSubtitle ? ` | ${t("dashboard.accountList.idShort", { id: compactId })}` : ""}
	                </p>
              </div>
              <StatusBadge status={displayStatus} />
              <span className="text-xs text-muted-foreground">{formatSlug(account.planType)}</span>
              <AccountQuotaCells account={account} />
	              <span className="font-medium tabular-nums">
	                {formatCreditValue(accountSubscriptionCredits(account))}
	              </span>
	              <span className="font-medium tabular-nums">
	                {formatPurchasedCredits(account, t("common.states.unlimited"))}
	              </span>
	              <div className="min-w-0 text-xs">
	                <p className={cn("font-medium", account.limitWarmupEnabled ? "text-primary" : "text-muted-foreground")}>
	                  {account.limitWarmupEnabled ? t("common.states.on") : t("common.states.off")}
	                </p>
                <p className="truncate text-[11px] text-muted-foreground">{warmupDetail}</p>
              </div>
              <div className="flex flex-wrap justify-end gap-1">
                <Button
                  type="button"
                  size="sm"
                  variant="ghost"
                  className="h-7 w-7 rounded-md p-0 text-muted-foreground hover:text-foreground"
	                  aria-label={t("dashboard.accountList.viewDetailsAria", { account: title })}
	                  title={t("dashboard.requests.columns.details")}
                  onClick={() => onAction?.(account, "details")}
                >
                  <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" />
                </Button>
                {hasResetCredits ? (
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    className="relative h-7 w-7 rounded-md p-0 text-muted-foreground hover:text-foreground"
	                    aria-label={t("dashboard.accountList.redeemResetAria", { account: title })}
                    title={resetButtonTitle}
                    disabled={resetCreditDisabled}
                    onClick={() => onAction?.(account, "reset-credit")}
                  >
                    <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
                    <span
                      aria-hidden="true"
                      className="absolute -top-1.5 -right-1.5 grid h-4 min-w-[1rem] place-items-center rounded-full bg-primary px-1 text-[9px] font-semibold leading-none text-primary-foreground"
                    >
                      {resetBadgeLabel}
                    </span>
                  </Button>
                ) : null}
                <Button
                  type="button"
                  size="sm"
                  variant="ghost"
                  className={cn(
                    "h-7 w-7 rounded-md p-0",
                    account.limitWarmupEnabled
                      ? "text-primary hover:bg-primary/10 hover:text-primary"
                      : "text-muted-foreground hover:text-foreground",
                  )}
	                  aria-label={
	                    account.limitWarmupEnabled
	                      ? t("dashboard.accountList.disableWarmupAria", { account: title })
	                      : t("dashboard.accountList.enableWarmupAria", { account: title })
	                  }
	                  title={t("settings.routing.limitWarmup.label")}
                  disabled={readOnly}
                  onClick={() => onAction?.(account, "warmup-toggle")}
                >
                  <Zap className="h-3.5 w-3.5" aria-hidden="true" />
                </Button>
                {status === "paused" || status === "deactivated" ? (
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    className="h-7 w-7 rounded-md p-0 text-emerald-600 hover:bg-emerald-500/10 hover:text-emerald-700 dark:text-emerald-400 dark:hover:text-emerald-300"
	                    aria-label={t("dashboard.accountList.resumeAria", { account: title })}
	                    title={t("common.actions.resume")}
                    disabled={readOnly}
                    onClick={() => onAction?.(account, "resume")}
                  >
                    <Play className="h-3.5 w-3.5" aria-hidden="true" />
                  </Button>
                ) : null}
                {status === "reauth" || status === "deactivated" ? (
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    className="h-7 w-7 rounded-md p-0 text-amber-600 hover:bg-amber-500/10 hover:text-amber-700 dark:text-amber-400 dark:hover:text-amber-300"
	                    aria-label={t("dashboard.accountList.reauthAria", { account: title })}
	                    title={t("common.actions.reauthenticate")}
                    disabled={readOnly}
                    onClick={() => onAction?.(account, "reauth")}
                  >
                    <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
                  </Button>
                ) : null}
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );
}
