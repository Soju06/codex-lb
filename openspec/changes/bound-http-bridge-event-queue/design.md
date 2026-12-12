## Live Responses delivery

Each HTTP bridge request has a retained live-event cap of twice the existing
16 MiB upstream frame limit. All live queues share the existing 256 MiB payload
budget. Completed transcript replay uses its separate durable spool and finite
startup buffer. These are implementation limits. Request admission still counts
requests rather than payload bytes.

The shared upstream reader never waits for a consumer to free live capacity.
Accepted events reserve their UTF-8 byte length until consumed or explicitly
discarded. Overflow revokes only the affected queue. Its consumer can drain
the retained prefix, one explicit failure, and EOS. The existing out-of-band
terminal path preserves ordering and also handles an actual request deadline.
Durable persistence, upstream settlement, request logging, and lifecycle
ownership continue independently of downstream delivery.

Native WebSocket transport follows the ordinary route selection. Bridge
consumers can stall without holding the shared reader in a queue capacity wait.
The reader can still await work unrelated to downstream queue capacity,
including existing persistence and lifecycle operations.
