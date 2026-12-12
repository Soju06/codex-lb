## ADDED Requirements

### Requirement: Parent-bound subagent preference requires positive continuity evidence
Child lineage MUST contain an exact child identity and nonblank
`x-openai-subagent` and `x-codex-parent-thread-id`. The `parent_bound_only` mode
MUST require durable evidence of the exact parent's nonblank
`previous_response_id` with a resolved owner. Shared process or session IDs,
standalone parent headers, and soft parent mappings do not qualify. Durable
evidence MUST contain derived keys and account identity only.

#### Scenario: Shared session is insufficient
- **GIVEN** a parent and child share a process session and the parent has only soft locality on account A
- **WHEN** `parent_bound_only` is enabled and the child starts
- **THEN** the system does not activate subagent diversification from that soft evidence

#### Scenario: Previous-response use establishes evidence
- **GIVEN** an exact parent thread sends a request with a nonblank `previous_response_id` whose owner resolves to account A
- **WHEN** the route is selected
- **THEN** the system records derived durable evidence that the exact parent thread is response-bound to account A
- **AND** it does not persist the raw parent thread id or response id in that evidence
