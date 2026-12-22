## Why

An HTTP bridge follow-up can carry plaintext client tool calls and outputs together with upstream encrypted call metadata. When the continuity owner's quota is exhausted, this metadata can block an otherwise portable full conversation resend.

## What Changes

- Project away the encrypted copy of supported client tool calls with complete plaintext fields, then apply the existing ownership, continuity, and paired-output checks.
- Keep unrecoverable history on the existing fail-closed path and explain recovery options when a verified full resend cannot move.

## Capabilities

### Modified Capabilities

- `responses-api-compat`: Extend verified HTTP bridge full-resend projection for paired plaintext tool calls.

## Impact

HTTP Responses bridge replay validation, tests, and routing guidance.
