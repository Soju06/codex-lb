## 1. Record the refusal

- [x] 1.1 Reproduce on an unchanged tree: a verified stale-anchor replay whose
      retry-circuit generation claim misses is refused as 503
      `upstream_request_timeout` without `local_pre_dispatch_refusal`.
- [x] 1.2 Set `local_pre_dispatch_refusal=True` on that raise, leaving the
      status, code, message, and `Retry-After` unchanged.

## 2. Coverage

- [x] 2.1 Unit regression: the refusal carries the flag, nothing is sent
      upstream, and the request is not enqueued.
- [x] 2.2 Pass the bridge, owner-forwarding, and proxy-utils suites, ruff, and
      strict OpenSpec validation of this change.
