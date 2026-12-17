## Why

The HTTP bridge can mistake a batch of pending tool outputs for a complete
conversation and release the previous-response anchor. Normalizing a string
into a user message can also move it across the full-resend threshold.

## What Changes

- Treat pending-tool-output-only input as a continuation.
- Apply the same text-length threshold before and after string normalization.
- Keep these rules in the existing HTTP bridge classifier.

## Capabilities

### Modified Capabilities

- `responses-api-compat`: HTTP bridge continuation classification preserves
  the response anchor for pending tool outputs.
