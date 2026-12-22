## Context

The limit warm-up sender calls `stream_responses` with an explicit header block. That block sets `x-codex-lb-limit-warmup: 1` and a custom User-Agent. The downstream upstream header builder normalizes non-native requests to the canonical `codex_cli_rs` fingerprint, replacing the User-Agent, but it does not drop `x-codex-lb-limit-warmup` because the header is not an internal proxy header. The sender also prefixes its generated `x-request-id` with `limit-warmup-` and passes the configured prompt verbatim.

Warm-up provenance is already persisted locally through the request-log `source` and `request_kind` fields, so the outbound marker is redundant.

## Goals / Non-Goals

**Goals:**

- Remove warm-up-specific identifying markers from outbound upstream requests.
- Allow operators to vary warm-up prompts without adding a new setting, schema column, or dashboard control.
- Preserve existing single-prompt configurations and local request-log classification.

**Non-Goals:**

- Changing warm-up eligibility, scheduling, deduplication, or accounting behavior.
- Reworking the global outbound transport or fingerprint policy from issue #1208.
- Adding virtualization, model selection, or prompt-scheduling features.

## Decisions

### Rely on existing header normalization

Remove the `x-codex-lb-limit-warmup` header and `user-agent` override from the warm-up sender's header block. The existing `_build_upstream_headers` path supplies the canonical Codex client fingerprint for a non-native request. The sender keeps a plain generated `x-request-id` without a warm-up-specific prefix. No new header filter entry is needed because the marker is never constructed.

### Encode prompt choices in the existing setting behind an explicit prefix

Require `limit_warmup_prompt` to begin with `choices:` before interpreting it as a choice list. Parse the prefixed value into trimmed non-empty choices split on `|` or line breaks; select one at random per attempt when multiple exist, use a single choice after trimming, and fall back to `Say OK.` for an empty prefixed list. Values that do not begin with `choices:`—including legacy values with pipes, line breaks, or leading whitespace before `choices:`—are sent verbatim as one prompt. Dashboard saves preserve leading spaces and validate the prompt's raw length rather than trimming them; the single-line dashboard field cannot carry newline separators, so newline-separated choices are edited through the settings API. This preserves the existing API schema and 512-character bound, requires no migration, and works with the existing single-line dashboard input.

### Keep local provenance in request logs

The request-log writer continues to record `source = limit_warmup` and `request_kind = warmup`; only the outbound fingerprint changes.
