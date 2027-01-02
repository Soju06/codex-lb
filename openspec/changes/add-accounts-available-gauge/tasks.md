## 1. Gauge

- [x] 1.1 Declare `codex_lb_accounts_available` in `app/core/metrics/prometheus.py`, with `livemostrecent` in multiprocess mode.
- [x] 1.2 Add `account_is_routing_eligible()` to `app/modules/proxy/account_eligibility.py`.

## 2. Periodic update

- [x] 2.1 Add `AccountPoolMetricsScheduler` and start and stop it in the app lifespan.
- [x] 2.2 Register the builder in the background-loop test harness.

## 3. Tests and docs

- [x] 3.1 `tests/unit/test_account_pool_metrics.py`: eligibility rules, empty pool, load-balancer limit writes, token expiry, failed update, disabled metrics, and a scrape of the metrics ASGI app.
- [x] 3.2 `docs/metrics.md` with the definition, the exclusions and example alerts.

## 4. Validation

- [x] 4.1 `make lint`, `uv run ty check`, related tests, strict OpenSpec validation and the strict docs build.
- [x] 4.2 Scrape `/metrics` on a running instance with an empty pool, a populated pool, after limit writes and after token expiry.
