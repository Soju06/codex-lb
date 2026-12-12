import { useReducer } from "react";
import { Route, Zap } from "lucide-react";
import { useTranslation } from "react-i18next";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import type { AccountSummary } from "@/features/accounts/schemas";
import { InheritBadge } from "@/features/settings/components/inherit-badge";
import { buildSettingsUpdateRequest } from "@/features/settings/payload";
import type {
  AdditionalQuotaRoutingPolicy,
  DashboardSettings,
  SettingsUpdateRequest,
} from "@/features/settings/schemas";
import { formatCompactAccountId } from "@/utils/account-identifiers";
import { isSingleAccountRoutingSelectable } from "@/utils/account-status";
import { cn } from "@/lib/utils";

const WARMUP_MODEL_MAX_LENGTH = 128;
const LIMIT_WARMUP_MODEL_MAX_LENGTH = 128;
const LIMIT_WARMUP_PROMPT_MAX_LENGTH = 512;
const WEEKDAYS = [
  { value: 0, key: "mon" },
  { value: 1, key: "tue" },
  { value: 2, key: "wed" },
  { value: 3, key: "thu" },
  { value: 4, key: "fri" },
  { value: 5, key: "sat" },
  { value: 6, key: "sun" },
] as const;
const WEEKLY_PACE_SMOOTHING_OPTIONS = [
  { value: 15, label: "15m" },
  { value: 30, label: "30m" },
  { value: 60, label: "1h" },
  { value: 120, label: "2h" },
  { value: 240, label: "4h" },
] as const;

const STRATEGY_GUIDE_VALUES: Record<string, string> = {
  weeklyFirst: "weekly_first",
  capacityWeighted: "capacity_weighted",
  relativeAvailability: "relative_availability",
  usageWeighted: "usage_weighted",
  roundRobin: "round_robin",
  fillFirst: "fill_first",
  sequentialDrain: "sequential_drain",
  resetDrain: "reset_drain",
  singleAccount: "single_account",
};

function parseWorkingDays(value: string): Set<number> {
  const days = new Set(
    value
      .split(",")
      .map((part) => Number(part.trim()))
      .filter((day) => Number.isInteger(day) && day >= 0 && day <= 6),
  );
  return days.size > 0 ? days : new Set(WEEKDAYS.map((day) => day.value));
}

function serializeWorkingDays(days: Set<number>): string {
  return Array.from(days).toSorted((a, b) => a - b).join(",");
}

export type RoutingSettingsProps = {
  settings: DashboardSettings;
  accounts?: AccountSummary[];
  accountsLoading?: boolean;
  busy: boolean;
  onSave: (payload: SettingsUpdateRequest) => Promise<void>;
};

const EMPTY_ACCOUNTS: AccountSummary[] = [];

function accountLabel(account: AccountSummary): string {
  const name = account.alias?.trim() || account.displayName?.trim() || account.email?.trim() || account.accountId;
  const compactId = formatCompactAccountId(account.accountId, 6, 4);
  return `${name} (${compactId})`;
}

type RoutingSettingsDraft = {
  warmupModel: string;
  cacheAffinityTtl: string;
  proxyAccountResponseCreateLimit: string;
  proxyAccountStreamLimit: string;
  proxyAccountStreamRecoveryReserve: string;
  proxyApiKeyFairShareCongestionThresholdPct: string;
  // C2-2 routing/overload: empty = inherit (environment or default).
  proxyOverloadIsolationSeconds: string;
  proxyAccountInflightPenaltyPct: string;
  proxyAccountLeaseTokenWeight: string;
  proxyAccountLeaseTtlSeconds: string;
  relativeAvailabilityPower: string;
  relativeAvailabilityTopK: string;
  stickyPrimaryThreshold: string;
  stickySecondaryThreshold: string;
  limitWarmupModel: string;
  limitWarmupPrompt: string;
  limitWarmupCooldown: string;
  limitWarmupExhaustedThreshold: string;
  limitWarmupIdleThreshold: string;
  additionalQuotaKey: string;
  additionalQuotaPolicy: AdditionalQuotaRoutingPolicy;
};

function createRoutingSettingsDraft(settings: DashboardSettings): RoutingSettingsDraft {
  return {
    warmupModel: settings.warmupModel,
    cacheAffinityTtl: String(settings.openaiCacheAffinityMaxAgeSeconds),
    proxyAccountResponseCreateLimit: overrideToInput(settings.proxyAccountResponseCreateLimitOverride),
    proxyAccountStreamLimit: overrideToInput(settings.proxyAccountStreamLimitOverride),
    proxyAccountStreamRecoveryReserve: overrideToInput(settings.proxyAccountStreamRecoveryReserveOverride),
    proxyApiKeyFairShareCongestionThresholdPct: overrideToInput(
      settings.proxyApiKeyFairShareCongestionThresholdPctOverride,
    ),
    proxyOverloadIsolationSeconds: overrideToInput(
      dashboardOwnedValue(settings, "proxy_overload_isolation_seconds", settings.proxyOverloadIsolationSeconds),
    ),
    proxyAccountInflightPenaltyPct: overrideToInput(
      dashboardOwnedValue(settings, "proxy_account_inflight_penalty_pct", settings.proxyAccountInflightPenaltyPct),
    ),
    proxyAccountLeaseTokenWeight: overrideToInput(
      dashboardOwnedValue(settings, "proxy_account_lease_token_weight", settings.proxyAccountLeaseTokenWeight),
    ),
    proxyAccountLeaseTtlSeconds: overrideToInput(
      dashboardOwnedValue(settings, "proxy_account_lease_ttl_seconds", settings.proxyAccountLeaseTtlSeconds),
    ),
    relativeAvailabilityPower: String(settings.relativeAvailabilityPower),
    relativeAvailabilityTopK: String(settings.relativeAvailabilityTopK),
    stickyPrimaryThreshold: String(settings.stickyReallocationPrimaryBudgetThresholdPct ?? 95),
    stickySecondaryThreshold: String(settings.stickyReallocationSecondaryBudgetThresholdPct ?? 100),
    limitWarmupModel: settings.limitWarmupModel,
    limitWarmupPrompt: settings.limitWarmupPrompt,
    limitWarmupCooldown: String(settings.limitWarmupCooldownSeconds),
    limitWarmupExhaustedThreshold: String(settings.limitWarmupExhaustedThresholdPercent),
    limitWarmupIdleThreshold: String(settings.limitWarmupIdleThresholdPercent),
    additionalQuotaKey: "",
    additionalQuotaPolicy: "inherit",
  };
}

function routingSettingsDraftReducer(
  state: RoutingSettingsDraft,
  patch: Partial<RoutingSettingsDraft>,
): RoutingSettingsDraft {
  return { ...state, ...patch };
}

function parseNonnegativeInteger(value: string): number | null {
  const normalized = value.trim();
  if (!/^\d+$/.test(normalized)) {
    return null;
  }
  const parsed = Number(normalized);
  return Number.isSafeInteger(parsed) && parsed >= 0 ? parsed : null;
}

function thresholdHintValues(value: number): { used: string; remaining: string } {
  // Derive the remaining percent from the rounded used percent so the two
  // displayed values always sum to exactly 100.
  const used = Number(value.toFixed(1));
  const remaining = Number((100 - used).toFixed(1));
  return { used: String(used), remaining: String(remaining) };
}

type ParsedCapacityOverride =
  | { valid: true; value: number | null }
  | { valid: false; value: null };

function parseCapacityOverride(value: string, max: number | null = null): ParsedCapacityOverride {
  if (value.trim() === "") {
    return { valid: true, value: null };
  }
  const parsed = parseNonnegativeInteger(value);
  if (parsed === null || (max !== null && parsed > max)) {
    return { valid: false, value: null };
  }
  return { valid: true, value: parsed };
}

function overrideToInput(value: number | null | undefined): string {
  return value == null ? "" : String(value);
}

/**
 * The dashboard-stored value of an inheritable setting that has no flat
 * `<name>Override` field: the effective value when `provenance` says the
 * dashboard owns it, otherwise null (inherited from the environment or the
 * default).
 */
function dashboardOwnedValue(settings: DashboardSettings, name: string, effective: number): number | null {
  return settings.provenance?.[name]?.source === "dashboard" ? effective : null;
}

type InheritableNumberBounds = {
  integer?: boolean;
  min?: number;
  exclusiveMin?: number;
  max?: number;
};

/** Empty input = inherit (null); otherwise a number inside the backend bounds. */
function parseInheritableNumber(value: string, bounds: InheritableNumberBounds): ParsedCapacityOverride {
  const normalized = value.trim();
  if (normalized === "") {
    return { valid: true, value: null };
  }
  const parsed = bounds.integer ? (/^\d+$/.test(normalized) ? Number(normalized) : Number.NaN) : Number(normalized);
  if (
    !Number.isFinite(parsed) ||
    (bounds.min !== undefined && parsed < bounds.min) ||
    (bounds.exclusiveMin !== undefined && parsed <= bounds.exclusiveMin) ||
    (bounds.max !== undefined && parsed > bounds.max)
  ) {
    return { valid: false, value: null };
  }
  return { valid: true, value: parsed };
}

export function RoutingSettings({
  settings,
  accounts = EMPTY_ACCOUNTS,
  accountsLoading = false,
  busy,
  onSave,
}: RoutingSettingsProps) {
  const { t } = useTranslation();
  const [draft, updateDraft] = useReducer(
    routingSettingsDraftReducer,
    settings,
    createRoutingSettingsDraft,
  );

  const save = (patch: Partial<SettingsUpdateRequest>) =>
    void onSave(buildSettingsUpdateRequest(settings, patch));
  const saveAdditionalQuotaPolicy = (
    quotaKey: string,
    policy: AdditionalQuotaRoutingPolicy,
  ) => {
    const normalizedKey = quotaKey.trim();
    if (!normalizedKey) {
      return;
    }
    save({
      additionalQuotaRoutingPolicies: {
        ...(settings.additionalQuotaRoutingPolicies ?? {}),
        [normalizedKey]: policy,
      },
    });
  };
  const removeAdditionalQuotaPolicy = (quotaKey: string) => {
    const next = { ...(settings.additionalQuotaRoutingPolicies ?? {}) };
    delete next[quotaKey];
    save({ additionalQuotaRoutingPolicies: next });
  };

  const parsedCacheAffinityTtl = Number.parseInt(draft.cacheAffinityTtl, 10);
  const cacheAffinityTtlValid = Number.isInteger(parsedCacheAffinityTtl) && parsedCacheAffinityTtl > 0;
  const cacheAffinityTtlChanged =
    cacheAffinityTtlValid && parsedCacheAffinityTtl !== settings.openaiCacheAffinityMaxAgeSeconds;
  const parsedProxyAccountResponseCreateLimit = parseCapacityOverride(draft.proxyAccountResponseCreateLimit);
  const parsedProxyAccountStreamLimit = parseCapacityOverride(draft.proxyAccountStreamLimit);
  const parsedProxyAccountStreamRecoveryReserve = parseCapacityOverride(
    draft.proxyAccountStreamRecoveryReserve,
  );
  const parsedProxyApiKeyFairShareCongestionThresholdPct = parseCapacityOverride(
    draft.proxyApiKeyFairShareCongestionThresholdPct,
    100,
  );
  const effectiveProxyAccountStreamLimit =
    parsedProxyAccountStreamLimit.value ?? settings.proxyAccountStreamLimitEnvironmentValue;
  const effectiveProxyAccountStreamRecoveryReserve =
    parsedProxyAccountStreamRecoveryReserve.value ?? settings.proxyAccountStreamRecoveryReserveEnvironmentValue;
  // Clearing one of the two dependent caps is rejected by the API when the
  // recovery reserve would end up above a bounded stream limit; the reset
  // action for that cap is disabled with the reason instead of failing.
  const inheritedStreamLimit = settings.proxyAccountStreamLimitEnvironmentValue;
  const streamLimitResetBlockedReason =
    inheritedStreamLimit > 0 && settings.proxyAccountStreamRecoveryReserve > inheritedStreamLimit
      ? t("settings.inherit.resetBlockedByReserve")
      : undefined;
  const streamRecoveryReserveResetBlockedReason =
    settings.proxyAccountStreamLimit > 0 &&
    settings.proxyAccountStreamRecoveryReserveEnvironmentValue > settings.proxyAccountStreamLimit
      ? t("settings.inherit.resetBlockedByReserve")
      : undefined;
  const accountCapacityLimitsValid =
    parsedProxyAccountResponseCreateLimit.valid &&
    parsedProxyAccountStreamLimit.valid &&
    parsedProxyAccountStreamRecoveryReserve.valid &&
    parsedProxyApiKeyFairShareCongestionThresholdPct.valid &&
    (effectiveProxyAccountStreamLimit === 0 ||
      effectiveProxyAccountStreamRecoveryReserve <= effectiveProxyAccountStreamLimit);
  const accountCapacityLimitsChanged =
    accountCapacityLimitsValid &&
    (parsedProxyAccountResponseCreateLimit.value !== (settings.proxyAccountResponseCreateLimitOverride ?? null) ||
      parsedProxyAccountStreamLimit.value !== (settings.proxyAccountStreamLimitOverride ?? null) ||
      parsedProxyAccountStreamRecoveryReserve.value !==
        (settings.proxyAccountStreamRecoveryReserveOverride ?? null) ||
      parsedProxyApiKeyFairShareCongestionThresholdPct.value !==
        (settings.proxyApiKeyFairShareCongestionThresholdPctOverride ?? null));
  const accountCapacityPatch: Partial<
    Pick<
      SettingsUpdateRequest,
      | "proxyAccountResponseCreateLimit"
      | "proxyAccountStreamLimit"
      | "proxyAccountStreamRecoveryReserve"
      | "proxyApiKeyFairShareCongestionThresholdPct"
    >
  > = {};
  if (parsedProxyAccountResponseCreateLimit.value !== (settings.proxyAccountResponseCreateLimitOverride ?? null)) {
    accountCapacityPatch.proxyAccountResponseCreateLimit = parsedProxyAccountResponseCreateLimit.value;
  }
  if (parsedProxyAccountStreamLimit.value !== (settings.proxyAccountStreamLimitOverride ?? null)) {
    accountCapacityPatch.proxyAccountStreamLimit = parsedProxyAccountStreamLimit.value;
  }
  if (
    parsedProxyAccountStreamRecoveryReserve.value !==
    (settings.proxyAccountStreamRecoveryReserveOverride ?? null)
  ) {
    accountCapacityPatch.proxyAccountStreamRecoveryReserve = parsedProxyAccountStreamRecoveryReserve.value;
  }
  if (
    parsedProxyApiKeyFairShareCongestionThresholdPct.value !==
    (settings.proxyApiKeyFairShareCongestionThresholdPctOverride ?? null)
  ) {
    accountCapacityPatch.proxyApiKeyFairShareCongestionThresholdPct =
      parsedProxyApiKeyFairShareCongestionThresholdPct.value;
  }
  // C2-2 routing/overload: four numeric inputs share one save action; the
  // error-rate toggle saves on change. Bounds mirror the backend schema.
  const routingOverloadFields = [
    {
      field: "proxyOverloadIsolationSeconds",
      name: "proxy_overload_isolation_seconds",
      parsed: parseInheritableNumber(draft.proxyOverloadIsolationSeconds, { integer: true, min: 0 }),
      current: dashboardOwnedValue(settings, "proxy_overload_isolation_seconds", settings.proxyOverloadIsolationSeconds),
    },
    {
      field: "proxyAccountInflightPenaltyPct",
      name: "proxy_account_inflight_penalty_pct",
      parsed: parseInheritableNumber(draft.proxyAccountInflightPenaltyPct, { min: 0, max: 100 }),
      current: dashboardOwnedValue(settings, "proxy_account_inflight_penalty_pct", settings.proxyAccountInflightPenaltyPct),
    },
    {
      field: "proxyAccountLeaseTokenWeight",
      name: "proxy_account_lease_token_weight",
      parsed: parseInheritableNumber(draft.proxyAccountLeaseTokenWeight, { min: 0 }),
      current: dashboardOwnedValue(settings, "proxy_account_lease_token_weight", settings.proxyAccountLeaseTokenWeight),
    },
    {
      field: "proxyAccountLeaseTtlSeconds",
      name: "proxy_account_lease_ttl_seconds",
      parsed: parseInheritableNumber(draft.proxyAccountLeaseTtlSeconds, { exclusiveMin: 0 }),
      current: dashboardOwnedValue(settings, "proxy_account_lease_ttl_seconds", settings.proxyAccountLeaseTtlSeconds),
    },
  ] as const;
  const routingOverloadValid = routingOverloadFields.every((entry) => entry.parsed.valid);
  const routingOverloadPatch: Partial<
    Pick<
      SettingsUpdateRequest,
      | "proxyOverloadIsolationSeconds"
      | "proxyAccountInflightPenaltyPct"
      | "proxyAccountLeaseTokenWeight"
      | "proxyAccountLeaseTtlSeconds"
    >
  > = {};
  for (const entry of routingOverloadFields) {
    if (entry.parsed.value !== entry.current) {
      routingOverloadPatch[entry.field] = entry.parsed.value;
    }
  }
  const routingOverloadChanged = routingOverloadValid && Object.keys(routingOverloadPatch).length > 0;
  const warmupModelChanged = draft.warmupModel.trim() !== settings.warmupModel;
  const warmupModelValid = draft.warmupModel.trim().length > 0 && draft.warmupModel.trim().length <= WARMUP_MODEL_MAX_LENGTH;
  const parsedLimitWarmupCooldown = Number(draft.limitWarmupCooldown);
  const limitWarmupCooldownValid = Number.isInteger(parsedLimitWarmupCooldown) && parsedLimitWarmupCooldown >= 60;
  const parsedLimitWarmupExhaustedThreshold = Number(draft.limitWarmupExhaustedThreshold);
  const limitWarmupExhaustedThresholdValid =
    draft.limitWarmupExhaustedThreshold.trim() !== "" &&
    Number.isFinite(parsedLimitWarmupExhaustedThreshold) &&
    parsedLimitWarmupExhaustedThreshold >= 0 &&
    parsedLimitWarmupExhaustedThreshold <= 100;
  const parsedLimitWarmupIdleThreshold = Number(draft.limitWarmupIdleThreshold);
  const limitWarmupIdleThresholdValid =
    Number.isFinite(parsedLimitWarmupIdleThreshold) &&
    parsedLimitWarmupIdleThreshold > 0 &&
    parsedLimitWarmupIdleThreshold <= 100;
  const limitWarmupFieldsChanged =
    draft.limitWarmupModel.trim() !== settings.limitWarmupModel ||
    draft.limitWarmupPrompt.trim() !== settings.limitWarmupPrompt ||
    (limitWarmupExhaustedThresholdValid &&
      parsedLimitWarmupExhaustedThreshold !== settings.limitWarmupExhaustedThresholdPercent) ||
    (limitWarmupIdleThresholdValid &&
      parsedLimitWarmupIdleThreshold !== settings.limitWarmupIdleThresholdPercent) ||
    (limitWarmupCooldownValid && parsedLimitWarmupCooldown !== settings.limitWarmupCooldownSeconds);
  const limitWarmupFieldsValid =
    draft.limitWarmupModel.trim().length > 0 &&
    draft.limitWarmupModel.trim().length <= LIMIT_WARMUP_MODEL_MAX_LENGTH &&
    draft.limitWarmupPrompt.trim().length > 0 &&
    draft.limitWarmupPrompt.trim().length <= LIMIT_WARMUP_PROMPT_MAX_LENGTH &&
    limitWarmupExhaustedThresholdValid &&
    limitWarmupIdleThresholdValid &&
    limitWarmupCooldownValid;

  const parsedRelativeAvailabilityPower = Number.parseFloat(draft.relativeAvailabilityPower);
  const relativeAvailabilityPowerValid =
    Number.isFinite(parsedRelativeAvailabilityPower) && parsedRelativeAvailabilityPower > 0;
  const relativeAvailabilityPowerChanged =
    relativeAvailabilityPowerValid && parsedRelativeAvailabilityPower !== settings.relativeAvailabilityPower;

  const relativeAvailabilityTopKTrimmed = draft.relativeAvailabilityTopK.trim();
  const parsedRelativeAvailabilityTopK = Number(relativeAvailabilityTopKTrimmed);
  const relativeAvailabilityTopKValid =
    /^[0-9]+$/.test(relativeAvailabilityTopKTrimmed) &&
    Number.isInteger(parsedRelativeAvailabilityTopK) &&
    parsedRelativeAvailabilityTopK >= 1 &&
    parsedRelativeAvailabilityTopK <= 20;
  const relativeAvailabilityTopKChanged =
    relativeAvailabilityTopKValid && parsedRelativeAvailabilityTopK !== settings.relativeAvailabilityTopK;

  const relativeAvailabilitySelected = settings.routingStrategy === "relative_availability";
  const selectableAccounts = accounts.filter((account) => isSingleAccountRoutingSelectable(account.status));
  const selectedAccount = accounts.find((account) => account.accountId === settings.singleAccountId);
  const blockedSelectedAccount =
    selectedAccount !== undefined && !isSingleAccountRoutingSelectable(selectedAccount.status) ? selectedAccount : null;
  const firstAccountId = selectableAccounts[0]?.accountId;
  const additionalQuotaOverrides = settings.additionalQuotaRoutingPolicies ?? {};
  const knownAdditionalQuotaKeys = new Set((settings.additionalQuotaPolicies ?? []).map((policy) => policy.quotaKey));
  const additionalQuotaRows = [
    ...(settings.additionalQuotaPolicies ?? []).map((policy) => ({
      quotaKey: policy.quotaKey,
      label: policy.displayLabel || policy.quotaKey,
      policy: policy.routingPolicy,
      hasOverride: Object.prototype.hasOwnProperty.call(additionalQuotaOverrides, policy.quotaKey),
    })),
    ...Object.entries(additionalQuotaOverrides).reduce<
      Array<{ quotaKey: string; label: string; policy: AdditionalQuotaRoutingPolicy; hasOverride: boolean }>
    >((rows, [quotaKey, policy]) => {
      if (!knownAdditionalQuotaKeys.has(quotaKey)) {
        rows.push({
          quotaKey,
          label: quotaKey,
          policy,
          hasOverride: true,
        });
      }
      return rows;
    }, []),
  ];
  const parsedStickyPrimaryThreshold = Number.parseFloat(draft.stickyPrimaryThreshold);
  const stickyPrimaryThresholdValid =
    Number.isFinite(parsedStickyPrimaryThreshold) &&
    parsedStickyPrimaryThreshold >= 0 &&
    parsedStickyPrimaryThreshold <= 100;
  const stickyPrimaryThresholdChanged =
    stickyPrimaryThresholdValid &&
    parsedStickyPrimaryThreshold !== (settings.stickyReallocationPrimaryBudgetThresholdPct ?? 95);
  const parsedStickySecondaryThreshold = Number.parseFloat(draft.stickySecondaryThreshold);
  const stickySecondaryThresholdValid =
    Number.isFinite(parsedStickySecondaryThreshold) &&
    parsedStickySecondaryThreshold >= 0 &&
    parsedStickySecondaryThreshold <= 100;
  const stickySecondaryThresholdChanged =
    stickySecondaryThresholdValid &&
    parsedStickySecondaryThreshold !== (settings.stickyReallocationSecondaryBudgetThresholdPct ?? 100);
  const workingDays = parseWorkingDays(settings.weeklyPaceWorkingDays);
  const toggleWorkingDay = (day: number, checked: boolean) => {
    const next = new Set(workingDays);
    if (checked) {
      next.add(day);
    } else if (next.size > 1) {
      next.delete(day);
    }
    save({ weeklyPaceWorkingDays: serializeWorkingDays(next) });
  };

  return (
    <section className="rounded-xl border bg-card p-5">
      <div className="space-y-3">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2.5">
            <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-primary/10">
              <Route className="h-4 w-4 text-primary" aria-hidden="true" />
            </div>
            <div>
              <h3 className="text-sm font-semibold">{t("settings.routing.title")}</h3>
              <p className="text-xs text-muted-foreground">{t("settings.routing.description")}</p>
            </div>
          </div>
        </div>

        <div className="divide-y rounded-lg border">
          <div className="space-y-3 p-3">
            <div className="flex items-center justify-between gap-4">
              <div>
                <p className="text-sm font-medium">{t("settings.routing.warmupModel.label")}</p>
                <p className="text-xs text-muted-foreground">
                  {t("settings.routing.warmupModel.description")}
                </p>
              </div>
            </div>
            <div className="flex flex-col gap-2 sm:flex-row">
              <Input
                value={draft.warmupModel}
                disabled={busy}
                maxLength={WARMUP_MODEL_MAX_LENGTH}
                onChange={(event) => updateDraft({ warmupModel: event.target.value })}
                className="h-8 text-xs"
                aria-label={t("settings.routing.warmupModel.label")}
              />
              <Button
                type="button"
                size="sm"
                variant="outline"
                className="h-8 text-xs sm:w-24"
                disabled={busy || !warmupModelChanged || !warmupModelValid}
                onClick={() => void save({ warmupModel: draft.warmupModel.trim() })}
              >
                {t("settings.routing.warmupModel.save")}
              </Button>
            </div>
          </div>

          <div className="flex items-center justify-between gap-4 p-3">
            <div>
              <p className="text-sm font-medium">{t("settings.routing.upstream.label")}</p>
              <p className="text-xs text-muted-foreground">
                {t("settings.routing.upstream.description")}
              </p>
            </div>
            <Select
              value={settings.upstreamStreamTransport}
              onValueChange={(value) =>
                save({ upstreamStreamTransport: value as "auto" | "http" | "websocket" })
              }
            >
              <SelectTrigger className="h-8 w-44 text-xs" disabled={busy}>
                <SelectValue />
              </SelectTrigger>
              <SelectContent align="end">
                <SelectItem value="auto">{t("settings.routing.upstream.auto")}</SelectItem>
                <SelectItem value="http">{t("settings.routing.upstream.http")}</SelectItem>
                <SelectItem value="websocket">{t("settings.routing.upstream.websocket")}</SelectItem>
              </SelectContent>
            </Select>
          </div>

          <div className="flex items-center justify-between gap-4 p-3">
            <div>
              <p className="text-sm font-medium">{t("settings.routing.fastMode.label")}</p>
              <p className="text-xs text-muted-foreground">{t("settings.routing.fastMode.description")}</p>
            </div>
            <Switch
              checked={settings.prohibitFastMode}
              disabled={busy}
              onCheckedChange={(prohibitFastMode) => save({ prohibitFastMode })}
              aria-label={t("settings.routing.fastMode.ariaLabel")}
            />
          </div>

          <div className="flex items-center justify-between gap-4 p-3">
            <div>
              <p className="text-sm font-medium">{t("settings.routing.httpDownstream.label")}</p>
              <p className="text-xs text-muted-foreground">
                {t("settings.routing.httpDownstream.description")}
              </p>
            </div>
            <Select
              value={settings.httpDownstreamTransportPolicy}
              onValueChange={(value) =>
                save({
                  httpDownstreamTransportPolicy:
                    value as DashboardSettings["httpDownstreamTransportPolicy"],
                })
              }
            >
              <SelectTrigger className="h-8 w-52 text-xs" disabled={busy} aria-label={t("settings.routing.httpDownstream.label")}>
                <SelectValue />
              </SelectTrigger>
              <SelectContent align="end">
                {(["smart", "always_http", "always_websocket", "pinned"] as const).map((value) => (
                  <SelectItem key={value} value={value}>
                    {t(`settings.routing.httpDownstream.policies.${value}`)}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>

          <div className="space-y-2 p-3">
            <div>
              <p className="text-sm font-medium">{t("settings.routing.strategy.label")}</p>
              <p className="text-xs text-muted-foreground">{t("settings.routing.strategy.description")}</p>
            </div>
            <div className="grid gap-2 md:grid-cols-2">
              {[
                "weeklyFirst",
                "capacityWeighted",
                "relativeAvailability",
                "usageWeighted",
                "roundRobin",
                "fillFirst",
                "sequentialDrain",
                "resetDrain",
                "singleAccount",
              ].map((strategy) => {
                const strategyValue = STRATEGY_GUIDE_VALUES[strategy];
                const isSelected = settings.routingStrategy === strategyValue;
                const isDisabled = strategyValue === "single_account" && !settings.singleAccountId && !firstAccountId;
                return (
                  <button
                    key={strategy}
                    type="button"
                    disabled={busy || isDisabled}
                    onClick={() => {
                      if (strategyValue === "single_account") {
                        const selectedAccountId = settings.singleAccountId ?? firstAccountId;
                        if (!selectedAccountId) return;
                        save({ routingStrategy: strategyValue as DashboardSettings["routingStrategy"], singleAccountId: selectedAccountId });
                        return;
                      }
                      save({ routingStrategy: strategyValue as DashboardSettings["routingStrategy"] });
                    }}
                    className={cn(
                      "space-y-0.5 rounded-md border p-2 text-left text-xs transition-colors",
                      isSelected
                        ? "border-primary/40 bg-primary/5"
                        : "border-border/40 hover:border-border hover:bg-muted/30",
                      (busy || isDisabled) && "cursor-not-allowed opacity-50",
                    )}
                    aria-pressed={isSelected}
                  >
                    <span className="flex items-center gap-1.5 font-medium text-foreground text-xs">
                      {isSelected && <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-primary" aria-hidden="true" />}
                      {t(`settings.routing.strategy.${strategy}`)}
                    </span>
                    <span className="block pl-3 text-muted-foreground text-xs">{t(`settings.routing.strategy.guide.${strategy}`)}</span>
                  </button>
                );
              })}
            </div>
            <p className="text-xs text-muted-foreground">{t("settings.routing.strategy.safetyNote")}</p>
          </div>

          <div className="flex flex-col gap-3 p-3 sm:flex-row sm:items-center sm:justify-between">
            <div className="max-w-2xl">
              <p className="text-sm font-medium">{t("settings.routing.subagents.label")}</p>
              <p className="text-xs text-muted-foreground">{t("settings.routing.subagents.description")}</p>
            </div>
            <Select
              value={settings.subagentAccountPreference}
              onValueChange={(value) =>
                save({
                  subagentAccountPreference: value as DashboardSettings["subagentAccountPreference"],
                })
              }
            >
              <SelectTrigger className="h-8 w-full text-xs sm:w-72" disabled={busy} aria-label={t("settings.routing.subagents.label")}>
                <SelectValue />
              </SelectTrigger>
              <SelectContent align="end">
                {(["off", "parent_bound_only", "always"] as const).map((value) => (
                  <SelectItem key={value} value={value}>
                    {t(`settings.routing.subagents.options.${value}`)}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>

          <div className="space-y-3 p-3">
            <div>
              <p className="text-sm font-medium">{t("settings.routing.additionalQuota.title")}</p>
              <p className="text-xs text-muted-foreground">{t("settings.routing.additionalQuota.description")}</p>
            </div>
            <div className="space-y-2">
              {additionalQuotaRows.map(({ quotaKey, label, policy, hasOverride }) => (
                <div key={quotaKey} className="flex flex-col gap-2 sm:flex-row sm:items-center">
                  <div className="min-w-0 flex-1 truncate rounded-md border bg-muted/20 px-2 py-1.5 text-xs">
                    {label}
                  </div>
                  <Select
                    value={policy}
                    onValueChange={(value) =>
                      saveAdditionalQuotaPolicy(quotaKey, value as AdditionalQuotaRoutingPolicy)
                    }
                  >
                    <SelectTrigger
                      className="h-8 w-full text-xs sm:w-36"
                      disabled={busy}
                      aria-label={t("settings.routing.additionalQuota.policyAria", { quotaKey })}
                    >
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent align="end">
                      <SelectItem value="inherit">{t("settings.routing.additionalQuota.policies.inherit")}</SelectItem>
                      <SelectItem value="normal">{t("settings.routing.additionalQuota.policies.normal")}</SelectItem>
                      <SelectItem value="burn_first">{t("settings.routing.additionalQuota.policies.burnFirst")}</SelectItem>
                      <SelectItem value="preserve">{t("settings.routing.additionalQuota.policies.preserve")}</SelectItem>
                    </SelectContent>
                  </Select>
                  {hasOverride ? (
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      className="h-8 text-xs sm:w-20"
                      disabled={busy}
                      onClick={() => removeAdditionalQuotaPolicy(quotaKey)}
                    >
                      {t("settings.routing.additionalQuota.reset")}
                    </Button>
                  ) : null}
                </div>
              ))}
              <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
                <Input
                  value={draft.additionalQuotaKey}
                  disabled={busy}
                  onChange={(event) => updateDraft({ additionalQuotaKey: event.target.value })}
                  className="h-8 text-xs"
                  aria-label={t("settings.routing.additionalQuota.keyAria")}
                  placeholder={t("settings.routing.additionalQuota.keyPlaceholder")}
                />
                <Select
                  value={draft.additionalQuotaPolicy}
                  onValueChange={(value) => updateDraft({ additionalQuotaPolicy: value as AdditionalQuotaRoutingPolicy })}
                >
                  <SelectTrigger
                    className="h-8 w-full text-xs sm:w-36"
                    disabled={busy}
                    aria-label={t("settings.routing.additionalQuota.selectAria")}
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent align="end">
                    <SelectItem value="inherit">{t("settings.routing.additionalQuota.policies.inherit")}</SelectItem>
                    <SelectItem value="normal">{t("settings.routing.additionalQuota.policies.normal")}</SelectItem>
                    <SelectItem value="burn_first">{t("settings.routing.additionalQuota.policies.burnFirst")}</SelectItem>
                    <SelectItem value="preserve">{t("settings.routing.additionalQuota.policies.preserve")}</SelectItem>
                  </SelectContent>
                </Select>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  className="h-8 text-xs sm:w-24"
                  disabled={busy || !draft.additionalQuotaKey.trim()}
                  onClick={() => saveAdditionalQuotaPolicy(draft.additionalQuotaKey, draft.additionalQuotaPolicy)}
                >
                  {t("settings.routing.additionalQuota.save")}
                </Button>
              </div>
            </div>
          </div>

          {relativeAvailabilitySelected ? (
            <>
              <div className="flex flex-col gap-3 p-3 sm:flex-row sm:items-center sm:justify-between">
                <div>
                  <p className="text-sm font-medium">{t("settings.routing.relativeAvailability.powerLabel")}</p>
                  <p className="text-xs text-muted-foreground">
                    {t("settings.routing.relativeAvailability.powerDescription")}
                  </p>
                </div>
                <div className="flex items-center gap-2">
                  <Input
                    aria-label={t("settings.routing.relativeAvailability.powerLabel")}
                    type="number"
                    min={0.1}
                    step={0.1}
                    inputMode="decimal"
                    value={draft.relativeAvailabilityPower}
                    disabled={busy}
                    onChange={(event) => updateDraft({ relativeAvailabilityPower: event.target.value })}
                    onKeyDown={(event) => {
                      if (event.key === "Enter" && relativeAvailabilityPowerChanged) {
                        void save({ relativeAvailabilityPower: parsedRelativeAvailabilityPower });
                      }
                    }}
                    className="h-8 w-28 text-xs"
                  />
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    className="h-8 text-xs"
                    disabled={busy || !relativeAvailabilityPowerChanged}
                    onClick={() => void save({ relativeAvailabilityPower: parsedRelativeAvailabilityPower })}
                  >
                    {t("settings.routing.relativeAvailability.savePower")}
                  </Button>
                </div>
              </div>

              <div className="flex flex-col gap-3 p-3 sm:flex-row sm:items-center sm:justify-between">
                <div>
                  <p className="text-sm font-medium">{t("settings.routing.relativeAvailability.topKLabel")}</p>
                  <p className="text-xs text-muted-foreground">
                    {t("settings.routing.relativeAvailability.topKDescription")}
                  </p>
                </div>
                <div className="flex items-center gap-2">
                  <Input
                    aria-label={t("settings.routing.relativeAvailability.topKLabel")}
                    type="number"
                    min={1}
                    max={20}
                    step={1}
                    inputMode="numeric"
                    value={draft.relativeAvailabilityTopK}
                    disabled={busy}
                    onChange={(event) => updateDraft({ relativeAvailabilityTopK: event.target.value })}
                    onKeyDown={(event) => {
                      if (event.key === "Enter" && relativeAvailabilityTopKChanged) {
                        void save({ relativeAvailabilityTopK: parsedRelativeAvailabilityTopK });
                      }
                    }}
                    className="h-8 w-28 text-xs"
                  />
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    className="h-8 text-xs"
                    disabled={busy || !relativeAvailabilityTopKChanged}
                    onClick={() => void save({ relativeAvailabilityTopK: parsedRelativeAvailabilityTopK })}
                  >
                    {t("settings.routing.relativeAvailability.saveTopK")}
                  </Button>
                </div>
              </div>
            </>
          ) : null}

          {settings.routingStrategy === "single_account" ? (
            <div className="flex flex-col gap-3 p-3 sm:flex-row sm:items-center sm:justify-between">
              <div>
                <p className="text-sm font-medium">{t("settings.routing.singleAccount.label")}</p>
                <p className="text-xs text-muted-foreground">
                  {t("settings.routing.singleAccount.description")}
                </p>
              </div>
              <Select
                value={settings.singleAccountId ?? undefined}
                onValueChange={(value) => save({ singleAccountId: value })}
              >
                <SelectTrigger
                  aria-label={t("settings.routing.singleAccount.label")}
                  className="h-8 w-full text-xs sm:w-64"
                  disabled={busy || accountsLoading || selectableAccounts.length === 0}
                >
                  <SelectValue
                    placeholder={
                      accountsLoading
                        ? t("settings.routing.singleAccount.loading")
                        : t("settings.routing.singleAccount.placeholder")
                    }
                  />
                </SelectTrigger>
                <SelectContent align="end">
                  {blockedSelectedAccount ? (
                    <SelectItem key={blockedSelectedAccount.accountId} value={blockedSelectedAccount.accountId} disabled>
                      {accountLabel(blockedSelectedAccount)}
                    </SelectItem>
                  ) : null}
                  {selectableAccounts.map((account) => (
                    <SelectItem key={account.accountId} value={account.accountId}>
                      {accountLabel(account)}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              {!accountsLoading && selectableAccounts.length === 0 ? (
                <p className="text-xs text-muted-foreground">{t("settings.routing.singleAccount.empty")}</p>
              ) : null}
            </div>
          ) : null}

          <div className="space-y-3 p-3">
            <div>
              <p className="text-sm font-medium">{t("settings.routing.overload.title")}</p>
              <p className="text-xs text-muted-foreground">{t("settings.routing.overload.description")}</p>
            </div>
            <div className="grid gap-2 sm:grid-cols-2">
              <label className="block space-y-1">
                <span className="block text-[11px] font-medium text-muted-foreground">
                  {t("settings.routing.overload.isolationSecondsLabel")}
                </span>
                <Input
                  aria-label={t("settings.routing.overload.isolationSecondsLabel")}
                  type="number"
                  min={0}
                  step={1}
                  inputMode="numeric"
                  className="h-8 text-xs"
                  value={draft.proxyOverloadIsolationSeconds}
                  placeholder={t("settings.routing.overload.inheritPlaceholder")}
                  onChange={(event) => updateDraft({ proxyOverloadIsolationSeconds: event.target.value })}
                />
                <span className="block text-[11px] text-muted-foreground">
                  {t("settings.routing.overload.isolationSecondsDescription")}
                </span>
                <InheritBadge
                  settings={settings}
                  name="proxy_overload_isolation_seconds"
                  field="proxyOverloadIsolationSeconds"
                  busy={busy}
                  onSave={onSave}
                />
              </label>
              <label className="block space-y-1">
                <span className="block text-[11px] font-medium text-muted-foreground">
                  {t("settings.routing.overload.inflightPenaltyPctLabel")}
                </span>
                <Input
                  aria-label={t("settings.routing.overload.inflightPenaltyPctLabel")}
                  type="number"
                  min={0}
                  max={100}
                  step="any"
                  inputMode="decimal"
                  className="h-8 text-xs"
                  value={draft.proxyAccountInflightPenaltyPct}
                  placeholder={t("settings.routing.overload.inheritPlaceholder")}
                  onChange={(event) => updateDraft({ proxyAccountInflightPenaltyPct: event.target.value })}
                />
                <span className="block text-[11px] text-muted-foreground">
                  {t("settings.routing.overload.inflightPenaltyPctDescription")}
                </span>
                <InheritBadge
                  settings={settings}
                  name="proxy_account_inflight_penalty_pct"
                  field="proxyAccountInflightPenaltyPct"
                  busy={busy}
                  onSave={onSave}
                />
              </label>
              <label className="block space-y-1">
                <span className="block text-[11px] font-medium text-muted-foreground">
                  {t("settings.routing.overload.leaseTokenWeightLabel")}
                </span>
                <Input
                  aria-label={t("settings.routing.overload.leaseTokenWeightLabel")}
                  type="number"
                  min={0}
                  step="any"
                  inputMode="decimal"
                  className="h-8 text-xs"
                  value={draft.proxyAccountLeaseTokenWeight}
                  placeholder={t("settings.routing.overload.inheritPlaceholder")}
                  onChange={(event) => updateDraft({ proxyAccountLeaseTokenWeight: event.target.value })}
                />
                <span className="block text-[11px] text-muted-foreground">
                  {t("settings.routing.overload.leaseTokenWeightDescription")}
                </span>
                <InheritBadge
                  settings={settings}
                  name="proxy_account_lease_token_weight"
                  field="proxyAccountLeaseTokenWeight"
                  busy={busy}
                  onSave={onSave}
                />
              </label>
              <label className="block space-y-1">
                <span className="block text-[11px] font-medium text-muted-foreground">
                  {t("settings.routing.overload.leaseTtlSecondsLabel")}
                </span>
                <Input
                  aria-label={t("settings.routing.overload.leaseTtlSecondsLabel")}
                  type="number"
                  min={0}
                  step="any"
                  inputMode="decimal"
                  className="h-8 text-xs"
                  value={draft.proxyAccountLeaseTtlSeconds}
                  placeholder={t("settings.routing.overload.inheritPlaceholder")}
                  onChange={(event) => updateDraft({ proxyAccountLeaseTtlSeconds: event.target.value })}
                />
                <span className="block text-[11px] text-muted-foreground">
                  {t("settings.routing.overload.leaseTtlSecondsDescription")}
                </span>
                <InheritBadge
                  settings={settings}
                  name="proxy_account_lease_ttl_seconds"
                  field="proxyAccountLeaseTtlSeconds"
                  busy={busy}
                  onSave={onSave}
                />
              </label>
            </div>
            <Button
              type="button"
              size="sm"
              variant="outline"
              className="h-8 text-xs sm:w-44"
              disabled={busy || !routingOverloadChanged}
              onClick={() => void save(routingOverloadPatch)}
            >
              {t("settings.routing.overload.save")}
            </Button>
            <div className="flex items-start justify-between gap-4 border-t pt-3">
              <div className="space-y-1">
                <p className="text-sm font-medium">{t("settings.routing.overload.errorRateWeightingLabel")}</p>
                <p className="text-xs text-muted-foreground">
                  {t("settings.routing.overload.errorRateWeightingDescription")}
                </p>
                <InheritBadge
                  settings={settings}
                  name="proxy_account_error_rate_weighting_enabled"
                  field="proxyAccountErrorRateWeightingEnabled"
                  busy={busy}
                  onSave={onSave}
                />
              </div>
              <Switch
                aria-label={t("settings.routing.overload.errorRateWeightingAriaLabel")}
                checked={settings.proxyAccountErrorRateWeightingEnabled}
                disabled={busy}
                onCheckedChange={(checked) => save({ proxyAccountErrorRateWeightingEnabled: checked })}
              />
            </div>
          </div>

          <div className="space-y-3 p-3">
            <div>
              <p className="text-sm font-medium">{t("settings.routing.accountCapacity.title")}</p>
              <p className="text-xs text-muted-foreground">
                {t("settings.routing.accountCapacity.description")}
              </p>
            </div>
            <div className="grid gap-2 sm:grid-cols-3">
              <label className="block space-y-1">
                <span className="block text-[11px] font-medium text-muted-foreground">
                  {t("settings.routing.accountCapacity.responseCreateLabel")}
                </span>
                <Input
                  aria-label={t("settings.routing.accountCapacity.responseCreateLabel")}
                  type="number"
                  min={0}
                  step={1}
                  inputMode="numeric"
                  value={draft.proxyAccountResponseCreateLimit}
                  placeholder={t("settings.routing.accountCapacity.inheritPlaceholder")}
                  disabled={busy}
                  onChange={(event) => updateDraft({ proxyAccountResponseCreateLimit: event.target.value })}
                  className="h-8 text-xs"
                />
                <span className="block text-[11px] text-muted-foreground">
                  {t("settings.routing.accountCapacity.responseCreateDescription")}
                </span>
                <InheritBadge
                  settings={settings}
                  name="proxy_account_response_create_limit"
                  field="proxyAccountResponseCreateLimit"
                  busy={busy}
                  onSave={onSave}
                  fallbackValue={draft.proxyAccountResponseCreateLimit.trim() === "" ? settings.proxyAccountResponseCreateLimitEnvironmentValue : undefined}
                />
              </label>
              <label className="block space-y-1">
                <span className="block text-[11px] font-medium text-muted-foreground">
                  {t("settings.routing.accountCapacity.streamLabel")}
                </span>
                <Input
                  aria-label={t("settings.routing.accountCapacity.streamLabel")}
                  type="number"
                  min={0}
                  step={1}
                  inputMode="numeric"
                  value={draft.proxyAccountStreamLimit}
                  placeholder={t("settings.routing.accountCapacity.inheritPlaceholder")}
                  disabled={busy}
                  onChange={(event) => updateDraft({ proxyAccountStreamLimit: event.target.value })}
                  className="h-8 text-xs"
                />
                <span className="block text-[11px] text-muted-foreground">
                  {t("settings.routing.accountCapacity.streamDescription")}
                </span>
                <InheritBadge
                  settings={settings}
                  name="proxy_account_stream_limit"
                  field="proxyAccountStreamLimit"
                  busy={busy}
                  onSave={onSave}
                  resetBlockedReason={streamLimitResetBlockedReason}
                  fallbackValue={draft.proxyAccountStreamLimit.trim() === "" ? settings.proxyAccountStreamLimitEnvironmentValue : undefined}
                />
              </label>
              <label className="block space-y-1">
                <span className="block text-[11px] font-medium text-muted-foreground">
                  {t("settings.routing.accountCapacity.streamRecoveryReserveLabel")}
                </span>
                <Input
                  aria-label={t("settings.routing.accountCapacity.streamRecoveryReserveLabel")}
                  type="number"
                  min={0}
                  step={1}
                  inputMode="numeric"
                  value={draft.proxyAccountStreamRecoveryReserve}
                  placeholder={t("settings.routing.accountCapacity.inheritPlaceholder")}
                  disabled={busy}
                  onChange={(event) => updateDraft({ proxyAccountStreamRecoveryReserve: event.target.value })}
                  className="h-8 text-xs"
                />
                <span className="block text-[11px] text-muted-foreground">
                  {t("settings.routing.accountCapacity.streamRecoveryReserveDescription")}
                </span>
                <InheritBadge
                  settings={settings}
                  name="proxy_account_stream_recovery_reserve"
                  field="proxyAccountStreamRecoveryReserve"
                  busy={busy}
                  onSave={onSave}
                  resetBlockedReason={streamRecoveryReserveResetBlockedReason}
                  fallbackValue={draft.proxyAccountStreamRecoveryReserve.trim() === "" ? settings.proxyAccountStreamRecoveryReserveEnvironmentValue : undefined}
                />
              </label>
              <label className="block space-y-1">
                <span className="block text-[11px] font-medium text-muted-foreground">
                  {t("settings.routing.accountCapacity.fairShareThresholdLabel")}
                </span>
                <Input
                  aria-label={t("settings.routing.accountCapacity.fairShareThresholdLabel")}
                  type="number"
                  min={0}
                  max={100}
                  step={1}
                  inputMode="numeric"
                  value={draft.proxyApiKeyFairShareCongestionThresholdPct}
                  placeholder={t("settings.routing.accountCapacity.inheritPlaceholder")}
                  disabled={busy}
                  onChange={(event) =>
                    updateDraft({ proxyApiKeyFairShareCongestionThresholdPct: event.target.value })
                  }
                  className="h-8 text-xs"
                />
                <span className="block text-[11px] text-muted-foreground">
                  {t("settings.routing.accountCapacity.fairShareThresholdDescription")}
                </span>
                <InheritBadge
                  settings={settings}
                  name="proxy_api_key_fair_share_congestion_threshold_pct"
                  field="proxyApiKeyFairShareCongestionThresholdPct"
                  busy={busy}
                  onSave={onSave}
                  fallbackValue={draft.proxyApiKeyFairShareCongestionThresholdPct.trim() === "" ? settings.proxyApiKeyFairShareCongestionThresholdPctEnvironmentValue : undefined}
                />
              </label>
            </div>
            <Button
              type="button"
              size="sm"
              variant="outline"
              className="h-8 text-xs sm:w-40"
              disabled={busy || !accountCapacityLimitsChanged}
              onClick={() => void save(accountCapacityPatch)}
            >
              {t("settings.routing.accountCapacity.save")}
            </Button>
          </div>

          <div className="space-y-2 p-3">
            <div className="flex items-center justify-between gap-4">
              <div>
                <p className="text-sm font-medium">{t("settings.routing.stickyThreads.label")}</p>
                <p className="text-xs text-muted-foreground">{t("settings.routing.stickyThreads.description")}</p>
              </div>
              <Switch
                aria-label={t("settings.routing.stickyThreads.ariaLabel")}
                checked={settings.stickyThreadsEnabled}
                disabled={busy}
                onCheckedChange={(checked) => save({ stickyThreadsEnabled: checked })}
              />
            </div>
            <p className="text-xs text-muted-foreground">
              {t("settings.routing.stickyThreads.hardAffinityNote")}
            </p>
          </div>

          <div className="space-y-1 p-3">
            <p className="text-sm font-medium">{t("settings.routing.quotaWindows.title")}</p>
            <p className="text-xs text-muted-foreground">{t("settings.routing.quotaWindows.explainer")}</p>
          </div>

          <div className="flex flex-col gap-3 p-3 sm:flex-row sm:items-center sm:justify-between">
            <div>
              <p className="text-sm font-medium">{t("settings.routing.stickyThresholds.primaryLabel")}</p>
              <p className="text-xs text-muted-foreground">{t("settings.routing.stickyThresholds.primaryDescription")}</p>
              {stickyPrimaryThresholdValid ? (
                <p className="text-xs text-muted-foreground">
                  {t(
                    "settings.routing.stickyThresholds.usedRemainingHint",
                    thresholdHintValues(parsedStickyPrimaryThreshold),
                  )}
                </p>
              ) : null}
            </div>
            <div className="flex items-center gap-2">
              <Input
                aria-label={t("settings.routing.stickyThresholds.primaryLabel")}
                type="number"
                min={0}
                max={100}
                step={0.1}
                inputMode="decimal"
                value={draft.stickyPrimaryThreshold}
                disabled={busy}
                onChange={(event) => updateDraft({ stickyPrimaryThreshold: event.target.value })}
                onKeyDown={(event) => {
                  if (event.key === "Enter" && stickyPrimaryThresholdChanged) {
                    void save({
                      stickyReallocationPrimaryBudgetThresholdPct: parsedStickyPrimaryThreshold,
                    });
                  }
                }}
                className="h-8 w-28 text-xs"
              />
              <Button
                type="button"
                size="sm"
                variant="outline"
                className="h-8 text-xs"
                disabled={busy || !stickyPrimaryThresholdChanged}
                onClick={() =>
                  void save({
                    stickyReallocationPrimaryBudgetThresholdPct: parsedStickyPrimaryThreshold,
                  })
                }
              >
                {t("settings.routing.stickyThresholds.savePrimary")}
              </Button>
            </div>
          </div>

          <div className="flex flex-col gap-3 p-3 sm:flex-row sm:items-center sm:justify-between">
            <div>
              <p className="text-sm font-medium">{t("settings.routing.stickyThresholds.secondaryLabel")}</p>
              <p className="text-xs text-muted-foreground">{t("settings.routing.stickyThresholds.secondaryDescription")}</p>
              {stickySecondaryThresholdValid ? (
                <p className="text-xs text-muted-foreground">
                  {t(
                    "settings.routing.stickyThresholds.usedRemainingHint",
                    thresholdHintValues(parsedStickySecondaryThreshold),
                  )}
                </p>
              ) : null}
            </div>
            <div className="flex items-center gap-2">
              <Input
                aria-label={t("settings.routing.stickyThresholds.secondaryLabel")}
                type="number"
                min={0}
                max={100}
                step={0.1}
                inputMode="decimal"
                value={draft.stickySecondaryThreshold}
                disabled={busy}
                onChange={(event) => updateDraft({ stickySecondaryThreshold: event.target.value })}
                onKeyDown={(event) => {
                  if (event.key === "Enter" && stickySecondaryThresholdChanged) {
                    void save({
                      stickyReallocationSecondaryBudgetThresholdPct: parsedStickySecondaryThreshold,
                    });
                  }
                }}
                className="h-8 w-28 text-xs"
              />
              <Button
                type="button"
                size="sm"
                variant="outline"
                className="h-8 text-xs"
                disabled={busy || !stickySecondaryThresholdChanged}
                onClick={() =>
                  void save({
                    stickyReallocationSecondaryBudgetThresholdPct: parsedStickySecondaryThreshold,
                  })
                }
              >
                {t("settings.routing.stickyThresholds.saveSecondary")}
              </Button>
            </div>
          </div>

          <div className="flex items-center justify-between p-3">
            <div>
              <p className="text-sm font-medium">{t("settings.routing.preferEarlier.label")}</p>
              <p className="text-xs text-muted-foreground">{t("settings.routing.preferEarlier.description")}</p>
            </div>
            <div className="flex items-center gap-3">
              <Select
                value={settings.preferEarlierResetWindow}
                onValueChange={(value) => save({ preferEarlierResetWindow: value as "primary" | "secondary" })}
              >
                <SelectTrigger
                  aria-label={t("settings.routing.preferEarlier.windowAria")}
                  className="h-8 w-36 text-xs"
                  disabled={busy || !settings.preferEarlierResetAccounts}
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent align="end">
                  <SelectItem value="secondary">{t("settings.routing.quotaWindows.weekly")}</SelectItem>
                  <SelectItem value="primary">{t("settings.routing.quotaWindows.fiveHour")}</SelectItem>
                </SelectContent>
              </Select>
              <Switch
                aria-label={t("settings.routing.preferEarlier.ariaLabel")}
                checked={settings.preferEarlierResetAccounts}
                disabled={busy}
                onCheckedChange={(checked) => save({ preferEarlierResetAccounts: checked })}
              />
            </div>
          </div>

          <div className="flex flex-col gap-3 p-3 sm:flex-row sm:items-center sm:justify-between">
            <div>
              <p className="text-sm font-medium">{t("settings.routing.workingDays.label")}</p>
              <p className="text-xs text-muted-foreground">{t("settings.routing.workingDays.description")}</p>
            </div>
            <div className="grid grid-cols-7 gap-1">
              {WEEKDAYS.map((day) => (
                <label
                  key={day.value}
                  className="flex min-w-0 flex-col items-center gap-1 rounded-md border bg-background px-2 py-1.5 text-[11px] font-medium"
                >
                  <Checkbox
                    aria-label={t("settings.routing.workingDays.dayAria", {
                      day: t(`settings.routing.workingDays.days.${day.key}`),
                    })}
                    checked={workingDays.has(day.value)}
                    disabled={busy || (workingDays.size === 1 && workingDays.has(day.value))}
                    onCheckedChange={(checked) => toggleWorkingDay(day.value, checked === true)}
                  />
                  {t(`settings.routing.workingDays.days.${day.key}`)}
                </label>
              ))}
            </div>
          </div>

          <div className="flex flex-col gap-3 p-3 sm:flex-row sm:items-center sm:justify-between">
            <div>
              <p className="text-sm font-medium">{t("settings.routing.paceSmoothing.label")}</p>
              <p className="text-xs text-muted-foreground">{t("settings.routing.paceSmoothing.description")}</p>
            </div>
            <Select
              value={String(settings.weeklyPaceSmoothingMinutes)}
              onValueChange={(value) =>
                save({ weeklyPaceSmoothingMinutes: Number(value) as SettingsUpdateRequest["weeklyPaceSmoothingMinutes"] })
              }
            >
              <SelectTrigger
                aria-label={t("settings.routing.paceSmoothing.label")}
                className="h-8 w-full text-xs sm:w-32"
                disabled={busy}
              >
                <SelectValue />
              </SelectTrigger>
              <SelectContent align="end">
                {WEEKLY_PACE_SMOOTHING_OPTIONS.map((option) => (
                  <SelectItem key={option.value} value={String(option.value)}>
                    {option.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>

          <div className="space-y-4 p-3">
            {/* --- Section header --- */}
            <div className="flex items-center gap-2">
              <Zap className="h-4 w-4 shrink-0 text-primary" aria-hidden="true" />
              <div>
                <p className="text-sm font-medium">{t("settings.routing.limitWarmup.label")}</p>
                <p className="text-xs text-muted-foreground">{t("settings.routing.limitWarmup.description")}</p>
              </div>
              <Switch
                aria-label={t("settings.routing.limitWarmup.ariaLabel")}
                checked={settings.limitWarmupEnabled}
                disabled={busy}
                onCheckedChange={(checked) => save({ limitWarmupEnabled: checked })}
                className="ml-auto"
              />
            </div>

            <>
                {/* --- Shared warm-up settings --- */}
                <div className="grid gap-2 sm:grid-cols-[10rem_minmax(0,1fr)_7rem_7rem]">
                  <div className="space-y-1">
                    <span className="block text-[11px] font-medium text-muted-foreground">{t("settings.routing.limitWarmup.shared.windowsLabel")}</span>
                    <Select
                      value={settings.limitWarmupWindows}
                      onValueChange={(value) => save({ limitWarmupWindows: value as "primary" | "secondary" | "both" })}
                    >
                      <SelectTrigger className="h-8 text-xs" disabled={busy} aria-label={t("settings.routing.limitWarmup.shared.windowsAria")}>
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent align="start">
                        <SelectItem value="both">{t("settings.routing.limitWarmup.windows.both")}</SelectItem>
                        <SelectItem value="primary">{t("settings.routing.limitWarmup.windows.primary")}</SelectItem>
                        <SelectItem value="secondary">{t("settings.routing.limitWarmup.windows.secondary")}</SelectItem>
                      </SelectContent>
                    </Select>
                  </div>
                  <label className="block space-y-1">
                    <span className="block text-[11px] font-medium text-muted-foreground">{t("settings.routing.limitWarmup.shared.modelLabel")}</span>
                    <Input
                      value={draft.limitWarmupModel}
                      disabled={busy}
                      maxLength={LIMIT_WARMUP_MODEL_MAX_LENGTH}
                      onChange={(event) => updateDraft({ limitWarmupModel: event.target.value })}
                      className="h-8 text-xs"
                      aria-label={t("settings.routing.limitWarmup.modelAria")}
                    />
                  </label>
                  <label className="block space-y-1">
                    <span className="block text-[11px] font-medium text-muted-foreground">{t("settings.routing.limitWarmup.shared.cooldownLabel")}</span>
                    <Input
                      type="number"
                      min={60}
                      step={60}
                      inputMode="numeric"
                      value={draft.limitWarmupCooldown}
                      disabled={busy}
                      onChange={(event) => updateDraft({ limitWarmupCooldown: event.target.value })}
                      className="h-8 text-xs"
                      aria-label={t("settings.routing.limitWarmup.cooldownAria")}
                    />
                  </label>
                  <label className="block space-y-1">
                    <span className="block text-[11px] font-medium text-muted-foreground">{t("settings.routing.limitWarmup.shared.promptLabel")}</span>
                    <Input
                      value={draft.limitWarmupPrompt}
                      disabled={busy}
                      maxLength={LIMIT_WARMUP_PROMPT_MAX_LENGTH}
                      onChange={(event) => updateDraft({ limitWarmupPrompt: event.target.value })}
                      className="h-8 text-xs"
                      aria-label={t("settings.routing.limitWarmup.promptAria")}
                    />
                  </label>
                </div>

                {/* --- Two warm-up modes side by side --- */}
                <div className="grid gap-2 sm:grid-cols-2">
                  {/* Mode 1: Reset-confirmed warm-up */}
                  <div className="space-y-2 rounded-lg border border-border/60 p-2.5">
                    <div className="flex items-center gap-2">
                      <Badge variant="secondary" className="text-[10px]">{t("settings.routing.limitWarmup.resetConfirmed.badge")}</Badge>
                      <p className="text-xs font-medium">{t("settings.routing.limitWarmup.resetConfirmed.title")}</p>
                    </div>
                    <p className="text-[11px] text-muted-foreground">
                      {t("settings.routing.limitWarmup.resetConfirmed.description")}
                    </p>
                    <label className="flex items-center gap-2">
                      <span className="text-[11px] font-medium text-muted-foreground whitespace-nowrap">{t("settings.routing.limitWarmup.resetConfirmed.thresholdLabel")}</span>
                      <Input
                        type="number"
                        min={0}
                        max={100}
                        step={0.1}
                        inputMode="decimal"
                        value={draft.limitWarmupExhaustedThreshold}
                        disabled={busy}
                        onChange={(event) => updateDraft({ limitWarmupExhaustedThreshold: event.target.value })}
                        className="h-8 w-full text-xs"
                        aria-label={t("settings.routing.limitWarmup.resetConfirmed.thresholdAria")}
                      />
                    </label>
                  </div>

                  {/* Mode 2: Staggered idle warm-up */}
                  <div className="space-y-2 rounded-lg border border-border/60 p-2.5">
                    <div className="flex items-center gap-2">
                      <Badge variant="secondary" className="text-[10px]">{t("settings.routing.limitWarmup.staggeredIdle.badge")}</Badge>
                      <p className="text-xs font-medium">{t("settings.routing.limitWarmup.staggeredIdle.title")}</p>
                      <Switch
                        aria-label={t("settings.routing.limitWarmup.staggeredIdle.toggleAria")}
                        checked={settings.limitWarmupStaggeredIdleEnabled}
                        disabled={busy}
                        onCheckedChange={(checked) => save({ limitWarmupStaggeredIdleEnabled: checked })}
                        className="ml-auto"
                      />
                    </div>
                    {settings.limitWarmupStaggeredIdleEnabled ? (
                      <>
                        <p className="text-[11px] text-muted-foreground">
                          {t("settings.routing.limitWarmup.staggeredIdle.description")}
                        </p>
                        <label className="flex items-center gap-2">
                          <span className="text-[11px] font-medium text-muted-foreground whitespace-nowrap">{t("settings.routing.limitWarmup.staggeredIdle.thresholdLabel")}</span>
                          <Input
                            type="number"
                            min={0.1}
                            max={100}
                            step={0.1}
                            inputMode="decimal"
                            value={draft.limitWarmupIdleThreshold}
                            disabled={busy}
                            onChange={(event) => updateDraft({ limitWarmupIdleThreshold: event.target.value })}
                            className="h-8 w-full text-xs"
                            aria-label={t("settings.routing.limitWarmup.staggeredIdle.thresholdAria")}
                          />
                        </label>
                      </>
                    ) : (
                      <p className="text-[11px] text-muted-foreground">
                        {t("settings.routing.limitWarmup.staggeredIdle.disabledDescription")}
                      </p>
                    )}
                  </div>
                </div>

                {/* --- Save button --- */}
                <div className="flex justify-end">
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    className="h-8 text-xs sm:w-24"
                    disabled={busy || !limitWarmupFieldsChanged || !limitWarmupFieldsValid}
                    aria-label={t("settings.routing.limitWarmup.saveAria")}
                    onClick={() =>
                      void save({
                        limitWarmupModel: draft.limitWarmupModel.trim(),
                        limitWarmupPrompt: draft.limitWarmupPrompt.trim(),
                        limitWarmupExhaustedThresholdPercent: parsedLimitWarmupExhaustedThreshold,
                        limitWarmupIdleThresholdPercent: parsedLimitWarmupIdleThreshold,
                        limitWarmupCooldownSeconds: parsedLimitWarmupCooldown,
                      })
                    }
                  >
                    {t("settings.routing.limitWarmup.save")}
                  </Button>
                </div>
              </>
          </div>

          <div className="flex flex-col gap-3 p-3 sm:flex-row sm:items-center sm:justify-between">
            <div>
              <p className="text-sm font-medium">{t("settings.routing.promptCacheTtl.label")}</p>
              <p className="text-xs text-muted-foreground">
                {t("settings.routing.promptCacheTtl.description")}
              </p>
            </div>
            <div className="flex items-center gap-2">
              <Input
                aria-label={t("settings.routing.promptCacheTtl.label")}
                type="number"
                min={1}
                step={1}
                inputMode="numeric"
                value={draft.cacheAffinityTtl}
                disabled={busy}
                onChange={(event) => updateDraft({ cacheAffinityTtl: event.target.value })}
                onKeyDown={(event) => {
                  if (event.key === "Enter" && cacheAffinityTtlChanged) {
                    void save({ openaiCacheAffinityMaxAgeSeconds: parsedCacheAffinityTtl });
                  }
                }}
                className="h-8 w-28 text-xs"
              />
              <Button
                type="button"
                size="sm"
                variant="outline"
                className="h-8 text-xs"
                disabled={busy || !cacheAffinityTtlChanged}
                onClick={() => void save({ openaiCacheAffinityMaxAgeSeconds: parsedCacheAffinityTtl })}
              >
                {t("settings.routing.promptCacheTtl.save")}
              </Button>
            </div>
          </div>

        </div>
      </div>
    </section>
  );
}
