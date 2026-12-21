# API Key Authentication

API key auth is **disabled by default**. In that mode, only local requests to the protected proxy routes can
proceed without a key; non-local requests are rejected until proxy authentication is configured. Enable it in
**Settings → API Key Auth** on the dashboard when clients connect remotely or through Docker, VM, or container
networking that appears non-local to the service.

When enabled, clients must pass a valid API key as a Bearer token:

```
Authorization: Bearer sk-clb-...
```

When keys are optional, clients that already have access may send a Codex-LB key to apply its account assignments and policies. An invalid Codex-LB key returns 401. A key does not change the existing connection requirements while global authentication is off.

## Protected routes

The protected proxy routes covered by this setting are:

- `/v1/*` (except `/v1/usage`, which always requires a valid key)
- `/backend-api/codex/*`
- `/backend-api/transcribe`

## Creating keys

Dashboard → API Keys → Create. The full key is shown **only once** at creation. Keys support optional expiration, model restrictions, and windowed rate limits for tokens, cost, or credits.

Keys can also be scoped to specific accounts, so a key draws quota only from the accounts assigned to it:

![API keys with assigned accounts](screenshots/apis-assigned-accounts.jpg)

## Credit limits

A `credits` rule is a local per-key budget based on the [published Codex text-token rates](https://learn.chatgpt.com/docs/pricing#token-rates). It does not debit purchased credits or reproduce the exact remaining allowance of a ChatGPT subscription. The dated supported-model rate card lives in `app/core/usage/credit_pricing.py`; unknown models are not assigned a guessed USD conversion rate.

Admission reserves estimated input and output usage. Settlement charges actual token counts, discounts cached input, and keeps the admitted model and requested tier even if the response uses different labels. Fast/Priority uses 2× the Standard credit rate; supported Ultrafast uses 6×. These are purchased-credit multipliers, not included-subscription multipliers. Flex and other unpriced tiers are refused when a credit rule applies. Use a supported model/tier or another limit type for such requests.

Fractions accumulate internally without rounding each request. Existing API fields remain integer whole credits: used credit is rounded down for display, and remaining credit is derived from that display value. A counter can therefore display zero before the first whole credit is consumed. Enforcement uses the precise counter and denies new requests once usage reaches the configured maximum; it does not stop an in-progress response at the exact boundary.

Adding a credit rule without resetting usage reconstructs its current window from that key's non-warmup request logs, including failed requests with reported tokens. Reconstruction uses the logged model and requested tier; an absent requested tier means Standard. Unpriced token-bearing history is rejected instead of treated as free. Editing the maximum preserves existing fractional usage. The existing reset option starts a fresh counter.

**Migration:** pause and drain every application writer before upgrading or downgrading. The migration converts existing credit counters and reservation entries to fractional storage units and adds an internal requested-tier field. Old and new writers cannot share those counters. Finish or release pending credit reservations with the legacy application before upgrading. The upgrade stops before conversion if pending legacy credit reservations remain, since the legacy ledger never saved their admitted pricing tiers. Existing values outside the signed 64-bit conversion range stop the upgrade before mutation. Downgrade restores whole-credit storage and discards fractions accumulated after upgrade.

## Codex-only models in `/v1/models`

Upstream marks some Codex models, such as `gpt-5.3-codex-spark`, as not supported in the API. The backend can
still serve them. "All models" keeps these models out of `/v1/models`. To list one for a client, select it in
the key's model restrictions. The picker labels these models **Not in All models**.

## Pool-relative limits (management API)

To give several devices one allowance, use one API key. Add `poolShare` to an unfiltered `total_tokens` or `cost_usd` rule in the key's `limits` array. For example, send this body when creating a key with `POST /api/api-keys/`:

```json
{
  "name": "shared-client",
  "limits": [
    {
      "limitType": "total_tokens",
      "limitWindow": "5h",
      "maxValue": 500000,
      "poolShare": {"percent": 50, "capacityByPlan": {"plus": 100000, "pro": 400000}}
    },
    {
      "limitType": "total_tokens",
      "limitWindow": "7d",
      "maxValue": 3000000,
      "poolShare": {"percent": 50, "capacityByPlan": {"plus": 600000, "pro": 2400000}}
    }
  ]
}
```

These example budgets are illustrative. With two Plus accounts and one Pro account the key gets 300,000 tokens per five hours and 1,800,000 per seven days. Each window resets on its own schedule. Reaching either ceiling blocks new requests with HTTP 429. Read `GET /v1/usage` with the key to see effective limits. The dashboard's fixed maximum remains a safety ceiling.

- Set an integer percentage from 1 to 100. Use the stored plan names and your own estimate of each plan's full budget per window. Cost limits use microdollars (1,000,000 per USD) and require priced models. Neither measure guarantees an exact share of provider quota. A request can settle above its reservation.
- Each admission counts eligible accounts within the key's assignments. Temporarily exhausted accounts still count. Paused, deactivated, reauthentication-required, pending-deletion and unmapped accounts contribute zero. An empty budget blocks admission. Changing capacity preserves usage.
- When replacing the limits array, include every rule you want to keep. Omitting `poolShare` on a matching rule preserves it. Explicit `null` removes it. Only give key management access to trusted administrators. Separate keys have independent counters.
- Upgrade all workers before enabling shares. Older workers enforce only fixed limits. Remove shares before downgrading, as the downgrade drops the policy column.

## Reasoning effort policies

A key can either enforce one reasoning effort or allow a selected non-empty set of client-requested efforts.
Leave the allowed-efforts selection empty to keep the existing unrestricted behavior. A request that explicitly
sets an effort outside its key's allowlist receives a `403 reasoning_effort_not_allowed` response. Requests that
omit a reasoning effort continue to use the model or upstream default.

The policy evaluates the effort selected by the client, including supported model aliases such as `-xhigh`.
Each configured effort is distinct: allowing `high` does not allow `xhigh`, and allowing `max` does not allow
`ultra`. The proxy still rewrites an allowed `ultra` request to the upstream wire value `max`.

![API key reasoning-effort policy](screenshots/apis-reasoning-efforts.jpg)

For wiring keys into each client, see [Client Setup](client-setup.md).

---

*Spec: [api-keys](https://github.com/Soju06/codex-lb/tree/main/openspec/specs/api-keys)*

## Compact cleanup failures

If compact settlement and its immediate fallback release both fail, the request reports `usage_settlement_failed`. Its reserved quota remains counted until the existing stale-reservation cleanup releases it; no endless retry task is retained. The cleanup scheduler runs hourly and normally requires six hours without a reservation update, with a 24-hour hard age limit. Recovery can therefore take hours after a storage outage. A process reporting no pending persistence tasks does not prove that all durable reservations were settled.

See the [API-key specification](https://github.com/Soju06/codex-lb/tree/main/openspec/specs/api-keys) for the cleanup contract.
