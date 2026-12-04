## REMOVED Requirements

### Requirement: Responses input images bypass the HTTP bridge

**Reason**: The proposed eligibility rule replaces the blanket bypass and retains exclusions for unsafe image shapes.
**Migration**: Apply the “Responses input image bridge eligibility” requirement for Responses routing. Compact routing stays unchanged.

## ADDED Requirements

### Requirement: Responses input image bridge eligibility

On the public and backend Responses routes, otherwise eligible requests with inline `data:` images within the WebSocket budget MUST retain their normal bridge affinity and send the original image content. The bridge MUST settle or retire failed and cancelled image turns so later requests can complete safely.

#### Scenario: Route variants retain their collection and streaming policy

- **WHEN** the client sends a collected or streamed image request to `/v1/responses` or `/backend-api/codex/responses`, with or without a trailing slash
- **THEN** the image alone does not alter the route's ordinary eligibility
- **AND** the backend route with explicit `stream: false` keeps its non-bridge collection path
- **AND** compact routes retain their existing transport and validation behavior

#### Scenario: Existing controls and validation take precedence

- **WHEN** a request refers to an unsupported uploaded image
- **THEN** validation rejects it before bridge dispatch
- **WHEN** an explicit HTTP control, disabled bridge, outage fallback or gateway safe mode excludes the request
- **THEN** the existing fallback applies and a later eligible request can still use the bridge

#### Scenario: Inline image retained across later text turns

- **GIVEN** a text request has warmed an eligible bridge session
- **WHEN** the same affinity sends an inline-image turn and then a text turn retaining that image in history
- **THEN** all three requests use the same physical upstream WebSocket session
- **AND** both image-bearing upstream payloads preserve the image bytes

#### Scenario: Nested inline image remains eligible

- **GIVEN** an otherwise bridge-eligible below-budget request
- **WHEN** an inline `data:` image appears in a top-level input item, nested message content or tool output content
- **THEN** the ordinary bridge carries that image unchanged

#### Scenario: Unsafe image shapes remain excluded

- **WHEN** an image request contains an external HTTP(S) URL anywhere in input or exceeds the WebSocket payload budget
- **THEN** the service bypasses the bridge and selects upstream HTTP
- **AND** an image-generation request still bypasses the bridge

#### Scenario: Invalid image rejected before acknowledgement

- **GIVEN** an image turn is pending on a reusable bridge session
- **WHEN** upstream sends a terminal invalid-image error before `response.created`
- **THEN** the request promptly returns the existing client-facing error
- **AND** its slot, gate and API-key reservation are settled
- **AND** a later eligible text request can complete

#### Scenario: Silent image upstream is not replayed

- **GIVEN** an inline-image request has been sent on a reusable bridge session
- **WHEN** no response-lifecycle event arrives before the existing acknowledgement deadline
- **THEN** the client receives an upstream timeout without resending the image or classifying the silence as an invalid-image error
- **AND** the session is retired and its slot, gate and reservation are settled
- **AND** a later eligible text request can complete on a fresh session

#### Scenario: Cancellation isolates ambiguous image work

- **GIVEN** an image request has been sent upstream but has not completed
- **WHEN** the downstream request is cancelled
- **THEN** its slot, gate and reservation are released and the ambiguous session is retired
- **AND** a later eligible request completes on a fresh session without receiving the cancelled turn's events
