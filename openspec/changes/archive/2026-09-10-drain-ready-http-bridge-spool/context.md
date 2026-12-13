An eligible queue needs no new event to trigger its next bounded pass. The [backlog regression](verification.md#regression-proof) uses a 60-second flush interval and observes all queued batches draining without waiting for it.

PR #1997 changes terminal persistence timeout and cleanup. This change affects the independent background loop and starts from current main. The integration candidate 971322208 and live source 1a58a006 contain the same sleeping loop, with separately owned terminal/scheduler changes around it.
