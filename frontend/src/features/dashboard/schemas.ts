import { ReadSnapshotSchema } from "@/schemas/read-snapshot";
import { z } from "zod";

import { AccountAdditionalQuotaSchema, AccountSummarySchema } from "@/features/accounts/schemas";
import type { AccountSummary } from "@/features/accounts/schemas";

export { AccountAdditionalQuotaSchema, AccountSummarySchema };
export type { AccountSummary };
export type { AccountAdditionalQuota as AdditionalQuota } from "@/features/accounts/schemas";

const OverviewTimeframeKeySchema = z.enum(["1d", "7d", "30d"]);
export type OverviewTimeframe = z.infer<typeof OverviewTimeframeKeySchema>;
export const DEFAULT_OVERVIEW_TIMEFRAME: OverviewTimeframe = "7d";

export function parseOverviewTimeframe(value: string | null | undefined): OverviewTimeframe {
  const parsed = OverviewTimeframeKeySchema.safeParse(value);
  return parsed.success ? parsed.data : DEFAULT_OVERVIEW_TIMEFRAME;
}

const ConversationTimeframeKeySchema = z.enum(["1d", "7d", "30d"]);
export type ConversationTimeframe = z.infer<typeof ConversationTimeframeKeySchema>;
export const DEFAULT_CONVERSATION_TIMEFRAME: ConversationTimeframe = "7d";

export function parseConversationTimeframe(value: string | null | undefined): ConversationTimeframe {
  const parsed = ConversationTimeframeKeySchema.safeParse(value);
  return parsed.success ? parsed.data : DEFAULT_CONVERSATION_TIMEFRAME;
}

const UsageHistoryItemSchema = z.object({
  accountId: z.string(),
  remainingPercentAvg: z.number().nullable(),
  capacityCredits: z.number(),
  remainingCredits: z.number(),
});

export const UsageWindowSchema = z.object({
  windowKey: z.string(),
  windowMinutes: z.number().nullable(),
  accounts: z.array(UsageHistoryItemSchema),
});

const UsageSummaryWindowSchema = z.object({
  remainingPercent: z.number(),
  capacityCredits: z.number(),
  remainingCredits: z.number(),
  resetAt: z.iso.datetime({ offset: true }).nullable(),
  windowMinutes: z.number().nullable(),
});

const DashboardOverviewTimeframeSchema = z.object({
  key: OverviewTimeframeKeySchema,
  windowMinutes: z.number().int().positive(),
  bucketSeconds: z.number().int().positive(),
  bucketCount: z.number().int().positive(),
});

const UsageCostSchema = z.object({
  currency: z.string(),
  totalUsd: z.number(),
});

const DashboardMetricsSchema = z.object({
  requests: z.number().nullable(),
  tokens: z.number().nullable(),
  cachedInputTokens: z.number().nullable(),
  errorRate: z.number().nullable(),
  errorCount: z.number().nullable(),
  cancelledCount: z.number().int().nonnegative().nullable().optional(),
  topError: z.string().nullable(),
  conversations: z.number().int().nullable().optional().default(null),
  conversationRequests: z.number().int().nonnegative().optional().default(0),
});

const DashboardMetricsComparisonPreviousSchema = z.object({
  requests: z.number(),
  tokens: z.number(),
  costUsd: z.number(),
});

const DashboardMetricsComparisonSchema = z.object({
  canCompare: z.boolean(),
  previous: DashboardMetricsComparisonPreviousSchema,
});

const TrendPointSchema = z.object({
  t: z.iso.datetime({ offset: true }),
  v: z.number(),
});

const MetricsTrendsSchema = z.object({
  requests: z.array(TrendPointSchema),
  tokens: z.array(TrendPointSchema),
  cost: z.array(TrendPointSchema),
  errorRate: z.array(TrendPointSchema),
  conversations: z.array(TrendPointSchema).optional().default([]),
});

export const DepletionSchema = z.object({
  risk: z.number(),
  riskLevel: z.enum(["safe", "warning", "danger", "critical"]),
  burnRate: z.number(),
  safeUsagePercent: z.number(),
  projectedExhaustionAt: z.iso.datetime({ offset: true }).nullable().optional(),
  secondsUntilExhaustion: z.number().nullable().optional(),
});

const WeeklyCreditResetEventSchema = z.object({
  at: z.iso.datetime({ offset: true }),
  creditsReturned: z.number(),
});

const WeeklyCreditApiKeyAttributionSchema = z.object({
  // Stable key id; absent on backends that predate per-key attribution ids.
  apiKeyId: z.string().nullable().optional(),
  name: z.string(),
  requests: z.number().int().nonnegative(),
  billableTokens: z.number().int().nonnegative(),
  cachedTokens: z.number().int().nonnegative(),
  dominantModel: z.string(),
});

const WeeklyCreditPaceStatusSchema = z.enum(["behind", "on_track", "ahead", "danger"]);
const WeeklyCreditRunwayStatusSchema = z.enum(["safe", "tight", "runs_dry"]);

const WeeklyCreditPaceSchema = z.object({
  totalFullCredits: z.number(),
  totalActualRemainingCredits: z.number(),
  totalExpectedRemainingCredits: z.number(),
  actualUsedPercent: z.number(),
  scheduledUsedPercent: z.number(),
  deltaPercent: z.number(),
  scheduleGapCredits: z.number(),
  smoothedDeltaPercent: z.number().optional(),
  smoothedScheduleGapCredits: z.number().optional(),
  paceGapSmoothingMinutes: z.number().int().positive().optional(),
  overPlanCredits: z.number(),
  projectedShortfallCredits: z.number(),
  pauseForBreakEvenHours: z.number().nullable(),
  paceMultiplier: z.number().nullable(),
  throttleToPercent: z.number().nullable(),
  reduceByPercent: z.number().nullable(),
  proAccountEquivalentToCoverOverPlan: z.number().nullable(),
  proAccountsToCoverOverPlan: z.number().int().nullable(),
  projectedDepletionHours: z.number().nullable(),
  projectedMinimumRemainingCredits: z.number().nullable(),
  forecastBurnRateCreditsPerHour: z.number().nullable(),
  scheduledBurnRateCreditsPerHour: z.number(),
  // Runway fields (additive; optional so older backends still parse).
  headroomPercent: z.number().optional(),
  headroomCredits: z.number().optional(),
  burnRateRecentCreditsPerHour: z.number().nullable().optional(),
  depletionEtaHours: z.number().nullable().optional(),
  nextReliefInHours: z.number().nullable().optional(),
  nextReliefCredits: z.number().nullable().optional(),
  resetEvents: z.array(WeeklyCreditResetEventSchema).optional(),
  runwayStatus: WeeklyCreditRunwayStatusSchema.optional(),
  saturatedAccountCount: z.number().int().nonnegative().optional(),
  topApiKeys: z.array(WeeklyCreditApiKeyAttributionSchema).optional(),
  addProAccounts: z.number().int().nullable().optional(),
  status: WeeklyCreditPaceStatusSchema,
  accountCount: z.number().int().nonnegative(),
  staleAccountCount: z.number().int().nonnegative(),
  inactiveAccountCount: z.number().int().nonnegative(),
  confidence: z.enum(["high", "medium", "low"]),
});

export const DashboardOverviewSchema = z.object({
  snapshot: ReadSnapshotSchema.nullable().optional(),
  lastSyncAt: z.iso.datetime({ offset: true }).nullable(),
  timeframe: DashboardOverviewTimeframeSchema,
  accounts: z.array(AccountSummarySchema),
  summary: z.object({
    primaryWindow: UsageSummaryWindowSchema,
    secondaryWindow: UsageSummaryWindowSchema.nullable(),
    cost: UsageCostSchema,
    metrics: DashboardMetricsSchema.nullable(),
    comparison: DashboardMetricsComparisonSchema.optional(),
  }),
  windows: z.object({
    primary: UsageWindowSchema,
    secondary: UsageWindowSchema.nullable(),
  }),
  trends: MetricsTrendsSchema,
  additionalQuotas: z.array(AccountAdditionalQuotaSchema).default([]),
  depletionPrimary: DepletionSchema.nullable().optional(),
  depletionSecondary: DepletionSchema.nullable().optional(),
  weeklyCreditPace: WeeklyCreditPaceSchema.nullable().optional(),
});

export const DashboardProjectionsSchema = z.object({
  snapshot: ReadSnapshotSchema.nullable().optional(),
  depletionPrimary: DepletionSchema.nullable().optional(),
  depletionSecondary: DepletionSchema.nullable().optional(),
  weeklyCreditPace: WeeklyCreditPaceSchema.nullable().optional(),
});

const RequestActivityDaySchema = z.object({
  date: z.iso.date(),
  requests: z.number().int().nonnegative(),
});

export const DashboardRequestActivitySchema = z.object({
  days: z.array(RequestActivityDaySchema),
});

export const RequestActivityResponseSchema = DashboardRequestActivitySchema;

const RequestLogCostBreakdownSchema = z.object({
  inputUsd: z.number().nullable().optional().default(null),
  cachedInputUsd: z.number().nullable().optional().default(null),
  outputUsd: z.number().nullable().optional().default(null),
  totalUsd: z.number().nullable().optional().default(null),
});

export const RequestLogSchema = z.object({
  requestedAt: z.iso.datetime({ offset: true }),
  accountId: z.string().nullable(),
  planType: z.string().nullable().optional().default(null),
  apiKeyName: z.string().nullable().optional().default(null),
  apiKeyId: z.string().nullable().optional().default(null),
  requestId: z.string(),
  archiveRequestId: z.string().nullable().optional(),
  requestKind: z.enum(["normal", "warmup", "limit_warmup", "prewarm", "compaction", "realtime_live"]).optional().default("normal"),
  connectionRequestKind: z.enum(["normal", "prewarm"]).nullable().optional(),
  model: z.string(),
  source: z.string().nullable().optional().default(null),
  modelSourceId: z.string().nullable().optional(),
  modelSourceKind: z.string().nullable().optional(),
  transport: z.string().nullable().optional().default(null),
  upstreamTransport: z.string().nullable().optional(),
  upstreamProxyRouteMode: z.string().nullable().optional(),
  upstreamProxyPoolId: z.string().nullable().optional(),
  upstreamProxyEndpointId: z.string().nullable().optional(),
  upstreamProxyFallbackUsed: z.boolean().nullable().optional(),
  upstreamProxyFailClosedReason: z.string().nullable().optional(),
  useragent: z.string().nullable().optional().default(null),
  useragentGroup: z.string().nullable().optional().default(null),
  clientIp: z.string().nullable().optional().default(null),
  conversationId: z.string().nullable().optional().default(null),
  stickyKeySource: z.string().nullable().optional(),
  stickyKind: z.string().nullable().optional(),
  stickyKeyHash: z.string().nullable().optional(),
  serviceTier: z.string().nullable().optional().default(null),
  requestedServiceTier: z.string().nullable().optional().default(null),
  actualServiceTier: z.string().nullable().optional().default(null),
  status: z.string(),
  errorCode: z.string().nullable(),
  errorMessage: z.string().nullable(),
  failurePhase: z.string().nullable().optional().default(null),
  failureDetail: z.string().nullable().optional().default(null),
  failureExceptionType: z.string().nullable().optional().default(null),
  upstreamStatusCode: z.number().int().nullable().optional().default(null),
  upstreamErrorCode: z.string().nullable().optional().default(null),
  bridgeStage: z.string().nullable().optional().default(null),
  tokens: z.number().nullable(),
  inputTokens: z.number().nullable().optional().default(null),
  outputTokens: z.number().nullable().optional().default(null),
  outputTokensRaw: z.number().nullable().optional().default(null),
  reasoningTokens: z.number().nullable().optional(),
  cachedInputTokens: z.number().nullable(),
  reasoningEffort: z.string().nullable(),
  costUsd: z.number().nullable(),
  costBreakdown: RequestLogCostBreakdownSchema.nullable().optional().default(null),
  latencyMs: z.number().nullable(),
  latencyFirstTokenMs: z.number().nullable().optional().default(null),
  latencyQueueMs: z.number().nullable().optional().default(null),
});

export const RequestLogsResponseSchema = z.object({
  requests: z.array(RequestLogSchema),
  total: z.number().int().nonnegative(),
  hasMore: z.boolean(),
  conversation: z.object({
    requestCount: z.number().int().nonnegative(),
    aggregatedCostUsd: z.number(),
  }).nullable().optional().default(null),
});

const RequestLogModelOptionSchema = z.object({
  model: z.string(),
  reasoningEffort: z.string().nullable(),
});

const RequestLogApiKeyOptionSchema = z.object({
  id: z.string(),
  name: z.string(),
  keyPrefix: z.string().nullable().optional().default(null),
});

export const SUBSCRIPTION_POOL_UPSTREAM = "subscription_pool";

const RequestLogUpstreamOptionSchema = z.object({
  id: z.string(),
  type: z.enum(["subscription_pool", "model_source"]),
  displayName: z.string().nullable().optional().default(null),
  modelSourceKind: z.string().nullable().optional().default(null),
  isDeleted: z.boolean().optional().default(false),
});

export const RequestLogFilterOptionsSchema = z.object({
  accountIds: z.array(z.string()),
  modelOptions: z.array(RequestLogModelOptionSchema),
  apiKeys: z.array(RequestLogApiKeyOptionSchema),
  statuses: z.array(z.string()),
  // Older backends omit the upstream facet; treat it as empty (#1870).
  upstreams: z.array(RequestLogUpstreamOptionSchema).optional().default([]),
});

const RequestLogTimeframeSchema = z.enum(["all", "1h", "24h", "7d"]);
export type RequestLogTimeframe = z.infer<typeof RequestLogTimeframeSchema>;

export const FilterStateSchema = z.object({
  search: z.string(),
  timeframe: RequestLogTimeframeSchema,
  accountIds: z.array(z.string()),
  apiKeyIds: z.array(z.string()),
  modelOptions: z.array(z.string()),
  statuses: z.array(z.string()),
  upstreams: z.array(z.string()).optional().default([]),
  conversationId: z.string().nullable().optional().default(null),
  limit: z.number().int().positive(),
  offset: z.number().int().nonnegative(),
});

export type DashboardMetrics = z.infer<typeof DashboardMetricsSchema>;
export type DashboardMetricsComparison = z.infer<typeof DashboardMetricsComparisonSchema>;
export type DashboardOverview = z.infer<typeof DashboardOverviewSchema>;
export type DashboardProjections = z.infer<typeof DashboardProjectionsSchema>;
export type DashboardOverviewTimeframe = z.infer<typeof DashboardOverviewTimeframeSchema>;
export type RequestActivityDay = z.infer<typeof RequestActivityDaySchema>;
export type RequestActivityResponse = z.infer<typeof RequestActivityResponseSchema>;
export type DashboardRequestActivity = RequestActivityResponse;
export type TrendPoint = z.infer<typeof TrendPointSchema>;
export type MetricsTrends = z.infer<typeof MetricsTrendsSchema>;
export type UsageWindow = z.infer<typeof UsageWindowSchema>;
export type RequestLog = z.infer<typeof RequestLogSchema>;
export type RequestLogsResponse = z.infer<typeof RequestLogsResponseSchema>;
export type RequestLogFilterOptions = z.infer<typeof RequestLogFilterOptionsSchema>;
export type RequestLogUpstreamOption = z.infer<typeof RequestLogUpstreamOptionSchema>;
export type FilterState = z.infer<typeof FilterStateSchema>;
export type Depletion = z.infer<typeof DepletionSchema>;
export type ServerWeeklyCreditPace = z.infer<typeof WeeklyCreditPaceSchema>;
export type WeeklyCreditResetEvent = z.infer<typeof WeeklyCreditResetEventSchema>;
export type WeeklyCreditApiKeyAttribution = z.infer<typeof WeeklyCreditApiKeyAttributionSchema>;
export type WeeklyCreditPaceStatus = z.infer<typeof WeeklyCreditPaceStatusSchema>;
export type WeeklyCreditRunwayStatus = z.infer<typeof WeeklyCreditRunwayStatusSchema>;

export const DashboardViewSchema = z.enum(["request-logs", "conversations"]);
export type DashboardView = z.infer<typeof DashboardViewSchema>;
export const DEFAULT_DASHBOARD_VIEW: DashboardView = "request-logs";

export function parseDashboardView(value: string | null | undefined): DashboardView {
  const parsed = DashboardViewSchema.safeParse(value);
  return parsed.success ? parsed.data : DEFAULT_DASHBOARD_VIEW;
}

const ConversationModelEffortSchema = z.object({
  model: z.string(),
  reasoningEffort: z.string().nullable().optional().default(null),
});

export const ConversationModelStatSchema = z.object({
  modelEffort: ConversationModelEffortSchema,
  reqs: z.number().int().nonnegative(),
  totalElapsedTime: z.number().int().nonnegative(),
  totalInputTokens: z.number().int().nonnegative(),
  cachedInputTokens: z.number().int().nonnegative().nullable(),
  totalOutputTokens: z.number().int().nonnegative(),
  totalCostUsd: z.number(),
});

export const ConversationEntrySchema = z.object({
  conversationId: z.string(),
  firstRequest: z.iso.datetime({ offset: true }),
  lastRequest: z.iso.datetime({ offset: true }),
  requestCount: z.number().int().nonnegative(),
  representativeAccount: z.string().nullable().optional().default(null),
  remainingAccountCount: z.number().int().nonnegative(),
  apiKeyId: z.string().nullable().optional().default(null),
  apiKeyName: z.string().nullable().optional().default(null),
  representativeModel: z.string().nullable().optional().default(null),
  remainingModelCount: z.number().int().nonnegative(),
  totalTokens: z.number().int().nonnegative(),
  cachedInputTokens: z.number().int().nonnegative().nullable(),
  totalCostUsd: z.number(),
});

export const ConversationsResponseSchema = z.object({
  conversations: z.array(ConversationEntrySchema),
  total: z.number().int().nonnegative(),
  hasMore: z.boolean(),
});

export const ConversationDetailsSchema = z.object({
  conversationId: z.string(),
  start: z.iso.datetime({ offset: true }),
  latest: z.iso.datetime({ offset: true }),
  accountCount: z.number().int().nonnegative(),
  totalElapsedTime: z.number().int().nonnegative(),
  dominantUseragentGroup: z.string().nullable().optional().default(null),
  modelStats: z.array(ConversationModelStatSchema).default([]),
});

export const ConversationFilterStateSchema = z.object({
  search: z.string(),
  limit: z.number().int().positive(),
  offset: z.number().int().nonnegative(),
  timeframe: ConversationTimeframeKeySchema,
});

export type ConversationModelEffort = z.infer<typeof ConversationModelEffortSchema>;
export type ConversationModelStat = z.infer<typeof ConversationModelStatSchema>;
export type ConversationEntry = z.infer<typeof ConversationEntrySchema>;
export type ConversationsResponse = z.infer<typeof ConversationsResponseSchema>;
export type ConversationDetails = z.infer<typeof ConversationDetailsSchema>;
export type ConversationFilterState = z.infer<typeof ConversationFilterStateSchema>;
