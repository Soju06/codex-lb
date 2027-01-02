import type { LimitRule } from "@/features/api-keys/schemas";

/** Same threshold at which the limit bars on the APIs page turn red. */
const NEAR_LIMIT_PERCENT = 90;

export type LimitUsageState = "near" | "reached";

/**
 * Returns the most severe state across a key's limits, or null when every
 * limit has room. A limit whose reset time has passed is skipped, because its
 * counter belongs to the previous window.
 */
export function getLimitUsageState(limits: LimitRule[], now: number = Date.now()): LimitUsageState | null {
  let state: LimitUsageState | null = null;
  for (const limit of limits) {
    if (limit.maxValue <= 0 || new Date(limit.resetAt).getTime() <= now) continue;
    if (limit.currentValue >= limit.maxValue) return "reached";
    if ((limit.currentValue / limit.maxValue) * 100 >= NEAR_LIMIT_PERCENT) state = "near";
  }
  return state;
}
