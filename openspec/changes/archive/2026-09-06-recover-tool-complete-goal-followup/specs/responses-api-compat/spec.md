## ADDED Requirements

### Requirement: Exact tool-manifest replay preserves fresh user follow-up

A resend with a verified durable prefix MUST allow trailing self-contained user
input after it exactly settles the previous response's pending-tool manifest.
Proof MUST match call IDs and types and reject duplicate or orphan results,
prefix call-ID collisions, interleaved user input, and any call, output, or
instruction-role message after the fresh-input suffix starts. The bounded
developer-interleave exception MUST NOT allow trailing input.

#### Scenario: Goal follow-up after completed tool batch can leave exhausted owner

- **GIVEN** the input contains a verified stored prefix and exactly settles its durable pending-tool manifest
- **AND** a self-contained goal-continuation user message follows the complete tool batch
- **WHEN** the previous owner is unavailable before dispatch and the complete projected body is account-neutral
- **THEN** the bridge can use its existing fresh replay path on another eligible account
- **AND** it retains the calls, results, and goal instruction without the old response anchor

#### Scenario: Fresh input does not conceal a missing parallel result

- **GIVEN** a durable manifest contains multiple calls
- **WHEN** a resend appends user input after only part of the recorded batch
- **THEN** context proof fails and cross-account replay remains forbidden

#### Scenario: New input does not relax developer-interleave bounds

- **GIVEN** a suffix uses the existing three-item custom-call/developer/output exception
- **WHEN** additional user input follows that suffix
- **THEN** this exception remains ineligible for exact-manifest proof

### Requirement: Tool-complete account switching requires current replay proof

Before changing accounts, the bridge MUST verify the durable prefix and the
complete projected request against the current manifest and enforce the
pre-dispatch and account-scope guards. Replay MUST preserve all calls, outputs,
and fresh input. The proof MUST NOT authorize transfer of encrypted compaction,
account-owned files, conversation references, or an unverified prefix.

#### Scenario: Turn-state takeover refreshes replay proof

- **GIVEN** a prior lookup verified the resend's projection and pending-tool manifest
- **WHEN** turn-state takeover refreshes the durable lookup after an owner forward fails
- **THEN** the bridge MUST derive replay authorization and the projected request from the refreshed lookup
- **AND** it MUST refuse account switching if the resend does not settle the refreshed manifest

#### Scenario: Projection does not conceal a later tool operation

- **GIVEN** a verified resend settles the pending tool manifest or retains prior assistant output
- **AND** a completed tool-search or web-search item is omitted from the suffix without a subsequent completed assistant boundary (before or after fresh user input)
- **WHEN** the continuity owner is unavailable before dispatch
- **THEN** the bridge does not switch accounts for that resend, including through on-request owner retirement

#### Scenario: Retained assistant output requires full manifest settlement

- **GIVEN** a durable pending-tool manifest names multiple calls
- **AND** a verified resend includes retained assistant output and fresh user input after settling only part of that manifest
- **WHEN** the continuity owner is unavailable before dispatch
- **THEN** context proof fails and the bridge does not switch accounts or retire the owner

#### Scenario: Unverified prefix cannot retire a pending-tool owner

- **GIVEN** a durable row records pending tool calls
- **AND** a request fails durable prefix verification
- **WHEN** the continuity owner is unavailable before dispatch
- **THEN** the bridge does not retire the owner or send the request to another account
