import { get, post } from "@/lib/api-client";

import {
  StickySessionsDeleteFilteredRequestSchema,
  StickySessionsDeleteFilteredResponseSchema,
  StickySessionsDeleteRequestSchema,
  StickySessionsDeleteResponseSchema,
  StickySessionsListParamsSchema,
  StickySessionsListResponseSchema,
  StickySessionsPurgeRequestSchema,
  StickySessionsPurgeResponseSchema,
  StickySessionReassignResponseSchema,
} from "@/features/sticky-sessions/schemas";

const STICKY_SESSIONS_PATH = "/api/sticky-sessions";
export const REASSIGN_STICKY_SESSION_TIMEOUT_MS = 15_000;

export function reassignStickySession(
  payload: {
    key: string;
    kind: "prompt_cache";
    expectedAccountId: string;
    accountId: string;
  },
  options?: { signal?: AbortSignal; timeoutMs?: number },
) {
  return post(`${STICKY_SESSIONS_PATH}/reassign`, StickySessionReassignResponseSchema, {
    body: payload,
    signal: options?.signal,
    timeoutMs: options?.timeoutMs ?? REASSIGN_STICKY_SESSION_TIMEOUT_MS,
  });
}

export function listStickySessions(params: unknown) {
  const validated = StickySessionsListParamsSchema.parse(params);
  const searchParams = new URLSearchParams({
    staleOnly: String(validated.staleOnly),
    offset: String(validated.offset),
    limit: String(validated.limit),
  });
  if (validated.accountQuery) {
    searchParams.set("accountQuery", validated.accountQuery);
  }
  if (validated.keyQuery) {
    searchParams.set("keyQuery", validated.keyQuery);
  }
  searchParams.set("sortBy", validated.sortBy);
  searchParams.set("sortDir", validated.sortDir);
  return get(`${STICKY_SESSIONS_PATH}?${searchParams.toString()}`, StickySessionsListResponseSchema);
}

export function deleteStickySessions(payload: unknown) {
  const validated = StickySessionsDeleteRequestSchema.parse(payload);
  return post(`${STICKY_SESSIONS_PATH}/delete`, StickySessionsDeleteResponseSchema, {
    body: validated,
  });
}

export function deleteFilteredStickySessions(payload: unknown) {
  const validated = StickySessionsDeleteFilteredRequestSchema.parse(payload);
  return post(`${STICKY_SESSIONS_PATH}/delete-filtered`, StickySessionsDeleteFilteredResponseSchema, {
    body: validated,
  });
}

export function purgeStickySessions(payload: unknown) {
  const validated = StickySessionsPurgeRequestSchema.parse(payload);
  return post(`${STICKY_SESSIONS_PATH}/purge`, StickySessionsPurgeResponseSchema, {
    body: validated,
  });
}
