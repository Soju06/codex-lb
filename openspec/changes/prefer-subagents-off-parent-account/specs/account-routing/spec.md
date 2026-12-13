## ADDED Requirements

### Requirement: Fresh subagents can prefer an account other than their parent
The persisted preference MUST support `off`, `parent_bound_only`, and `always`, defaulting to `off`. Enabled modes MAY diversify a fresh
child with exact lineage only when it has no established affinity or hard
owner. Selection MUST prefer an eligible account other than the parent,
falling back to normal selection if none is available. A successful selection
MUST bind later turns to the child's chosen account. All existing ownership
and eligibility constraints apply.

#### Scenario: Parent-bound child uses another eligible account
- **GIVEN** `parent_bound_only` is enabled, a parent is positively bound by previous-response continuity to account A, and a fresh account-neutral child identifies that parent
- **WHEN** account B is otherwise eligible
- **THEN** the child initially binds to an eligible account other than account A
- **AND** subsequent child turns retain the child's independent binding

#### Scenario: Parent account is the safe fallback
- **GIVEN** subagent account preference is enabled for an account-neutral fresh child
- **WHEN** the parent account is the only account that satisfies normal routing constraints
- **THEN** the child is allowed to bind to the parent account

#### Scenario: Child hard continuity is never diversified
- **GIVEN** a subagent request carries a hard ownership dependency
- **WHEN** subagent account preference is enabled
- **THEN** the request remains bound to its required owner or fails closed under the existing continuity rules

#### Scenario: Existing child binding is stable
- **GIVEN** a child exact thread already has an account mapping
- **WHEN** a later account-neutral turn arrives with subagent account preference enabled
- **THEN** the preference does not displace or alternate that established child mapping

### Requirement: Subagent routing keeps internal parent evidence

When enabled, the preference MUST keep derived response-owner evidence, hide
it from hard-session lists and cleanup, and expire it with the prompt-cache
affinity TTL. Routing MUST write no lineage evidence with the preference off.
Owner lookup MUST prefer exact response-bound evidence. The `always` mode MAY
use the parent's soft affinity only if exact evidence is absent.

#### Scenario: Response-bound parent owner outranks a stale soft mapping
- **GIVEN** `always` is enabled, the parent's soft prompt-cache mapping names account A, and its response-binding evidence names account B
- **WHEN** a fresh account-neutral child identifies that parent
- **THEN** the preferred selection attempt excludes account B rather than account A

#### Scenario: Disabled preference writes no lineage evidence
- **GIVEN** subagent account preference is `off`
- **WHEN** a request with an exact thread and `previous_response_id` resolves an account
- **THEN** no subagent-lineage evidence is persisted

#### Scenario: Lineage evidence is internal and expires
- **GIVEN** subagent account preference is enabled and parent response-binding evidence was recorded
- **WHEN** an operator lists sticky sessions or the stale hard-mapping cleanup runs
- **THEN** the evidence is neither listed nor tombstoned as a hard session
- **AND** periodic cleanup deletes it once it is older than the prompt-cache affinity TTL
