## ADDED Requirements

### Requirement: Fresh requests may exhaust usage-draining burn-first accounts

For an owner-free request, meaning an unbound request or a soft-sticky key with no existing mapping, the load balancer SHALL include a `burn_first` account that is `DRAINING` solely because of quota usage, and below 100% in every applicable window, in the routing selection when a separate `HEALTHY` account is selectable for the same request.

#### Scenario: Fresh request spends remaining burn-first quota

- **GIVEN** a `burn_first` account whose only current drain cause is quota usage and whose usage is below 100%
- **AND** a separate `HEALTHY` account is selectable for the same request
- **WHEN** an owner-free request selects an account
- **THEN** the load balancer selects the usage-draining `burn_first` account

#### Scenario: Exhausted burn-first account remains excluded

- **GIVEN** a `burn_first` account at 100% usage in an applicable window
- **WHEN** an owner-free request selects an account
- **THEN** the load balancer does not admit that account through the usage-drain exception

### Requirement: Usage-drain classification ignores error-draining accounts

The load balancer MUST NOT apply the usage-drain exception to an account with error-based drain evidence that is current at selection time. It SHALL classify accounts on the error evidence they had before the recovery-probe pass, which clears error counts once an error backoff expires.

#### Scenario: Error-draining burn-first account remains excluded

- **GIVEN** a `burn_first` account with current error-based drain evidence
- **AND** a separate `HEALTHY` account is selectable
- **WHEN** an owner-free request selects an account
- **THEN** the load balancer does not admit the `burn_first` account through the usage-drain exception

#### Scenario: Errors past their backoff still count as drain evidence

- **GIVEN** a `burn_first` account at 92% secondary usage with three errors, the last one 45 seconds old
- **AND** a separate `HEALTHY` account is selectable
- **WHEN** an owner-free request selects an account and the recovery-probe pass expires the account's 30 second error backoff
- **THEN** the load balancer selects the `HEALTHY` account

### Requirement: Usage-drain classification uses persisted usage

The load balancer SHALL decide whether a `burn_first` account is draining solely because of quota usage from its persisted usage, without the extra pressure of active leases or in-flight streams.

#### Scenario: Runtime lease pressure does not exclude a draining burn_first account

- **GIVEN** a `burn_first` account draining solely because of persisted quota usage below 100%
- **AND** the account holds an active lease or in-flight stream whose runtime pressure would lift its effective usage to 100% or more
- **WHEN** an owner-free request selects an account with a selectable healthy fallback
- **THEN** the usage-drain exception classifies the account by persisted usage and still admits it

### Requirement: Usage-drain exception leaves owned and drain-strategy routing alone

The load balancer MUST NOT apply the usage-drain exception to a request with an existing soft-sticky owner, a hard-continuity owner, or an unresolved ownership requirement, or under `sequential_drain`, `reset_drain` or `single_account` routing. Recovery-probe admission SHALL take precedence over the exception.

#### Scenario: Existing soft-sticky owner keeps baseline routing

- **GIVEN** a request whose soft-sticky key maps to a selectable owner
- **AND** another `burn_first` account is draining solely because of quota usage
- **WHEN** sticky selection occurs
- **THEN** the usage-drain exception does not change the owner's routing
- **AND** the owner follows the baseline sticky behavior, including budget-pressure reallocation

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

### Requirement: Usage-drain exception keeps baseline routing without a fallback

When no separate healthy account is selectable, the load balancer MUST route the original candidate pool exactly as it would without the usage-drain exception. The fallback eligibility check MUST run only when a qualifying usage-draining `burn_first` account exists.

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

### Requirement: Usage-drain exception draws one routing winner

The fallback eligibility check MUST NOT consume or log a weighted routing winner. The load balancer SHALL return the original account state of the single authoritative routing winner.

#### Scenario: Weighted winner is returned without a redraw

- **GIVEN** a usage-draining `burn_first` candidate and selectable healthy fallbacks
- **WHEN** a weighted routing strategy selects an account
- **THEN** the fallback eligibility check does not consume or log a weighted winner
- **AND** the returned account is the original state of the single weighted winner

### Requirement: Usage-drain outcome is logged

The load balancer SHALL log exactly one INFO record per evaluation that has a usage-draining `burn_first` candidate, and none otherwise. When the request asks for sensitive details to be redacted, the record MUST NOT contain account ids.

#### Scenario: Usage-drain outcome is logged once per evaluation

- **GIVEN** at least one usage-draining `burn_first` candidate is evaluated for an owner-free request
- **WHEN** the selection completes
- **THEN** the service logs exactly one INFO record with the prefix `Usage-draining burn_first outcome=` naming the outcome (`no_fallback`, `selected_burn_first`, `selected_healthy`, or `no_selection`), the selected account (or `-`), the candidate account ids, the healthy fallback count, and the persisted primary and secondary usage percentages
- **AND** no such record is logged when no usage-draining `burn_first` candidate exists

#### Scenario: Redacted request hides account ids in the outcome record

- **GIVEN** an owner-free request that asks for sensitive details to be redacted
- **AND** a usage-draining `burn_first` candidate is evaluated
- **WHEN** the selection completes
- **THEN** the outcome record shows `<redacted>` in place of the selected and candidate account ids
