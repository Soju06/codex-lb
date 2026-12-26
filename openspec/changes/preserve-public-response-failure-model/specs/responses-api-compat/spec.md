## ADDED Requirements

### Requirement: Public Responses failure envelopes carry model metadata
Public Responses failure envelopes with a missing model MUST include the known effective request model, or the model already observed for that response. They MUST NOT replace a reported upstream model, change the terminal error to success, or initiate a replay.

#### Scenario: Truncated public stream before response creation provides model metadata
- **GIVEN** an effective request model is known
- **WHEN** the public stream ends before a response envelope or a contract violation is observed, without forwarding unparseable SSE data
- **THEN** the synthetic created and failed response events MUST include that model
- **AND** the failed event MUST retain the truncation error

#### Scenario: Existing response model takes precedence
- **GIVEN** upstream supplies a non-empty model in an original response envelope, regardless of event type
- **WHEN** a public failure envelope is normalized
- **THEN** the reported model MUST be preserved
- **AND** a later synthetic failure MUST use the observed model if its own model is absent

#### Scenario: Unparseable source data is passed through
- **GIVEN** a public source-routed stream forwards unparseable SSE data
- **WHEN** the stream ends without an interpretable terminal event
- **THEN** the normalizer MUST NOT synthesize a terminal failure solely because the stream ended

#### Scenario: Native Codex failure is unaffected
- **GIVEN** the public Responses compatibility contract is disabled
- **WHEN** a native stream fails
- **THEN** the native failure event MUST NOT gain public-only model metadata
