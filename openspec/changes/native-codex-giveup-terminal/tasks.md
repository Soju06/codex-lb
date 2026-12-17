## 1. Native terminal carrier

- [x] 1.2 Preserve the synthetic transport marker through retry exhaustion for
  native streams that already committed a response.
- [x] 1.3 Render one public `response.failed` only for confirmed retry-layer
  give-up; preserve the native abort for unconfirmed transport exceptions.
- [x] 1.4 Keep local pre-dispatch refusals, unmarked raw EOF, non-native shaping,
  and internal account-health/request-log error codes unchanged.

## 2. Regression coverage

- [x] 2.1 Cover marked transport and incomplete-terminal conversion.
- [x] 2.2 Cover pre-frame EOF and raised failures through the public stream.
- [x] 2.3 Cover the native retry-layer committed-stream path and assert the
  original internal marker/code before public normalization.
- [x] 2.4 Cover local refusal and non-give-up negative controls.
- [x] 2.5 Keep the existing lease-release regression on the new terminal path.

## 3. Validation

- [x] 3.1 Run focused native-stream regressions.
- [x] 3.2 Run `tests/unit/test_proxy_utils.py`.
- [x] 3.3 Run Responses contract, bridge, streaming-retry, timeout-hardening,
  and transient-retry suites.
- [ ] 3.4 Run current-head CI after publication.
- [x] 3.5 Run strict OpenSpec validation and validate all canonical specs.
