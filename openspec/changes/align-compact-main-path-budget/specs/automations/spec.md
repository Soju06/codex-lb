## MODIFIED Requirements

### Requirement: Scheduler is safe in multi-replica deployments

Replicas implementing the shared claim deadline MUST execute each due schedule slot `(job_id, scheduled_for)` at most once while its owner may still be sending a compact request. Each claim and reclaim MUST store its compact budget in `automation_runs.claim_budget_seconds`. All account attempts share one execution deadline at the persisted claim start plus that pin; predispatch and retry delays consume the same budget, and no compact request may be dispatched after the deadline. A claim MUST NOT be reclaimed until its age exceeds the larger of its pin (if present) and the current budget, plus 30 seconds. The no-overlap guarantee begins after active claims from older replicas that granted a full budget per attempt have drained. A rollout from pre-pin replicas MUST also drain their active claims before changing the budget.

#### Scenario: Two replicas contend for the same due job

- **WHEN** two scheduler instances observe the same due job
- **THEN** only one instance successfully claims and executes that `(job_id, scheduled_for)` slot
- **AND** the other instance skips execution without creating duplicate run records

#### Scenario: Scheduler run claiming remains deterministic after retries

- **WHEN** one scheduler replica crashes after claiming a slot and before completion
- **THEN** no second replica creates a duplicate claim row for the same slot
- **AND** the existing run row remains the single source of truth for that slot

#### Scenario: Lowering the dashboard compact budget does not reclaim an in-flight run

- **GIVEN** a run claimed while the effective compact request budget was 600 seconds, 200 seconds ago
- **WHEN** the dashboard lowers the compact request budget to 60 seconds and the scheduler evaluates the slot
- **THEN** the run is not reclaimed and no second compact ping is started for that slot
- **AND** the run becomes reclaimable only once it has been held longer than 630 seconds

#### Scenario: Budget raised and lowered again preserves a pin-aware owner's reclaim floor

- **GIVEN** a running claim pinned at 60 seconds by a replica enforcing the shared deadline
- **WHEN** the dashboard budget is raised to 600 seconds and then lowered to 60 seconds again, and another replica evaluates the slot 80 seconds after the claim
- **THEN** the claim is not reclaimed, because the owner may still be running within its pinned 60 seconds plus grace
- **AND** the same replica reclaims it once it has been held longer than 90 seconds, re-pinning the row to the budget in effect at that moment

#### Scenario: Raising the dashboard compact budget widens the window of a claim pinned lower

- **GIVEN** a running claim whose stored budget is 60 seconds, held for 200 seconds
- **WHEN** the effective compact request budget is 600 seconds (a pre-pin writer that advanced the claim without refreshing the stored budget may be executing under it; this is a best-effort widening, not a guarantee)
- **THEN** the claim is not reclaimed
- **AND** it becomes reclaimable only once it has been held longer than 630 seconds

#### Scenario: Legacy claim without a captured budget follows the current budget

- **GIVEN** a running claim whose `claim_budget_seconds` is NULL, held for 200 seconds (outside the pin-aware guarantee)
- **WHEN** the effective compact request budget is 600 seconds
- **THEN** the claim is still in flight
- **AND** once the effective budget is 60 seconds the same claim is reclaimed, which is the documented limit for rows no pin-aware replica stored a budget on


#### Scenario: Default reclaim window follows the default compact budget

- **GIVEN** default configuration, where `compact_request_budget_seconds` is 900 seconds
- **WHEN** a claimed run is abandoned without an orderly release (for example the replica is killed mid-flight)
- **THEN** the slot becomes reclaimable once the claim has been held longer than 930 seconds (budget plus the 30-second grace)
- **AND** the automation's own compact request is bounded by the same 900-second budget
