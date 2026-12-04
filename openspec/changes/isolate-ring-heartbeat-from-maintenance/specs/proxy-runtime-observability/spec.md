## ADDED Requirements

### Requirement: Readiness reports local bridge-ring heartbeat age
The `/health/ready` `bridge_ring` payload MUST expose a nonnegative `heartbeat_age_seconds` when the local ring row exists and its age can be read. It MUST expose null when there is no local row or the age is unavailable.

#### Scenario: Ready response exposes fresh local heartbeat age
- **GIVEN** the probed replica has a ring row with a fresh heartbeat
- **WHEN** `/health/ready` returns its bridge-ring payload
- **THEN** `heartbeat_age_seconds` is a nonnegative number below the stale threshold

#### Scenario: Missing local row exposes unknown age and fails readiness
- **GIVEN** bridge registration completed but the probed replica has no ring row
- **AND** the active ring contains another replica
- **WHEN** `/health/ready` checks ring membership
- **THEN** the bridge-ring payload represents heartbeat age as null
- **AND** readiness fails because the local replica is not active

### Requirement: Bridge-ring heartbeat and maintenance metrics are bounded
Prometheus-enabled runtimes MUST expose `codex_lb_bridge_ring_heartbeat_last_success_timestamp_seconds`, `codex_lb_bridge_ring_heartbeat_failures_total`, and `codex_lb_bridge_ring_maintenance_total`. The maintenance counter MUST use only the `phase` and `outcome` labels. Allowed phases are `durable_ownership`, `idle_sweep`, and `cap_partition`. Allowed outcomes are `success`, `failure`, and `timeout`.

#### Scenario: Successful heartbeat updates the timestamp metric
- **WHEN** a ring heartbeat commits successfully
- **THEN** `codex_lb_bridge_ring_heartbeat_last_success_timestamp_seconds` advances to the successful attempt time
- **AND** no instance-id label is added

#### Scenario: Failed heartbeat is counted
- **WHEN** a heartbeat attempt fails or times out
- **THEN** `codex_lb_bridge_ring_heartbeat_failures_total` increments

#### Scenario: Maintenance timeout is low-cardinality
- **WHEN** durable-ownership reconciliation exceeds its phase deadline
- **THEN** `codex_lb_bridge_ring_maintenance_total{phase="durable_ownership",outcome="timeout"}` increments

### Requirement: Periodic bridge diagnostics record outcomes without sensitive identifiers
Heartbeat failures, recovery after failure, unexpected worker exits, and phase failures or timeouts MUST emit structured diagnostics with phase, outcome, elapsed or heartbeat-age seconds when available, and consecutive failure count when applicable. Logs and metrics MUST omit request IDs, raw affinity keys, API keys, account emails, and request payloads. Metric labels MUST omit instance IDs.

#### Scenario: Heartbeat recovery and maintenance timeout emit diagnostics
- **WHEN** a heartbeat succeeds after failures or a maintenance phase times out
- **THEN** diagnostics record the recovery or timeout with timing and consecutive-failure data when available
- **AND** diagnostics omit sensitive identifiers
