# HTTP bridge quarantine evidence

## Purpose
Preserve process-local quarantine evidence across asynchronous cleanup and bounded admission.

## Requirements

### Requirement: Quarantine generations and owners preserve evidence lifetime
The proxy MUST allocate strictly increasing quarantine generations for the service lifetime, including first strikes, re-arms, revocations and downgrades. Pruning or replacing entries MUST NOT recycle an observed generation. Primary completion cleanup MUST match the canonical session when present, otherwise a weak owner reference; a detached predecessor MUST NOT clear a replacement's evidence. An absent captured generation MUST NOT authorize cleanup of a later entry, including same-key recovery.

#### Scenario: Old recovery completes after key reuse
- **GIVEN** recovery captured a quarantine generation and the entry was pruned and re-armed
- **WHEN** that recovery completes
- **THEN** the newer entry survives even when it uses the same key

#### Scenario: Detached predecessor completes
- **GIVEN** a replacement is canonical for a key while the predecessor still has a pending completion
- **WHEN** the predecessor completes
- **THEN** replacement quarantine and first-strike evidence survives

### Requirement: Cleanup preserves evidence acquired after authorization
Completion and recovery MUST capture quarantine provenance, raw generation and first-strike count before their first relevant await. Completion settlement MUST NOT recapture them. Active poison cleanup MUST match poison provenance while retaining concurrent weaker fences and first strikes recorded after capture. After poison expires, cleanup MUST match the captured raw generation. Revocation MUST use its arm-time evidence and MUST NOT remove a later first strike.

#### Scenario: Settlement races a first strike
- **GIVEN** completion captured poison evidence before settlement
- **WHEN** a first eventless strike is recorded during settlement
- **THEN** completion can clear the observed poison but retains the strike for the next timeout

#### Scenario: Poison appears during durable loading
- **GIVEN** completion observed no quarantine
- **WHEN** durable loading arms poison during completion
- **THEN** completion preserves that unobserved evidence without recapturing its fence
- **AND** after successful settlement and fresh-anchor registration, the next request's first-touch durable load MUST revoke the poison arm when it accepts a zero-failure row without an abandonment tombstone and the stale-load and newer-local-failure guards pass
- **AND** reuse selection MUST clear the stale session quarantine flag once no independent quarantine evidence remains
- **AND** failed settlement, unreadable durable state, an abandonment tombstone, or newer poison evidence MUST keep the relevant fence in force; independent weaker quarantine and later first-strike evidence MUST remain protected

### Requirement: Poison admission remains bounded and conservative
The registry MUST admit at most 1024 entries, evicting non-poison entries deterministically before refusing admission and retaining active poison until its deadline. At saturation, a rejected poison arm MUST record only its own affected key in a bounded key-scoped overflow map without classifying unrelated keys or letting later arms extend another key's deadline. Rejection MUST be logged without exposing raw keys and MUST NOT write account health or block failure handling.

#### Scenario: Poison fills the registry
- **GIVEN** every registry slot contains active poison evidence
- **WHEN** another poison key is rejected
- **THEN** the registry does not grow or evict active poison
- **AND** the key-scoped overflow entry prevents anchorless deltas on that rejected key from dispatching as new conversations, while unrelated keys remain unaffected

#### Scenario: A weaker entry is admitted during overflow
- **GIVEN** a rejected poison key is recorded in the bounded overflow map and a registry slot becomes available
- **WHEN** an eventless first strike is admitted for that rejected key
- **THEN** its weaker entry cannot hide its active overflow poison classification
