## ADDED Requirements

### Requirement: Session-anchored prefix trimming strips only recorded completed outputs

When HTTP bridge or WebSocket session continuity injects `previous_response_id` and trims a verified prefix, it MUST strip only leading items matching that response's recorded completed outputs without emptying `input`, splitting `tool_search` pairs, or altering stored retry counts. It MUST NOT run heuristic `id` trimming on unmatched trailing items or suffixes without recorded outputs.

#### Scenario: Recorded completed outputs trim replayed items and preserve trailing new tool calls

- **WHEN** a session-anchored HTTP bridge or WebSocket follow-up matches the stored input prefix and its suffix begins with outputs completed by the anchored response followed by a new `id`-bearing tool call and output
- **THEN** the service strips only the matching completed output items before interrupted-output injection and forwards the new tool call and output unchanged

#### Scenario: Unmatched synthetic assistant messages, unproven suffixes, and empty-only suffixes are preserved

- **WHEN** the post-prefix suffix begins with an unmatched synthetic assistant message, reattaches through durable state without recorded in-memory completed outputs, or consists solely of completed outputs that would trim `input` to empty
- **THEN** the service preserves the unmatched synthetic message, unproven suffix items, or non-empty input unchanged

#### Scenario: Normalized assistant content matches id-less replay without empty annotations

- **WHEN** an upstream assistant message `output_text` part is recorded with `"annotations": []` and the client replays the id-less assistant message after request normalization strips empty annotations
- **THEN** the recorded content fingerprint matches the normalized replay item and strips it as a completed output
