## ADDED Requirements

### Requirement: Fresh requests may exhaust usage-draining burn-first accounts

For an owner-free request, meaning an unbound request or a soft-sticky key with no existing mapping, and no unresolved ownership requirement, the load balancer SHALL include a `burn_first` account that is `DRAINING` solely because of quota usage in the authoritative routing selection when that account is below 100% usage in every applicable window, at least one separate `HEALTHY` account is selectable for the same request, and the routing strategy applies health-tier pool ordering. The load balancer MUST NOT apply this exception to an account with current error-based drain evidence, to a request with an existing soft-sticky owner, to a request with a hard-continuity owner, to a request carrying an unresolved ownership requirement, or to `sequential_drain`, `reset_drain`, or `single_account` routing. Recovery-probe admission SHALL retain precedence over this exception. When no separate healthy account is selectable, the load balancer MUST route the original candidate pool exactly as it would without this exception. The fallback eligibility check MUST run only when a qualifying usage-draining `burn_first` account exists, MUST NOT consume or log a weighted routing winner, and the load balancer SHALL return the original account state corresponding to the single authoritative routing winner.

#### Scenario: Fresh request spends remaining burn-first quota

- **GIVEN** a `burn_first` account whose only current drain cause is quota usage and whose usage is below 100%
- **AND** a separate `HEALTHY` account is selectable for the same request
- **WHEN** an owner-free request selects an account
- **THEN** the load balancer selects the usage-draining `burn_first` account

#### Scenario: Error-draining burn-first account remains excluded

- **GIVEN** a `burn_first` account with current error-based drain evidence
- **AND** a separate `HEALTHY` account is selectable
- **WHEN** an owner-free request selects an account
- **THEN** the load balancer does not admit the `burn_first` account through the usage-drain exception

#### Scenario: Exhausted burn-first account remains excluded

- **GIVEN** a `burn_first` account at 100% usage in an applicable window
- **WHEN** an owner-free request selects an account
- **THEN** the load balancer does not admit that account through the usage-drain exception

#### Scenario: Missing fallback leaves routing unchanged

- **GIVEN** a `burn_first` account draining solely because of quota usage
- **AND** no separate `HEALTHY` account is selectable for the same request
- **WHEN** an owner-free request selects an account
- **THEN** the load balancer does not admit that account through the usage-drain exception
- **AND** the original candidate pool is routed exactly as it would be without the exception

#### Scenario: No qualifying candidate adds no selection pass

- **GIVEN** no `burn_first` account is draining solely because of quota usage
- **WHEN** an owner-free request selects an account
- **THEN** the load balancer performs no fallback eligibility check

#### Scenario: Existing soft-sticky owner remains selected

- **GIVEN** a request whose soft-sticky key maps to a selectable owner
- **AND** another `burn_first` account is draining solely because of quota usage
- **WHEN** sticky selection occurs
- **THEN** the existing owner remains selected and its mapping is not rebound

#### Scenario: Hard-continuity owner remains selected

- **GIVEN** a request with a required hard-continuity owner
- **AND** another `burn_first` account is draining solely because of quota usage
- **WHEN** account selection occurs
- **THEN** the required owner remains the only eligible account

#### Scenario: Unresolved owner-bearing request is not fresh routing

- **GIVEN** a request that requires an unambiguous account owner whose owner has not resolved yet
- **WHEN** unbound or fresh soft-sticky selection occurs
- **THEN** the usage-drain exception is not applied

#### Scenario: Due recovery probe keeps precedence

- **GIVEN** an eligible `PROBING` account is due for recovery admission
- **AND** a usage-draining `burn_first` account with a selectable healthy fallback
- **WHEN** an owner-free request selects an account
- **THEN** the recovery probe is admitted before the usage-drain exception is considered

#### Scenario: Weighted winner is returned without a redraw

- **GIVEN** a usage-draining `burn_first` candidate and selectable healthy fallbacks
- **WHEN** a weighted routing strategy selects an account
- **THEN** the fallback eligibility check does not consume or log a weighted winner
- **AND** the returned account is the original state of the single weighted winner

#### Scenario: Runtime lease pressure does not exclude a draining burn_first account

- **GIVEN** a `burn_first` account draining solely because of persisted quota usage below 100%
- **AND** the account holds an active lease or in-flight stream whose runtime pressure would lift its effective usage to 100% or more
- **WHEN** an owner-free request selects an account with a selectable healthy fallback
- **THEN** the usage-drain exception classifies the account by persisted usage and still admits it

#### Scenario: Usage-drain outcome is logged once per evaluation

- **GIVEN** at least one usage-draining `burn_first` candidate is evaluated for an owner-free request
- **WHEN** the selection completes
- **THEN** the service logs exactly one INFO record with the prefix `Usage-draining burn_first outcome=` naming the outcome (`no_fallback`, `selected_burn_first`, `selected_healthy`, or `no_selection`), the selected account (or `-`), the candidate account ids, the healthy fallback count, and the persisted primary and secondary usage percentages
- **AND** no such record is logged when no usage-draining `burn_first` candidate exists
