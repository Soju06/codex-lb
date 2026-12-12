## MODIFIED Requirements

### Requirement: Internal host selection

Images generation and edit routes MUST select the first visible, unsuppressed host in this order: `gpt-5.6-sol`, `gpt-6-astra`, `gpt-5.5`. For account-scoped API keys, selection MUST consider only candidates compatible with the key's selectable assigned accounts. If none qualifies, they MUST use `gpt-5.6-sol`. The public image model and default account-probe host order MUST remain unchanged.

#### Scenario: Cold registry prefers the current host
- **WHEN** the registry uses the bootstrap catalog
- **THEN** the resolver applies the same Images candidate order and fallback as for a populated registry

#### Scenario: Preferred model unavailable in registry
- **WHEN** only `gpt-5.5` has registry plan visibility without suppression
- **THEN** the internal model is `gpt-5.5`

#### Scenario: Account-scoped API key selects a compatible host
- **GIVEN** `gpt-5.6-sol` is visible only for `pro` accounts and `gpt-5.5` is visible for `plus` accounts
- **WHEN** an API key scoped to a `plus` account sends an Images request
- **THEN** the internal model is `gpt-5.5`

#### Scenario: No candidate qualifies
- **WHEN** no Images candidate has plan visibility without suppression
- **THEN** the selected host is `gpt-5.6-sol` and existing downstream error handling applies

#### Scenario: Images routes prefer an image-compatible host
- **GIVEN** `gpt-5.6-sol` is visible and unsuppressed in the model registry
- **WHEN** a client sends a valid generation or edit request
- **THEN** the internal Responses request uses `gpt-5.6-sol`
- **AND** the image tool retains the publicly requested `gpt-image-*` model
