# Design

## Context

The affected Chat Completions request took the raw upstream HTTP stream path. Its failure was already classified as non-retryable and surfaced unchanged. The account-health handler then treated the rejected input as a transient account failure.

## Goals / Non-Goals

Recognize the explicit request-validation failure only at the account-health decision. Do not change the retry/failover policy, error rendering, bridge recovery, or client configuration.

## Decisions

Reuse the account-neutral skip and its existing log. Carry the raw error code and parsed parameter into the health decision instead of re-parsing the public response or relying on the error code alone. The observed downstream rejections carry the exact parameter. Do not infer the rejected field from a message or treat missing and malformed parameters as matches.

## Risks / Trade-offs

A broad `unsupported_value` exemption would mask unrelated failures; require the upstream HTTP status and the exact structured parameter, without a message heuristic.
