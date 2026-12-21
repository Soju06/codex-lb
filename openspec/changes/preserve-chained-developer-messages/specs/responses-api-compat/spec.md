## MODIFIED Requirements

### Requirement: Non-message system and developer input items are preserved

When normalizing Responses or compact request `input`, the service MUST keep `developer`-role input messages in `input` in their original position (still subject to message input sanitization) rather than hoisting them into top-level `instructions`, and MUST only hoist `system`-role instruction messages whose `type` is omitted or `"message"` into the top-level `instructions` field (unless retained in `input` as `developer` for JSON mode). Any `system`/`developer`-role input item carrying any other `type` value, including item types the service does not model, MUST be forwarded upstream unchanged and in its original input position. This preservation MUST hold both when the request is validated and when the request is serialized for upstream delivery, and it exempts non-message directive items from input sanitization: keys such as `reasoning_content`, `reasoning_details`, `tool_calls`, and `function_call` MUST NOT be stripped from a preserved non-message item. When compact requests exceed the upstream input budget and the service trims the input middle, preserved non-message `system`/`developer` items MUST be treated as trim anchors and retained in the trimmed payload rather than replaced by the trim marker. When a `developer` message or non-message `system`/`developer` item is preserved and the request carries no top-level `instructions` and no hoistable `system` instruction messages, the service MUST default `instructions` to the empty string so the request still validates and forwards. Requests whose input contains an `additional_tools` item remain governed by the Responses Lite rule that leaves the entire input array and top-level `instructions` unchanged.

#### Scenario: unknown non-message developer input item survives normalization

- **WHEN** a Responses or compact request `input` contains a typed, non-message item such as `{"type": "future_directive", "role": "developer", ...}` alongside `developer` instruction messages, `system` instruction messages, and `user` messages
- **THEN** the `system` instruction messages are hoisted into `instructions`
- **AND** the `developer` instruction messages and `future_directive` item remain in `input` in their original positions
- **AND** the upstream-serialized payload retains the `future_directive` item unchanged

#### Scenario: preserved directive keeps reasoning and tool-call keys

- **WHEN** a Responses or compact request `input` contains a typed, non-message `system`/`developer` item carrying keys the interleaved reasoning sanitizer strips from message items (such as `reasoning_content`, `reasoning_details`, `tool_calls`, or `function_call`)
- **THEN** the item is retained byte-identical after validation
- **AND** the upstream-serialized payload retains the item byte-identical

#### Scenario: directive-only request without instructions still validates

- **WHEN** a Responses or compact request omits top-level `instructions` and its `input` contains only a typed, non-message `system`/`developer` item (such as `{"type": "future_directive", "role": "developer", ...}`) alongside user messages
- **THEN** the request validates with `instructions` defaulted to `""`
- **AND** the directive item remains in `input` unchanged, including in the upstream-serialized payload

#### Scenario: preserved directive survives compact input trimming

- **WHEN** a compact request is large enough to trigger upstream input trimming and its input middle contains a typed, non-message `system`/`developer` item such as `{"type": "future_directive", "role": "developer", ...}`
- **THEN** the trimmed upstream payload retains the item unchanged
- **AND** the item is not replaced by the trim marker

#### Scenario: typeless system messages keep hoisting behavior

- **WHEN** an OpenAI-compatible client sends `input` containing `{"role": "system", "content": "sys"}` without a `type` field
- **THEN** that item is hoisted into `instructions` as before

#### Scenario: developer input messages remain in input across chained requests

- **WHEN** a Responses or compact request `input` contains a `developer` message (with or without `additional_tools`, with or without `previous_response_id`, and with or without top-level `instructions`)
- **THEN** the `developer` message remains in `input` in its original position and is not hoisted into `instructions`
- **AND** top-level `instructions` remains unchanged if provided or defaults to `""` if omitted or `null`
