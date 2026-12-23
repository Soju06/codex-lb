# API Keys Context

See `openspec/specs/api-keys/spec.md` for normative requirements.

## Background reset sweep progress

The sweep pages by increasing limit ID and advances from the last selected row even when a guarded update misses. This keeps batches bounded without accumulating skipped IDs or weakening the exact `reset_at` ownership guard.

For example, SQLite text `2026-09-19 10:30:18` parses to the same datetime as `2026-09-19 10:30:18.000000`, but does not equal SQLAlchemy's bound representation. That row remains expired and unchanged; it no longer keeps the sweep in a busy loop or blocks later rows. Timestamp normalization and compatibility in lazy-reset/reservation paths are outside this fix. A row already passed by the cursor is reconsidered on the next scheduled sweep.

## Request-aware reservation estimate

The admission budget for token and `cost_usd` limits (Requirement
"Request-aware API-key usage reservations") sizes the input side from the
forwarded request payload: `min(utf8_length(serialized_payload_minus_caps), 8192)`.
Two implementation notes keep that value exact while avoiding redundant work on
the hot path:

- **Shared dump.** `ResponsesRequest.to_payload()` is deterministic, so the
  HTTP bridge prepare path computes it once and threads the same dict through
  client-metadata derivation, the forwarded `response.create` frame and
  `estimate_api_key_request_usage(payload, upstream_payload=...)`. The budget,
  frame bytes and input fingerprints are byte-identical to computing each stage
  from its own dump. When the prepare path rewrites the request (replayed
  side-effect tool-call dedupe under `previous_response_id`) the caller's dump
  is discarded and recomputed from the rewritten request, so the forwarded
  frame never carries un-deduped input. Callers that do not hold a dump keep
  the default single-argument form.
- **Early-exit serialization.** Because the estimate is capped at 8192 bytes,
  the estimator returns the cap as soon as it is proven: an `instructions`
  string of 8192+ characters alone suffices (a JSON string literal is never
  shorter than its character count), otherwise the payload is streamed through
  the same `sort_keys`/`ensure_ascii=False` encoder and stopped once 8192 bytes
  have been produced. Sub-cap payloads still yield the exact serialized length.
  The opaque-context checks (`previous_response_id`, `conversation`, file or
  image references) run before either shortcut, so the conservative `None`
  budget is unchanged.

Edge: a lone surrogate (`"\ud800"`) anywhere in the payload used to raise
`UnicodeEncodeError` (HTTP 500) from the full dump. It now raises only when it
sits in a chunk that is actually UTF-8 encoded, i.e. within the first ~8 KiB of
serialized output and not inside a string literal that the length shortcuts
(`instructions` >= 8192 chars, or a single chunk that alone covers the
remaining budget) prove the cap without encoding. Surrogates skipped that way
yield the 8192 cap like any other large payload.

## Compact cleanup when persistence fails

Compact keeps shielded settlement and immediate fail-safe release, including existing bounded SQLite contention retries. If both fail, no extra detached retry is retained: the durable reservation stays counted until existing stale reclamation can release it. The scheduler runs hourly with a six-hour idle cutoff and a 24-hour hard age ceiling. Quota can remain reserved for hours after a storage outage; the response remains `usage_settlement_failed`, release is unconfirmed and account-health writes remain suppressed.

For example, repeated compact requests that each encounter two failed cleanup writes leave accounted reservations, not an unbounded collection of sleeping retry tasks. The process drain observer reports registered process work, not unresolved durable rows or historical write success.

## Pool-relative limits

A pool share divides a calibrated token or cost budget across a key's devices. For example, 50% of two 1,000-token accounts allows 1,000 tokens. An account-wide reserve would also restrict unrelated keys. Sampling changes in provider quota cannot reliably attribute concurrent usage, so the operator supplies per-plan weights in the same units as the existing limit. Count temporarily exhausted accounts until they leave the pool to avoid charging their consumption twice. A plan without a weight contributes nothing.

The policy shares existing reservation and reset semantics. In-flight requests may settle above estimates. Only the fixed ceiling is enforced by older workers. Upgrade the whole fleet before enabling the policy. Each key remains an independent budget and key administrators retain control.
