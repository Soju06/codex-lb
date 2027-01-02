import { describe, expect, it } from "vitest";

import { getLimitUsageState } from "@/features/api-keys/limit-usage";
import type { LimitRule } from "@/features/api-keys/schemas";

const NOW = Date.parse("2026-01-01T12:00:00Z");

function limit(currentValue: number, overrides: Partial<LimitRule> = {}): LimitRule {
  return {
    id: 1,
    limitType: "total_tokens",
    limitWindow: "weekly",
    maxValue: 100,
    currentValue,
    modelFilter: null,
    resetAt: "2026-01-02T12:00:00Z",
    ...overrides,
  };
}

describe("getLimitUsageState", () => {
  it.each([
    [0, null],
    [89, null],
    [90, "near"],
    [99, "near"],
    [100, "reached"],
    [120, "reached"],
  ] as const)("maps %i%% used to %s", (used, expected) => {
    expect(getLimitUsageState([limit(used)], NOW)).toBe(expected);
  });

  it("returns null without limits", () => {
    expect(getLimitUsageState([], NOW)).toBeNull();
  });

  it("reports the most severe limit regardless of order", () => {
    expect(getLimitUsageState([limit(100), limit(95), limit(10)], NOW)).toBe("reached");
    expect(getLimitUsageState([limit(10), limit(95), limit(100)], NOW)).toBe("reached");
    expect(getLimitUsageState([limit(95), limit(10)], NOW)).toBe("near");
  });

  it("ignores a limit whose window has already reset", () => {
    expect(getLimitUsageState([limit(100, { resetAt: "2026-01-01T12:00:00Z" })], NOW)).toBeNull();
  });
});
