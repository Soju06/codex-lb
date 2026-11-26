import { describe, expect, it } from "vitest";

import {
  AccountAuthExportResponseSchema,
  AccountProbeResponseSchema,
  AccountSequentialDrainPriorityUpdateRequestSchema,
  AccountSequentialDrainPriorityUpdateResponseSchema,
  AccountSummarySchema,
  ConsumeRateLimitResetCreditResponseSchema,
  ImportStateSchema,
  OAuthStateSchema,
  RateLimitResetCreditsSnapshotSchema,
} from "@/features/accounts/schemas";

const ISO = "2026-01-01T00:00:00+00:00";

describe("AccountSummarySchema", () => {
  it("parses lightweight account payload", () => {
    const parsed = AccountSummarySchema.parse({
      accountId: "acc-1",
      email: "user@example.com",
      displayName: "User",
      planType: "pro",
      status: "active",
      usage: {
        primaryRemainingPercent: 85,
        secondaryRemainingPercent: null,
        monthlyRemainingPercent: 95,
      },
      resetAtPrimary: ISO,
      resetAtSecondary: null,
      resetAtMonthly: ISO,
      windowMinutesPrimary: null,
      windowMinutesSecondary: 10080,
      windowMinutesMonthly: 43200,
      requestUsage: {
        requestCount: 3,
        totalTokens: 1500,
        cachedInputTokens: 1100,
        totalCostUsd: 0.02,
      },
      auth: {
        access: {
          expiresAt: ISO,
          state: "valid",
        },
        refresh: {
          state: "stored",
        },
        idToken: {
          state: "parsed",
        },
      },
    });

    expect(parsed.accountId).toBe("acc-1");
    expect(parsed.routingPolicy ?? "normal").toBe("normal");
    expect(parsed.usage?.primaryRemainingPercent).toBe(85);
    expect(parsed.usage?.monthlyRemainingPercent).toBe(95);
    expect(parsed.windowMinutesSecondary).toBe(10080);
    expect(parsed.windowMinutesMonthly).toBe(43200);
    expect(parsed.requestUsage?.totalCostUsd).toBe(0.02);
  });

  it("parses manual routing policy", () => {
    const parsed = AccountSummarySchema.parse({
      accountId: "acc-1",
      email: "user@example.com",
      displayName: "User",
      planType: "pro",
      status: "active",
      routingPolicy: "preserve",
    });

    expect(parsed.routingPolicy).toBe("preserve");
  });

  it("parses the sequential drain priority when set, null, or omitted", () => {
    const base = {
      accountId: "acc-1",
      email: "user@example.com",
      displayName: "User",
      planType: "pro",
      status: "active",
    };

    expect(
      AccountSummarySchema.parse({ ...base, sequentialDrainPriority: 12 }).sequentialDrainPriority,
    ).toBe(12);
    expect(
      AccountSummarySchema.parse({ ...base, sequentialDrainPriority: null }).sequentialDrainPriority,
    ).toBeNull();
    expect(AccountSummarySchema.parse(base).sequentialDrainPriority).toBeUndefined();
  });

  it("rejects a non-integer sequential drain priority", () => {
    const result = AccountSummarySchema.safeParse({
      accountId: "acc-1",
      email: "user@example.com",
      displayName: "User",
      planType: "pro",
      status: "active",
      sequentialDrainPriority: 1.5,
    });

    expect(result.success).toBe(false);
  });
});

describe("AccountSequentialDrainPriorityUpdateRequestSchema", () => {
  it("accepts an integer or null", () => {
    expect(
      AccountSequentialDrainPriorityUpdateRequestSchema.parse({ sequentialDrainPriority: 10 }),
    ).toEqual({ sequentialDrainPriority: 10 });
    expect(
      AccountSequentialDrainPriorityUpdateRequestSchema.parse({ sequentialDrainPriority: null }),
    ).toEqual({ sequentialDrainPriority: null });
  });

  it("rejects non-integer values", () => {
    expect(
      AccountSequentialDrainPriorityUpdateRequestSchema.safeParse({
        sequentialDrainPriority: 1.5,
      }).success,
    ).toBe(false);
  });
});

describe("AccountSequentialDrainPriorityUpdateResponseSchema", () => {
  it("parses set and cleared responses", () => {
    expect(
      AccountSequentialDrainPriorityUpdateResponseSchema.parse({
        accountId: "acc-1",
        sequentialDrainPriority: 10,
      }),
    ).toEqual({ accountId: "acc-1", sequentialDrainPriority: 10 });
    expect(
      AccountSequentialDrainPriorityUpdateResponseSchema.parse({
        accountId: "acc-1",
        sequentialDrainPriority: null,
      }),
    ).toEqual({ accountId: "acc-1", sequentialDrainPriority: null });
  });
});

describe("AccountAuthExportResponseSchema", () => {
  it("parses combined auth export payloads with raw Codex keys", () => {
    const parsed = AccountAuthExportResponseSchema.parse({
      filename: "opencode-auth-user.json",
      account: {
        accountId: "acc-1",
        chatgptAccountId: "chatgpt-acc-1",
        email: "user@example.com",
      },
      tokens: {
        idToken: "id-token",
        accessToken: "access-token",
        refreshToken: "refresh-token",
        expiresAtMs: 2_000_000_000_000,
      },
      codexAuthJson: {
        auth_mode: "chatgpt",
        OPENAI_API_KEY: null,
        tokens: {
          id_token: "id-token",
          access_token: "access-token",
          refresh_token: "refresh-token",
          account_id: "chatgpt-acc-1",
        },
        last_refresh: "2026-01-01T00:00:00.000000Z",
      },
      opencodeAuthJson: {
        openai: {
          type: "oauth",
          refresh: "refresh-token",
          access: "access-token",
          expires: 2_000_000_000_000,
          accountId: "chatgpt-acc-1",
        },
      },
    });

    expect(parsed.codexAuthJson.tokens.account_id).toBe("chatgpt-acc-1");
    expect(parsed.codexAuthJson.OPENAI_API_KEY).toBeNull();
  });
});

describe("OAuthStateSchema", () => {
  it("parses pending device flow state", () => {
    const parsed = OAuthStateSchema.parse({
      status: "pending",
      method: "device",
      authorizationUrl: null,
      callbackUrl: null,
      verificationUrl: "https://example.com/device",
      userCode: "ABCD-EFGH",
      deviceAuthId: "device-1",
      intervalSeconds: 5,
      expiresInSeconds: 300,
      errorMessage: null,
    });

    expect(parsed.status).toBe("pending");
    expect(parsed.method).toBe("device");
  });

  it("rejects invalid status", () => {
    const result = OAuthStateSchema.safeParse({
      status: "done",
      method: null,
      authorizationUrl: null,
      callbackUrl: null,
      verificationUrl: null,
      userCode: null,
      deviceAuthId: null,
      intervalSeconds: null,
      expiresInSeconds: null,
      errorMessage: null,
    });

    expect(result.success).toBe(false);
  });
});

describe("ImportStateSchema", () => {
  it("parses import states", () => {
    expect(
      ImportStateSchema.safeParse({
        status: "uploading",
        message: null,
      }).success,
    ).toBe(true);

    expect(
      ImportStateSchema.safeParse({
        status: "success",
        message: "Imported 1 account",
      }).success,
    ).toBe(true);
  });
});

describe("AccountProbeResponseSchema", () => {
  it("parses probe response payloads", () => {
    const parsed = AccountProbeResponseSchema.parse({
      status: "probed",
      accountId: "acc-1",
      probeStatusCode: 200,
      primaryUsedPercentBefore: 80,
      primaryUsedPercentAfter: 79,
      secondaryUsedPercentBefore: 50,
      secondaryUsedPercentAfter: 49,
      accountStatusBefore: "active",
      accountStatusAfter: "active",
    });

    expect(parsed.probeStatusCode).toBe(200);
    expect(parsed.accountId).toBe("acc-1");
  });
});

describe("RateLimitResetCreditsSnapshotSchema", () => {
  it("parses reset-credit items when nullable backend fields are omitted or null", () => {
    const parsed = RateLimitResetCreditsSnapshotSchema.parse({
      availableCount: 2,
      nearestExpiresAt: null,
      credits: [
        {
          id: "credit-1",
          expiresAt: ISO,
        },
        {
          id: "credit-2",
          status: null,
          expiresAt: null,
        },
      ],
    });

    expect(parsed.credits[0]?.status).toBeUndefined();
    expect(parsed.credits[1]?.status).toBeNull();
  });
});

describe("ConsumeRateLimitResetCreditResponseSchema", () => {
  it("parses consume responses when nullable backend fields are omitted or null", () => {
    expect(
      ConsumeRateLimitResetCreditResponseSchema.parse({
        redeemedAt: ISO,
      }),
    ).toMatchObject({
      redeemedAt: ISO,
    });

    expect(
      ConsumeRateLimitResetCreditResponseSchema.parse({
        code: null,
        windowsReset: null,
        redeemedAt: null,
      }),
    ).toMatchObject({
      code: null,
      windowsReset: null,
      redeemedAt: null,
    });
  });
});
