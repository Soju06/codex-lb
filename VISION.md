# Agent LB vision

Agent LB is a general-purpose load balancer for AI accounts. A developer
should be able to connect two subscriptions behind one endpoint and keep
using their preferred client without writing routing rules. A team should
be able to share capacity and decide which accounts and models each API
key can use.

## Make Agent LB accessible

Users should be able to install, configure, operate, and troubleshoot
Agent LB using its public documentation alone. Documentation should
include practical examples, explain routing behavior and configuration
options, and evolve alongside the software. Setup should explain provider
restrictions and account risks.

## Keep operators in control

Routing policy should be fully configurable. Operators decide which
models to offer, which providers may serve them, how to rank eligible
routes, and when to switch. They should be able to combine built-in rules,
set their precedence, or supply their own policy implementation without
modifying Agent LB.

The core discovers models, routes requests, and handles failover. It
enforces access and quota limits under every policy. Client-specific
behavior belongs in external adapters.

Someone sharing a personal subscription with a team should be able to
combine rules like these.

- **Prioritize interactive work.** When the account has 30% or less of its
  weekly quota left, send background jobs elsewhere.
- **Protect a personal reserve.** At 20% or less, stop routing new requests
  to that account across all pools, even during failover. Resume after the
  weekly reset.
- **Use expiring quota first.** Send new work to the eligible account
  closest to its scheduled reset, down to its reserve. After each reset,
  automatically return the fresh quota to the pool and favor the next
  account due to reset.
- **Make reset credits count.** Operators could allow Agent LB to redeem
  a credit automatically if the pool would run out of quota at the current
  pace before the next scheduled reset. Choose the account where the
  credit would restore the most usable quota.

Limits determine which routes are eligible. Preferences rank those routes.
If none qualify, Agent LB should explain why and when to try again
without revealing private account details.

Every fallback must respect the key’s account and model permissions,
preserve the client’s API contract, and maintain session continuity.
Switching models also requires an explicit policy.

## Share capacity fairly

Teams should be able to allocate quota by user, project, or API key.
For example, all the keys for a project could draw from one budget.
If a batch job exhausts that budget, it cannot use quota reserved for
other projects.

## Route by capability

Accounts and pools should answer the same question. *Can you serve this
request?* A pool should be able to delegate to an account or another
pool, including one on a remote Agent LB instance.

Pools should form automatically by provider, model, or model family.
Operators can also select members by name or tag. A Claude pool could
include routes through both Anthropic and Antigravity. Permission to use
one route should never imply permission to use the other. Overlapping
pools must count shared capacity only once.

Providers and operators should be able to describe new capabilities with
tags, down to a specific model on a single account. A pool should report
whether all, some, or none of the members accessible to the caller support
a feature, and say when support is unknown. If a request needs two features,
one route must support both.

Agent LB should track advertised capabilities separately from observed
behavior. If a route rejects a feature it claims to support, Agent LB
should automatically try another eligible route when it can safely replay
the request. A single failure should never permanently disqualify an account.

## Make routing easy to debug

Trusted clients should be able to request diagnostics for a single call, whether
it succeeds or fails. Agent LB should explain which rules determined the
route and what triggered any failover. A support engineer might see
“Account A reached its quota floor. Agent LB chose B because its quota
resets first among eligible accounts.”

Operators decide what each API key may reveal, including in explanations.
They can further restrict or disable diagnostics by client type. Account
details stay private by default.

A shared team key might reveal only Agent LB’s request ID. A trusted
support key could also reveal the provider, model, account ID, and the
upstream request ID, status, and error code when available.

Pinning a test request to a provider, pool, or account should require
separate permission. Agent LB should stay within that route or report
that it is unavailable. All access and quota rules still apply.

## Build for many clients

Agent LB should expose usage statistics, remaining quota, and reset times
through a documented API. For example, a dashboard could show the quota
available to a team’s key in each pool without identifying the accounts
behind it.

Clients can supply optional project, session, and parent session IDs so
usage reports can group delegated work under the task that started it.

Adapters can serve those statistics over other protocols and translate
client session data into common usage records. When the core detects low
quota or stale credentials, adapters can deliver alerts. Routing should
continue if an adapter goes offline.

When a contribution starts with one deployment’s needs, ask what another
operator could reuse. That shared capability belongs in the core.
