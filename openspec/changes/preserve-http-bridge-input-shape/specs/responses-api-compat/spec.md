## ADDED Requirements

### Requirement: Quarantine selection distinguishes local reuse from durable context

An active quarantine MUST exclude every live session under its key from local reuse and from counting as a local anchor source. Full-resend requests MAY suppress anchor injection and send their untrimmed input; delta-only continuations MUST retain durable anchors without mutating account health, routing, or durable ownership.

#### Scenario: Quarantine preserves durable context for delta-only requests

- **GIVEN** a live bridge session is quarantined and its durable anchor is
  available
- **WHEN** a genuine delta-only continuation arrives for that session key
- **THEN** the quarantined live session is excluded from local reuse and
  full-resend anchor injection
- **AND** the request still resolves and receives its durable anchor
- **AND** no account health, routing, or durable ownership state changes

### Requirement: Full-resend classification preserves pre-normalization input shapes

The canonical full-resend predicate MUST inspect decoded `input` before durable lookup using Unicode code point / ASCII-escaped compact JSON lengths (4096 threshold): strings >= 4096 are full-resend; multi-item arrays are full-resend unless all items are tool outputs; single tool outputs are delta-only; other one-item arrays use full-array compact JSON >= 4096; empty/null are delta-only. Normalization and owner forwarding MUST preserve raw string shape and length.

#### Scenario: Large single tool output retains its continuation anchor

- **GIVEN** a quarantined session has a durable turn-state anchor
- **AND** a request contains one tool output whose serialized size exceeds 4096 characters
- **AND** the client omits `previous_response_id`
- **WHEN** the bridge classifies the request
- **THEN** it MUST treat the input as delta-only and retain the durable anchor
- **AND** forwarding to an owner with a disagreeing legacy classifier MUST require the existing capability and process-epoch proof

### Requirement: Legacy owner forwarding preserves conservative classification compatibility

When an older origin forwards without an exact-body input-shape signature, the receiving owner MUST classify canonical normalized one-item `user` `input_text` arrays by contained text length rather than array/item wrapper JSON, and MUST apply the legacy compact-item predicate to noncanonical one-item arrays.

#### Scenario: Legacy owner forwarding uses canonical normalized text length

- **GIVEN** an older origin normalized a below-boundary client string into a
  one-item array before forwarding it to a newer owner
- **AND** the forward validates only through the rolling-upgrade legacy
  signature fallback
- **WHEN** the newer owner classifies the request shape
- **THEN** it MUST classify the exact canonical normalized shape by its
  contained text length, not by its normalization envelope
- **AND** it MUST retain the durable previous-response anchor

#### Scenario: Legacy fallback uses the compact-item predicate for noncanonical arrays

- **GIVEN** an older origin forwards a genuinely noncanonical one-item array
  such as `["x" * 4094]`
- **AND** the forward validates only through the rolling-upgrade legacy
  signature fallback
- **WHEN** the newer owner classifies the request shape
- **THEN** it MUST use the compact serialization of that item for the 4096-character
  boundary
- **AND** it MUST classify the item as full-resend-shaped at exactly 4096
  characters

### Requirement: Upgraded origins gate classification-ambiguous forwards on owner capability and epoch

An upgraded origin MUST NOT dispatch an input whose current and legacy classifications disagree unless a live ring advertisement proves input-shape-classifier capability and matches the owner's `owner_process_epoch`. Missing or stale proof MUST fail closed (`owner_input_shape_upgrade_required`) or trigger authorized local takeover via fresh durable lookup, never treating proxy-injected anchors as client-supplied.

#### Scenario: Current origin does not expose a delta to a legacy owner

- **GIVEN** an upgraded origin selects a remote owner whose current classifier
  capability is not positively known
- **AND** the request is delta-only under the current classifier but full-resend
  shaped after legacy normalization
- **WHEN** the origin reaches the owner-forward boundary
- **THEN** it MUST NOT dispatch the request to that owner
- **AND** it MUST fail closed or use an already-authorized local recovery path
  before the legacy owner can suppress the durable anchor

#### Scenario: Proven upgraded owner receives an ambiguous delta

- **GIVEN** an upgraded origin selects a live remote owner
- **AND** the ring advertises the exact input-shape-classifier capability with
  a process epoch equal to the durable owner's recorded process epoch
- **AND** the request is delta-only under the current classifier but
  full-resend shaped after legacy normalization
- **WHEN** the origin reaches the owner-forward boundary
- **THEN** it MAY dispatch the request to that owner
- **AND** the owner MUST retain the durable previous-response anchor

#### Scenario: Replaced owner process cannot inherit capability proof

- **GIVEN** an instance id has a classifier-capable ring advertisement from an
  earlier owner process
- **AND** the durable owner record names a different current process epoch
- **WHEN** an upgraded origin evaluates an ambiguous delta-only owner forward
- **THEN** the stale advertisement MUST NOT authorize dispatch
- **AND** the origin MUST fail closed or use an already-authorized local
  recovery path before owner I/O

### Requirement: Capability-gated forwards authenticate owner process epoch exclusively with shape-v2

Capability-gated forwards MUST carry `x-codex-bridge-owner-process-epoch` authenticated solely by `x-codex-bridge-input-shape-signature-v2` (omitting legacy primary and public V2 proofs). Receivers MUST reject nonempty epoch mismatches before continuity selection and reject nonempty epochs under legacy or pre-input-shape V2 proofs.

#### Scenario: Owner is replaced after capability proof

- **GIVEN** an origin proved the selected owner's process epoch and classifier
  capability for an ambiguous delta-only request
- **WHEN** a replacement process receives the forward at the same instance id
- **THEN** an upgraded replacement MUST reject the signed process-epoch mismatch
- **AND** a predecessor replacement MUST fail signature validation without a
  legacy primary fallback
- **AND** neither replacement may select continuity or suppress the durable anchor

### Requirement: Versioned input-shape forwarding headers require authenticated exact-body provenance

Known-shape owner forwards MUST emit `x-codex-bridge-input-shape-version: 2` and `x-codex-bridge-input-shape-signature-v2` while preserving `x-codex-bridge-signature-v2` for unambiguous forwards. Receivers MUST accept authenticated legacy shape-v2 signatures, reject unsupported nonempty versions before continuity, ignore unauthenticated version markers, and preserve legacy classification when re-forwarding already-legacy payloads.

#### Scenario: Unauthenticated input-shape marker stays legacy

- **GIVEN** a forwarded body carries `x-codex-bridge-input-shape-version: 2`
- **AND** its exact-body signature is missing or does not bind that marker
- **WHEN** the owner validates the primary bridge signature
- **THEN** it MUST accept only under legacy compatibility classification
- **AND** it MUST NOT infer current-shape mode from the marker alone
