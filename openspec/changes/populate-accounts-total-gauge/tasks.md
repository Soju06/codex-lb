## 1. Gauge

- [x] 1.1 Add a helper in `app/modules/proxy/account_cache.py` that counts a `{account_id: status}` snapshot by status and sets `accounts_total{status}` for every `AccountStatus` value, with 0 for empty statuses, guarded by `PROMETHEUS_AVAILABLE and accounts_total is not None`.
- [x] 1.2 Call the helper at the end of `RoutingAvailabilityCache.refresh_from_db()`, after the snapshot is stored.

## 2. Tests

- [x] 2.1 `tests/unit/test_account_cache_metrics.py`: populated pool counts, empty pool zeros, a status that empties drops to 0 on the next rebuild, no-op when the client is absent, and the value read from the real Prometheus registry (skipped when the `metrics` extra is not installed).

## 3. Validation

- [x] 3.1 `uv run ruff check .`, `uv run ruff format --check .`, and the `make lint` architecture scripts.
- [x] 3.2 `npx --yes @fission-ai/openspec@1.16.0 validate populate-accounts-total-gauge --strict` and `validate --specs`.
- [x] 3.3 Scrape `/metrics` with an empty pool and a populated pool and record the samples.
