## Why

An OpenAI Chat client should be able to tune recovery without submitting the same HTTP request again. CLB already has the local send fence and owner-aware reconnect lifecycle. The client supplies a preference; the gateway remains the only owner of reconnect decisions.

## What Changes

- Add a versioned, strict request header for the existing streaming Chat bridge reconnect budget. Retain the old behavior when absent.
- Authorize a configurable reconnect only before dispatch and downstream output, with local transport provenance and the original deadline. Preserve the separate existing quota and account-ownership contracts.
- Keep legacy dispatch-evidence opt-in independent. No new settings, data migrations, or client/provider routes.

## Scope

Local subscription streaming Chat (including Lite and the existing slash alias). Raw upstream HTTP, forwarded bridge, external sources and non-Chat paths are unchanged. Implementation and real loopback fault verification are isolated; no live traffic or deployment.
