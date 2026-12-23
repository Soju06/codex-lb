# responses-api-compat delta

## MODIFIED Requirements

### Requirement: Oversized response.create payloads are slimmed or rejected fail-fast before upstream send

When the service prepares a Responses `response.create` request for the upstream websocket, it MUST measure the serialized outbound request size before sending it upstream. If the payload exceeds the upstream websocket budget, the service MUST first attempt to slim only the historical portion of `input` that precedes the most recent user turn: historical inline images MUST be replaced with textual omission notices, historical inline `input_audio` items/parts (`data:audio/` URLs, non-empty `input_audio.data`, or non-empty raw `data`) MUST be replaced with textual audio omission notices, historical inline `input_file` items/parts whose UTF-8 `file_data` exceeds 64 KiB MUST be replaced with textual file omission notices (leaving remote audio URLs, `file_id` references, and inline files up to 64 KiB intact), and oversized historical tool outputs (including string outputs containing `"data:image/"` or `"data:audio/"`) MUST be replaced with textual omission notices that preserve the item in sequence. Historical slimming MUST cover tool-call output items of every supported type — `function_call_output`, `custom_tool_call_output`, and `apply_patch_call_output` — including inline media nested inside list- or mapping-valued `output` content parts, which MUST be replaced with the corresponding omission notice while non-media parts, item order, `call_id`, and `status` fields are preserved. If Pass 1 leaves the request over budget, the service MAY run a Pass 2 fallback strictly when the request is unanchored (no non-empty `previous_response_id`), contains at least one `role == "user"` item in `input`, and has more than 4 items in the recent suffix: Pass 2 MUST slim only eligible older tool-call outputs in `recent[:-4]` (with media slimming disabled) while preserving the final 4 items, current-turn user media attachments, and namespaced `collaboration` / `multi_agent_v1` agent-control outputs (paired across the full input list before namespace stripping). Anchored incremental deltas (`previous_response_id` set) and output-only batches (no `role == "user"` item) MUST NOT enter Pass 2. If the request still exceeds budget after eligible slimming, the service MUST fail locally with status `400` — not `413` — carrying `error.code = "payload_too_large"`, `error.type = "invalid_request_error"`, and `error.param = "input"`, because the official Codex client treats `400` as a non-retryable invalid-request error surfaced immediately while `413` triggers five full-payload retries followed by a sticky session-wide websocket-to-HTTP transport downgrade.

#### Scenario: Historical inline artifacts are slimmed and the latest user turn is preserved
- **WHEN** a Responses request exceeds the upstream websocket budget because historical inline images, inline audio, inline files over 64 KiB, or historical oversized tool outputs dominate the serialized `input`
- **AND** replacing those historical artifacts with omission notices reduces the serialized request below budget
- **THEN** the service forwards the slimmed `response.create` upstream
- **AND** it preserves the most recent user turn, remote audio URLs, `file_id` references, and inline files up to 64 KiB unchanged

#### Scenario: Unanchored long single-turn loop slims older tool outputs in Pass 2
- **WHEN** an unanchored Responses request (no `previous_response_id`, containing a `role == "user"` item, and more than 4 items in the recent suffix) still exceeds the upstream websocket budget after Pass 1
- **AND** replacing eligible older tool-call outputs in `recent[:-4]` reduces the serialized request within budget
- **THEN** the service forwards the slimmed `response.create` upstream
- **AND** it preserves the final 4 items, current-turn user media attachments, and namespaced `collaboration` / `multi_agent_v1` agent-control outputs unchanged

#### Scenario: Anchored incremental deltas and output-only batches are excluded from Pass 2
- **WHEN** an oversized `response.create` either carries a non-empty `previous_response_id` or contains no `role == "user"` item in `input`
- **AND** Pass 1 cannot reduce the payload within budget
- **THEN** Pass 2 MUST NOT slim items in the recent suffix
- **AND** the service fails locally with status `400`, `error.code = "payload_too_large"`, `error.type = "invalid_request_error"`, and `error.param = "input"`

#### Scenario: HTTP Responses route fails locally with 400 when the payload still exceeds budget
- **WHEN** an HTTP `/v1/responses` or `/backend-api/codex/responses` request still exceeds the upstream websocket budget after eligible slimming
- **THEN** the service returns HTTP `400`
- **AND** the error envelope code is `payload_too_large`
- **AND** the error envelope type is `invalid_request_error`
- **AND** the error envelope param is `input`
- **AND** the service MUST NOT allocate or reuse an upstream websocket bridge session for that request

#### Scenario: Websocket Responses route fails locally with a status-400 error event when the payload still exceeds budget
- **WHEN** a websocket `/v1/responses` or `/backend-api/codex/responses` request still exceeds the upstream websocket budget after eligible slimming
- **THEN** the service emits a websocket error event with `"type": "error"` and `"status": 400`
- **AND** the error envelope code is `payload_too_large`
- **AND** the error envelope type is `invalid_request_error`
- **AND** the error envelope param is `input`
- **AND** the service MUST NOT connect the upstream websocket for that request

#### Scenario: Inline images nested in historical tool-call outputs are slimmed
- **GIVEN** an oversized `response.create` whose historical `input` contains a `custom_tool_call_output` (or `function_call_output` / `apply_patch_call_output`) whose `output` is a list of content parts including `data:image/` inline images
- **WHEN** the size guard triggers historical slimming
- **THEN** each nested inline image part is replaced with the image omission notice part
- **AND** non-image parts, item order, `call_id`, and `status` are preserved
- **AND** the slimmed request is forwarded upstream when it fits the budget

#### Scenario: Oversized string outputs are slimmed for all tool-call output types
- **GIVEN** a historical `custom_tool_call_output` or `apply_patch_call_output` whose string `output` exceeds the oversized-tool-output threshold
- **WHEN** the size guard triggers historical slimming
- **THEN** the string output is replaced with the tool-output omission notice, matching the existing `function_call_output` behavior
