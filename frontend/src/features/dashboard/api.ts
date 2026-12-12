import { get } from "@/lib/api-client";

import {
  ConversationDetailsSchema,
  ConversationsResponseSchema,
  DEFAULT_OVERVIEW_TIMEFRAME,
  DashboardOverviewSchema,
  DashboardProjectionsSchema,
  RequestActivityResponseSchema,
  RequestLogFilterOptionsSchema,
  RequestLogsResponseSchema,
  type ConversationTimeframe,
  type OverviewTimeframe,
  type RequestLogTimeframe,
} from "@/features/dashboard/schemas";

const DASHBOARD_PATH = "/api/dashboard";
const REQUEST_LOGS_PATH = "/api/request-logs";
const CONVERSATIONS_PATH = "/api/conversations";
const REQUEST_ACTIVITY_PATH = `${DASHBOARD_PATH}/request-activity`;

export type RequestLogsListFilters = {
  limit?: number;
  offset?: number;
  search?: string;
  accountIds?: string[];
  apiKeyIds?: string[];
  statuses?: string[];
  modelOptions?: string[];
  upstreams?: string[];
  timeframe?: Exclude<RequestLogTimeframe, "all">;
  since?: string;
  until?: string;
  conversationId?: string;
};

export type RequestLogFacetFilters = {
  timeframe?: Exclude<RequestLogTimeframe, "all">;
  since?: string;
  until?: string;
  accountIds?: string[];
  apiKeyIds?: string[];
  modelOptions?: string[];
  upstreams?: string[];
  statuses?: string[];
};

export type DashboardOverviewParams = {
  timeframe?: OverviewTimeframe;
};

export type DashboardRequestActivityParams = {
  timezone?: string;
};

function appendMany(params: URLSearchParams, key: string, values?: string[]): void {
  if (!values || values.length === 0) {
    return;
  }
  for (const value of values) {
    if (value) {
      params.append(key, value);
    }
  }
}

export function getDashboardOverview(params: DashboardOverviewParams = {}) {
  const query = new URLSearchParams();
  query.set("timeframe", params.timeframe ?? DEFAULT_OVERVIEW_TIMEFRAME);
  query.set("timezone", Intl.DateTimeFormat().resolvedOptions().timeZone);
  return get(`${DASHBOARD_PATH}/overview?${query.toString()}`, DashboardOverviewSchema);
}

export function getDashboardProjections() {
  return get(`${DASHBOARD_PATH}/projections`, DashboardProjectionsSchema);
}

export function getDashboardRequestActivity(params: DashboardRequestActivityParams = {}) {
  const query = new URLSearchParams();
  if (params.timezone) {
    query.set("timezone", params.timezone);
  }
  const suffix = query.size > 0 ? `?${query.toString()}` : "";
  return get(`${REQUEST_ACTIVITY_PATH}${suffix}`, RequestActivityResponseSchema);
}

export function getRequestLogs(params: RequestLogsListFilters = {}) {
  const query = new URLSearchParams();
  if (typeof params.limit === "number") {
    query.set("limit", String(params.limit));
  }
  if (typeof params.offset === "number") {
    query.set("offset", String(params.offset));
  }
  if (params.search) {
    query.set("search", params.search);
  }
  appendMany(query, "accountId", params.accountIds);
  appendMany(query, "apiKeyId", params.apiKeyIds);
  appendMany(query, "status", params.statuses);
  appendMany(query, "modelOption", params.modelOptions);
  appendMany(query, "upstream", params.upstreams);
  if (params.conversationId) {
    query.set("conversation_id", params.conversationId);
  }
  if (params.timeframe) {
    query.set("timeframe", params.timeframe);
  }
  if (params.since) {
    query.set("since", params.since);
  }
  if (params.until) {
    query.set("until", params.until);
  }
  const suffix = query.size > 0 ? `?${query.toString()}` : "";
  return get(`${REQUEST_LOGS_PATH}${suffix}`, RequestLogsResponseSchema);
}

export function getRequestLogOptions(params: RequestLogFacetFilters = {}) {
  const query = new URLSearchParams();
  if (params.timeframe) {
    query.set("timeframe", params.timeframe);
  }
  if (params.since) {
    query.set("since", params.since);
  }
  if (params.until) {
    query.set("until", params.until);
  }
  appendMany(query, "accountId", params.accountIds);
  appendMany(query, "apiKeyId", params.apiKeyIds);
  appendMany(query, "modelOption", params.modelOptions);
  appendMany(query, "upstream", params.upstreams);
  appendMany(query, "status", params.statuses);
  const suffix = query.size > 0 ? `?${query.toString()}` : "";
  return get(`${REQUEST_LOGS_PATH}/options${suffix}`, RequestLogFilterOptionsSchema);
}

export type ConversationListFilters = {
  limit?: number;
  offset?: number;
  search?: string;
  timeframe?: ConversationTimeframe;
  since?: string;
};

export function getConversations(params: ConversationListFilters = {}) {
  const query = new URLSearchParams();
  if (typeof params.limit === "number") {
    query.set("limit", String(params.limit));
  }
  if (typeof params.offset === "number") {
    query.set("offset", String(params.offset));
  }
  if (params.search) {
    query.set("search", params.search);
  }
  if (params.timeframe) {
    query.set("timeframe", params.timeframe);
  }
  if (params.since) {
    query.set("since", params.since);
  }
  const suffix = query.size > 0 ? `?${query.toString()}` : "";
  return get(`${CONVERSATIONS_PATH}${suffix}`, ConversationsResponseSchema);
}

export function getConversationDetails(conversationId: string) {
  const opaqueId = conversationId === "." || conversationId === ".."
    ? ` ${conversationId}`
    : conversationId;
  const encoded = encodeURIComponent(opaqueId);
  return get(`${CONVERSATIONS_PATH}/${encoded}`, ConversationDetailsSchema);
}
