## Why

Limit warm-up currently marks its synthetic upstream requests with a dedicated `x-codex-lb-limit-warmup` header, a warm-up-specific User-Agent override and request-ID prefix, and a single fixed prompt. Existing upstream fingerprint normalization replaces the User-Agent but leaves the custom header in place, so warm-up traffic remains trivially distinguishable from normal Codex traffic. Operators can configure the prompt, but the default behavior sends the same text on every attempt.

## What Changes

- Stop attaching the warm-up-specific upstream header, User-Agent override, and request-ID prefix while preserving local warm-up provenance in request logs.
- Reuse the existing `limit_warmup_prompt` setting as a list of prompt choices when the value begins with `choices:` and separates choices with `|` or newlines. Trim entries, ignore blanks, choose randomly per attempt when multiple choices exist, keep a single choice after trimming, and fall back to `Say OK.` when no non-empty choice remains. Values that do not begin with `choices:` remain verbatim single prompts for backward compatibility.
- Add regression coverage for generated request headers, request-ID shape, prompt parsing/selection, and warm-up request-log classification.
- Document prompt choices in `docs/routing.md` and update the `usage-refresh-policy` capability spec.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `usage-refresh-policy`: Limit warm-up requests avoid identifying markers and rotate configured prompt choices.

## Impact

Backend limit warm-up service, unit tests, and docs. No database migration, new setting, API field, dashboard control, or dependency change.
