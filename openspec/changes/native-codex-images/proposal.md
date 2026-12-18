## Why
Codex sends native Images JSON. Translating through a text host breaks eligible subscriptions when that host retires.

## What Changes
Forward non-streaming GPT Image 2 requests via the existing authenticated Codex transport. Leave public OpenAI routes untouched.

## Capabilities
### Modified Capabilities
- `images-api-compat`: route by protocol, not a new operator setting.

## Impact
Codex image requests only. No configuration or database changes.
