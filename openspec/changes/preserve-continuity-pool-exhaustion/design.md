## Context

A response belongs to one account. Its owner can be the only safe dispatch
target even though other accounts are eligible for fresh work.

## Decisions

Use the same request-scoped state and usage windows as ordinary selection.
Require evidence for the owner as well as the eligible pool. Keep peer states
out of dispatch, sticky mutations and lease acquisition. Reuse the existing
usage-limit envelope so only exhausted windows contribute a reset time.
Weekly-first filtering can hide a pinned owner before selection. Retain the
eligible snapshot when each account has a known full short window or an
unfunded full weekly window. Credits cover only the long window. An existing
hard mapping must survive the refusal. On WebSocket reuse, keep the same quota
metadata in the turn's terminal event. During bridge cleanup, attach the error
to the reconnecting turn before settling the queue.

Preserve the ownership rules for accepted replays and file-bound work. An
unavailable owner, a local cap or a retry hint alone cannot establish quota
exhaustion.

## Verification

Exercise native and public Responses requests, bridge reconnect and direct
WebSocket selection. Check healthy peers, missing usage evidence, non-quota
owner failures and lease cleanup.
