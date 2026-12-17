## Context

The rejected ciphertext is opaque and account-bound; codex-lb cannot repair it, only stop sending it. The client owns the history and will keep sending the same items, so recovery must persist across turns without depending on a session key that can change between instances or turns.

## Goals / Non-Goals

Goals: one transparent replay for the rejected turn; later turns of the same conversation stop failing; untouched behavior for every other error and for new ciphertext.

Non-goals: decrypting or re-encrypting reasoning, moving the conversation to another account, changing direct WebSocket or forced-HTTP transports, persisting the rejected set.

## Decisions

- Key the set by SHA-256 of the ciphertext, not by session. A ciphertext only ever appears in its own conversation, so a digest match is precise and survives session-key changes. Newly produced ciphertext never matches.
- Drop the whole `reasoning`, `compaction` or `compaction_summary` item instead of only its `encrypted_content`, because a stateless (`store=false`) reasoning item without ciphertext cannot be resolved upstream.
- Reuse `_retry_http_bridge_precreated_request` for the replay so admission, retry-circuit, ownership and settlement rules stay in one place. The original body carries ciphertext, so the existing account-bound replay rules keep the retry on the session's account.
- Strip in `_send_http_bridge_request_text_with_archive_id`, the single choke point for HTTP bridge sends, so first sends, replays and reconnect sends behave the same.
- Bound memory: 24 h TTL and at most 50,000 digests, oldest evicted first.

## Risks / Trade-offs

- The model loses the dropped reasoning/compaction state for the affected turns; visible messages and tool calls are kept. A dropped compaction item loses the summary it carried.
- The set is process-local. After a restart, or on another bridge instance, the first request fails once more and is then recovered by the replay unless staging or reconnecting the replay fails before sending, in which case the original `invalid_encrypted_content` error is returned (while the rejected digests remain recorded for later turns).
- Tests use a fake upstream websocket; they prove routing, replay and stripping, not upstream cryptographic behavior.
