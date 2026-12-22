import { Flame, Shield, ShieldCheck } from "lucide-react";
import { useId } from "react";
import { useTranslation } from "react-i18next";

import { Badge } from "@/components/ui/badge";
import { AccountSubscriptionInfo } from "./account-subscription-info";
import { cn } from "@/lib/utils";
import { isEmailLabel } from "@/components/blur-email";
import { usePrivacyStore } from "@/hooks/use-privacy";
import { useAccountQuotaDisplayStore } from "@/hooks/use-account-quota-display";
import { useDateDisplayFormatStore } from "@/hooks/use-date-format";
import { useSmoothPercent } from "@/hooks/use-smooth-percent";
import { StatusBadge } from "@/components/status-badge";
import { MiniQuotaBar } from "@/components/mini-quota-bar";
import { UsageQuotaSummary } from "@/components/usage-quota-bar";
import type {
  AccountRoutingPolicy,
  AccountSummary,
} from "@/features/accounts/schemas";
import { getAccountDisplayStatus, normalizeStatus } from "@/utils/account-status";
import { formatCompactAccountId } from "@/utils/account-identifiers";
import {
  formatDateTimeInline,
  formatPercentNullable,
  formatQuotaResetLabel,
  formatSlug,
} from "@/utils/formatters";

export type AccountListItemProps = {
  account: AccountSummary;
  selected: boolean;
  showAccountId?: boolean;
  showResetCreditBadge?: boolean;
  onSelect: (accountId: string) => void;
};

export function AccountListItem({
  account,
  selected,
  showAccountId = false,
  showResetCreditBadge = true,
  onSelect,
}: AccountListItemProps) {
  const { t } = useTranslation();
  const warmupDescriptionId = useId();
  const blurred = usePrivacyStore((s) => s.blurred);
  const quotaDisplay = useAccountQuotaDisplayStore((s) => s.quotaDisplay);
  const dateDisplayFormat = useDateDisplayFormatStore((s) => s.dateDisplayFormat);
  const status = normalizeStatus(account.status);
  const displayStatus = getAccountDisplayStatus(account.status, account.usageLimitState);
  const title = account.displayName || account.email;
  const titleIsEmail = isEmailLabel(title, account.email);
  const emailSubtitle = account.displayName && account.displayName !== account.email
    ? account.email
    : null;
  const workspaceLabel = account.chatgptAccountId || account.workspaceLabel || account.workspaceId || t("accounts.detail.unknownWorkspace");
  const seatLabel = account.seatType ? ` | ${formatSlug(account.seatType)}` : "";
  const slotSubtitle = `${formatSlug(account.planType)} | ${workspaceLabel}${seatLabel}`;
  const idSuffix = showAccountId ? ` | ID ${formatCompactAccountId(account.accountId)}` : "";
  const primaryState = useSmoothPercent(account.usage?.primaryRemainingPercent ?? null);
  const secondaryState = useSmoothPercent(account.usage?.secondaryRemainingPercent ?? null);
  const monthlyState = useSmoothPercent(account.usage?.monthlyRemainingPercent ?? null);
  const primary = primaryState.percent;
  const secondary = secondaryState.percent;
  const monthly = monthlyState.percent;
  const hasPrimaryWindow =
    account.windowMinutesPrimary != null ||
    primary !== null ||
    account.resetAtPrimary != null ||
    primaryState.everKnown;
  const hasSecondaryWindow =
    account.windowMinutesSecondary != null ||
    secondary !== null ||
    account.resetAtSecondary != null ||
    secondaryState.everKnown;
  const hasMonthlyWindow =
    account.windowMinutesMonthly != null ||
    monthly !== null ||
    account.resetAtMonthly != null ||
    monthlyState.everKnown;
  const monthlyOnly = hasMonthlyWindow && !hasPrimaryWindow && !hasSecondaryWindow;
  const showMonthlyRow = monthlyOnly;
  const showPrimaryRow =
    !monthlyOnly && hasPrimaryWindow && (quotaDisplay !== "weekly" || !hasSecondaryWindow);
  const showSecondaryRow =
    !monthlyOnly && hasSecondaryWindow && (quotaDisplay !== "5h" || !hasPrimaryWindow);
  const visibleQuotaRows = Number(showPrimaryRow) + Number(showSecondaryRow) + Number(showMonthlyRow);
  const showRoutingPolicy = status !== "reauth" && status !== "deactivated";
  const warmupLabel = account.limitWarmupEnabled ? t("accounts.listItem.warmupOn") : t("accounts.listItem.warmupOff");
  const warmupMeta = account.limitWarmup
    ? `${formatSlug(account.limitWarmup.status)} | ${formatSlug(account.limitWarmup.model)} | ${formatDateTimeInline(account.limitWarmup.completedAt ?? account.limitWarmup.attemptedAt, dateDisplayFormat)}`
    : t("accounts.listItem.noAttempts");
  const availableResetCredits = account.availableResetCredits ?? 0;
  const resetBadgeLabel = availableResetCredits > 99 ? "99+" : String(availableResetCredits);
  const statusEligibilityHint = displayStatus === "active" ? t("accounts.listItem.statusActiveHint") : undefined;

  return (
    <div className={cn(
      "relative min-w-0 rounded-lg transition-colors",
      selected ? "bg-primary/8 ring-1 ring-primary/25" : "hover:bg-muted/50",
    )} onClick={(event) => {
      if (!(event.target as HTMLElement).closest("button, a")) onSelect(account.accountId);
    }}>
    <button
      type="button"
      // Native title on the focusable row doubles as the accessible
      // description, so keyboard and screen-reader users get the
      // status-vs-eligibility hint without hovering the badge.
      title={statusEligibilityHint}
      aria-describedby={warmupDescriptionId}
      onClick={() => onSelect(account.accountId)}
      className="relative min-w-0 w-full rounded-lg px-2.5 pt-1.5 pb-0.5 text-left"
    >
      {showResetCreditBadge && availableResetCredits > 0 ? (
        <span className="absolute -top-1 -right-1 grid h-5 min-w-[1.25rem] place-items-center rounded-full bg-primary px-1 text-[10px] font-medium text-primary-foreground">
          {resetBadgeLabel}
        </span>
      ) : null}
      <div className="flex items-start gap-2.5">
        <div className="min-w-0 flex-1">
          <p className="truncate text-xs leading-tight font-medium">
            {titleIsEmail && blurred ? (
              <span className="privacy-blur">{title}</span>
            ) : (
              title
            )}
          </p>
          <p className="truncate text-[10px] leading-tight text-muted-foreground" title={showAccountId ? t("accounts.detail.accountIdTitle", { accountId: account.accountId }) : undefined}>
            {emailSubtitle ? <><span className={blurred ? "privacy-blur" : undefined}>{emailSubtitle}</span> | {slotSubtitle}{idSuffix}</> : <>{slotSubtitle}{idSuffix}</>}
          </p>
        </div>
        {showRoutingPolicy ? (
          <RoutingPolicyBadge
            policy={account.routingPolicy as AccountRoutingPolicy | undefined}
          />
        ) : null}
        {account.securityWorkAuthorized === true ? (
          <ShieldCheck
            className="h-3.5 w-3.5 text-emerald-600"
            aria-label={t("accounts.actions.trustedAccess")}
          />
        ) : null}
        <StatusBadge status={displayStatus} title={statusEligibilityHint} />
      </div>
      <div
        className={cn(
          "mt-1 grid gap-1.5",
          visibleQuotaRows > 1 ? "grid-cols-1 sm:grid-cols-2" : "grid-cols-1",
        )}
      >
        {showMonthlyRow ? (
          <MiniQuotaRow
            label={t("common.quota.monthly")}
            percent={monthly} cap={account.effectiveLimitMonthly}
            resetAt={account.resetAtMonthly}
          />
        ) : null}
        {showPrimaryRow ? (
          <MiniQuotaRow
            label="5h"
            percent={primary} cap={account.effectiveLimitPrimary}
            resetAt={account.resetAtPrimary}
          />
        ) : null}
        {showSecondaryRow ? (
          <MiniQuotaRow
            label={t("common.quota.weekly")}
            percent={secondary} cap={account.effectiveLimitSecondary}
            resetAt={account.resetAtSecondary}
          />
        ) : null}
      </div>
    </button>
      <div className="flex min-w-0 flex-wrap items-center justify-between gap-x-2 gap-y-0 px-2.5 pb-1 text-[10px] text-muted-foreground">
        <AccountSubscriptionInfo compact expiresOn={account.subscriptionExpiresOn} sellerUrl={account.sellerUrl} />
        <span id={warmupDescriptionId} className="min-w-0 truncate" title={`${warmupLabel} · ${warmupMeta}`}>
          {warmupLabel} · {warmupMeta}
          {statusEligibilityHint ? <span className="sr-only"> · {statusEligibilityHint}</span> : null}
        </span>
      </div>
    </div>
  );
}

function RoutingPolicyBadge({
  policy,
}: {
  policy: AccountRoutingPolicy | undefined;
}) {
  const { t } = useTranslation();
  if (policy === "burn_first") {
    return (
      <Badge
        variant="outline"
        className="shrink-0 gap-1 border-amber-300 bg-amber-50 px-1.5 text-[11px] text-amber-700 dark:border-amber-500/30 dark:bg-amber-500/10 dark:text-amber-300"
      >
        <Flame className="h-3 w-3" aria-hidden="true" />
        {t("common.routingPolicies.burnFirst")}
      </Badge>
    );
  }
  if (policy === "preserve") {
    return (
      <Badge
        variant="outline"
        className="shrink-0 gap-1 border-sky-300 bg-sky-50 px-1.5 text-[11px] text-sky-700 dark:border-sky-500/30 dark:bg-sky-500/10 dark:text-sky-300"
      >
        <Shield className="h-3 w-3" aria-hidden="true" />
        {t("common.routingPolicies.preserve")}
      </Badge>
    );
  }
  return (
    <Badge
      variant="outline"
      className="shrink-0 px-1.5 text-[11px] text-muted-foreground"
    >
      {t("common.routingPolicies.normal")}
    </Badge>
  );
}

function MiniQuotaRow({
  label,
  percent,
  cap,
  resetAt,
}: {
  label: string;
  percent: number | null;
  cap?: number | null;
  resetAt: string | null | undefined;
}) {
  const { t } = useTranslation();
  return (
    <div className="space-y-0.5">
      <div className="flex items-center justify-between text-[11px] leading-tight">
        <span className="text-muted-foreground">{label}</span>
        <span className="tabular-nums font-medium">
          {formatPercentNullable(percent, 1)}
        </span>
      </div>
      <MiniQuotaBar
        cap={cap}
        aria-label={t("accounts.listItem.quotaRemainingAria", { label })}
        percent={percent}
        testId={`mini-quota-track-${label.toLowerCase()}`}
      />
      <div className="text-[10px] leading-tight text-muted-foreground">
        {formatMiniQuotaResetLabel(resetAt ?? null, t)}
      </div>
      <UsageQuotaSummary percent={percent} cap={cap} />
    </div>
  );
}

function formatMiniQuotaResetLabel(resetAt: string | null, t: ReturnType<typeof useTranslation>["t"]): string {
  const label = formatQuotaResetLabel(resetAt);
  return label.startsWith("Reset ") ? label : t("accounts.listItem.resetAt", { label });
}
