# Tasks

## 1. Upstream reasoning-effort rejection

- [x] 1.1 Add a raw HTTP `/v1/chat/completions` regression with mocked upstream responses; observe the qualifying errors fail on account health and the nonqualifying controls preserve their existing behavior.
- [x] 1.2 Use explicit upstream status and narrowly scoped error evidence to skip the account penalty, without changing retry or the response envelope; rerun the regression.
- [x] 1.3 Run the nearby routing regressions and strictly validate this change.
- [x] 1.4 Prove an error `type` of `unsupported_value` is not a substitute for the exact error `code` by running the keyed route regression before and after hardening.
