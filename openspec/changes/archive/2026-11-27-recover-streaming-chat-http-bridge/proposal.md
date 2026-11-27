## Why

Streaming subscription Chat shares the HTTP Responses bridge with other surfaces. Its generic pre-created recovery has a one-replay limit and excludes Lite; a failed replacement can surface as a broken stream rather than state why it stopped. Existing lifetime-limit handling retires the socket but does not recover the in-flight Chat request on the proof-gated before-send exception. Existing account-proxy failover and unkeyed raw fallback are separate from same-request WebSocket reconnect.

## What Changes

- Reuse the request-local exclusion and evidence principles of [walk-account-pool-before-surfacing-429](../../walk-account-pool-before-surfacing-429/proposal.md), without implementing its broader transport changes or marking its tasks done.
- Add an account walk for proven pre-acceptance account quota rejection and a separate pre-send reconnect budget for local transient dial failure or fenced socket expiry.
- Add a narrow Lite exception for explicit quota rejection; revalidate representation for the selected owner. Preserve the no-replay rule for ambiguous sends.
- Retain one Chat stream, one reservation, dispatch-recovery v1 semantics, and established ownership and cleanup paths.

## Impact

Only streaming subscription Chat Completions on a local HTTP bridge (including trailing-slash and Lite). External model sources, non-streaming Chat, Responses, direct WebSocket, compact, and forwarded bridge traffic are outside this change. No new settings, data changes or client features.

## Design notes

Use the existing request deadline, a 64-account runaway fence (above the design reference fleet of 28), a monotone quota-rejection set, and a separate allowance of three reconnects with short delays of 100/200/400 ms bounded by deadline. Reuse the selector's eligibility and quota proof: combine proven request-local rejects with authoritative active quota evidence for the same legal candidates. Preserve policy, and distinguish quota rejects from temporary capacity, transient exclusions, and unknown candidates. A replacement connection is not another account attempt until a model send is authorized. Commit to the send fence immediately before send; a connect error at the transport-open site or the typed unsent expiry signal is not interchangeable with any 502 or lifetime terminal.
