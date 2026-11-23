# Local rollout notes

## Round 2 — direct-only approach did not cover DSH

The live DSH Chat route uses the HTTP session bridge under the existing smart policy. A non-null bridge queue wait (including zero) was present on all 250 recent gpt-6.2-sol DSH samples and the eight real canary requests (request log IDs 14886, 14889, 14890, 14892–14896). A null bridge_stage is not evidence of direct egress. Both canary arms returned the expected content and zero cached input on the same Team account. The directory showed exact model and plan support for that account, but the direct-only patch did not convert either arm on this transport. The prior patch was restored, and DSH opt-in was left disabled.

## Follow-up to verify before cutover

- Route the original standard Chat representation through unchanged transport policy, capacity, affinity, and ordinary account selection. Do not classify rate-limited accounts as permanently excluded. Test the real smart bridge path with a prompt cache key and with historical tool results, including same-socket reuse.
- Start with full-input, soft-affinity local bridge requests without client/proxy anchors or recovery. Prove exact selected account and plan at the final owner (including after pre-send reconnect). If proof is missing, send the ordinary representation to that same owner; do not reject or reselect solely for Lite.
- Audit semantic input fingerprints, final-size checks, and operation/recovery ledger effects before selecting any wire rewrite seam. No changed representation may be used as an alternate send after ambiguous dispatch. Forwarded, anchored, and recovery-sensitive requests should remain standard unless evidence and state can be preserved end to end.
- Add a privacy-preserving way to verify the actual canary response.create representation. Conversation archive is disabled; archive correlation IDs do not prove payload availability. Verify outbound mode plus same-account/transport warm cache before applying the desktop profile header or claiming success.
