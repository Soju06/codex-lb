import { z } from "zod";

const UsageTrendPointSchema = z.object({
  t: z.iso.datetime({ offset: true }),
  v: z.number(),
});

const AccountUsageSchema = z.object({
  primaryRemainingPercent: z.number().nullable(),
  secondaryRemainingPercent: z.number().nullable(),
  monthlyRemainingPercent: z.number().nullable().optional(),
});

const AccountRequestUsageSchema = z.object({
  requestCount: z.number().int().nonnegative(),
  totalTokens: z.number().int().nonnegative(),
  cachedInputTokens: z.number().int().nonnegative(),
  totalCostUsd: z.number().nonnegative(),
});

export const AccountUsageResetCreditsSchema = z.object({
  availableCount: z.number().int().nonnegative(),
});

export const AccountUsageResetCreditsResponseSchema = z.object({
  accountId: z.string(),
  rateLimitResetCredits: AccountUsageResetCreditsSchema,
});

const AccountTokenStatusSchema = z.object({
  expiresAt: z.iso.datetime({ offset: true }).nullable().optional(),
  state: z.string().nullable().optional(),
});

const AccountAuthSchema = z.object({
  access: AccountTokenStatusSchema.nullable().optional(),
  refresh: AccountTokenStatusSchema.nullable().optional(),
  idToken: AccountTokenStatusSchema.nullable().optional(),
});

const AccountLimitWarmupStatusSchema = z.object({
  window: z.enum(["primary", "secondary"]).or(z.string()),
  resetAt: z.number().int(),
  status: z.string(),
  model: z.string(),
  attemptedAt: z.iso.datetime({ offset: true }),
  completedAt: z.iso.datetime({ offset: true }).nullable().optional(),
  errorCode: z.string().nullable().optional(),
  errorMessage: z.string().nullable().optional(),
});

const AccountAdditionalWindowSchema = z.object({
  usedPercent: z.number(),
  resetAt: z.number().nullable().optional(),
  windowMinutes: z.number().nullable().optional(),
});

export const AccountAdditionalQuotaSchema = z.object({
  quotaKey: z.string().nullable().optional(),
  limitName: z.string(),
  meteredFeature: z.string(),
  displayLabel: z.string().nullable().optional(),
  routingPolicy: z.enum(["inherit", "normal", "burn_first", "preserve"]).nullable().optional(),
  primaryWindow: AccountAdditionalWindowSchema.nullable().optional(),
  secondaryWindow: AccountAdditionalWindowSchema.nullable().optional(),
});

// A maximum-used cap: 100 keeps nothing back, and 0 is rejected because it would block every request.
const UsageLimitPercentSchema = z.number().gt(0).max(100);

export const AccountSubscriptionInfoRequestSchema = z.object({
  subscriptionExpiresOn: z.iso.date().nullable(),
  sellerUrl: z.string().trim().max(4096).transform((s) => s || null).nullable().refine((value) => {
    if (!value) return true;
    try {
      const url = new URL(value);
      return ["http:", "https:"].includes(url.protocol) && !!url.hostname && !url.username && !url.password;
    } catch { return false; }
  }),
});
export type AccountSubscriptionInfoRequest = z.infer<typeof AccountSubscriptionInfoRequestSchema>;
export const AccountSubscriptionInfoResponseSchema = z.object({
  accountId: z.string(),
  subscriptionExpiresOn: z.iso.date().nullable(),
  sellerUrl: z.string().nullable(),
});

export const AccountSummarySchema = z.object({
  subscriptionExpiresOn: z.iso.date().nullable().optional(),
  sellerUrl: z.string().nullable().optional(),
  accountId: z.string(),
  chatgptAccountId: z.string().nullable().optional(),
  email: z.string(),
  alias: z.string().nullable().optional(),
  displayName: z.string(),
  workspaceId: z.string().nullable().optional(),
  workspaceLabel: z.string().nullable().optional(),
  seatType: z.string().nullable().optional(),
  planType: z.string(),
  routingPolicy: z.enum(["normal", "burn_first", "preserve"]).optional(),
  usageLimitEnabled: z.boolean().optional(),
  usageLimitPercent: UsageLimitPercentSchema.nullable().optional(),
  usageLimit5HPercent: UsageLimitPercentSchema.nullable().optional(),
  usageLimitWeeklyPercent: UsageLimitPercentSchema.nullable().optional(),
  effectiveLimitPrimary: z.number().nullable().optional(),
  effectiveLimitSecondary: z.number().nullable().optional(),
  effectiveLimitMonthly: z.number().nullable().optional(),
  usageLimitState: z.enum(["disabled", "available", "reached", "data_unavailable"]).optional(),
  status: z.string(),
  securityWorkAuthorized: z.boolean().optional(),
  usage: AccountUsageSchema.nullable().optional(),
  resetAtPrimary: z.iso.datetime({ offset: true }).nullable().optional(),
  resetAtSecondary: z.iso.datetime({ offset: true }).nullable().optional(),
  resetAtMonthly: z.iso.datetime({ offset: true }).nullable().optional(),
  windowMinutesPrimary: z.number().nullable().optional(),
  windowMinutesSecondary: z.number().nullable().optional(),
  windowMinutesMonthly: z.number().nullable().optional(),
  capacityCreditsPrimary: z.number().nullable().optional(),
  remainingCreditsPrimary: z.number().nullable().optional(),
  capacityCreditsSecondary: z.number().nullable().optional(),
  remainingCreditsSecondary: z.number().nullable().optional(),
  capacityCreditsMonthly: z.number().nullable().optional(),
  remainingCreditsMonthly: z.number().nullable().optional(),
  creditsHas: z.boolean().nullable().optional(),
  creditsUnlimited: z.boolean().nullable().optional(),
  creditsBalance: z.number().nullable().optional(),
  requestUsage: AccountRequestUsageSchema.nullable().optional(),
  auth: AccountAuthSchema.nullable().optional(),
  additionalQuotas: z.array(AccountAdditionalQuotaSchema).default([]),
  limitWarmupEnabled: z.boolean().default(false),
  limitWarmup: AccountLimitWarmupStatusSchema.nullable().optional(),
  isEmailDuplicate: z.boolean().optional(),
  availableResetCredits: z.number().nullable().optional(),
  resetCreditNearestExpiresAt: z.iso.datetime({ offset: true }).nullable().optional(),
});

const RateLimitResetCreditItemSchema = z.object({
  id: z.string(),
  status: z.string().nullable().optional(),
  resetType: z.string().nullable().optional(),
  grantedAt: z.iso.datetime({ offset: true }).nullable().optional(),
  expiresAt: z.iso.datetime({ offset: true }).nullable().optional(),
  title: z.string().nullable().optional(),
  description: z.string().nullable().optional(),
  redeemedAt: z.iso.datetime({ offset: true }).nullable().optional(),
  redeemStartedAt: z.iso.datetime({ offset: true }).nullable().optional(),
});

export const RateLimitResetCreditsSnapshotSchema = z.object({
  availableCount: z.number(),
  nearestExpiresAt: z.iso.datetime({ offset: true }).nullable(),
  credits: z.array(RateLimitResetCreditItemSchema),
});

export const ConsumeRateLimitResetCreditResponseSchema = z.object({
  code: z.string().nullable().optional(),
  windowsReset: z.number().nullable().optional(),
  redeemedAt: z.iso.datetime({ offset: true }).nullable(),
});

export const AccountTrendsResponseSchema = z.object({
  accountId: z.string(),
  primary: z.array(UsageTrendPointSchema),
  secondary: z.array(UsageTrendPointSchema),
  secondaryScheduled: z.array(UsageTrendPointSchema).default([]),
});

export const AccountsResponseSchema = z.object({
  accounts: z.array(AccountSummarySchema),
});

export const AccountImportResponseSchema = z.object({
  accountId: z.string(),
  email: z.string(),
  workspaceId: z.string().nullable().optional(),
  workspaceLabel: z.string().nullable().optional(),
  seatType: z.string().nullable().optional(),
  planType: z.string(),
  status: z.string(),
});

const OpenCodeOAuthAuthSchema = z.object({
  type: z.literal("oauth"),
  refresh: z.string(),
  access: z.string(),
  expires: z.number().int().nonnegative(),
  accountId: z.string().nullable().optional(),
});

const OpenCodeAuthJsonSchema = z.object({
  openai: OpenCodeOAuthAuthSchema,
});

const AccountOpenCodeAuthExportAccountSchema = z.object({
  accountId: z.string(),
  chatgptAccountId: z.string().nullable().optional(),
  email: z.string(),
});

const CodexAuthTokensSchema = z.object({
  id_token: z.string(),
  access_token: z.string(),
  refresh_token: z.string(),
  account_id: z.string().nullable().optional(),
});

const CodexAuthJsonSchema = z.object({
  auth_mode: z.string(),
  OPENAI_API_KEY: z.string().nullable().optional(),
  tokens: CodexAuthTokensSchema,
  last_refresh: z.string(),
});

const AccountAuthExportTokensSchema = z.object({
  idToken: z.string(),
  accessToken: z.string(),
  refreshToken: z.string(),
  expiresAtMs: z.number().int().nonnegative(),
});

export const AccountAuthExportResponseSchema = z.object({
  filename: z.string(),
  account: AccountOpenCodeAuthExportAccountSchema,
  tokens: AccountAuthExportTokensSchema,
  codexAuthJson: CodexAuthJsonSchema,
  opencodeAuthJson: OpenCodeAuthJsonSchema,
});

export const AccountActionResponseSchema = z.object({
  status: z.string(),
});

export const AccountRoutingObservationSchema = z.object({
  accountId: z.string(),
  scope: z.literal("replica_local"),
  healthTier: z.number().int(),
  inflightStreams: z.number().int().nonnegative(),
  inflightResponseCreates: z.number().int().nonnegative(),
  recentErrors: z.number().int().nonnegative(),
  lastSelectedAt: z.iso.datetime({ offset: true }).nullable(),
  cooldownUntil: z.iso.datetime({ offset: true }).nullable(),
  overloadBackoffUntil: z.iso.datetime({ offset: true }).nullable(),
  burstBackoffUntil: z.iso.datetime({ offset: true }).nullable(),
});

export const AccountProbeRequestSchema = z.object({
  model: z.string().min(1).optional(),
  mode: z.enum(["wakeup", "completion"]).optional(),
});

export const AccountProbeResponseSchema = z.object({
  status: z.string(),
  accountId: z.string(),
  probeStatusCode: z.number().int().nullable(),
  primaryUsedPercentBefore: z.number().nullable(),
  primaryUsedPercentAfter: z.number().nullable(),
  secondaryUsedPercentBefore: z.number().nullable(),
  secondaryUsedPercentAfter: z.number().nullable(),
  accountStatusBefore: z.string(),
  accountStatusAfter: z.string(),
  model: z.string().nullable().optional(),
  outcome: z.enum(["completed", "failed", "incomplete"]).nullable().optional(),
  latencyMs: z.number().int().nonnegative().nullable().optional(),
  errorCode: z.string().nullable().optional(),
  errorMessage: z.string().nullable().optional(),
});

export const AccountUsageResetConsumeRequestSchema = z.object({
  redeemRequestId: z.string().trim().min(1).optional(),
});

export const AccountUsageResetConsumeResponseSchema = z.object({
  status: z.string(),
  accountId: z.string(),
  code: z.string(),
  windowsReset: z.number().int().nonnegative(),
  usageWritten: z.boolean(),
  primaryUsedPercentBefore: z.number().nullable(),
  primaryUsedPercentAfter: z.number().nullable(),
  secondaryUsedPercentBefore: z.number().nullable(),
  secondaryUsedPercentAfter: z.number().nullable(),
  accountStatusBefore: z.string(),
  accountStatusAfter: z.string(),
});

const AccountRoutingPolicySchema = z.enum(["normal", "burn_first", "preserve"]);

export const AccountAliasRequestSchema = z.object({
  alias: z.string().max(255).nullable(),
});

export const AccountAliasResponseSchema = z.object({
  accountId: z.string(),
  alias: z.string().nullable(),
});

export const AccountLimitWarmupUpdateRequestSchema = z.object({
  enabled: z.boolean(),
});

export const AccountLimitWarmupUpdateResponseSchema = z.object({
  status: z.string(),
  enabled: z.boolean(),
});

export const AccountRoutingPolicyUpdateRequestSchema = z.object({
  routingPolicy: AccountRoutingPolicySchema,
});

export const AccountRoutingPolicyUpdateResponseSchema = z.object({
  accountId: z.string(),
  routingPolicy: AccountRoutingPolicySchema,
});

// An omitted percentage keeps the saved value; null clears it.
export const AccountUsageLimitUpdateRequestSchema = z.object({
  enabled: z.boolean(),
  percent: UsageLimitPercentSchema.nullable().optional(),
  percent5H: UsageLimitPercentSchema.nullable().optional(),
  percentWeekly: UsageLimitPercentSchema.nullable().optional(),
});

export const AccountUsageLimitUpdateResponseSchema = z.object({
  accountId: z.string(),
  enabled: z.boolean(),
  percent: UsageLimitPercentSchema.nullable(),
  percent5H: UsageLimitPercentSchema.nullable(),
  percentWeekly: UsageLimitPercentSchema.nullable(),
});

export const AccountUpdateRequestSchema = z.object({
  securityWorkAuthorized: z.boolean().optional(),
});

export const OauthStartRequestSchema = z.object({
  forceMethod: z.string().optional(),
  accountId: z.string().optional(),
});

export const OauthStartResponseSchema = z.object({
  flowId: z.string().nullable().optional(),
  method: z.string(),
  authorizationUrl: z.string().nullable(),
  callbackUrl: z.string().nullable(),
  verificationUrl: z.string().nullable(),
  userCode: z.string().nullable(),
  deviceAuthId: z.string().nullable(),
  intervalSeconds: z.number().nullable(),
  expiresInSeconds: z.number().nullable(),
});

export const OauthStatusResponseSchema = z.object({
  status: z.string(),
  errorMessage: z.string().nullable(),
});

export const OauthCompleteRequestSchema = z.object({
  flowId: z.string().optional(),
  deviceAuthId: z.string().optional(),
  userCode: z.string().optional(),
});

export const OauthCompleteResponseSchema = z.object({
  status: z.string(),
  errorMessage: z.string().nullable().optional(),
});

export const ManualOauthCallbackRequestSchema = z.object({
  callbackUrl: z.string(),
  flowId: z.string().optional(),
});

export const ManualOauthCallbackResponseSchema = z.object({
  status: z.string(),
  errorMessage: z.string().nullable(),
});

export const RuntimeConnectAddressResponseSchema = z.object({
  connectAddress: z.string(),
});

export const OAuthStateSchema = z.object({
  flowId: z.string().nullable().optional(),
  status: z.enum(["idle", "starting", "pending", "success", "error"]),
  method: z.enum(["browser", "device"]).nullable(),
  authorizationUrl: z.string().nullable(),
  callbackUrl: z.string().nullable(),
  verificationUrl: z.string().nullable(),
  userCode: z.string().nullable(),
  deviceAuthId: z.string().nullable(),
  intervalSeconds: z.number().nullable(),
  expiresInSeconds: z.number().nullable(),
  errorMessage: z.string().nullable(),
});

export const ImportStateSchema = z.object({
  status: z.enum(["idle", "uploading", "success", "error"]),
  message: z.string().nullable(),
});

export const AccountBundlePortableMetadataSchema = z.object({
  alias: z.string().nullable(),
  planType: z.string(),
  routingPolicy: AccountRoutingPolicySchema,
  limitWarmupEnabled: z.boolean(),
  securityWorkAuthorized: z.boolean(),
});

export const AccountBundlePreflightResponseSchema = z.object({
  integrityToken: z.string(),
  accountCount: z.number().int().nonnegative(),
  newCount: z.number().int().nonnegative(),
  matchingCount: z.number().int().nonnegative(),
  accounts: z.array(z.object({
    index: z.number().int().nonnegative(),
    maskedIdentity: z.string(),
    state: z.enum(["new", "matching"]),
    metadata: AccountBundlePortableMetadataSchema,
  })),
});

export const AccountBundleCommitResponseSchema = z.object({
  summary: z.object({
    imported: z.number().int().nonnegative(),
    replaced: z.number().int().nonnegative(),
    skipped: z.number().int().nonnegative(),
    failed: z.number().int().nonnegative(),
  }),
  results: z.array(z.object({
    index: z.number().int().nonnegative(),
    outcome: z.enum(["imported", "replaced", "skipped", "failed"]),
    destinationAccountId: z.string().nullable(),
    warning: z.string().nullable(),
  })),
  warnings: z.array(z.string()),
});

export type UsageTrendPoint = z.infer<typeof UsageTrendPointSchema>;
export type AccountSummary = z.infer<typeof AccountSummarySchema>;
export type RateLimitResetCreditItem = z.infer<typeof RateLimitResetCreditItemSchema>;
export type RateLimitResetCreditsSnapshot = z.infer<
  typeof RateLimitResetCreditsSnapshotSchema
>;
export type ConsumeRateLimitResetCreditResponse = z.infer<
  typeof ConsumeRateLimitResetCreditResponseSchema
>;
export type AccountRoutingPolicy = z.infer<typeof AccountRoutingPolicySchema>;
export type AccountUsageLimitUpdateRequest = z.infer<
  typeof AccountUsageLimitUpdateRequestSchema
>;
export type AccountUsageLimitUpdateResponse = z.infer<
  typeof AccountUsageLimitUpdateResponseSchema
>;
export type AccountAliasResponse = z.infer<typeof AccountAliasResponseSchema>;
export type AccountLimitWarmupStatus = z.infer<
  typeof AccountLimitWarmupStatusSchema
>;
export type AccountAdditionalWindow = z.infer<
  typeof AccountAdditionalWindowSchema
>;
export type AccountAdditionalQuota = z.infer<
  typeof AccountAdditionalQuotaSchema
>;
export type AccountUsageResetCredits = z.infer<
  typeof AccountUsageResetCreditsSchema
>;
export type AccountUsageResetCreditsResponse = z.infer<
  typeof AccountUsageResetCreditsResponseSchema
>;
export type AccountProbeResponse = z.infer<typeof AccountProbeResponseSchema>;
export type AccountUsageResetConsumeRequest = z.infer<
  typeof AccountUsageResetConsumeRequestSchema
>;
export type AccountUsageResetConsumeResponse = z.infer<
  typeof AccountUsageResetConsumeResponseSchema
>;
export type AccountTrendsResponse = z.infer<typeof AccountTrendsResponseSchema>;
export type OpenCodeAuthJson = z.infer<typeof OpenCodeAuthJsonSchema>;
export type CodexAuthJson = z.infer<typeof CodexAuthJsonSchema>;
export type AccountAuthExportTokens = z.infer<typeof AccountAuthExportTokensSchema>;
export type AccountAuthExportResponse = z.infer<typeof AccountAuthExportResponseSchema>;
export type OauthStartResponse = z.infer<typeof OauthStartResponseSchema>;
export type OauthStatusResponse = z.infer<typeof OauthStatusResponseSchema>;
export type ManualOauthCallbackResponse = z.infer<
  typeof ManualOauthCallbackResponseSchema
>;
export type RuntimeConnectAddressResponse = z.infer<
  typeof RuntimeConnectAddressResponseSchema
>;
export type OAuthState = z.infer<typeof OAuthStateSchema>;
export type ImportState = z.infer<typeof ImportStateSchema>;
export type AccountBundlePreflightResponse = z.infer<typeof AccountBundlePreflightResponseSchema>;
export type AccountBundleCommitResponse = z.infer<typeof AccountBundleCommitResponseSchema>;
