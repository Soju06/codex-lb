# account-routing Delta

## ADDED Requirements

### Requirement: The sequential drain priority is presented only where it applies

The per-account sequential drain priority SHALL affect selection only under the
`sequential_drain` routing strategy. While any other strategy is configured, the
dashboard SHALL NOT present the priority: the account list SHALL omit the
priority column (header, cells, grid track and minimum width) and the account
detail SHALL omit the priority editor, so no surface offers a value that routing
ignores. When the configured strategy is `sequential_drain`, both surfaces SHALL
present the priority as before. While the routing-strategy setting is still
loading, the surfaces SHALL keep presenting it, so a reload does not flash the
control away. The routing-policy selector SHALL remain visible under every
strategy, because that policy applies outside drain.

#### Scenario: Priority column disappears under a non-drain strategy

- **GIVEN** the configured routing strategy is not `sequential_drain`
- **WHEN** the dashboard renders the account list
- **THEN** no priority header, priority cell, or priority grid track is rendered
- **AND** the remaining columns keep their pre-priority widths

#### Scenario: Priority editor disappears under a non-drain strategy

- **GIVEN** the configured routing strategy is not `sequential_drain`
- **WHEN** an operator opens an account's details
- **THEN** the sequential drain priority editor is not rendered
- **AND** the routing-policy selector is still rendered

#### Scenario: Switching back to sequential drain restores the surfaces

- **GIVEN** the operator previously set priorities while `sequential_drain` was configured
- **WHEN** the routing strategy is switched away from and back to `sequential_drain`
- **THEN** the column and editor are present again with the stored values
