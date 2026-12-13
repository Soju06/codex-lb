## ADDED Requirements

### Requirement: Session-anchored prefix trimming strips only recorded completed outputs

When HTTP bridge or WebSocket session continuity injects `previous_response_id` and trims a verified prefix, it MUST strip leading items matching that response's recorded completed outputs without emptying `input`, splitting `tool_search` pairs, or altering stored retry counts. When completed output records for that anchor are known, it MUST NOT run heuristic `id` trimming on unmatched trailing items.

#### Scenario: Known completed outputs trim replayed items and preserve trailing new tool calls

- **WHEN** a session-anchored HTTP bridge or WebSocket follow-up matches the stored input prefix and its suffix begins with outputs completed by the anchored response followed by a new `id`-bearing tool call and output
- **THEN** the service strips only the matching completed output items before interrupted-output injection and forwards the new tool call and output unchanged

#### Scenario: Unmatched synthetic assistant messages and empty-only suffixes are preserved

- **WHEN** the post-prefix suffix begins with an unmatched synthetic assistant message or consists solely of completed outputs that would trim `input` to empty
- **THEN** the service preserves the unmatched synthetic message or non-empty input unchanged

#### Scenario: Durable reattach without in-memory outputs falls back to heuristic tool-prefix trimming

- **WHEN** an anchored HTTP bridge follow-up reattaches through durable state onto a fresh session with no recorded in-memory completed output signatures and replays a marked tool call followed by its tool output
- **THEN** the heuristic previous-response trimmer strips the marked replayed tool-call prefix while leaving the tool output and follow-up input intact
