import { describe, expect, it } from "vitest";

import { handlers } from "@/test/mocks/handlers";

/**
 * Structural test that ensures the MSW handler set covers every API endpoint
 * consumed by the frontend. When a new endpoint is added to an api.ts file,
 * add the corresponding method+path here so this test forces the mock handler
 * to be created at the same time.
 */

function extractHandlerPaths(): string[] {
	return handlers.map((handler) => {
		const { method, path } = handler.info;
		// Normalize: MSW stores method in uppercase, path as the string literal
		return `${String(method).toUpperCase()} ${String(path)}`;
	});
}

// All API endpoints consumed by the frontend (method + MSW path pattern).
// Parameterized segments use MSW `:param` syntax.
const EXPECTED_ENDPOINTS = [
	// health
	"GET /health",
	"GET /health/ready",
	// runtime
	"GET /api/runtime/version",
	// dashboard
	"GET /api/dashboard/overview",
	"GET /api/dashboard/projections",
	"GET /api/dashboard/request-activity",
	"GET /api/request-logs",
	"GET /api/request-logs/options",
	// conversations
	"GET /api/conversations",
	"GET /api/conversations/:conversationId",
	// accounts
	"GET /api/accounts",
	"POST /api/accounts/import",
	"PATCH /api/accounts/:accountId",
	"POST /api/accounts/:accountId/pause",
	"POST /api/accounts/:accountId/reactivate",
	"POST /api/accounts/:accountId/probe",
	"PUT /api/accounts/:accountId/alias",
	"PUT /api/accounts/:accountId/limit-warmup",
	"PUT /api/accounts/:accountId/routing-policy",
	"PUT /api/accounts/:accountId/usage-limit",
	"GET /api/accounts/:accountId/trends",
	"GET /api/accounts/:accountId/usage-reset-credits",
	"POST /api/accounts/:accountId/usage-reset-credits/consume",
	"POST /api/accounts/:accountId/export/auth",
	"DELETE /api/accounts/:accountId",
	// oauth
	"POST /api/oauth/start",
	"GET /api/oauth/status",
	"POST /api/oauth/complete",
	// auth
	"GET /api/dashboard-auth/session",
	"POST /api/dashboard-auth/password/setup",
	"POST /api/dashboard-auth/password/login",
	"POST /api/dashboard-auth/guest/login",
	"POST /api/dashboard-auth/password/change",
	"POST /api/dashboard-auth/guest/password",
	"DELETE /api/dashboard-auth/guest/password",
	"DELETE /api/dashboard-auth/password",
	"POST /api/dashboard-auth/totp/setup/start",
	"POST /api/dashboard-auth/totp/setup/confirm",
	"POST /api/dashboard-auth/totp/verify",
	"POST /api/dashboard-auth/totp/disable",
	"POST /api/dashboard-auth/step-up",
	"POST /api/dashboard-auth/logout",
	"POST /api/dashboard-auth/logout-all",
	"GET /api/dashboard-auth/invite/:token",
	"POST /api/dashboard-auth/invite/accept",
	// dashboard users / roles
	"GET /api/dashboard-users",
	"POST /api/dashboard-users",
	"GET /api/dashboard-users/invites",
	"PATCH /api/dashboard-users/:userId",
	"DELETE /api/dashboard-users/:userId",
	"POST /api/dashboard-users/:userId/invite",
	"DELETE /api/dashboard-users/:userId/invite",
	"POST /api/dashboard-users/:userId/reset-totp",
	"POST /api/dashboard-users/:userId/revoke-sessions",
	"GET /api/dashboard-roles",
	"GET /api/dashboard-roles/permissions",
	// organisation (sign-in providers, group-to-role rules, refused sign-ins)
	"GET /api/auth-providers",
	"PATCH /api/auth-providers/:providerId",
	"POST /api/dashboard-auth/oidc/test-login/start",
	"GET /api/role-mappings",
	"GET /api/role-mappings/assignable-roles",
	"POST /api/role-mappings",
	"PUT /api/role-mappings/order",
	"PATCH /api/role-mappings/:mappingId",
	"DELETE /api/role-mappings/:mappingId",
	"GET /api/scim-tokens",
	"POST /api/scim-tokens",
	"POST /api/scim-tokens/:tokenId/rotate",
	"DELETE /api/scim-tokens/:tokenId",
	"GET /api/audit-logs",
	// settings
	"GET /api/settings",
	"PUT /api/settings",
	"GET /api/settings/telemetry",
	"PUT /api/settings/telemetry",
	"POST /api/settings/telemetry/notice-ack",
	"GET /api/settings/upstream-proxy",
	"POST /api/settings/upstream-proxy/endpoints",
	"POST /api/settings/upstream-proxy/endpoints/:endpointId/test",
	"GET /api/settings/upstream-proxy/nordvpn/detection",
	"GET /api/settings/upstream-proxy/nordvpn/catalog",
	"POST /api/settings/upstream-proxy/nordvpn/test",
	"POST /api/settings/upstream-proxy/nordvpn/import",
	"POST /api/settings/upstream-proxy/pools",
	"POST /api/settings/upstream-proxy/pools/:poolId/members",
	"PUT /api/settings/upstream-proxy/accounts/:accountId/binding",
	"GET /api/settings/model-context-window-overrides",
	"PUT /api/settings/model-context-window-overrides/:slug*",
	"DELETE /api/settings/model-context-window-overrides/:slug*",
	"GET /api/sticky-sessions",
	"POST /api/sticky-sessions/delete",
	"POST /api/sticky-sessions/delete-filtered",
	"POST /api/sticky-sessions/purge",
	// quota planner
	"GET /api/quota-planner/settings",
	"PUT /api/quota-planner/settings",
	"GET /api/quota-planner/decisions",
	"GET /api/quota-planner/forecast",
	"POST /api/quota-planner/warm-now",
	"POST /api/quota-planner/decisions/:decisionId/cancel",
	// firewall
	"GET /api/firewall/ips",
	"POST /api/firewall/ips",
	"DELETE /api/firewall/ips/:ipAddress",
	// models
	"GET /api/models",
	"GET /api/model-sources/",
	"POST /api/model-sources/",
	"PATCH /api/model-sources/:sourceId",
	"DELETE /api/model-sources/:sourceId",
	// api-keys
	"GET /api/api-keys/",
	"POST /api/api-keys/",
	"PATCH /api/api-keys/:keyId",
	"DELETE /api/api-keys/:keyId",
	"POST /api/api-keys/:keyId/regenerate",
	"GET /api/api-keys/:keyId/trends",
	"GET /api/api-keys/:keyId/usage-7d",
	// automations
	"GET /api/automations",
	"GET /api/automations/options",
	"GET /api/automations/runs",
	"GET /api/automations/runs/options",
	"GET /api/automations/runs/:runId/details",
	"POST /api/automations",
	"PATCH /api/automations/:automationId",
	"DELETE /api/automations/:automationId",
	"POST /api/automations/:automationId/run-now",
	"GET /api/automations/:automationId/runs",
];

describe("MSW handler coverage", () => {
	it("covers all expected API endpoints", () => {
		const actual = new Set(extractHandlerPaths());
		const missing = EXPECTED_ENDPOINTS.filter((ep) => !actual.has(ep));
		expect(missing, "Missing MSW handlers for these endpoints").toEqual([]);
	});

	it("has no unexpected handlers outside the expected set", () => {
		const expected = new Set(EXPECTED_ENDPOINTS);
		const actual = extractHandlerPaths();
		const extra = actual.filter((ep) => !expected.has(ep));
		expect(
			extra,
			"Unexpected MSW handlers — add them to EXPECTED_ENDPOINTS",
		).toEqual([]);
	});
});
