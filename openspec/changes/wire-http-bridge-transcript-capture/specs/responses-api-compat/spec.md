# responses-api-compat delta

## ADDED Requirements

### Requirement: Terminal output capture is gated and fail-closed

With the capture flag disabled (default), HTTP bridge request handling MUST
leave the transcript-core columns untouched and MUST NOT collect terminal
output items. When the flag is enabled, the relay MUST capture the canonical
terminal output for a completed operation only from valid
`response.output_item.added`/`done` frames keyed by `output_index` together
with the terminal `response.completed` output, using the deterministic
identity and echo rules of the transcript helpers.

#### Scenario: Default release keeps the request path untouched

- **GIVEN** the capture flag is unset
- **WHEN** a bridge operation completes
- **THEN** no output item is collected and the transcript columns keep their
  conservative defaults
- **AND** the relay hot path performs no capture work

#### Scenario: Enabled capture persists only a complete, bounded transcript

- **GIVEN** the capture flag is enabled
- **WHEN** a completed operation's terminal spool append committed and its
  collected output is complete and within the capture budget
- **THEN** the operation row records the serialized output items with
  `transcript_version = 1` and the completeness marker

#### Scenario: Corrupt lifecycle evidence is never persisted

- **GIVEN** the capture flag is enabled
- **WHEN** any lifecycle frame is malformed, an output index duplicates, an
  added identity mismatches, an added item never completes, or the
  serialized capture exceeds the budget
- **THEN** the operation row keeps no complete transcript for that operation

### Requirement: Capture persistence is fenced on spool completeness

The gated capture writer MUST persist terminal output items only after the
terminal spool append committed and the durable operation reports
`event_spool_complete`. A live collector MUST NOT be persisted as a complete
transcript while any durable event write failed.

#### Scenario: Empty terminal output is materialized from the spool

- **GIVEN** the capture flag is enabled
- **WHEN** a completed operation carries its canonical items only on
  `response.output_item.done` events with an empty terminal output
- **THEN** the writer persists the materialized items as the complete
  transcript

#### Scenario: An incomplete or unmaterializable spool persists nothing

- **GIVEN** the capture flag is enabled
- **WHEN** the durable spool is incomplete or cannot be materialized
- **THEN** no complete transcript is persisted

### Requirement: Recovery reader remains unwired

This change MUST NOT write the replay-input snapshot columns, MUST NOT read
the transcript columns for replay, and MUST NOT change any replay dispatch
behavior. Those paths belong to the later recovery release.

#### Scenario: Replay-input columns stay untouched

- **WHEN** a completed operation is captured with the flag enabled
- **THEN** `response_replay_input_json`,
  `response_replay_input_complete`, and
  `response_replay_input_turn_count` keep their conservative defaults
- **AND** no replay decision reads the captured transcript
