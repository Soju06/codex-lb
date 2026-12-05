# Automatic Daybreak routing

Compact budget exhaustion after local waits already reached upstream health
handling before this feature. The new grant read adds another such wait.
Compact budget refusals now use the existing local pre-dispatch flag, preserving
the downstream timeout while preventing an account-health penalty. For example,
a valid grant read that consumes the final request budget sends no upstream
request and settles the key reservation without marking the account unhealthy.

Publication validation passed 187 HTTP/compact tests. The full local CI run was
interrupted during the broader backend unit suite; it is not a passing full-CI
result. Current-head cloud CI and review remain required before merge.

Rationale, conversation boundaries and upgrade behavior are recorded in the
[canonical routing context](../../specs/responses-api-compat/context.md#automatic-daybreak-routing).

The contributor configuration and generated README credit are required by the
existing `Contributors attribution` CI job, which checks the PR author and
commit authors as well as merged contributors. Compact trailing-slash aliases
implement the equivalent-path recognition required by this change's Responses
compatibility specification. Both alias forms have native and legacy Daybreak
account-selection coverage in `test_native_daybreak_http.py`.

The Create API key screenshots use synthetic dashboard fixtures, built assets,
and the default unchecked toggle. Before is upstream main `72630bbf`.

| Before | After |
| --- | --- |
| ![Before](screenshots/before.png) | ![After](screenshots/after.png) |
