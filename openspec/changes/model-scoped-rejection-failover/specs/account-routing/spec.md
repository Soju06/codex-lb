## ADDED Requirements

### Requirement: Model-scoped rejection does not alter account health

An upstream error with exact code `model_not_found` is model-scoped. Before
downstream output, a movable request MAY use bounded eligible-account failover
because account entitlements may differ. Each rejected account MUST retain its
prior error count, backoff, and availability. Other `invalid_request_error`
codes remain non-retryable.

#### Scenario: Unknown model is neutral while a valid neighbour still works

- **GIVEN** two eligible accounts receive a pre-visible `model_not_found`
  rejection for the same requested model
- **WHEN** bounded failover exhausts those accounts
- **THEN** neither account gains an error penalty or backoff
- **AND** a subsequent request for a model either account supports remains
  eligible for normal routing

#### Scenario: HTTP 429 model rejection does not engage burst backoff

- **GIVEN** upstream returns HTTP 429 with exact code `model_not_found`
- **WHEN** a keyed or owner-bound stream handles the rejection
- **THEN** the account's error count and burst backoff remain unchanged
- **AND** the owner-bound request is not retried as a burst


#### Scenario: Ordinary invalid request remains terminal

- **GIVEN** upstream returns `invalid_request_error` with a code other than
  `model_not_found`
- **WHEN** the request is handled before output
- **THEN** the proxy preserves its existing ordinary invalid-request behavior
