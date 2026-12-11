# Verification

The original client investigation used Codex 0.159.0; it is not an
installed-client result for the follow-up below.

## Focused Linux follow-up

Tested parent `6288e5b45e448015e4cdcff30a1a7cd002bca944` with the discovery-flag
assertion from this change (test file Git blob
`9c6c43802594a1eea627ee5c97fe8eefa76cf456`). Pytest selected six cases:
**5 passed, 1 skipped**. The portable config fixture and four routing cases
passed. Installed-Codex E2E skipped despite opt-in because the harness requires
macOS `sandbox-exec`; this run did not verify installed-client behavior.

```bash
CODEX_LB_RUN_CODEX_PROFILE_E2E=1 .venv/bin/python -m pytest -q -rs \
  tests/e2e/test_codex_daybreak_profile.py \
  tests/integration/test_proxy_websocket_responses.py::test_codex_provider_profiles_route_before_first_account_attempt
```


## Original client investigation

The original investigation adapted the shipped example in an isolated
app-server with an API-key environment setting and a different origin. The
record does not identify the selected provider or preserve its exact TOML, so
it does not verify the shipped provider tables unchanged. After
`initialize` and in-memory authentication, `model/list` returned
`gpt-6.1-sol` with `hidden: false`. No inference request was submitted.
The temporary process exited successfully and its home was removed.

The negative controls from the investigation omitted Sol without discovery
settings and with only the discovery feature enabled. Adding the explicit
catalog URL made it visible through the same client binary and provider.

## Original OpenSpec validation

The change delta passes strict validation and is synced to the main spec.
Repository-wide `openspec validate --specs --strict` reports 50 passing and
17 failing specs. The unchanged baseline has the same 17 failures; the owning
`model-catalog-compat` spec has the same three missing-SHALL/MUST errors at
`requirements.6.text`, `requirements.22.text`, and `requirements.28.text`.
The baseline and candidate owner validation reports are identical.

Those pre-existing spec errors are outside this configuration change. Full
local CI was not run; verification was limited to the affected config
consumers, documentation, and specification delta.
