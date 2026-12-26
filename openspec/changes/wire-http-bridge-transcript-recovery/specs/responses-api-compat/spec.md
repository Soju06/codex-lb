# responses-api-compat delta

## ADDED Requirements

### Requirement: Stale-anchor recovery is gated and fail-closed

With the recovery flag disabled (default), HTTP bridge request handling MUST
leave the transcript-core replay-input columns untouched and MUST NOT read
the durable transcript chain for replay; the stale-anchor
`previous_response_not_found` MUST keep its fail-closed rewrite. When
enabled, a stale-anchor denial MAY be retried from the durable complete
transcript only when the replay is proven complete, bounded, and
account-neutral; every other failure MUST leave fail-closed handling intact.

#### Scenario: Default release keeps the request path untouched

- **GIVEN** the recovery flag is unset
- **WHEN** a stale-anchor `previous_response_not_found` is processed
- **THEN** the fail-closed `stream_incomplete` rewrite and 502 override are
  applied unchanged
- **AND** no transcript read or replay dispatch occurs

#### Scenario: Enabled recovery retries only a proven complete replay

- **GIVEN** the recovery flag is enabled
- **WHEN** a stale-anchor denial is processed and the durable chain yields a
  complete, bounded, account-neutral replay body
- **THEN** the request is retried from the durable transcript through the
  bounded fresh-upstream retry path
- **AND** the client-visible anchor is not re-injected

#### Scenario: Every recovery failure leaves fail-closed handling

- **GIVEN** the recovery flag is enabled
- **WHEN** the replay is ineligible, over-bound, or the lookup fails, or
  the rebind returns no snapshot without proving a concurrent winner
- **THEN** the ordinary fail-closed stale-anchor handling is preserved
- **AND** no duplicate dispatch is authorized

### Requirement: Recovery dispatch is fenced by the recovery generation

A complete-transcript recovery MUST claim the operation's
`recovery_dispatch_count` generation with a compare-and-set on the durable
row: the rebind claims the generation it observed and advances it, and a
pre-dispatch rollback MUST refund exactly the generation it advanced. The
rebind MUST also write a durable `rebind_claim_id` token so compensation is
fenced to the attempt that committed. A second concurrent recovery MUST NOT
roll back the winner's generation.

#### Scenario: Concurrent recovery loses the CAS claim

- **GIVEN** one recovery already advanced the generation
- **WHEN** a second recovery rebinds against the stale observed generation
- **THEN** the durable row is unchanged by the loser
- **AND** the loser does not roll back the winner's dispatch

#### Scenario: An ambiguous rebind exception cannot refund a concurrent winner

- **GIVEN** a recovery rebind raised before its response was read and a
  concurrent recovery committed the generation advance
- **WHEN** the losing caller's ambiguous-exception compensation attempts the
  pre-dispatch rollback
- **THEN** the rollback presents the losing attempt's own claim token, which
  the winner's row does not carry
- **AND** the rollback fails closed and the winner's generation and in-flight
  replay are preserved

#### Scenario: A confirmed concurrent winner returns early

- **GIVEN** a recovery rebind returns no snapshot
- **WHEN** the durable row proves a concurrent recovery advanced the
  generation under the same owner fence
- **THEN** the handler returns early and preserves the winner's shared
  registration
- **AND** no fail-closed rewrite or duplicate dispatch is applied

#### Scenario: An ineligibility failure keeps fail-closed handling

- **GIVEN** a recovery rebind returns no snapshot
- **WHEN** the failure is ineligible, over-bound, or a lookup failure rather
  than a confirmed concurrent winner
- **THEN** the ordinary fail-closed stale-anchor handling is preserved
- **AND** no duplicate dispatch is authorized

#### Scenario: A stale cleanup cannot refund a newer generation

- **GIVEN** the operation row advanced its generation twice
- **WHEN** a cleanup claiming an older generation attempts a pre-dispatch
  rollback
- **THEN** the rollback fails the generation check
- **AND** the current operation stays submitted

### Requirement: Recovery replay is bounded and never partial

The recovery reader MUST reconstruct the replay only from durably captured
request bodies and terminal output items, and MUST bound the replay by the
turn, byte, and input-item limits. An ambiguous, unsupported, over-bound, or
unproofable-depth transcript MUST fail closed; a partial transcript MUST
never be marked complete.

#### Scenario: Unknown root depth is rejected

- **GIVEN** the recovery flag is enabled
- **WHEN** a client-supplied root has no durably proven represented depth
  within the turn bound
- **THEN** no replay is constructed or dispatched

#### Scenario: A validated client root proves its own depth

- **GIVEN** the recovery flag is enabled and the durable chain is absent
- **WHEN** a validated client root's input is self-contained,
  account-neutral, and its structurally counted depth is within the turn
  bound
- **THEN** a replay is constructed and dispatched from that root body
- **AND** an unknown or over-bound depth still fails closed

#### Scenario: A control-rejected chain is not a usable root fallback

- **GIVEN** the recovery flag is enabled
- **WHEN** the anchor resolves to a completed operation whose chain a
  recovery control rejected (cycle, over-bound, unprovable depth, or
  incomplete snapshot) rather than being genuinely absent
- **THEN** the client-root fallback does not run
- **AND** the ordinary fail-closed stale-anchor handling is preserved,
  because the durable reader declined the very history the root would
  replace

#### Scenario: Over-bound transcript fails closed

- **GIVEN** the recovery flag is enabled
- **WHEN** the reconstructed replay exceeds the byte bound or the turn bound
- **THEN** no replay is constructed or dispatched
- **AND** the durable transcript keeps its conservative defaults

### Requirement: Replay-input snapshot is gated and depth-proven

The gated replay-input snapshot columns MUST be written only while the
recovery flag is enabled, only from a proven represented-turn depth against
the durable parent chain, and an unsnapshotted root MUST retain a positive
over-bound marker so a later reader cannot treat it as one represented turn.

#### Scenario: Snapshot is written only for a proven depth

- **GIVEN** the recovery flag is enabled
- **WHEN** a completed operation's terminal output persists with a proven
  represented-turn depth
- **THEN** the replay-input snapshot records the canonical self-contained
  input with its proven depth

#### Scenario: Unsnapshotted root keeps the over-bound marker

- **GIVEN** the recovery flag is enabled
- **WHEN** a completion has no proven replay snapshot
- **THEN** the positive over-bound turn marker is retained
- **AND** a later recovery cannot bypass the turn bound

### Requirement: Unsafe partial replay remains unwired

This change MUST NOT wire the unsafe partial-replay path
(`_try_unsafe_partial_transcript_recovery`, `unsafe_partial_replay_*`), and
MUST NOT change any replay dispatch behavior other than the gated
complete-transcript recovery.

#### Scenario: Partial replay path stays unreachable

- **WHEN** any recovery flag is enabled
- **THEN** the unsafe partial-replay path remains unreachable