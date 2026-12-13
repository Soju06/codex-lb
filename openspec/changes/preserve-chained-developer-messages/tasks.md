## 1. Implementation

- [x] 1.1 Update `_normalize_responses_input_instructions_with_positions` in
  `app/core/openai/requests.py` so `developer` input messages stay in `input` in
  their original position while defaulting missing or `null` top-level
  `instructions` to `""`.
- [x] 1.2 Keep `system` instruction-message hoisting, JSON-mode `json` mention
  preservation, `additional_tools` Lite bypass, and non-message directive
  preservation intact.

## 2. Regression coverage

- [x] 2.1 Add unit tests verifying `developer` input messages stay in `input`
  for `ResponsesRequest` and `ResponsesCompactRequest` (with/without
  `instructions` and `previous_response_id`) while still sanitizing interleaved
  fields and tracking `system` hoist positions.
- [x] 2.2 Add integration tests reproducing issue #2563 across WebSocket prewarm +
  chained turn with `developer` messages + tool-output follow-up, non-Lite
  prewarm chains, and HTTP `previous_response_id` chains.
- [x] 2.3 Align unit, golden-corpus, and bridge-forwarding tests whose assertions
  previously depended on `developer` message hoisting.

## 3. Validation

- [x] 3.1 Run `make lint`, `make typecheck`, simplicity/contributor checks, and
  affected unit + integration pytest suites.
- [x] 3.2 Validate this OpenSpec change strictly (`openspec validate --type change --strict`).
