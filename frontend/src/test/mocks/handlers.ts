import { HttpResponse, http } from "msw";
import { z } from "zod";

import { AccountUsageLimitUpdateRequestSchema } from "@/features/accounts/schemas";
import type { InviteDescription } from "@/features/auth/schemas";
import type { DashboardRole, DashboardUser } from "@/features/access/api";
import type { AuditEntry, AuthProvider, RoleMapping, ScimToken } from "@/features/organisation/api";

import {
  LIMIT_TYPES,
  LIMIT_WINDOWS,
  TRAFFIC_CLASSES,
} from "@/features/api-keys/schemas";
import {
  type AccountSummary,
  type ApiKey,
  type ConversationDetails,
  type ConversationEntry,
  createAccountSummary,
  createAccountTrends,
  createApiKey,
  createApiKeyCreateResponse,
  createApiKeyTrends,
  createApiKeyUsage7Day,
  createConversationDetails,
  createConversationsResponse,
  createDashboardAuthSession,
  createDefaultAuthProviders,
  createDefaultDashboardRoles,
  createDefaultDashboardUsers,
  createDefaultRefusedSignIns,
  createPermissionDescriptors,
  createSessionUser,
  OPERATOR_PERMISSIONS,
  createDashboardOverview,
  createDashboardProjections,
  createDashboardSettings,
  createDefaultAccounts,
  createDefaultApiKeys,
  createDefaultConversations,
  createDefaultModelSources,
  createDefaultRequestLogs,
  createModelSource,
  createOauthCompleteResponse,
  createOauthStartResponse,
  createOauthStatusResponse,
  createQuotaPlannerDecision,
  createQuotaPlannerForecast,
  createQuotaPlannerSettings,
  createQuotaPlannerWarmupActionResponse,
  createRequestLogFilterOptions,
  createTelemetryConsent,
  createModelContextWindowOverrides,
  createTelemetryPreview,
  createUpstreamProxyAdmin,
  createRequestLogsResponse,
  createScimToken,
  SCIM_BASE_PATH,
  type DashboardAuthSession,
  type DashboardSettings,
  type ModelContextWindowOverrides,
  type ModelSource,
  type QuotaPlannerDecision,
  type QuotaPlannerForecast,
  type QuotaPlannerSettings,
  type RequestLogEntry,
  type TelemetryConsent,
  type UpstreamProxyAdmin,
} from "@/test/mocks/factories";

const MODEL_OPTION_DELIMITER = ":::";
const STATUS_ORDER = ["ok", "cancelled", "rate_limit", "quota", "error"] as const;

// ── Zod schemas for mock request bodies ──

export const MOCK_INVITE_TOKEN = "invite-token-valid";

export const MOCK_ISSUED_INVITE_TOKEN = "invite-token-issued";

const DashboardUserCreatePayloadSchema = z.looseObject({
  username: z.string(),
  displayName: z.string().optional(),
  roleId: z.string(),
  ssoOnly: z.boolean().optional(),
  expectedIdentity: z.object({ provider: z.string(), providerKey: z.string(), subject: z.string() }).optional(),
});

const DashboardUserUpdatePayloadSchema = z.looseObject({
  username: z.string().optional(),
  roleId: z.string().optional(),
  status: z.enum(["active", "disabled"]).optional(),
  force: z.boolean().optional(),
});

const OidcConfigPayloadSchema = z.looseObject({
  issuer: z.string(),
  discoveryUrl: z.string().nullable().optional(),
  clientId: z.string(),
  clientSecret: z.string(),
  redirectUri: z.string(),
  subjectClaim: z.string().nullable().optional(),
  emailClaim: z.string().nullable().optional(),
  nameClaim: z.string().nullable().optional(),
  groupsClaim: z.string().nullable().optional(),
});

/** Where the mock identity provider sends the browser; never navigated to in tests. */
const OIDC_AUTHORIZE_URL = "https://login.example.com/authorize";

/** `mask_oidc_config`: everything in clear except the secret, defaults filled in. */
function maskOidcConfig(config: z.infer<typeof OidcConfigPayloadSchema>): Record<string, string> {
  const secret = config.clientSecret;
  return {
    issuer: config.issuer,
    discoveryUrl: config.discoveryUrl ?? `${config.issuer.replace(/\/$/, "")}/.well-known/openid-configuration`,
    clientId: config.clientId,
    clientSecret: `****${secret.slice(-4)}`,
    redirectUri: config.redirectUri,
    subjectClaim: config.subjectClaim ?? "sub",
    emailClaim: config.emailClaim ?? "email",
    nameClaim: config.nameClaim ?? "name",
    groupsClaim: config.groupsClaim ?? "groups",
  };
}

const AuthProviderUpdatePayloadSchema = z.looseObject({
  label: z.string().optional(),
  enabled: z.boolean().optional(),
  unknownIdentityRoleId: z.string().nullable().optional(),
  noMatchRoleId: z.string().nullable().optional(),
  linkByEmail: z.boolean().optional(),
  skipRoleSync: z.boolean().optional(),
  config: OidcConfigPayloadSchema.optional(),
});

const RoleMappingCreatePayloadSchema = z.looseObject({
  provider: z.string(),
  providerKey: z.string(),
  claimName: z.string(),
  claimValue: z.string(),
  roleId: z.string(),
});

const RoleMappingUpdatePayloadSchema = z.looseObject({
  claimValue: z.string().optional(),
  roleId: z.string().optional(),
});

const RoleMappingOrderPayloadSchema = z.looseObject({
  provider: z.string(),
  providerKey: z.string(),
  ids: z.array(z.string()),
});

const InviteAcceptPayloadSchema = z.looseObject({
  token: z.string(),
  username: z.string().optional(),
  password: z.string(),
  displayName: z.string().optional(),
});

const OauthStartPayloadSchema = z.looseObject({
  forceMethod: z.string().optional(),
});

const ApiKeyCreatePayloadSchema = z.looseObject({
  name: z.string().optional(),
  trafficClass: z.enum(TRAFFIC_CLASSES).optional(),
  transportPolicyOverride: z.enum(["smart", "always_http", "always_websocket"]).nullable().optional(),
  assignedAccountIds: z.array(z.string()).optional(),
  assignedSourceIds: z.array(z.string()).optional(),
});

const FirewallIpCreatePayloadSchema = z.looseObject({
  ipAddress: z.string().optional(),
});

const ApiKeyUpdatePayloadSchema = z.looseObject({
  name: z.string().optional(),
  allowedModels: z.array(z.string()).nullable().optional(),
  trafficClass: z.enum(TRAFFIC_CLASSES).optional(),
  transportPolicyOverride: z.enum(["smart", "always_http", "always_websocket"]).nullable().optional(),
  isActive: z.boolean().optional(),
  assignedAccountIds: z.array(z.string()).optional(),
  assignedSourceIds: z.array(z.string()).optional(),
  resetUsage: z.boolean().optional(),
  limits: z
    .array(
      z.object({
        limitType: z.enum(LIMIT_TYPES),
        limitWindow: z.enum(LIMIT_WINDOWS),
        maxValue: z.number(),
        modelFilter: z.string().nullable().optional(),
      }),
    )
    .optional(),
});

const AccountAliasPayloadSchema = z.object({
  alias: z.string().max(255).nullable(),
});

const TelemetryConsentPayloadSchema = z.object({
  enabled: z.boolean(),
});

const AccountRoutingPolicyPayloadSchema = z.object({
  routingPolicy: z.enum(["normal", "burn_first", "preserve"]),
});

const SettingsPayloadSchema = z.looseObject({
  stickyThreadsEnabled: z.boolean().optional(),
  upstreamStreamTransport: z
    .enum(["auto", "http", "websocket"])
    .optional(),
  httpDownstreamTransportPolicy: z
    .enum(["smart", "always_http", "always_websocket", "pinned"])
    .optional(),
  upstreamProxyRoutingEnabled: z.boolean().optional(),
  upstreamProxyDefaultPoolId: z.string().nullable().optional(),
  preferEarlierResetAccounts: z.boolean().optional(),
  preferEarlierResetWindow: z.enum(["primary", "secondary"]).optional(),
  showResetCreditBadges: z.boolean().optional(),
  autoRedeemResetCreditsBeforeExpiry: z.boolean().optional(),
  showResetCreditExpiryBadge: z.boolean().optional(),
  routingStrategy: z
    .enum([
      "usage_weighted",
      "round_robin",
      "capacity_weighted",
      "relative_availability",
      "fill_first",
      "sequential_drain",
      "reset_drain",
      "single_account",
    ])
    .optional(),
  subagentAccountPreference: z.enum(["off", "parent_bound_only", "always"]).optional(),
  relativeAvailabilityPower: z.number().positive().optional(),
  relativeAvailabilityTopK: z.number().int().min(1).max(20).optional(),
  singleAccountId: z.string().nullable().optional(),
  openaiCacheAffinityMaxAgeSeconds: z.number().int().positive().optional(),
  stickyReallocationBudgetThresholdPct: z.number().min(0).max(100).optional(),
  stickyReallocationPrimaryBudgetThresholdPct: z
    .number()
    .min(0)
    .max(100)
    .optional(),
  stickyReallocationSecondaryBudgetThresholdPct: z
    .number()
    .min(0)
    .max(100)
    .optional(),
  importWithoutOverwrite: z.boolean().optional(),
  totpRequiredOnLogin: z.boolean().optional(),
  totpConfigured: z.boolean().optional(),
  apiKeyAuthEnabled: z.boolean().optional(),
  limitWarmupStaggeredIdleEnabled: z.boolean().optional(),
  hideUpstreamQuotaFromApiKeys: z.boolean().optional(),
});

const ModelSourceCreatePayloadSchema = z.looseObject({
  name: z.string().optional(),
  baseUrl: z.string().optional(),
  supportsChatCompletions: z.boolean().optional(),
  supportsResponses: z.boolean().optional(),
  supportsAudioTranscriptions: z.boolean().optional(),
  supportsEmbeddings: z.boolean().optional(),
  supportsDecisions: z.boolean().optional(),
  supportsSystemone: z.boolean().optional(),
  models: z
    .array(
      z.looseObject({
        model: z.string(),
        displayName: z.string().nullable().optional(),
        contextWindow: z.number().nullable().optional(),
        maxOutputTokens: z.number().nullable().optional(),
        supportsStreaming: z.boolean().optional(),
        supportsTools: z.boolean().optional(),
        supportsVision: z.boolean().optional(),
      }),
    )
    .optional(),
});

const ModelSourceUpdatePayloadSchema = z.looseObject({
  isEnabled: z.boolean().optional(),
  supportsEmbeddings: z.boolean().optional(),
  supportsDecisions: z.boolean().optional(),
  supportsSystemone: z.boolean().optional(),
});

const QuotaPlannerSettingsPayloadSchema = z.looseObject({
  mode: z.enum(["off", "shadow", "suggest", "auto"]).optional(),
  timezone: z.string().optional(),
  workingDays: z.array(z.number().int().min(0).max(6)).optional(),
  workingHoursStart: z.string().optional(),
  workingHoursEnd: z.string().optional(),
  prewarmEnabled: z.boolean().optional(),
  prewarmLeadMinutes: z.number().int().min(0).optional(),
  maxWarmupsPerDay: z.number().int().min(0).optional(),
  maxWarmupCreditsPerDay: z.number().min(0).optional(),
  minExpectedGain: z.number().min(0).optional(),
  forecastQuantile: z.enum(["p50", "p75", "p90"]).optional(),
  allowSyntheticTraffic: z.boolean().optional(),
  warmupModelPreference: z.string().nullable().optional(),
  dryRun: z.boolean().optional(),
});

const AutomationSchedulePayloadSchema = z.object({
	type: z.literal("daily"),
	time: z.string().regex(/^\d{2}:\d{2}$/),
	timezone: z.string().min(1),
	thresholdMinutes: z.number().int().min(0).max(240).default(0),
	days: z
		.array(z.enum(["mon", "tue", "wed", "thu", "fri", "sat", "sun"]))
		.min(1)
		.max(7),
});

const AutomationCreatePayloadSchema = z.object({
	name: z.string().min(1),
	enabled: z.boolean().optional(),
	includePausedAccounts: z.boolean().optional(),
	schedule: AutomationSchedulePayloadSchema,
	model: z.string().min(1),
	reasoningEffort: z.enum(["minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"]).nullable().optional(),
	prompt: z.string().optional(),
	accountIds: z.array(z.string().min(1)),
});

const AutomationUpdatePayloadSchema = z
	.object({
		name: z.string().min(1).optional(),
		enabled: z.boolean().optional(),
		includePausedAccounts: z.boolean().optional(),
		schedule: AutomationSchedulePayloadSchema.optional(),
		model: z.string().min(1).optional(),
		reasoningEffort: z.enum(["minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"]).nullable().optional(),
		prompt: z.string().min(1).optional(),
		accountIds: z.array(z.string().min(1)).optional(),
	})
	.passthrough();

// ── Helpers ──

async function parseJsonBody<T>(
  request: Request,
  schema: z.ZodType<T>,
): Promise<T | null> {
  try {
    const raw: unknown = await request.json();
    const result = schema.safeParse(raw);
    return result.success ? result.data : null;
  } catch {
    return null;
  }
}

/** Winner-first order onto the contiguous `N..1` priorities the server owns. */
function renumberMappings(ordered: readonly RoleMapping[]): RoleMapping[] {
  return ordered.map((mapping, index) => ({ ...mapping, priority: ordered.length - index }));
}

/**
 * The plaintext an issue or a rotate answers with — the only place one ever
 * appears. Assembled from parts, and derived from the row id rather than
 * written out, so no line here reads as a credential to a secret scanner and
 * no two rows hand back the same value.
 */
function scimSecretFor(seed: string): string {
  return [["clb", "scim"].join("-"), seed, "0".repeat(8)].join("_");
}

/**
 * `admin` is reserved for the local break-glass account, whether or not a row
 * currently holds the name.
 *
 * `DashboardUsersService._new_username` refuses it before it looks anything up,
 * so the reservation outlives the row: once the bootstrap account is renamed
 * away, no account — including that one — may take the name back. A mock that
 * only checked for a duplicate would accept that rename and let a test prove a
 * workflow production refuses.
 */
const RESERVED_USERNAME = "admin";

function reservedUsernameRefusal(username: string | null | undefined): Response | null {
  if (username !== RESERVED_USERNAME) return null;
  return HttpResponse.json(
    { error: { code: "validation_error", message: "'admin' is reserved for the local break-glass account" } },
    { status: 422 },
  );
}

type MockState = {
  accounts: AccountSummary[];
  requestLogs: RequestLogEntry[];
  conversations: ConversationEntry[];
  conversationDetails: ConversationDetails[];
  authSession: DashboardAuthSession;
  inviteDescription: InviteDescription;
  dashboardUsers: DashboardUser[];
  dashboardRoles: DashboardRole[];
  settings: DashboardSettings;
  telemetryConsent: TelemetryConsent;
  quotaPlannerSettings: QuotaPlannerSettings;
  quotaPlannerDecisions: QuotaPlannerDecision[];
  upstreamProxyAdmin: UpstreamProxyAdmin;
  modelContextWindowOverrides: ModelContextWindowOverrides;
  quotaPlannerForecast: QuotaPlannerForecast;
  apiKeys: ApiKey[];
  automations: Array<{
    id: string;
    name: string;
    enabled: boolean;
    includePausedAccounts: boolean;
    schedule: {
      type: "daily";
      time: string;
      timezone: string;
      thresholdMinutes: number;
      days: Array<"mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun">;
    };
    model: string;
    reasoningEffort: "minimal" | "low" | "medium" | "high" | "xhigh" | "max" | "ultra" | "persistent" | null;
    prompt: string;
    accountIds: string[];
    nextRunAt: string | null;
    lastRun: {
      id: string;
      jobId: string;
      model: string | null;
      reasoningEffort: "minimal" | "low" | "medium" | "high" | "xhigh" | "max" | "ultra" | "persistent" | null;
      trigger: "scheduled" | "manual";
      status: "running" | "success" | "failed" | "partial";
      scheduledFor: string;
      startedAt: string;
      finishedAt: string | null;
      accountId: string | null;
      errorCode: string | null;
      errorMessage: string | null;
      attemptCount: number;
    } | null;
  }>;
  automationRuns: Record<
    string,
    Array<{
      id: string;
      jobId: string;
      model: string | null;
      reasoningEffort:
        | "minimal"
        | "low"
        | "medium"
        | "high"
        | "xhigh"
        | "max"
        | "ultra"
        | "persistent"
        | null;
      trigger: "scheduled" | "manual";
      status: "running" | "success" | "failed" | "partial";
      scheduledFor: string;
      startedAt: string;
      finishedAt: string | null;
      accountId: string | null;
      errorCode: string | null;
      errorMessage: string | null;
      attemptCount: number;
    }>
  >;
  modelSources: ModelSource[];
  authProviders: AuthProvider[];
  roleMappings: RoleMapping[];
  scimTokens: ScimToken[];
  refusedSignIns: AuditEntry[];
  firewallEntries: Array<{ ipAddress: string; createdAt: string }>;
  stickySessions: Array<{
    key: string;
    displayName: string;
    kind: "codex_session" | "sticky_thread" | "prompt_cache";
    createdAt: string;
    updatedAt: string;
    expiresAt: string | null;
    isStale: boolean;
  }>;
};

function createInitialState(accounts: AccountSummary[] = createDefaultAccounts()): MockState {
  return {
    accounts,
    requestLogs: createDefaultRequestLogs(),
    conversations: createDefaultConversations(),
    conversationDetails: [
      createConversationDetails({ conversationId: "conv_abc" }),
      createConversationDetails({
        conversationId: "conv_def",
        accountCount: 1,
        dominantUseragentGroup: "codex",
      }),
    ],
    authSession: createDashboardAuthSession(),
    inviteDescription: {
      roleName: "Operator",
      inviterDisplayName: "admin",
      suggestedUsername: "sarah",
      usernameLocked: false,
      expiresAt: "2026-02-01T18:00:00Z",
    },
    dashboardUsers: createDefaultDashboardUsers(),
    dashboardRoles: createDefaultDashboardRoles(),
    settings: createDashboardSettings(),
    telemetryConsent: createTelemetryConsent(),
    quotaPlannerSettings: createQuotaPlannerSettings(),
    quotaPlannerDecisions: [createQuotaPlannerDecision()],
    upstreamProxyAdmin: createUpstreamProxyAdmin(),
    modelContextWindowOverrides: createModelContextWindowOverrides(),
    quotaPlannerForecast: createQuotaPlannerForecast(),
    apiKeys: createDefaultApiKeys(),
    automations: [],
    automationRuns: {},
    modelSources: createDefaultModelSources(),
    authProviders: createDefaultAuthProviders(),
    // Zero rules is the shipped default: the empty state is the common case.
    roleMappings: [],
    // Same for credentials: nothing is provisioning accounts until somebody connects it.
    scimTokens: [],
    refusedSignIns: createDefaultRefusedSignIns(),
    firewallEntries: [],
    stickySessions: [],
  };
}

let state: MockState = createInitialState();

export function resetMockState(accounts?: AccountSummary[]): void {
  state = createInitialState(accounts);
}

function parseDateValue(value: string | null): number | null {
  if (!value) {
    return null;
  }
  const timestamp = new Date(value).getTime();
  return Number.isNaN(timestamp) ? null : timestamp;
}

function filterRequestLogs(
  url: URL,
  options?: { includeStatuses?: boolean; ignoreApiKeyIds?: boolean },
): RequestLogEntry[] {
  const includeStatuses = options?.includeStatuses ?? true;
  const ignoreApiKeyIds = options?.ignoreApiKeyIds ?? false;
  const accountIds = new Set(url.searchParams.getAll("accountId"));
  const apiKeyIds = new Set(url.searchParams.getAll("apiKeyId"));
  const statuses = new Set(
    url.searchParams.getAll("status").map((value) => value.toLowerCase()),
  );
  const models = new Set(url.searchParams.getAll("model"));
  const reasoningEfforts = new Set(url.searchParams.getAll("reasoningEffort"));
  const modelOptions = new Set(url.searchParams.getAll("modelOption"));
  const search = (url.searchParams.get("search") || "").trim().toLowerCase();
  const since = parseDateValue(url.searchParams.get("since"));
  const until = parseDateValue(url.searchParams.get("until"));

  return state.requestLogs.filter((entry) => {
    if (
      accountIds.size > 0 &&
      (!entry.accountId || !accountIds.has(entry.accountId))
    ) {
      return false;
    }
    if (
      !ignoreApiKeyIds &&
      apiKeyIds.size > 0 &&
      (!entry.apiKeyId || !apiKeyIds.has(entry.apiKeyId))
    ) {
      return false;
    }

    if (
      includeStatuses &&
      statuses.size > 0 &&
      !statuses.has("all") &&
      !statuses.has(entry.status)
    ) {
      return false;
    }

    if (models.size > 0 && !models.has(entry.model)) {
      return false;
    }

    if (reasoningEfforts.size > 0) {
      const effort = entry.reasoningEffort ?? "";
      if (!reasoningEfforts.has(effort)) {
        return false;
      }
    }

    if (modelOptions.size > 0) {
      const key = `${entry.model}${MODEL_OPTION_DELIMITER}${entry.reasoningEffort ?? ""}`;
      const matchNoEffort = modelOptions.has(entry.model);
      if (!modelOptions.has(key) && !matchNoEffort) {
        return false;
      }
    }

    const timestamp = new Date(entry.requestedAt).getTime();
    if (since !== null && timestamp < since) {
      return false;
    }
    if (until !== null && timestamp > until) {
      return false;
    }

    if (search.length > 0) {
      const haystack = [
        entry.accountId,
        entry.apiKeyId,
        entry.apiKeyName,
        entry.requestId,
        entry.model,
        entry.reasoningEffort,
        entry.errorCode,
        entry.errorMessage,
        entry.status,
      ]
        .filter(Boolean)
        .join(" ")
        .toLowerCase();
      if (!haystack.includes(search)) {
        return false;
      }
    }

    return true;
  });
}

function requestLogOptionsFromEntries(
  entries: RequestLogEntry[],
  apiKeyEntries: RequestLogEntry[] = entries,
) {
  const accountIds = [
    ...new Set(
      entries
        .map((entry) => entry.accountId)
        .filter((id): id is string => id != null),
    ),
  ].sort();

  const modelMap = new Map<
    string,
    { model: string; reasoningEffort: string | null }
  >();
  for (const entry of entries) {
    const key = `${entry.model}${MODEL_OPTION_DELIMITER}${entry.reasoningEffort ?? ""}`;
    if (!modelMap.has(key)) {
      modelMap.set(key, {
        model: entry.model,
        reasoningEffort: entry.reasoningEffort ?? null,
      });
    }
  }
  const modelOptionsList = [...modelMap.values()].sort((a, b) => {
    if (a.model !== b.model) {
      return a.model.localeCompare(b.model);
    }
    return (a.reasoningEffort ?? "").localeCompare(b.reasoningEffort ?? "");
  });

  const apiKeyMap = new Map<
    string,
    { id: string; name: string; keyPrefix: string | null }
  >();
  for (const entry of apiKeyEntries) {
    if (!entry.apiKeyId) continue;
    const apiKey = findApiKey(entry.apiKeyId);
    apiKeyMap.set(entry.apiKeyId, {
      id: entry.apiKeyId,
      name: apiKey?.name ?? entry.apiKeyName ?? entry.apiKeyId,
      keyPrefix: apiKey?.keyPrefix ?? null,
    });
  }
  const apiKeys = [...apiKeyMap.values()].sort((a, b) => {
    if (a.name !== b.name) {
      return a.name.localeCompare(b.name);
    }
    return (a.keyPrefix ?? "").localeCompare(b.keyPrefix ?? "");
  });

  const presentStatuses = new Set(entries.map((entry) => entry.status));
  const statuses = STATUS_ORDER.filter((status) => presentStatuses.has(status));

  return createRequestLogFilterOptions({
    accountIds,
    modelOptions: modelOptionsList,
    apiKeys,
    statuses: [...statuses],
  });
}

function findAccount(accountId: string): AccountSummary | undefined {
  return state.accounts.find((account) => account.accountId === accountId);
}

function effectiveMockUsageLimit(account: AccountSummary, windowMinutes: number | null | undefined): number | null {
  if (!account.usageLimitEnabled) return null;
  if (windowMinutes === 300) return account.usageLimit5HPercent ?? account.usageLimitPercent ?? null;
  if (windowMinutes === 10_080) return account.usageLimitWeeklyPercent ?? account.usageLimitPercent ?? null;
  return account.usageLimitPercent ?? null;
}

// The real evaluation lives in the backend; the mock only keeps reads consistent with the saved policy.
function refreshMockUsageLimitSnapshot(account: AccountSummary): void {
  account.effectiveLimitPrimary = effectiveMockUsageLimit(account, account.windowMinutesPrimary);
  account.effectiveLimitSecondary = effectiveMockUsageLimit(account, account.windowMinutesSecondary);
  account.effectiveLimitMonthly = effectiveMockUsageLimit(account, account.windowMinutesMonthly);
  account.usageLimitState = account.usageLimitEnabled ? "available" : "disabled";
}

function findApiKey(keyId: string): ApiKey | undefined {
  return state.apiKeys.find((item) => item.id === keyId);
}

function findAutomation(automationId: string) {
	return state.automations.find((item) => item.id === automationId);
}

function findAutomationRun(runId: string) {
	for (const runs of Object.values(state.automationRuns)) {
		const run = runs.find((entry) => entry.id === runId);
		if (run) {
			return run;
		}
	}
	return null;
}

function randomId(prefix: string): string {
	return `${prefix}_${Math.random().toString(16).slice(2, 10)}`;
}

function createAutomationRun(automationId: string, trigger: "manual" | "scheduled") {
	const nowIso = new Date().toISOString();
	const automation = findAutomation(automationId);
	const run = {
		id: randomId("run"),
		jobId: automationId,
		model: automation?.model ?? null,
		reasoningEffort: automation?.reasoningEffort ?? null,
		trigger,
		status: "success" as const,
		scheduledFor: nowIso,
		startedAt: nowIso,
		finishedAt: nowIso,
		accountId: null,
		errorCode: null,
		errorMessage: null,
		attemptCount: 1,
	};
	const existingRuns = state.automationRuns[automationId] ?? [];
	state.automationRuns[automationId] = [run, ...existingRuns].slice(0, 20);
	if (automation) {
		automation.lastRun = run;
	}
	return run;
}

function toFiniteNonNegative(value: string | null, fallback: number): number {
	const parsed = Number(value);
	if (!Number.isFinite(parsed)) {
		return fallback;
	}
	const normalized = Math.floor(parsed);
	return normalized >= 0 ? normalized : fallback;
}

function listFilteredAutomationJobs(url: URL) {
	const search = (url.searchParams.get("search") || "").trim().toLowerCase();
	const accountIds = new Set(url.searchParams.getAll("accountId"));
	const models = new Set(url.searchParams.getAll("model"));
	const statuses = new Set(url.searchParams.getAll("status").map((value) => value.toLowerCase()));
	const scheduleTypes = new Set(url.searchParams.getAll("scheduleType"));

	return state.automations.filter((automation) => {
		if (search.length > 0) {
			const haystack = [
				automation.id,
				automation.name,
				automation.prompt,
				automation.model,
				automation.reasoningEffort,
			]
				.filter(Boolean)
				.join(" ")
				.toLowerCase();
			if (!haystack.includes(search)) {
				return false;
			}
		}

		if (accountIds.size > 0) {
			const isAllAccountsJob = automation.accountIds.length === 0;
			const hasMatch = automation.accountIds.some((accountId) => accountIds.has(accountId));
			if (!isAllAccountsJob && !hasMatch) {
				return false;
			}
		}

		if (models.size > 0 && !models.has(automation.model)) {
			return false;
		}

		if (scheduleTypes.size > 0 && !scheduleTypes.has(automation.schedule.type)) {
			return false;
		}

		if (statuses.size > 0 && !statuses.has("all")) {
			const mappedStatus = automation.enabled ? "enabled" : "disabled";
			if (!statuses.has(mappedStatus)) {
				return false;
			}
		}

		return true;
	});
}

function listAutomationRunsWithContext() {
	const entries: Array<
		(MockState["automationRuns"][string][number] & {
			jobName: string | null;
			model: string | null;
			reasoningEffort: "minimal" | "low" | "medium" | "high" | "xhigh" | "max" | "ultra" | "persistent" | null;
			effectiveStatus: "running" | "success" | "failed" | "partial";
			totalAccounts: number;
			completedAccounts: number;
			pendingAccounts: number;
			cycleKey: string;
		})
	> = [];

	for (const [jobId, runs] of Object.entries(state.automationRuns)) {
		const job = findAutomation(jobId);
		for (const run of runs) {
			entries.push({
				...run,
				jobName: job?.name ?? null,
				model: job?.model ?? null,
				reasoningEffort: run.reasoningEffort ?? job?.reasoningEffort ?? null,
				effectiveStatus: run.status,
				totalAccounts: 1,
				completedAccounts: 1,
				pendingAccounts: 0,
				cycleKey: `${run.trigger}:${run.jobId}:${run.id}`,
			});
		}
	}

	entries.sort((a, b) => {
		const aTs = new Date(a.startedAt).getTime();
		const bTs = new Date(b.startedAt).getTime();
		return bTs - aTs;
	});
	return entries;
}

function listFilteredAutomationRuns(url: URL) {
	const search = (url.searchParams.get("search") || "").trim().toLowerCase();
	const accountIds = new Set(url.searchParams.getAll("accountId"));
	const models = new Set(url.searchParams.getAll("model"));
	const statuses = new Set(url.searchParams.getAll("status").map((value) => value.toLowerCase()));
	const triggers = new Set(url.searchParams.getAll("trigger").map((value) => value.toLowerCase()));
	const automationIds = new Set(url.searchParams.getAll("automationId"));

	return listAutomationRunsWithContext().filter((run) => {
		if (search.length > 0) {
			const haystack = [
				run.id,
				run.jobId,
				run.jobName,
				run.model,
				run.reasoningEffort,
				run.accountId,
				run.errorCode,
				run.errorMessage,
			]
				.filter(Boolean)
				.join(" ")
				.toLowerCase();
			if (!haystack.includes(search)) {
				return false;
			}
		}

		if (accountIds.size > 0 && (!run.accountId || !accountIds.has(run.accountId))) {
			return false;
		}

		if (models.size > 0 && (!run.model || !models.has(run.model))) {
			return false;
		}

		if (statuses.size > 0 && !statuses.has("all") && !statuses.has(run.status)) {
			return false;
		}

		if (triggers.size > 0 && !triggers.has(run.trigger)) {
			return false;
		}

		if (automationIds.size > 0 && !automationIds.has(run.jobId)) {
			return false;
		}

		return true;
	});
}

export const handlers = [
  http.get("/health", () => {
    return HttpResponse.json({ status: "ok" });
  }),

  http.get("/health/ready", () => {
    return HttpResponse.json({ status: "ok" });
  }),

  http.get("/api/runtime/version", () => {
    return HttpResponse.json({
      currentVersion: "1.19.0",
      latestVersion: "1.19.0",
      updateAvailable: false,
      checkedAt: "2026-05-26T00:00:00Z",
      source: "github",
      releaseUrl: "https://github.com/Soju06/codex-lb/releases/latest",
    });
  }),

  http.get("/api/dashboard/overview", () => {
    return HttpResponse.json(
      createDashboardOverview({
        accounts: state.accounts,
      }),
    );
  }),

  http.get("/api/dashboard/projections", () => {
    return HttpResponse.json(createDashboardProjections());
  }),

  http.get("/api/dashboard/request-activity", () => {
    return HttpResponse.json({ days: [] });
  }),

  http.get("/api/request-logs", ({ request }) => {
    const url = new URL(request.url);
    const filtered = filterRequestLogs(url);
    const total = filtered.length;
    const limitRaw = Number(url.searchParams.get("limit") ?? 50);
    const offsetRaw = Number(url.searchParams.get("offset") ?? 0);
    const limit =
      Number.isFinite(limitRaw) && limitRaw > 0 ? Math.floor(limitRaw) : 50;
    const offset =
      Number.isFinite(offsetRaw) && offsetRaw > 0 ? Math.floor(offsetRaw) : 0;
    const requests = filtered.slice(offset, offset + limit);
    return HttpResponse.json(
      createRequestLogsResponse(requests, total, offset + limit < total),
    );
  }),

  http.get("/api/request-logs/options", ({ request }) => {
    const url = new URL(request.url);
    const filtered = filterRequestLogs(url, {
      includeStatuses: false,
    });
    const apiKeyFiltered = filterRequestLogs(url, {
      includeStatuses: false,
      ignoreApiKeyIds: true,
    });
    return HttpResponse.json(
      requestLogOptionsFromEntries(filtered, apiKeyFiltered),
    );
  }),

  http.get("/api/conversations", ({ request }) => {
    const url = new URL(request.url);
    const search = (url.searchParams.get("search") || "").trim().toLowerCase();
    const filtered = state.conversations.filter((entry) => {
      if (search.length === 0) {
        return true;
      }
      return entry.conversationId.toLowerCase().includes(search);
    });
    const total = filtered.length;
    const limitRaw = Number(url.searchParams.get("limit") ?? 50);
    const offsetRaw = Number(url.searchParams.get("offset") ?? 0);
    const limit =
      Number.isFinite(limitRaw) && limitRaw > 0 ? Math.floor(limitRaw) : 50;
    const offset =
      Number.isFinite(offsetRaw) && offsetRaw > 0 ? Math.floor(offsetRaw) : 0;
    const conversations = filtered.slice(offset, offset + limit);
    return HttpResponse.json(
      createConversationsResponse(conversations, total, offset + limit < total),
    );
  }),

  http.get("/api/conversations/:conversationId", ({ params }) => {
    const rawId = decodeURIComponent(String(params.conversationId));
    const trimmed = rawId.trim();
    if (!trimmed) {
      return HttpResponse.json(
        { error: { code: "not_found", message: "Conversation not found" } },
        { status: 404 },
      );
    }
    const details = state.conversationDetails.find(
      (item) => item.conversationId === trimmed,
    );
    if (!details) {
      return HttpResponse.json(
        { error: { code: "not_found", message: "Conversation not found" } },
        { status: 404 },
      );
    }
    return HttpResponse.json(details);
  }),

  http.get("/api/accounts", () => {
    return HttpResponse.json({ accounts: state.accounts });
  }),

  http.post("/api/accounts/import", async () => {
    const sequence = state.accounts.length + 1;
    const created = createAccountSummary({
      accountId: `acc_imported_${sequence}`,
      email: `imported-${sequence}@example.com`,
      displayName: `imported-${sequence}@example.com`,
      status: "active",
    });
    state.accounts = [...state.accounts, created];
    return HttpResponse.json({
      accountId: created.accountId,
      email: created.email,
      planType: created.planType,
      status: created.status,
    });
  }),

  http.post("/api/accounts/:accountId/pause", ({ params }) => {
    const accountId = String(params.accountId);
    const account = findAccount(accountId);
    if (!account) {
      return HttpResponse.json(
        { error: { code: "account_not_found", message: "Account not found" } },
        { status: 404 },
      );
    }
    account.status = "paused";
    return HttpResponse.json({ status: "paused" });
  }),

  http.post("/api/accounts/:accountId/reactivate", ({ params }) => {
    const accountId = String(params.accountId);
    const account = findAccount(accountId);
    if (!account) {
      return HttpResponse.json(
        { error: { code: "account_not_found", message: "Account not found" } },
        { status: 404 },
      );
    }
    account.status = "active";
    return HttpResponse.json({ status: "reactivated" });
  }),

  http.put("/api/accounts/:accountId/alias", async ({ params, request }) => {
    const accountId = String(params.accountId);
    const account = findAccount(accountId);
    if (!account) {
      return HttpResponse.json(
        { error: { code: "account_not_found", message: "Account not found" } },
        { status: 404 },
      );
    }
    const payload = await parseJsonBody(request, AccountAliasPayloadSchema);
    if (!payload) {
      return HttpResponse.json(
        {
          error: { code: "validation_error", message: "Invalid alias payload" },
        },
        { status: 422 },
      );
    }
    const normalized =
      typeof payload.alias === "string" ? payload.alias.trim() : null;
    account.alias = normalized === "" ? null : normalized;
    account.displayName = account.alias ?? account.email;
    return HttpResponse.json({ accountId, alias: account.alias });
  }),

  http.put(
    "/api/accounts/:accountId/limit-warmup",
    async ({ params, request }) => {
      const accountId = String(params.accountId);
      const account = findAccount(accountId);
      if (!account) {
        return HttpResponse.json(
          {
            error: { code: "account_not_found", message: "Account not found" },
          },
          { status: 404 },
        );
      }
      const body = await request.json().catch(() => ({}));
      const enabled =
        typeof body === "object" && body !== null && "enabled" in body
          ? Boolean((body as { enabled?: unknown }).enabled)
          : false;
      account.limitWarmupEnabled = enabled;
      return HttpResponse.json({
        status: enabled ? "enabled" : "disabled",
        enabled,
      });
    },
  ),

  http.put(
    "/api/accounts/:accountId/routing-policy",
    async ({ params, request }) => {
      const accountId = String(params.accountId);
      const account = findAccount(accountId);
      if (!account) {
        return HttpResponse.json(
          {
            error: { code: "account_not_found", message: "Account not found" },
          },
          { status: 404 },
        );
      }
      const payload = await parseJsonBody(
        request,
        AccountRoutingPolicyPayloadSchema,
      );
      if (!payload) {
        return HttpResponse.json(
          {
            error: {
              code: "validation_error",
              message: "Invalid routing policy payload",
            },
          },
          { status: 422 },
        );
      }
      account.routingPolicy = payload.routingPolicy;
      return HttpResponse.json({
        accountId,
        routingPolicy: account.routingPolicy,
      });
    },
  ),

  http.put(
    "/api/accounts/:accountId/usage-limit",
    async ({ params, request }) => {
      const accountId = String(params.accountId);
      const account = findAccount(accountId);
      if (!account) {
        return HttpResponse.json(
          {
            error: { code: "account_not_found", message: "Account not found" },
          },
          { status: 404 },
        );
      }
      const payload = await parseJsonBody(request, AccountUsageLimitUpdateRequestSchema);
      const percentages = payload && [
        payload.percent === undefined ? account.usageLimitPercent : payload.percent,
        payload.percent5H === undefined ? account.usageLimit5HPercent : payload.percent5H,
        payload.percentWeekly === undefined ? account.usageLimitWeeklyPercent : payload.percentWeekly,
      ];
      if (!payload || (payload.enabled && !percentages?.some((value) => value != null))) {
        return HttpResponse.json(
          {
            error: {
              code: "validation_error",
              message: "Invalid account usage limit payload",
            },
          },
          { status: 422 },
        );
      }
      account.usageLimitEnabled = payload.enabled;
      if (payload.percent !== undefined) {
        account.usageLimitPercent = payload.percent;
      }
      if (payload.percent5H !== undefined) {
        account.usageLimit5HPercent = payload.percent5H;
      }
      if (payload.percentWeekly !== undefined) {
        account.usageLimitWeeklyPercent = payload.percentWeekly;
      }
      refreshMockUsageLimitSnapshot(account);
      return HttpResponse.json({
        accountId,
        enabled: account.usageLimitEnabled,
        percent: account.usageLimitPercent ?? null,
        percent5H: account.usageLimit5HPercent ?? null,
        percentWeekly: account.usageLimitWeeklyPercent ?? null,
      });
    },
  ),

  http.patch("/api/accounts/:accountId", async ({ params, request }) => {
    const accountId = String(params.accountId);
    const account = findAccount(accountId);
    if (!account) {
      return HttpResponse.json(
        { error: { code: "account_not_found", message: "Account not found" } },
        { status: 404 },
      );
    }
    const payload = (await request.json()) as {
      securityWorkAuthorized?: boolean;
    };
    if (typeof payload.securityWorkAuthorized === "boolean") {
      account.securityWorkAuthorized = payload.securityWorkAuthorized;
    }
    return HttpResponse.json({ status: "updated" });
  }),

  http.get("/api/accounts/:accountId/trends", ({ params }) => {
    const accountId = String(params.accountId);
    const account = findAccount(accountId);
    if (!account) {
      return HttpResponse.json(
        { error: { code: "account_not_found", message: "Account not found" } },
        { status: 404 },
      );
    }
    return HttpResponse.json(createAccountTrends(accountId));
  }),

  http.get("/api/accounts/:accountId/usage-reset-credits", ({ params }) => {
    const accountId = String(params.accountId);
    const account = findAccount(accountId);
    if (!account) {
      return HttpResponse.json(
        { error: { code: "account_not_found", message: "Account not found" } },
        { status: 404 },
      );
    }
    return HttpResponse.json({
      accountId,
      rateLimitResetCredits: { availableCount: 3 },
    });
  }),

  http.post("/api/accounts/:accountId/usage-reset-credits/consume", ({ params }) => {
    const accountId = String(params.accountId);
    const account = findAccount(accountId);
    if (!account) {
      return HttpResponse.json(
        { error: { code: "account_not_found", message: "Account not found" } },
        { status: 404 },
      );
    }
    return HttpResponse.json({
      status: "reset",
      accountId,
      code: "reset",
      windowsReset: 2,
      usageWritten: true,
      primaryUsedPercentBefore: 99,
      primaryUsedPercentAfter: 1,
      secondaryUsedPercentBefore: 80,
      secondaryUsedPercentAfter: 0,
      accountStatusBefore: account.status,
      accountStatusAfter: account.status,
    });
  }),

  http.post("/api/accounts/:accountId/probe", ({ params }) => {
    const accountId = String(params.accountId);
    const account = findAccount(accountId);
    if (!account) {
      return HttpResponse.json(
        { error: { code: "account_not_found", message: "Account not found" } },
        { status: 404 },
      );
    }
    return HttpResponse.json({
      status: "probed",
      accountId,
      probeStatusCode: 200,
      primaryUsedPercentBefore: account.usage?.primaryRemainingPercent ?? null,
      primaryUsedPercentAfter: account.usage?.primaryRemainingPercent ?? null,
      secondaryUsedPercentBefore: account.usage?.secondaryRemainingPercent ?? null,
      secondaryUsedPercentAfter: account.usage?.secondaryRemainingPercent ?? null,
      accountStatusBefore: account.status,
      accountStatusAfter: account.status,
    });
  }),

	http.post("/api/accounts/:accountId/export/auth", ({ params }) => {
		const accountId = String(params.accountId);
		const account = findAccount(accountId);
		if (!account) {
			return HttpResponse.json(
				{ error: { code: "account_not_found", message: "Account not found" } },
				{ status: 404 },
			);
		}
		return HttpResponse.json({
			filename: `opencode-auth-${account.email}.json`,
			account: {
				accountId: account.accountId,
				chatgptAccountId: account.accountId,
				email: account.email,
			},
			tokens: {
				idToken: "id-token-mock-value",
				accessToken: "access-token-mock-value",
				refreshToken: "refresh-token-mock-value",
				expiresAtMs: 2_000_000_000_000,
			},
			codexAuthJson: {
				auth_mode: "chatgpt",
				OPENAI_API_KEY: null,
				tokens: {
					id_token: "id-token",
					access_token: "access-token",
					refresh_token: "refresh-token",
					account_id: accountId,
				},
				last_refresh: "2026-01-01T12:00:00.000000Z",
			},
			opencodeAuthJson: {
				openai: {
					type: "oauth",
					refresh: "refresh-token",
					access: "access-token",
					expires: 2_000_000_000_000,
					accountId: accountId,
				},
			},
		});
	}),

	http.delete("/api/accounts/:accountId", ({ params }) => {
		const accountId = String(params.accountId);
		const exists = state.accounts.some(
			(account) => account.accountId === accountId,
		);
		if (!exists) {
			return HttpResponse.json(
				{ error: { code: "account_not_found", message: "Account not found" } },
				{ status: 404 },
			);
		}
		state.accounts = state.accounts.filter(
			(account) => account.accountId !== accountId,
		);
		return HttpResponse.json({ status: "deleted" });
	}),

  http.delete("/api/accounts/:accountId", ({ params }) => {
    const accountId = String(params.accountId);
    const exists = state.accounts.some(
      (account) => account.accountId === accountId,
    );
    if (!exists) {
      return HttpResponse.json(
        { error: { code: "account_not_found", message: "Account not found" } },
        { status: 404 },
      );
    }
    state.accounts = state.accounts.filter(
      (account) => account.accountId !== accountId,
    );
    return HttpResponse.json({ status: "deleted" });
  }),

  http.post("/api/oauth/start", async ({ request }) => {
    const payload = await parseJsonBody(request, OauthStartPayloadSchema);
    if (payload?.forceMethod === "device") {
      return HttpResponse.json(
        createOauthStartResponse({
          method: "device",
          authorizationUrl: null,
          callbackUrl: null,
          verificationUrl: "https://auth.example.com/device",
          userCode: "AAAA-BBBB",
          deviceAuthId: "device-auth-id",
          intervalSeconds: 5,
          expiresInSeconds: 900,
        }),
      );
    }
    return HttpResponse.json(createOauthStartResponse());
  }),

  http.get("/api/oauth/status", () => {
    return HttpResponse.json(createOauthStatusResponse());
  }),

  http.post("/api/oauth/complete", () => {
    return HttpResponse.json(createOauthCompleteResponse());
  }),

  http.get("/api/settings", () => {
    return HttpResponse.json(state.settings);
  }),

  http.get("/api/settings/telemetry", ({ request }) => {
    // include_preview=true is the on-demand path: both preview bodies are
    // attached regardless of consent state.
    if (new URL(request.url).searchParams.get("include_preview") === "true") {
      return HttpResponse.json({
        ...state.telemetryConsent,
        preview: createTelemetryPreview(),
      });
    }
    return HttpResponse.json(state.telemetryConsent);
  }),

  http.put("/api/settings/telemetry", async ({ request }) => {
    const payload = await parseJsonBody(request, TelemetryConsentPayloadSchema);
    if (!payload) {
      return HttpResponse.json(state.telemetryConsent);
    }
    state.telemetryConsent = createTelemetryConsent({
      state: payload.enabled ? "enabled" : "disabled",
      source: "persisted",
      active: payload.enabled,
      preview: null,
    });
    return HttpResponse.json(state.telemetryConsent);
  }),

  http.post("/api/settings/telemetry/notice-ack", async ({ request }) => {
    const payload = await parseJsonBody(request, z.object({ notice_version: z.number().int() }));
    if (!payload) {
      return HttpResponse.json(state.telemetryConsent);
    }
    state.telemetryConsent = createTelemetryConsent({
      ...state.telemetryConsent,
      notice_version: Math.min(payload.notice_version, state.telemetryConsent.notice_version),
      preview: null,
    });
    return HttpResponse.json(state.telemetryConsent);
  }),

  http.get("/api/settings/upstream-proxy", () => {
    return HttpResponse.json(state.upstreamProxyAdmin);
  }),

  http.post("/api/settings/upstream-proxy/endpoints", async ({ request }) => {
    const payload = await parseJsonBody(
      request,
      z.looseObject({
          name: z.string().min(1),
          scheme: z.enum(["http", "https", "socks5", "socks5h"]),
          host: z.string().min(1),
          port: z.number().int(),
          username: z.string().nullable().optional(),
          isActive: z.boolean().optional(),
        }),
    );
    if (!payload) {
      return HttpResponse.json(
        {
          error: {
            code: "invalid_proxy_endpoint",
            message: "Invalid proxy endpoint",
          },
        },
        { status: 400 },
      );
    }
    const endpoint = {
      id: `ep_${state.upstreamProxyAdmin.endpoints.length + 1}`,
      name: payload.name,
      scheme: payload.scheme,
      host: payload.host,
      port: payload.port,
      username: payload.username ?? null,
      isActive: payload.isActive ?? true,
      // Mirrors the server: credentials on http/socks5 cross the proxy hop unencrypted.
      plaintextCredentials:
        payload.scheme !== "https" && (payload.username != null || payload.password != null),
    };
    state.upstreamProxyAdmin = {
      ...state.upstreamProxyAdmin,
      endpoints: [...state.upstreamProxyAdmin.endpoints, endpoint],
    };
    return HttpResponse.json(endpoint);
  }),

  http.post("/api/settings/upstream-proxy/endpoints/:endpointId/test", ({ params }) => {
    const endpointId = String(params.endpointId);
    const endpoint = state.upstreamProxyAdmin.endpoints.find((item) => item.id === endpointId);
    if (!endpoint) {
      return HttpResponse.json(
        { error: { code: "proxy_endpoint_not_found", message: "Proxy endpoint not found" } },
        { status: 404 },
      );
    }
    return HttpResponse.json({
      endpointId,
      ok: true,
      statusCode: 200,
      elapsedMs: 24,
      error: null,
    });
  }),

  http.get("/api/settings/upstream-proxy/nordvpn/detection", () =>
    HttpResponse.json({
      credentialsSource: "saved",
      proxyScheme: "https",
      proxyPort: 89,
    }),
  ),

  http.get("/api/settings/upstream-proxy/nordvpn/catalog", () =>
    HttpResponse.json({
      countries: [
        {
          code: "NL",
          name: "Netherlands",
          serverCount: 1,
          servers: [
            {
              id: "201",
              name: "NL 201",
              server: "nl201",
              hostname: "nl201.nordvpn.com",
              proxyHost: "nl201.proxy.nordvpn.com",
              countryCode: "NL",
              country: "Netherlands",
              city: "Amsterdam",
              load: 7,
            },
          ],
        },
        {
          code: "US",
          name: "United States",
          serverCount: 2,
          servers: [
            {
              id: "102",
              name: "US 102",
              server: "us102",
              hostname: "us102.nordvpn.com",
              proxyHost: "us102.proxy.nordvpn.com",
              countryCode: "US",
              country: "United States",
              city: "New York",
              load: 12,
            },
            {
              id: "101",
              name: "US 101",
              server: "us101",
              hostname: "us101.nordvpn.com",
              proxyHost: "us101.proxy.nordvpn.com",
              countryCode: "US",
              country: "United States",
              city: "New York",
              load: 30,
            },
          ],
        },
      ],
      totalServers: 3,
    }),
  ),

  http.post("/api/settings/upstream-proxy/nordvpn/test", async ({ request }) => {
    const payload = await parseJsonBody(
      request,
      z.looseObject({
        username: z.string().nullable().optional(),
        password: z.string().nullable().optional(),
        proxyHost: z.string().nullable().optional(),
      }),
    );
    if (!payload) {
      return HttpResponse.json(
        { error: { code: "nordvpn_credentials_required", message: "Credentials required" } },
        { status: 400 },
      );
    }
    const host = payload.proxyHost ?? "nl201.proxy.nordvpn.com";
    return HttpResponse.json({
      server: host.replace(/\.proxy\.nordvpn\.com$/, ""),
      ip: "203.0.113.10",
      elapsedMs: 24,
    });
  }),

  http.post("/api/settings/upstream-proxy/nordvpn/import", async ({ request }) => {
    const payload = await parseJsonBody(
      request,
      z.looseObject({
        username: z.string().nullable().optional(),
        password: z.string().nullable().optional(),
        servers: z
          .array(
            z.looseObject({
              proxyHost: z.string(),
              countryCode: z.string().nullable().optional(),
              city: z.string().nullable().optional(),
            }),
          )
          .min(1),
        poolName: z.string().nullable().optional(),
      }),
    );
    if (!payload) {
      return HttpResponse.json(
        { error: { code: "nordvpn_credentials_required", message: "Credentials required" } },
        { status: 400 },
      );
    }
    const existingTransports = new Set(
      state.upstreamProxyAdmin.endpoints.map(
        (endpoint) => `${endpoint.scheme.toLowerCase()}|${endpoint.host.toLowerCase()}|${endpoint.port}`,
      ),
    );
    const imported: UpstreamProxyAdmin["endpoints"] = [];
    let skippedCount = 0;
    for (const server of payload.servers) {
      const host = server.proxyHost.toLowerCase();
      const transport = `https|${host}|89`;
      if (existingTransports.has(transport)) {
        skippedCount += 1;
        continue;
      }
      existingTransports.add(transport);
      const endpoint = {
        id: `ep_nordvpn_${state.upstreamProxyAdmin.endpoints.length + imported.length + 1}`,
        name: `NordVPN ${host.replace(/\.proxy\.nordvpn\.com$/, "")}`,
        scheme: "https" as const,
        host,
        port: 89,
        username: payload.username ?? "saved-user",
        isActive: true,
        plaintextCredentials: false,
      };
      imported.push(endpoint);
    }
    let poolId: string | null = null;
    if (payload.poolName && imported.length > 0) {
      poolId = `pool_nordvpn_${state.upstreamProxyAdmin.pools.length + 1}`;
      state.upstreamProxyAdmin = {
        ...state.upstreamProxyAdmin,
        pools: [
          ...state.upstreamProxyAdmin.pools,
          {
            id: poolId,
            name: payload.poolName,
            isActive: true,
            endpointIds: imported.map((endpoint) => endpoint.id),
          },
        ],
      };
    }
    state.upstreamProxyAdmin = {
      ...state.upstreamProxyAdmin,
      endpoints: [...state.upstreamProxyAdmin.endpoints, ...imported],
    };
    return HttpResponse.json({
      imported,
      skippedCount,
      poolId,
    });
  }),

  http.post("/api/settings/upstream-proxy/pools", async ({ request }) => {
    const payload = await parseJsonBody(
      request,
      z.looseObject({
          name: z.string().min(1),
          endpointIds: z.array(z.string()).optional(),
          isActive: z.boolean().optional(),
        }),
    );
    if (!payload) {
      return HttpResponse.json(
        { error: { code: "invalid_proxy_pool", message: "Invalid proxy pool" } },
        { status: 400 },
      );
    }
    const pool = {
      id: `pool_${state.upstreamProxyAdmin.pools.length + 1}`,
      name: payload.name,
      isActive: payload.isActive ?? true,
      endpointIds: payload.endpointIds ?? [],
    };
    state.upstreamProxyAdmin = {
      ...state.upstreamProxyAdmin,
      pools: [...state.upstreamProxyAdmin.pools, pool],
    };
    return HttpResponse.json(pool);
  }),

  http.post(
    "/api/settings/upstream-proxy/pools/:poolId/members",
    async ({ params, request }) => {
      const poolId = String(params.poolId);
      const payload = await parseJsonBody(
        request,
        z.looseObject({ endpointId: z.string().min(1) }),
      );
      const pool = state.upstreamProxyAdmin.pools.find(
        (item) => item.id === poolId,
      );
      if (!pool || !payload) {
        return HttpResponse.json(
          {
            error: {
              code: "proxy_pool_not_found",
              message: "Proxy pool not found",
            },
          },
          { status: 404 },
        );
      }
      if (pool.endpointIds.includes(payload.endpointId)) {
        return HttpResponse.json(
          {
            error: {
              code: "proxy_pool_member_duplicate",
              message: "Proxy endpoint is already a member of this pool",
            },
          },
          { status: 400 },
        );
      }
      const updatedPool = {
        ...pool,
        endpointIds: [...pool.endpointIds, payload.endpointId],
      };
      state.upstreamProxyAdmin = {
        ...state.upstreamProxyAdmin,
        pools: state.upstreamProxyAdmin.pools.map((item) =>
          item.id === poolId ? updatedPool : item,
        ),
      };
      return HttpResponse.json(updatedPool);
    },
  ),

  http.put(
    "/api/settings/upstream-proxy/accounts/:accountId/binding",
    async ({ params, request }) => {
      const accountId = String(params.accountId);
      const payload = await parseJsonBody(
        request,
        z.looseObject({ poolId: z.string().min(1), isActive: z.boolean().optional() }),
      );
      if (!payload) {
        return HttpResponse.json(
          {
            error: {
              code: "invalid_proxy_binding",
              message: "Invalid proxy binding",
            },
          },
          { status: 400 },
        );
      }
      const binding = {
        accountId,
        poolId: payload.poolId,
        isActive: payload.isActive ?? true,
      };
      state.upstreamProxyAdmin = {
        ...state.upstreamProxyAdmin,
        bindings: [
          ...state.upstreamProxyAdmin.bindings.filter(
            (item) => item.accountId !== accountId,
          ),
          binding,
        ],
      };
      return HttpResponse.json(binding);
    },
  ),

  http.get("/api/firewall/ips", () => {
    return HttpResponse.json({
      mode:
        state.firewallEntries.length === 0 ? "allow_all" : "allowlist_active",
      entries: state.firewallEntries,
    });
  }),

  http.post("/api/firewall/ips", async ({ request }) => {
    const payload = await parseJsonBody(request, FirewallIpCreatePayloadSchema);
    const ipAddress = String(payload?.ipAddress || "").trim();
    if (!ipAddress) {
      return HttpResponse.json(
        { error: { code: "invalid_ip", message: "IP address is required" } },
        { status: 400 },
      );
    }
    if (state.firewallEntries.some((entry) => entry.ipAddress === ipAddress)) {
      return HttpResponse.json(
        { error: { code: "ip_exists", message: "IP address already exists" } },
        { status: 409 },
      );
    }
    const created = { ipAddress, createdAt: new Date().toISOString() };
    state.firewallEntries = [...state.firewallEntries, created];
    return HttpResponse.json(created);
  }),

	http.post("/api/dashboard-auth/password/login", () => {
		state.authSession = createDashboardAuthSession({
			...state.authSession,
			authenticated: !state.authSession.totpRequiredOnLogin,
			role: "admin",
			permissions: ["read", "write"],
		});
		return HttpResponse.json(state.authSession);
	}),

	http.post("/api/dashboard-auth/guest/login", () => {
		state.authSession = createDashboardAuthSession({
			...state.authSession,
			authenticated: true,
			role: "guest",
			permissions: ["read"],
			guestAccessEnabled: true,
		});
		return HttpResponse.json(state.authSession);
	}),

  http.delete("/api/firewall/ips/:ipAddress", ({ params }) => {
    const ipAddress = decodeURIComponent(String(params.ipAddress));
    const exists = state.firewallEntries.some(
      (entry) => entry.ipAddress === ipAddress,
    );
    if (!exists) {
      return HttpResponse.json(
        { error: { code: "ip_not_found", message: "IP address not found" } },
        { status: 404 },
      );
    }
    state.firewallEntries = state.firewallEntries.filter(
      (entry) => entry.ipAddress !== ipAddress,
    );
    return HttpResponse.json({ status: "deleted" });
  }),

  http.get("/api/quota-planner/settings", () =>
    HttpResponse.json(state.quotaPlannerSettings),
  ),

	http.post("/api/dashboard-auth/guest/password", () => {
		state.settings = createDashboardSettings({
			...state.settings,
			guestPasswordConfigured: true,
		});
		state.authSession = createDashboardAuthSession({
			...state.authSession,
			guestPasswordRequired: true,
		});
		return HttpResponse.json({ status: "ok" });
	}),

	http.delete("/api/dashboard-auth/guest/password", () => {
		state.settings = createDashboardSettings({
			...state.settings,
			guestPasswordConfigured: false,
		});
		state.authSession = createDashboardAuthSession({
			...state.authSession,
			guestPasswordRequired: false,
		});
		return HttpResponse.json({ status: "ok" });
	}),

	http.delete("/api/dashboard-auth/password", () => {
		state.authSession = createDashboardAuthSession({
			authenticated: false,
			passwordRequired: false,
			totpRequiredOnLogin: false,
			totpConfigured: false,
		});
		return HttpResponse.json({ status: "ok" });
	}),

  http.put("/api/quota-planner/settings", async ({ request }) => {
    const payload = await parseJsonBody(
      request,
      QuotaPlannerSettingsPayloadSchema,
    );
    if (!payload) {
      return HttpResponse.json(state.quotaPlannerSettings);
    }
    state.quotaPlannerSettings = createQuotaPlannerSettings({
      ...state.quotaPlannerSettings,
      ...payload,
    });
    return HttpResponse.json(state.quotaPlannerSettings);
  }),

  http.get("/api/quota-planner/decisions", ({ request }) => {
    const url = new URL(request.url);
    const limit = Number(url.searchParams.get("limit") ?? "50");
    return HttpResponse.json(state.quotaPlannerDecisions.slice(0, limit));
  }),

  http.get("/api/quota-planner/forecast", () =>
    HttpResponse.json(state.quotaPlannerForecast),
  ),

  http.post("/api/quota-planner/warm-now", async ({ request }) => {
    const payload = await parseJsonBody(
      request,
      z.object({
        accountId: z.string().min(1),
        model: z.string().nullable().optional(),
        apiKeyId: z.string().nullable().optional(),
        forceProbe: z.boolean().optional(),
      }),
    );
    const decision = createQuotaPlannerDecision({
      id: `decision_${state.quotaPlannerDecisions.length + 1}`,
      accountId: payload?.accountId ?? null,
      action: "warmup",
      status: "skipped",
      reason: "synthetic_traffic_disabled",
    });
    state.quotaPlannerDecisions = [decision, ...state.quotaPlannerDecisions];
    return HttpResponse.json(
      createQuotaPlannerWarmupActionResponse({
        decisionId: decision.id,
        status: decision.status,
        reason: decision.reason ?? "synthetic_traffic_disabled",
      }),
    );
  }),

  http.post("/api/quota-planner/decisions/:decisionId/cancel", ({ params }) => {
    const decisionId = String(params.decisionId);
    state.quotaPlannerDecisions = state.quotaPlannerDecisions.map((decision) =>
      decision.id === decisionId
        ? { ...decision, status: "canceled", reason: "admin_canceled" }
        : decision,
    );
    return HttpResponse.json(
      createQuotaPlannerWarmupActionResponse({
        decisionId,
        status: "canceled",
        reason: "admin_canceled",
      }),
    );
  }),

  http.get("/api/settings/model-context-window-overrides", () => {
    return HttpResponse.json(state.modelContextWindowOverrides);
  }),

  http.put("/api/settings/model-context-window-overrides/:slug*", async ({ params, request }) => {
    // `:slug*` and no trim: the backend routes the slug as a path segment
    // (vendor/model) and rejects — never trims — a slug with whitespace.
    const slug = decodeURIComponent(String(params.slug));
    const payload = await parseJsonBody(request, z.object({ contextWindow: z.number().int().positive() }));
    if (!payload) {
      return HttpResponse.json(
        { error: { code: "validation_error", message: "contextWindow must be a positive integer" } },
        { status: 422 },
      );
    }
    if (!slug || /\s/.test(slug)) {
      return HttpResponse.json(
        { error: { code: "invalid_model_slug", message: "Invalid model slug" } },
        { status: 400 },
      );
    }
    const existing = state.modelContextWindowOverrides.overrides.find((entry) => entry.slug === slug);
    const others = state.modelContextWindowOverrides.overrides.filter((entry) => entry.slug !== slug);
    state.modelContextWindowOverrides = {
      overrides: [
        ...others,
        { slug, contextWindow: payload.contextWindow, source: "dashboard" as const, envValue: existing?.envValue ?? null },
      ].sort((a, b) => a.slug.localeCompare(b.slug)),
    };
    return HttpResponse.json(state.modelContextWindowOverrides);
  }),

  http.delete("/api/settings/model-context-window-overrides/:slug*", ({ params }) => {
    const slug = decodeURIComponent(String(params.slug));
    const existing = state.modelContextWindowOverrides.overrides.find((entry) => entry.slug === slug);
    if (!existing || existing.source !== "dashboard") {
      return HttpResponse.json(
        { error: { code: "model_context_window_override_not_found", message: "Override not found" } },
        { status: 404 },
      );
    }
    const others = state.modelContextWindowOverrides.overrides.filter((entry) => entry.slug !== slug);
    state.modelContextWindowOverrides = {
      overrides:
        existing.envValue !== null
          ? [...others, { slug, contextWindow: existing.envValue, source: "env" as const, envValue: existing.envValue }].sort(
              (a, b) => a.slug.localeCompare(b.slug),
            )
          : others,
    };
    return HttpResponse.json(state.modelContextWindowOverrides);
  }),

  http.put("/api/settings", async ({ request }) => {
    const payload = await parseJsonBody(request, SettingsPayloadSchema);
    if (!payload) {
      return HttpResponse.json(state.settings);
    }
    state.settings = createDashboardSettings({
      ...state.settings,
      ...payload,
    });
    if (
      payload.upstreamProxyRoutingEnabled !== undefined ||
      payload.upstreamProxyDefaultPoolId !== undefined
    ) {
      state.upstreamProxyAdmin = {
        ...state.upstreamProxyAdmin,
        routingEnabled:
          payload.upstreamProxyRoutingEnabled ??
          state.upstreamProxyAdmin.routingEnabled,
        defaultPoolId:
          payload.upstreamProxyDefaultPoolId !== undefined
            ? payload.upstreamProxyDefaultPoolId
            : state.upstreamProxyAdmin.defaultPoolId,
      };
    }
    return HttpResponse.json(state.settings);
  }),

  http.get("/api/sticky-sessions", ({ request }) => {
    const url = new URL(request.url);
    const staleOnly = url.searchParams.get("staleOnly") === "true";
    const accountQuery = (url.searchParams.get("accountQuery") ?? "")
      .trim()
      .toLowerCase();
    const keyQuery = (url.searchParams.get("keyQuery") ?? "")
      .trim()
      .toLowerCase();
    const sortBy = url.searchParams.get("sortBy") ?? "updated_at";
    const sortDir = url.searchParams.get("sortDir") ?? "desc";
    const offset = Number(url.searchParams.get("offset") ?? "0");
    const limit = Number(url.searchParams.get("limit") ?? "10");
    const filteredEntries = state.stickySessions
      .filter((entry) => {
        if (staleOnly && !(entry.kind === "prompt_cache" && entry.isStale)) {
          return false;
        }
        if (
          accountQuery &&
          !entry.displayName.toLowerCase().includes(accountQuery)
        ) {
          return false;
        }
        if (keyQuery && !entry.key.toLowerCase().includes(keyQuery)) {
          return false;
        }
        return true;
      })
      .sort((left, right) => {
        const direction = sortDir === "asc" ? 1 : -1;
        if (sortBy === "account") {
          return left.displayName.localeCompare(right.displayName) * direction;
        }
        if (sortBy === "key") {
          return left.key.localeCompare(right.key) * direction;
        }
        const leftTime = Date.parse(
          sortBy === "created_at" ? left.createdAt : left.updatedAt,
        );
        const rightTime = Date.parse(
          sortBy === "created_at" ? right.createdAt : right.updatedAt,
        );
        if (leftTime !== rightTime) {
          return (leftTime - rightTime) * direction;
        }
        return left.key.localeCompare(right.key);
      });
    const entries = filteredEntries.slice(offset, offset + limit);
    const stalePromptCacheCount = state.stickySessions.filter(
      (entry) => entry.kind === "prompt_cache" && entry.isStale,
    ).length;
    return HttpResponse.json({
      entries,
      stalePromptCacheCount,
      total: filteredEntries.length,
      hasMore: offset + entries.length < filteredEntries.length,
    });
  }),
  http.get("/api/automations", ({ request }) => {
    const url = new URL(request.url);
    const filtered = listFilteredAutomationJobs(url);
    const total = filtered.length;
    const limit = Math.max(1, toFiniteNonNegative(url.searchParams.get("limit"), 25));
    const offset = toFiniteNonNegative(url.searchParams.get("offset"), 0);
    const items = filtered.slice(offset, offset + limit);
    return HttpResponse.json({
      items,
      total,
      hasMore: offset + limit < total,
    });
  }),

  http.get("/api/automations/options", ({ request }) => {
    const filtered = listFilteredAutomationJobs(new URL(request.url));
    const accountIds = [
      ...new Set(state.accounts.map((account) => account.accountId)),
    ].sort();
    const models = [
      ...new Set(
        filtered
          .map((entry) => entry.model)
          .filter((value) => value.length > 0),
      ),
    ].sort();
    const scheduleTypes = [
      ...new Set(
        filtered
          .map((entry) => entry.schedule.type)
          .filter((value) => value.length > 0),
      ),
    ].sort();
    const statuses = [
      ...new Set(filtered.map((entry) => (entry.enabled ? "enabled" : "disabled"))),
    ].sort();
    return HttpResponse.json({
      accountIds,
      models,
      statuses,
      scheduleTypes,
    });
  }),

  http.post("/api/automations", async ({ request }) => {
    const payload = await parseJsonBody(request, AutomationCreatePayloadSchema);
    if (!payload) {
      return HttpResponse.json(
        { error: { code: "validation_error", message: "Invalid request payload" } },
        { status: 422 },
      );
    }
    const now = new Date();
    const nextRunAt = new Date(now.getTime() + 60 * 60 * 1000).toISOString();
    const item = {
      id: randomId("job"),
      name: payload.name,
      enabled: payload.enabled ?? true,
      schedule: payload.schedule,
      model: payload.model,
      reasoningEffort: payload.reasoningEffort ?? null,
      includePausedAccounts: payload.includePausedAccounts ?? false,
      prompt: payload.prompt ?? "ping",
      accountIds: payload.accountIds,
      nextRunAt: payload.enabled === false ? null : nextRunAt,
      lastRun: null,
    };
    state.automations = [item, ...state.automations];
    state.automationRuns[item.id] = [];
    return HttpResponse.json(item);
  }),

  http.patch("/api/automations/:automationId", async ({ params, request }) => {
    const automationId = String(params.automationId);
    const automation = findAutomation(automationId);
    if (!automation) {
      return HttpResponse.json(
        { error: { code: "automation_not_found", message: "Automation not found" } },
        { status: 404 },
      );
    }
    const payload = await parseJsonBody(request, AutomationUpdatePayloadSchema);
    if (!payload) {
      return HttpResponse.json(
        { error: { code: "validation_error", message: "Invalid request payload" } },
        { status: 422 },
      );
    }
    if (payload.name !== undefined) automation.name = payload.name;
    if (payload.enabled !== undefined) automation.enabled = payload.enabled;
    if (payload.schedule !== undefined) automation.schedule = payload.schedule;
    if (payload.model !== undefined) automation.model = payload.model;
    if (payload.reasoningEffort !== undefined) {
      automation.reasoningEffort = payload.reasoningEffort;
    }
    if (payload.includePausedAccounts !== undefined) {
      automation.includePausedAccounts = payload.includePausedAccounts;
    }
    if (payload.prompt !== undefined) automation.prompt = payload.prompt;
    if (payload.accountIds !== undefined) automation.accountIds = payload.accountIds;
    if (!automation.enabled) {
      automation.nextRunAt = null;
    } else if (!automation.nextRunAt) {
      automation.nextRunAt = new Date(Date.now() + 60 * 60 * 1000).toISOString();
    }
    return HttpResponse.json(automation);
  }),

  http.delete("/api/automations/:automationId", ({ params }) => {
    const automationId = String(params.automationId);
    const exists = state.automations.some((item) => item.id === automationId);
    if (!exists) {
      return HttpResponse.json(
        { error: { code: "automation_not_found", message: "Automation not found" } },
        { status: 404 },
      );
    }
    state.automations = state.automations.filter((item) => item.id !== automationId);
    delete state.automationRuns[automationId];
    return HttpResponse.json({ status: "deleted" });
  }),

  http.post("/api/automations/:automationId/run-now", ({ params }) => {
    const automationId = String(params.automationId);
    const automation = findAutomation(automationId);
    if (!automation) {
      return HttpResponse.json(
        { error: { code: "automation_not_found", message: "Automation not found" } },
        { status: 404 },
      );
    }
    const run = createAutomationRun(automationId, "manual");
    return HttpResponse.json(run, { status: 202 });
  }),

  http.get("/api/automations/runs", ({ request }) => {
    const url = new URL(request.url);
    const filtered = listFilteredAutomationRuns(url);
    const total = filtered.length;
    const limit = Math.max(1, toFiniteNonNegative(url.searchParams.get("limit"), 25));
    const offset = toFiniteNonNegative(url.searchParams.get("offset"), 0);
    const items = filtered.slice(offset, offset + limit);
    return HttpResponse.json({
      items,
      total,
      hasMore: offset + limit < total,
    });
  }),

  http.get("/api/automations/runs/options", ({ request }) => {
    const filtered = listFilteredAutomationRuns(new URL(request.url));
    const accountIds = [
      ...new Set(state.accounts.map((account) => account.accountId)),
    ].sort();
    const models = [
      ...new Set(
        filtered
          .map((entry) => entry.model)
          .filter((value): value is string => !!value && value.length > 0),
      ),
    ].sort();
    const statuses = ["running", "success", "partial", "failed"];
    const triggers = ["scheduled", "manual"];
    return HttpResponse.json({
      accountIds,
      models,
      statuses,
      triggers,
    });
  }),

  http.get("/api/automations/runs/:runId/details", ({ params }) => {
    const runId = String(params.runId);
    const run = findAutomationRun(runId);
    if (!run) {
      return HttpResponse.json(
        {
          error: { code: "automation_run_not_found", message: "Automation run not found" },
        },
        { status: 404 },
      );
    }
    const automation = findAutomation(run.jobId);
    return HttpResponse.json({
      run: {
        ...run,
        jobName: automation?.name ?? null,
        model: run.model ?? automation?.model ?? null,
        reasoningEffort: run.reasoningEffort ?? automation?.reasoningEffort ?? null,
        effectiveStatus: run.status,
        totalAccounts: run.accountId ? 1 : 0,
        completedAccounts: run.accountId ? 1 : 0,
        pendingAccounts: 0,
        cycleKey: `${run.trigger}:${run.jobId}:${run.id}`,
      },
      accounts: run.accountId
        ? [
            {
              accountId: run.accountId,
              status: run.status,
              runId: run.id,
              scheduledFor: run.scheduledFor,
              startedAt: run.startedAt,
              finishedAt: run.finishedAt,
              errorCode: run.errorCode,
              errorMessage: run.errorMessage,
            },
          ]
        : [],
      totalAccounts: run.accountId ? 1 : 0,
      completedAccounts: run.accountId ? 1 : 0,
      pendingAccounts: 0,
    });
  }),

  http.get("/api/automations/:automationId/runs", ({ params, request }) => {
    const automationId = String(params.automationId);
    const automation = findAutomation(automationId);
    if (!automation) {
      return HttpResponse.json(
        { error: { code: "automation_not_found", message: "Automation not found" } },
        { status: 404 },
      );
    }
    const url = new URL(request.url);
    const limit = Math.max(1, toFiniteNonNegative(url.searchParams.get("limit"), 20));
    const all = state.automationRuns[automationId] ?? [];
    const items = all.slice(0, limit).map((run) => ({
      ...run,
      jobName: automation.name,
      model: automation.model,
      reasoningEffort: run.reasoningEffort ?? automation.reasoningEffort ?? null,
    }));
    return HttpResponse.json({
      items,
      total: all.length,
      hasMore: all.length > limit,
    });
  }),

  http.post("/api/sticky-sessions/delete", async ({ request }) => {
    const payload = (await parseJsonBody(
      request,
      z.object({
        sessions: z
          .array(
            z.object({
              key: z.string().min(1),
              kind: z.enum(["codex_session", "sticky_thread", "prompt_cache"]),
            }),
          )
          .min(1)
          .max(500)
          .refine(
            (sessions) =>
              new Set(
                sessions.map((session) => `${session.kind}:${session.key}`),
              ).size === sessions.length,
            "Duplicate sticky session targets are not allowed",
          ),
      }),
    )) ?? { sessions: [] };
    const targets = new Set(
      payload.sessions.map((session) => `${session.kind}:${session.key}`),
    );
    const deleted = state.stickySessions
      .filter((entry) => targets.has(`${entry.kind}:${entry.key}`))
      .map((entry) => ({ key: entry.key, kind: entry.kind }));
    const deletedTargets = new Set(
      deleted.map((entry) => `${entry.kind}:${entry.key}`),
    );
    state.stickySessions = state.stickySessions.filter(
      (entry) => !targets.has(`${entry.kind}:${entry.key}`),
    );
    return HttpResponse.json({
      deletedCount: deleted.length,
      deleted,
      failed: payload.sessions
        .filter(
          (session) => !deletedTargets.has(`${session.kind}:${session.key}`),
        )
        .map((session) => ({
          key: session.key,
          kind: session.kind,
          reason: "not_found",
        })),
    });
  }),

  http.post("/api/sticky-sessions/delete-filtered", async ({ request }) => {
    const payload = (await parseJsonBody(
      request,
      z.object({
        staleOnly: z.boolean().default(false),
        accountQuery: z.string().default(""),
        keyQuery: z.string().default(""),
      }),
    )) ?? {
      staleOnly: false,
      accountQuery: "",
      keyQuery: "",
    };
    const accountQuery = payload.accountQuery.trim().toLowerCase();
    const keyQuery = payload.keyQuery.trim().toLowerCase();
    const matched = state.stickySessions.filter((entry) => {
      if (
        payload.staleOnly &&
        !(entry.kind === "prompt_cache" && entry.isStale)
      ) {
        return false;
      }
      if (
        accountQuery &&
        !entry.displayName.toLowerCase().includes(accountQuery)
      ) {
        return false;
      }
      if (keyQuery && !entry.key.toLowerCase().includes(keyQuery)) {
        return false;
      }
      return true;
    });
    const targets = new Set(
      matched.map((entry) => `${entry.kind}:${entry.key}`),
    );
    state.stickySessions = state.stickySessions.filter(
      (entry) => !targets.has(`${entry.kind}:${entry.key}`),
    );
    return HttpResponse.json({ deletedCount: matched.length });
  }),

  http.post("/api/sticky-sessions/purge", async ({ request }) => {
    const payload = (await parseJsonBody(
      request,
      z.object({ staleOnly: z.boolean().default(true) }),
    )) ?? {
      staleOnly: true,
    };
    if (payload.staleOnly) {
      const before = state.stickySessions.length;
      state.stickySessions = state.stickySessions.filter(
        (entry) => !entry.isStale,
      );
      return HttpResponse.json({
        deletedCount: before - state.stickySessions.length,
      });
    }
    const deletedCount = state.stickySessions.length;
    state.stickySessions = [];
    return HttpResponse.json({ deletedCount });
  }),

  http.get("/api/dashboard-auth/session", () => {
    return HttpResponse.json(state.authSession);
  }),

  http.post("/api/dashboard-auth/password/setup", () => {
    state.authSession = createDashboardAuthSession({
      authenticated: true,
      passwordRequired: true,
      totpRequiredOnLogin: false,
      totpConfigured: state.authSession.totpConfigured,
    });
    return HttpResponse.json(state.authSession);
  }),

  http.post("/api/dashboard-auth/password/login", () => {
    state.authSession = createDashboardAuthSession({
      ...state.authSession,
      authenticated: !state.authSession.totpRequiredOnLogin,
    });
    return HttpResponse.json(state.authSession);
  }),

  http.post("/api/dashboard-auth/password/change", () => {
    return HttpResponse.json({ status: "ok" });
  }),

  http.delete("/api/dashboard-auth/password", () => {
    state.authSession = createDashboardAuthSession({
      authenticated: false,
      passwordRequired: false,
      totpRequiredOnLogin: false,
      totpConfigured: false,
    });
    return HttpResponse.json({ status: "ok" });
  }),

  http.post("/api/dashboard-auth/totp/setup/start", () => {
    return HttpResponse.json({
      secret: "JBSWY3DPEHPK3PXP",
      otpauthUri: "otpauth://totp/codex-lb?secret=JBSWY3DPEHPK3PXP",
      qrSvgDataUri: "data:image/svg+xml;base64,PHN2Zy8+",
    });
  }),

  http.post("/api/dashboard-auth/totp/setup/confirm", () => {
    state.authSession = createDashboardAuthSession({
      ...state.authSession,
      totpConfigured: true,
      authenticated: true,
    });
    return HttpResponse.json({ status: "ok" });
  }),

  http.post("/api/dashboard-auth/totp/verify", () => {
    state.authSession = createDashboardAuthSession({
      ...state.authSession,
      authenticated: true,
    });
    return HttpResponse.json(state.authSession);
  }),

  http.post("/api/dashboard-auth/totp/disable", () => {
    state.authSession = createDashboardAuthSession({
      ...state.authSession,
      totpConfigured: false,
      totpRequiredOnLogin: false,
      authenticated: true,
    });
    return HttpResponse.json({ status: "ok" });
  }),

  http.post("/api/dashboard-auth/step-up", () => {
    const verifiedAt = Math.floor(Date.now() / 1000);
    state.authSession = createDashboardAuthSession({
      ...state.authSession,
      stepUp: { verifiedAt, expiresAt: verifiedAt + 300, methods: state.authSession.stepUp?.methods ?? ["password"] },
    });
    return HttpResponse.json({ verifiedAt, expiresAt: verifiedAt + 300 });
  }),

  http.post("/api/dashboard-auth/logout", () => {
    state.authSession = createDashboardAuthSession({
      ...state.authSession,
      authenticated: false,
    });
    return HttpResponse.json({ status: "ok" });
  }),

  http.post("/api/dashboard-auth/logout-all", () => {
    state.authSession = createDashboardAuthSession({
      ...state.authSession,
      authenticated: false,
      user: null,
    });
    return HttpResponse.json({ status: "ok" });
  }),

  // Invite acceptance (public). Only the fixed token is valid; every other
  // token gets the single 404 the backend returns for unknown/expired/consumed.
  http.get("/api/dashboard-auth/invite/:token", ({ params }) => {
    if (params.token !== MOCK_INVITE_TOKEN) {
      return HttpResponse.json(
        { error: { code: "invite_not_found", message: "Invite not found" } },
        { status: 404 },
      );
    }
    return HttpResponse.json(state.inviteDescription);
  }),

  http.post("/api/dashboard-auth/invite/accept", async ({ request }) => {
    const payload = await parseJsonBody(request, InviteAcceptPayloadSchema);
    if (!payload || payload.token !== MOCK_INVITE_TOKEN) {
      return HttpResponse.json(
        { error: { code: "invite_not_found", message: "Invite not found" } },
        { status: 404 },
      );
    }
    if (state.authSession.user) {
      return HttpResponse.json(
        { error: { code: "already_signed_in", message: "Sign out before accepting an invite" } },
        { status: 409 },
      );
    }
    state.authSession = createDashboardAuthSession({
      authenticated: true,
      passwordRequired: true,
      totpRequiredOnLogin: false,
      totpConfigured: false,
      permissions: OPERATOR_PERMISSIONS,
      user: createSessionUser({
        id: "user_invited",
        username: payload.username ?? state.inviteDescription.suggestedUsername,
        displayName: payload.displayName ?? null,
        role: { id: "role_operator", slug: "operator", name: "Operator", kind: "preset" },
      }),
      login: {
        usernameField: "shown",
        providers: [{ kind: "password", providerKey: "default", label: "Password", loginUrl: null }],
        localLogin: "enabled",
        pendingIdentity: false,
        pendingArrival: null,
      },
    });
    return HttpResponse.json(state.authSession);
  }),

  // ── Dashboard users / roles (`users:manage`) ──
  // Refusals mirror the service invariants the People tab has to surface.

  http.get("/api/dashboard-users", () => {
    return HttpResponse.json(state.dashboardUsers);
  }),

  http.post("/api/dashboard-users", async ({ request }) => {
    const payload = await parseJsonBody(request, DashboardUserCreatePayloadSchema);
    if (!payload) {
      return HttpResponse.json({ error: { code: "validation_error", message: "Invalid payload" } }, { status: 422 });
    }
    const reservedOnCreate = reservedUsernameRefusal(payload.username);
    if (reservedOnCreate) return reservedOnCreate;
    if (state.dashboardUsers.some((user) => user.username === payload.username)) {
      return HttpResponse.json(
        { error: { code: "username_taken", message: "Username is already taken" } },
        { status: 409 },
      );
    }
    const role = state.dashboardRoles.find((candidate) => candidate.id === payload.roleId);
    if (!role || !role.assignableToUsers) {
      return HttpResponse.json(
        { error: { code: "role_not_assignable", message: "Role cannot be assigned" } },
        { status: 422 },
      );
    }
    const expiresAt = new Date(Date.now() + 24 * 3600_000).toISOString();
    const user: DashboardUser = {
      id: `user_${payload.username}`,
      username: payload.username,
      displayName: payload.displayName ?? null,
      email: null,
      role: { id: role.id, slug: role.slug, name: role.name, kind: role.kind },
      roleSource: "manual",
      status: "invited",
      isBreakGlass: false,
      totpConfigured: false,
      hasPassword: false,
      createdAt: new Date().toISOString(),
      lastLoginAt: null,
      pendingInvite: payload.ssoOnly ? { expiresAt: null, ssoOnly: true } : { expiresAt, ssoOnly: false },
    };
    state.dashboardUsers = [...state.dashboardUsers, user];
    // An SSO-only account has no link: the token never leaves the server.
    const invite = payload.ssoOnly ? null : { token: MOCK_ISSUED_INVITE_TOKEN, expiresAt };
    return HttpResponse.json({ user, invite }, { status: 201 });
  }),

  http.get("/api/dashboard-users/invites", () => {
    return HttpResponse.json(
      state.dashboardUsers
        .filter((user) => user.status === "invited" && user.pendingInvite)
        .map((user) => ({
          userId: user.id,
          username: user.username,
          roleId: user.role.id,
          expiresAt: user.pendingInvite?.expiresAt ?? null,
          createdByUserId: "user_admin",
          ssoOnly: user.pendingInvite?.ssoOnly ?? false,
        })),
    );
  }),

  http.patch("/api/dashboard-users/:userId", async ({ params, request }) => {
    const payload = await parseJsonBody(request, DashboardUserUpdatePayloadSchema);
    const user = state.dashboardUsers.find((candidate) => candidate.id === params.userId);
    if (!user || !payload) {
      return HttpResponse.json({ error: { code: "user_not_found", message: "User not found" } }, { status: 404 });
    }
    const changesAccess = Boolean(payload.roleId && payload.roleId !== user.role.id) || Boolean(payload.status);
    // A rename is neither: it is allowed on any account, including the caller's own.
    // The reservation is checked on the name that was sent, before the "did it
    // actually change" filter, because the service validates it the same way --
    // so even the bootstrap account re-sending its own `admin` is refused.
    const reservedOnRename = reservedUsernameRefusal(payload.username);
    if (reservedOnRename) return reservedOnRename;
    const renamesTo = payload.username && payload.username !== user.username ? payload.username : null;
    if (renamesTo && state.dashboardUsers.some((candidate) => candidate.username === renamesTo)) {
      return HttpResponse.json(
        { error: { code: "username_taken", message: "Username is already taken" } },
        { status: 409 },
      );
    }
    if (user.id === state.authSession.user?.id && changesAccess) {
      return HttpResponse.json(
        { error: { code: "self_modification_forbidden", message: "You cannot change your own account" } },
        { status: 409 },
      );
    }
    if (user.status === "invited" && payload.status) {
      return HttpResponse.json(
        { error: { code: "invite_pending", message: "This account has not accepted its invite yet" } },
        { status: 409 },
      );
    }
    const otherActiveAdmins = state.dashboardUsers.filter(
      (candidate) => candidate.id !== user.id && candidate.status === "active" && candidate.role.slug === "admin",
    );
    const demotes = user.role.slug === "admin" && ((payload.roleId && payload.roleId !== user.role.id) || payload.status === "disabled");
    if (demotes && otherActiveAdmins.length === 0) {
      return HttpResponse.json(
        { error: { code: "last_admin_protected", message: "At least one active admin must remain" } },
        { status: 409 },
      );
    }
    // A role the company login manages needs the take-over to be explicit.
    if (user.roleSource !== "manual" && payload.roleId && payload.roleId !== user.role.id && !payload.force) {
      return HttpResponse.json(
        { error: { code: "role_managed_externally", message: "This role is managed by the sign-in provider" } },
        { status: 409 },
      );
    }
    const role = payload.roleId ? state.dashboardRoles.find((candidate) => candidate.id === payload.roleId) : null;
    const updated: DashboardUser = {
      ...user,
      username: renamesTo ?? user.username,
      role: role ? { id: role.id, slug: role.slug, name: role.name, kind: role.kind } : user.role,
      status: payload.status ?? user.status,
      roleSource: payload.force ? "manual" : user.roleSource,
    };
    state.dashboardUsers = state.dashboardUsers.map((candidate) => (candidate.id === user.id ? updated : candidate));
    return HttpResponse.json(updated);
  }),

  http.delete("/api/dashboard-users/:userId", ({ params }) => {
    const user = state.dashboardUsers.find((candidate) => candidate.id === params.userId);
    if (!user) {
      return HttpResponse.json({ error: { code: "user_not_found", message: "User not found" } }, { status: 404 });
    }
    if (user.id === state.authSession.user?.id) {
      return HttpResponse.json(
        { error: { code: "self_modification_forbidden", message: "You cannot delete your own account" } },
        { status: 409 },
      );
    }
    const otherActiveAdmins = state.dashboardUsers.filter(
      (candidate) => candidate.id !== user.id && candidate.status === "active" && candidate.role.slug === "admin",
    );
    if (user.status === "active" && user.role.slug === "admin" && otherActiveAdmins.length === 0) {
      return HttpResponse.json(
        { error: { code: "last_admin_protected", message: "At least one active admin must remain" } },
        { status: 409 },
      );
    }
    state.dashboardUsers = state.dashboardUsers.filter((candidate) => candidate.id !== user.id);
    return new HttpResponse(null, { status: 204 });
  }),

  http.post("/api/dashboard-users/:userId/invite", ({ params }) => {
    const user = state.dashboardUsers.find((candidate) => candidate.id === params.userId);
    if (!user || user.status !== "invited") {
      return HttpResponse.json(
        { error: { code: "invite_not_pending", message: "No pending invite" } },
        { status: 409 },
      );
    }
    const expiresAt = new Date(Date.now() + 24 * 3600_000).toISOString();
    state.dashboardUsers = state.dashboardUsers.map((candidate) =>
      candidate.id === user.id ? { ...candidate, pendingInvite: { expiresAt, ssoOnly: false } } : candidate,
    );
    return HttpResponse.json({ token: MOCK_ISSUED_INVITE_TOKEN, expiresAt });
  }),

  http.delete("/api/dashboard-users/:userId/invite", ({ params }) => {
    const user = state.dashboardUsers.find((candidate) => candidate.id === params.userId);
    if (!user || user.status !== "invited") {
      return HttpResponse.json(
        { error: { code: "invite_not_pending", message: "No pending invite" } },
        { status: 409 },
      );
    }
    state.dashboardUsers = state.dashboardUsers.filter((candidate) => candidate.id !== user.id);
    return new HttpResponse(null, { status: 204 });
  }),

  http.post("/api/dashboard-users/:userId/reset-totp", ({ params }) => {
    const user = state.dashboardUsers.find((candidate) => candidate.id === params.userId);
    if (!user) {
      return HttpResponse.json({ error: { code: "user_not_found", message: "User not found" } }, { status: 404 });
    }
    if (user.id === state.authSession.user?.id) {
      return HttpResponse.json(
        { error: { code: "self_modification_forbidden", message: "Disable your own TOTP from Settings" } },
        { status: 409 },
      );
    }
    state.dashboardUsers = state.dashboardUsers.map((candidate) =>
      candidate.id === params.userId ? { ...candidate, totpConfigured: false } : candidate,
    );
    return HttpResponse.json({ status: "ok" });
  }),

  http.post("/api/dashboard-users/:userId/revoke-sessions", () => {
    return HttpResponse.json({ status: "ok" });
  }),

  // ── Organisation: sign-in providers, group-to-role rules, refusals ──

  http.get("/api/auth-providers", () => {
    return HttpResponse.json(state.authProviders);
  }),

  http.patch("/api/auth-providers/:providerId", async ({ params, request }) => {
    const payload = await parseJsonBody(request, AuthProviderUpdatePayloadSchema);
    const provider = state.authProviders.find((candidate) => candidate.id === params.providerId);
    if (!provider || !payload) {
      return HttpResponse.json(
        { error: { code: "provider_not_found", message: "Provider not found" } },
        { status: 404 },
      );
    }
    // Writing the connection replaces it whole, masks the secret on the way
    // out and clears the test-login proof, exactly as the service does: a proof
    // earned against one identity provider may not enable a different one.
    const connection = payload.config;
    const updated: AuthProvider = {
      ...provider,
      label: payload.label ?? provider.label,
      enabled: payload.enabled ?? provider.enabled,
      active: payload.enabled ?? provider.active,
      unknownIdentityRoleId:
        payload.unknownIdentityRoleId === undefined
          ? provider.unknownIdentityRoleId
          : payload.unknownIdentityRoleId,
      noMatchRoleId: payload.noMatchRoleId === undefined ? provider.noMatchRoleId : payload.noMatchRoleId,
      linkByEmail: payload.linkByEmail ?? provider.linkByEmail,
      skipRoleSync: payload.skipRoleSync ?? provider.skipRoleSync,
      config: connection ? maskOidcConfig(connection) : provider.config,
      testLoginVerifiedAt: connection ? null : provider.testLoginVerifiedAt,
    };
    state.authProviders = state.authProviders.map((candidate) =>
      candidate.id === provider.id ? updated : candidate,
    );
    return HttpResponse.json(updated);
  }),

  // The pre-flight only says where to send the window; its verdict arrives as
  // `testLoginVerifiedAt` on the row, which a test advances for itself.
  http.post("/api/dashboard-auth/oidc/test-login/start", () => {
    return HttpResponse.json({ authorizationUrl: `${OIDC_AUTHORIZE_URL}?state=mock` });
  }),

  http.get("/api/role-mappings", () => {
    return HttpResponse.json(state.roleMappings);
  }),

  // The rules surface serves its own, smaller roles read: this group is
  // `security:write`, and the full list is `users:manage`.
  http.get("/api/role-mappings/assignable-roles", () => {
    return HttpResponse.json(
      state.dashboardRoles
        .filter((role) => role.assignableToUsers)
        .map(({ id, slug, name, description, kind, locked }) => ({ id, slug, name, description, kind, locked })),
    );
  }),

  http.post("/api/role-mappings", async ({ request }) => {
    const payload = await parseJsonBody(request, RoleMappingCreatePayloadSchema);
    if (!payload) {
      return HttpResponse.json({ error: { code: "validation_error", message: "Invalid payload" } }, { status: 422 });
    }
    const claimValue = payload.claimValue.trim().toLowerCase();
    if (
      state.roleMappings.some(
        (mapping) => mapping.claimName === payload.claimName && mapping.claimValue === claimValue,
      )
    ) {
      return HttpResponse.json(
        { error: { code: "mapping_exists", message: "A rule for that value already exists" } },
        { status: 409 },
      );
    }
    const created: RoleMapping = {
      id: `mapping_${claimValue}`,
      provider: payload.provider,
      providerKey: payload.providerKey,
      claimName: payload.claimName,
      claimValue,
      roleId: payload.roleId,
      priority: 1,
      createdAt: new Date().toISOString(),
      updatedAt: new Date().toISOString(),
    };
    // Appended at the bottom, then renumbered winner-first like the server does.
    state.roleMappings = renumberMappings([...state.roleMappings, created]);
    return HttpResponse.json(state.roleMappings.find((mapping) => mapping.id === created.id), { status: 201 });
  }),

  http.put("/api/role-mappings/order", async ({ request }) => {
    const payload = await parseJsonBody(request, RoleMappingOrderPayloadSchema);
    if (!payload) {
      return HttpResponse.json({ error: { code: "validation_error", message: "Invalid payload" } }, { status: 422 });
    }
    const known = new Set(state.roleMappings.map((mapping) => mapping.id));
    if (payload.ids.length !== known.size || payload.ids.some((id) => !known.has(id))) {
      return HttpResponse.json(
        { error: { code: "order_stale", message: "The order must list every rule exactly once" } },
        { status: 409 },
      );
    }
    const byId = new Map(state.roleMappings.map((mapping) => [mapping.id, mapping]));
    state.roleMappings = renumberMappings(payload.ids.map((id) => byId.get(id) as RoleMapping));
    return HttpResponse.json(state.roleMappings);
  }),

  http.patch("/api/role-mappings/:mappingId", async ({ params, request }) => {
    const payload = await parseJsonBody(request, RoleMappingUpdatePayloadSchema);
    const mapping = state.roleMappings.find((candidate) => candidate.id === params.mappingId);
    if (!mapping || !payload) {
      return HttpResponse.json(
        { error: { code: "mapping_not_found", message: "Rule not found" } },
        { status: 404 },
      );
    }
    const updated: RoleMapping = {
      ...mapping,
      claimValue: payload.claimValue?.trim().toLowerCase() ?? mapping.claimValue,
      roleId: payload.roleId ?? mapping.roleId,
    };
    state.roleMappings = state.roleMappings.map((candidate) =>
      candidate.id === mapping.id ? updated : candidate,
    );
    return HttpResponse.json(updated);
  }),

  http.delete("/api/role-mappings/:mappingId", ({ params }) => {
    if (!state.roleMappings.some((mapping) => mapping.id === params.mappingId)) {
      return HttpResponse.json(
        { error: { code: "mapping_not_found", message: "Rule not found" } },
        { status: 404 },
      );
    }
    state.roleMappings = renumberMappings(
      state.roleMappings.filter((mapping) => mapping.id !== params.mappingId),
    );
    return new HttpResponse(null, { status: 204 });
  }),

  // ── Organisation: automatic account management credentials ──

  http.get("/api/scim-tokens", () => {
    return HttpResponse.json({ tokens: state.scimTokens, basePath: SCIM_BASE_PATH });
  }),

  http.post("/api/scim-tokens", async ({ request }) => {
    const payload = (await request.json().catch(() => null)) as { label?: string } | null;
    const label = (payload?.label ?? "").trim();
    if (label === "") {
      return HttpResponse.json({ error: { code: "validation_error", message: "Invalid payload" } }, { status: 422 });
    }
    const issued = createScimToken({ id: `scim_token_${state.scimTokens.length + 1}`, label });
    state.scimTokens = [...state.scimTokens, issued];
    return HttpResponse.json({ token: issued, secret: scimSecretFor(issued.id) }, { status: 201 });
  }),

  http.post("/api/scim-tokens/:tokenId/rotate", ({ params }) => {
    const row = state.scimTokens.find((token) => token.id === params.tokenId);
    if (!row) {
      return HttpResponse.json(
        { error: { code: "scim_token_not_found", message: "No such token" } },
        { status: 404 },
      );
    }
    // In place, exactly as the server rotates it: same id, same label, same
    // history — only the verifier behind it changes.
    const rotated = { ...row, rotatedAt: "2026-02-01T00:00:00Z" };
    state.scimTokens = state.scimTokens.map((token) => (token.id === row.id ? rotated : token));
    return HttpResponse.json({ token: rotated, secret: scimSecretFor(`${row.id}-again`) });
  }),

  http.delete("/api/scim-tokens/:tokenId", ({ params }) => {
    if (!state.scimTokens.some((token) => token.id === params.tokenId)) {
      return HttpResponse.json(
        { error: { code: "scim_token_not_found", message: "No such token" } },
        { status: 404 },
      );
    }
    state.scimTokens = state.scimTokens.filter((token) => token.id !== params.tokenId);
    return new HttpResponse(null, { status: 204 });
  }),

  http.get("/api/audit-logs", ({ request }) => {
    const url = new URL(request.url);
    const action = url.searchParams.get("action");
    const reason = url.searchParams.get("reason");
    return HttpResponse.json(
      state.refusedSignIns.filter(
        (entry) =>
          (action === null || entry.action === action) &&
          (reason === null || entry.details?.["reason"] === reason),
      ),
    );
  }),

  http.get("/api/dashboard-roles", () => {
    return HttpResponse.json(state.dashboardRoles);
  }),

  http.get("/api/dashboard-roles/permissions", () => {
    return HttpResponse.json(createPermissionDescriptors());
  }),

  http.get("/api/models", () => {
    return HttpResponse.json({
      models: [
        { id: "gpt-5.1", name: "GPT 5.1" },
        { id: "gpt-5.1-codex-mini", name: "GPT 5.1 Codex Mini" },
        { id: "gpt-4o-mini", name: "GPT 4o Mini" },
      ],
    });
  }),

  http.get("/api/model-sources/", () => {
    return HttpResponse.json({ sources: state.modelSources });
  }),

  http.post("/api/model-sources/", async ({ request }) => {
    const payload = await parseJsonBody(request, ModelSourceCreatePayloadSchema);
    const sequence = state.modelSources.length + 1;
    const sourceId = `src_mock_${sequence}`;
    const now = new Date().toISOString();
    const source = createModelSource({
      id: sourceId,
      name: payload?.name ?? `Model source ${sequence}`,
      baseUrl: payload?.baseUrl ?? "http://localhost:8000/v1",
      supportsChatCompletions: payload?.supportsChatCompletions ?? true,
      supportsResponses: payload?.supportsResponses ?? false,
      supportsAudioTranscriptions: payload?.supportsAudioTranscriptions ?? false,
      supportsEmbeddings: payload?.supportsEmbeddings ?? false,
      supportsDecisions: payload?.supportsDecisions ?? false,
      supportsSystemone: payload?.supportsSystemone ?? false,
      models: (payload?.models ?? [{ model: `model-${sequence}` }]).map(
        (model, index) => ({
          id: index + 1,
          sourceId,
          model: model.model,
          displayName: model.displayName ?? model.model,
          contextWindow: model.contextWindow ?? null,
          maxOutputTokens: model.maxOutputTokens ?? null,
          supportsStreaming: model.supportsStreaming ?? true,
          supportsTools: model.supportsTools ?? false,
          supportsVision: model.supportsVision ?? false,
          inputPer1M: null,
          cachedInputPer1M: null,
          outputPer1M: null,
          audioPerMinute: null,
          rawMetadataJson: null,
          isEnabled: true,
          createdAt: now,
          updatedAt: now,
        }),
      ),
    });
    state.modelSources = [...state.modelSources, source];
    return HttpResponse.json(source);
  }),

  http.patch("/api/model-sources/:sourceId", async ({ params, request }) => {
    const sourceId = String(params.sourceId);
    const existing = state.modelSources.find((source) => source.id === sourceId);
    if (!existing) {
      return HttpResponse.json(
        { error: { code: "not_found", message: "Model source not found" } },
        { status: 404 },
      );
    }
    const payload = await parseJsonBody(request, ModelSourceUpdatePayloadSchema);
    const updated = createModelSource({
      ...existing,
      ...(payload?.isEnabled !== undefined ? { isEnabled: payload.isEnabled } : {}),
      ...(payload?.supportsEmbeddings !== undefined
        ? { supportsEmbeddings: payload.supportsEmbeddings }
        : {}),
      ...(payload?.supportsDecisions !== undefined
        ? { supportsDecisions: payload.supportsDecisions }
        : {}),
      ...(payload?.supportsSystemone !== undefined
        ? { supportsSystemone: payload.supportsSystemone }
        : {}),
      updatedAt: new Date().toISOString(),
    });
    state.modelSources = state.modelSources.map((source) =>
      source.id === sourceId ? updated : source,
    );
    return HttpResponse.json(updated);
  }),

  http.delete("/api/model-sources/:sourceId", ({ params }) => {
    const sourceId = String(params.sourceId);
    const exists = state.modelSources.some((source) => source.id === sourceId);
    if (!exists) {
      return HttpResponse.json(
        { error: { code: "not_found", message: "Model source not found" } },
        { status: 404 },
      );
    }
    state.modelSources = state.modelSources.filter(
      (source) => source.id !== sourceId,
    );
    state.apiKeys = state.apiKeys.map((apiKey) =>
      createApiKey({
        ...apiKey,
        assignedSourceIds: apiKey.assignedSourceIds.filter((id) => id !== sourceId),
      }),
    );
    return new HttpResponse(null, { status: 204 });
  }),

  http.get("/api/api-keys/", () => {
    return HttpResponse.json(state.apiKeys);
  }),

  http.post("/api/api-keys/", async ({ request }) => {
    const payload = await parseJsonBody(request, ApiKeyCreatePayloadSchema);
    const sequence = state.apiKeys.length + 1;
    const created = createApiKeyCreateResponse({
      ...createApiKey({
        id: `key_${sequence}`,
        name: payload?.name ?? `API Key ${sequence}`,
        accountAssignmentScopeEnabled:
          (payload?.assignedAccountIds?.length ?? 0) > 0,
        sourceAssignmentScopeEnabled:
          (payload?.assignedSourceIds?.length ?? 0) > 0,
        assignedAccountIds: payload?.assignedAccountIds ?? [],
        assignedSourceIds: payload?.assignedSourceIds ?? [],
        trafficClass: payload?.trafficClass ?? "foreground",
      }),
      key: `sk-test-generated-${sequence}`,
    });
    state.apiKeys = [...state.apiKeys, createApiKey(created)];
    return HttpResponse.json(created);
  }),

  http.patch("/api/api-keys/:keyId", async ({ params, request }) => {
    const keyId = String(params.keyId);
    const existing = findApiKey(keyId);
    if (!existing) {
      return HttpResponse.json(
        { error: { code: "not_found", message: "API key not found" } },
        { status: 404 },
      );
    }
    const payload = await parseJsonBody(request, ApiKeyUpdatePayloadSchema);
    if (!payload) {
      return HttpResponse.json(existing);
    }

    // Build override with converted limits (create format → response format)
    const overrides: Partial<ApiKey> = {
      ...(payload.name !== undefined ? { name: payload.name } : {}),
      ...(payload.allowedModels !== undefined
        ? { allowedModels: payload.allowedModels }
        : {}),
      ...(payload.isActive !== undefined ? { isActive: payload.isActive } : {}),
      ...(payload.trafficClass !== undefined
        ? { trafficClass: payload.trafficClass }
        : {}),
      ...(payload.assignedAccountIds !== undefined
        ? {
            accountAssignmentScopeEnabled:
              payload.assignedAccountIds.length > 0,
          }
        : {}),
      ...(payload.assignedAccountIds !== undefined
        ? { assignedAccountIds: payload.assignedAccountIds }
        : {}),
      ...(payload.assignedSourceIds !== undefined
        ? {
            sourceAssignmentScopeEnabled:
              payload.assignedSourceIds.length > 0,
            assignedSourceIds: payload.assignedSourceIds,
          }
        : {}),
    };

    if (payload.limits) {
      overrides.limits = payload.limits.map((l, idx) => ({
        id: idx + 100,
        limitType: l.limitType,
        limitWindow: l.limitWindow,
        maxValue: l.maxValue,
        currentValue: 0,
        modelFilter: l.modelFilter ?? null,
        resetAt: new Date(Date.now() + 7 * 24 * 60 * 60 * 1000).toISOString(),
      }));
    }

    const updated = createApiKey({
      ...existing,
      ...overrides,
      id: keyId,
    });
    state.apiKeys = state.apiKeys.map((item) =>
      item.id === keyId ? updated : item,
    );
    return HttpResponse.json(updated);
  }),

  http.delete("/api/api-keys/:keyId", ({ params }) => {
    const keyId = String(params.keyId);
    const exists = state.apiKeys.some((item) => item.id === keyId);
    if (!exists) {
      return HttpResponse.json(
        { error: { code: "not_found", message: "API key not found" } },
        { status: 404 },
      );
    }
    state.apiKeys = state.apiKeys.filter((item) => item.id !== keyId);
    return new HttpResponse(null, { status: 204 });
  }),

  http.post("/api/api-keys/:keyId/regenerate", ({ params }) => {
    const keyId = String(params.keyId);
    const existing = findApiKey(keyId);
    if (!existing) {
      return HttpResponse.json(
        { error: { code: "not_found", message: "API key not found" } },
        { status: 404 },
      );
    }
    const regenerated = createApiKeyCreateResponse({
      ...existing,
      key: `sk-test-regenerated-${keyId}`,
    });
    state.apiKeys = state.apiKeys.map((item) =>
      item.id === keyId ? createApiKey(regenerated) : item,
    );
    return HttpResponse.json(regenerated);
  }),

  http.get("/api/api-keys/:keyId/trends", ({ params }) => {
    const keyId = String(params.keyId);
    const existing = findApiKey(keyId);
    if (!existing) {
      return HttpResponse.json(
        { error: { code: "not_found", message: "API key not found" } },
        { status: 404 },
      );
    }
    return HttpResponse.json(createApiKeyTrends({ keyId }));
  }),

  http.get("/api/api-keys/:keyId/usage-7d", ({ params }) => {
    const keyId = String(params.keyId);
    const existing = findApiKey(keyId);
    if (!existing) {
      return HttpResponse.json(
        { error: { code: "not_found", message: "API key not found" } },
        { status: 404 },
      );
    }
    return HttpResponse.json(createApiKeyUsage7Day({ keyId }));
  }),
];
