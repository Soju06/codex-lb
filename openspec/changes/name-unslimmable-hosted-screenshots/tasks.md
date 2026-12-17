## 1. Error messages

- [x] 1.1 Count hosted computer screenshots with inline image bytes in one shared helper.
- [x] 1.2 Name them in the `payload_too_large` message of both `response.create` size guards.
- [x] 1.3 Name required ones in the compact fail-closed `responses_compact_input_too_large` message.

## 2. Validation

- [x] 2.1 Compact route regression for a required hosted screenshot, with a generic-message control.
- [x] 2.2 Websocket and HTTP bridge route regressions for an oversized request that holds a hosted screenshot, with text-only controls.
- [x] 2.3 Unit coverage for the helper, the message wording and the core client's websocket size guard.
