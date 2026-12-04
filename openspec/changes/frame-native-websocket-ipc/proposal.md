## Why

A native WebSocket message can fit its transport limit while its serialized IPC event exceeds the Python reader's line limit. One such event can interrupt every operation sharing the helper.

## What Changes

Bound opaque text and binary IPC events, reassemble one ordered message within the connection's receive limit, and negotiate the format before using the helper. Preserve the existing WebSocket transport limits and delivery-queue budgets.
