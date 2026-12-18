# Design

## Context

See `proposal.md` for motivation and `specs/responses-api-compat/spec.md` for the normative contract. HTTP bridge retries have separate raw client history and upstream payload representations; durable recovery lookup/write and session state must use the same raw-input identity, while proxy-injected anchors and response-owned tool-search IDs must not leak into a fresh retry body.

## Goals / Non-Goals

**Goals:** Keep recovery journal identity, input-prefix proof, and next-turn continuity bound to the original client history across both transports and both anchor sources. Preserve fail-closed ordering and completion checks before trimming.

**Non-Goals:** Change account selection, durable schema, WebSocket framing, or tool-search ownership/allowlists.

## Decisions

- Construct one canonical HTTP recovery fingerprint from the anchor-free client request, retaining original input IDs. Reuse it for both recovery-attempt lookup and dispatch recording. This avoids hashing a sanitized retry body and losing the client identity.
- For a proxy-injected durable anchor, use the validated durable row's stored input count and fingerprint for prefix trimming when both are present; use session metadata otherwise. Keep count and fingerprint from the same source. This supports reattached sessions whose in-memory context is absent without weakening raw-prefix proof.
- Build a fresh retry body from the raw full resend, remove the proxy anchor, and strip response-owned tool-search IDs only from the outbound projection. Preserve the unprojected client count and fingerprint for subsequent turns.
- Validate tool-search call/output order across the entire input before trimming, shared by HTTP bridge and WebSocket paths. Explicit non-string status is not a completion marker; omitted status retains its existing compatibility behavior.
- Reuse the WebSocket's already-computed original-history fingerprint; compute lazily only when no original fingerprint exists.

## Risks / Trade-offs

- [Risk] Durable metadata could be stale or incomplete → trim only when its positive count and fingerprint are available and the raw prefix matches; otherwise preserve/fail closed.
- [Risk] Sanitization can diverge from identity used for recovery → maintain separate raw fingerprint and outbound body, and assert lookup/write key equality and next-turn original-ID continuity in regressions.

## Migration Plan

No schema or migration change. Apply the code and regression tests together; rollback is a normal commit revert if validation fails.
