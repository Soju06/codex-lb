## ADDED Requirements

### Requirement: Model registry refresh retains temporarily rate- or quota-limited accounts

During a leader refresh, the scheduler MUST fetch upstream catalogs only from
`ACTIVE` accounts while retaining `RATE_LIMITED` and `QUOTA_EXCEEDED` accounts
in `active_account_plans`. `PAUSED`, `DEACTIVATED`, and `REAUTH_REQUIRED`
accounts MUST still be pruned. When no `ACTIVE` accounts remain but at least one
`RATE_LIMITED` or `QUOTA_EXCEEDED` account exists, the scheduler MUST NOT clear
the registry.

#### Scenario: Sole account for a plan becomes rate limited

- **GIVEN** the model registry contains authoritative catalogs for `promax` and
  a sole `team` account
- **AND** the `team` account transitions to `RATE_LIMITED` or `QUOTA_EXCEEDED`
  while `promax` remains `ACTIVE`
- **WHEN** the leader model registry refresh runs
- **THEN** upstream models are fetched only from `ACTIVE` accounts
- **AND** the refreshed snapshot retains the `team` account and its plan entries
  in `plan_models`, `account_plans`, and `model_accounts`
- **AND** `PAUSED`, `DEACTIVATED`, and `REAUTH_REQUIRED` accounts are pruned

#### Scenario: All accounts are temporarily rate or quota limited

- **GIVEN** no `ACTIVE` accounts exist and at least one account is
  `RATE_LIMITED` or `QUOTA_EXCEEDED`
- **WHEN** the leader model registry refresh runs
- **THEN** the model registry is not cleared
