import { ChevronDown, ChevronUp, Download, Plus, RotateCcw, Search } from "lucide-react";
import { useMemo, useState } from "react";
import { useTranslation } from "react-i18next";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { AccountListItem } from "@/features/accounts/components/account-list-item";
import { AddAccountDialog } from "@/features/accounts/components/add-account-dialog";
import { WindowsOauthHelp } from "@/features/accounts/components/windows-oauth-help";
import type { AccountSummary } from "@/features/accounts/schemas";
import {
  ACCOUNT_SORT_OPTIONS,
  DEFAULT_ACCOUNT_SORT_MODE,
  sortAccountsForDisplay,
  type AccountSortMode,
} from "@/features/accounts/sorting";
import { useAccountQuotaDisplayStore } from "@/hooks/use-account-quota-display";
import {
  getAccountDisplayStatus,
  type AccountDisplayStatus,
} from "@/utils/account-status";
import { cn } from "@/lib/utils";
import { formatSlug } from "@/utils/formatters";

const ALL_PLANS = "all";

const STATUS_FILTER_OPTIONS = [
  "all",
  "active",
  "paused",
  "limited",
  "exceeded",
  "limitReached",
  "usageUnavailable",
  "reauth",
  "deactivated",
] as const satisfies readonly (AccountDisplayStatus | "all")[];

type AccountStatusFilter = (typeof STATUS_FILTER_OPTIONS)[number];

export type AccountListProps = {
  accounts: AccountSummary[];
  selectedAccountId: string | null;
  onSelect: (accountId: string) => void;
  onOpenImport: () => void;
  onOpenImportBundle?: () => void;
  onOpenExportBundle?: () => void;
  onOpenOauth: () => void;
  /** Number of accounts that can redeem a reset credit; the action is hidden at zero. */
  redeemAllAccountCount?: number;
  onRedeemAllResetCredits?: () => void;
  sortMode?: AccountSortMode;
  onSortModeChange?: (sortMode: AccountSortMode) => void;
  showResetCreditBadges?: boolean;
  readOnly?: boolean;
};

export function AccountList({
  accounts,
  selectedAccountId,
  onSelect,
  onOpenImport,
  onOpenImportBundle,
  onOpenExportBundle,
  onOpenOauth,
  redeemAllAccountCount = 0,
  onRedeemAllResetCredits,
  sortMode,
  onSortModeChange,
  showResetCreditBadges = true,
  readOnly = false,
}: AccountListProps) {
  const { t } = useTranslation();
  const [search, setSearch] = useState("");
  const [planFilter, setPlanFilter] = useState(ALL_PLANS);
  const [statusFilter, setStatusFilter] = useState<AccountStatusFilter>("all");
  const [helpOpen, setHelpOpen] = useState(false);
  const [chooserOpen, setChooserOpen] = useState(false);
  const quotaDisplay = useAccountQuotaDisplayStore((s) => s.quotaDisplay);
  const activeSortMode = sortMode ?? DEFAULT_ACCOUNT_SORT_MODE;

  const plans = useMemo(
    () => [...new Set(accounts.map((account) => account.planType).filter(Boolean))].sort(),
    [accounts],
  );
  const selectedPlan = plans.find((plan) => `plan:${plan}` === planFilter);

  const filtered = useMemo(() => {
    const needle = search.trim().toLowerCase();
    return sortAccountsForDisplay(accounts, quotaDisplay, activeSortMode).filter((account) => {
      if (selectedPlan && account.planType !== selectedPlan) {
        return false;
      }
      if (
        statusFilter !== "all" &&
        getAccountDisplayStatus(account.status, account.usageLimitState) !== statusFilter
      ) {
        return false;
      }
      if (!needle) {
        return true;
      }
      return (
        account.email.toLowerCase().includes(needle) ||
        (account.alias?.toLowerCase().includes(needle) ?? false) ||
        account.displayName.toLowerCase().includes(needle) ||
        account.accountId.toLowerCase().includes(needle) ||
        account.planType.toLowerCase().includes(needle)
      );
    });
  }, [accounts, quotaDisplay, search, statusFilter, activeSortMode, selectedPlan]);

  return (
    <div className="flex max-h-[calc(100dvh-14rem)] min-h-0 min-w-0 flex-1 flex-col gap-2">
      <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
        <div className="relative min-w-0">
          <Search className="pointer-events-none absolute top-1/2 left-2.5 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground/60" aria-hidden />
          <Input
            placeholder={t("accounts.list.searchPlaceholder")}
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            className="h-8 pl-8"
          />
        </div>
        <Select value={selectedPlan ? planFilter : ALL_PLANS} onValueChange={setPlanFilter}>
          <SelectTrigger size="sm" className="w-full min-w-0" aria-label={t("accounts.list.planFilterAria")}>
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={ALL_PLANS}>{t("accounts.list.allPlans")}</SelectItem>
            {plans.map((plan) => (
              <SelectItem key={plan} value={`plan:${plan}`}>{formatSlug(plan)}</SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Select
          value={statusFilter}
          onValueChange={(value) => setStatusFilter(value as AccountStatusFilter)}
        >
          <SelectTrigger
            size="sm"
            className="w-full min-w-0"
            aria-label={t("accounts.list.statusFilterAria")}
          >
            <SelectValue placeholder={t("accounts.list.statusPlaceholder")} />
          </SelectTrigger>
          <SelectContent>
            {STATUS_FILTER_OPTIONS.map((option) => (
              <SelectItem key={option} value={option}>
                {option === "all"
                  ? t("accounts.list.allStatuses")
                  : t(`common.status.${option}`)}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Select
          value={activeSortMode}
          onValueChange={(nextMode) => onSortModeChange?.(nextMode as AccountSortMode)}
        >
          <SelectTrigger
            size="sm"
            className="w-full min-w-0"
            aria-label={t("accounts.list.sortAria")}
          >
            <SelectValue placeholder={t("accounts.list.sortPlaceholder")} />
          </SelectTrigger>
          <SelectContent>
            {ACCOUNT_SORT_OPTIONS.map((option) => (
              <SelectItem key={option.value} value={option.value}>
                {t(`accounts.sort.${option.value}`, { defaultValue: option.label })}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>

      <div className={cn("flex flex-wrap items-center gap-3", readOnly ? "justify-end" : "justify-between")}>
        {readOnly ? null : (
          <Button
            type="button"
            variant="link"
            size="sm"
            className="h-auto px-0 text-xs"
            onClick={() => setHelpOpen((current) => !current)}
          >
            {t("accounts.list.needHelp")}
            {helpOpen ? <ChevronUp className="h-3.5 w-3.5" /> : <ChevronDown className="h-3.5 w-3.5" />}
          </Button>
        )}
        <div className="flex items-center gap-2">
          <Button type="button" variant="outline" size="sm" className="gap-1.5" disabled={readOnly} onClick={onOpenExportBundle}>
            <Download className="h-3.5 w-3.5" />
            {t("accounts.bundle.exportTitle")}
          </Button>
          <Button
            type="button"
            size="sm"
            className="gap-1.5"
            disabled={readOnly}
            onClick={() => setChooserOpen(true)}
          >
            <Plus className="h-3.5 w-3.5" />
            {t("accounts.list.addAccount")}
          </Button>
        </div>
      </div>

      {!readOnly && onRedeemAllResetCredits && redeemAllAccountCount > 0 ? (
        <Button
          type="button"
          size="sm"
          variant="outline"
          className="w-full gap-1.5"
          onClick={onRedeemAllResetCredits}
        >
          <RotateCcw className="h-3.5 w-3.5" />
          {t("accounts.list.redeemAll", { count: redeemAllAccountCount })}
        </Button>
      ) : null}

      {helpOpen && !readOnly ? <WindowsOauthHelp /> : null}

      <div
        className="flex-1 min-h-0 space-y-0.5 overflow-y-auto p-1"
        data-testid="account-list-scroll-region"
      >
        {filtered.length === 0 ? (
          <div className="flex flex-col items-center gap-2 rounded-lg border border-dashed p-6 text-center">
            <p className="text-sm font-medium text-muted-foreground">
              {accounts.length === 0 ? t("accounts.list.emptyTitle") : t("accounts.list.noMatches")}
            </p>
            <p className="text-xs text-muted-foreground/70">
              {accounts.length === 0 ? t("accounts.list.emptyDescription") : t("accounts.list.adjustFilters")}
            </p>
          </div>
        ) : (
          filtered.map((account) => (
            <AccountListItem
              key={account.accountId}
              account={account}
              selected={account.accountId === selectedAccountId}
              showAccountId={account.isEmailDuplicate === true}
              showResetCreditBadge={showResetCreditBadges}
              onSelect={onSelect}
            />
          ))
        )}
      {accounts.length > 0 ? (
        <p className="px-1 text-[11px] leading-snug text-muted-foreground/80">
          {t("accounts.list.statusEligibilityNote")}
        </p>
      ) : null}
      </div>

      <AddAccountDialog
        open={chooserOpen}
        onOpenChange={setChooserOpen}
        onImport={onOpenImport}
        onImportBundle={onOpenImportBundle}
        onAddAccount={onOpenOauth}
      />
    </div>
  );
}
