## ADDED Requirements

### Requirement: Upstream filters use exact listing counts with isolated cache identity

When an `upstream` filter is set, listing `total` MUST come from raw request-log rows, and the count-cache signature MUST include the normalized upstream selection and every existing filter dimension. Different upstream selections MUST NOT share cached counts. Listings without an upstream filter MUST retain their existing count path.

#### Scenario: Upstream-filtered total is exact when demand rollups exist
- **GIVEN** folded demand-rollup rows and raw request logs from two different upstreams
- **WHEN** the listing is requested with `upstream=src_a`
- **THEN** `total` equals the number of visible `src_a` rows

#### Scenario: Different upstream selections have isolated cached totals
- **GIVEN** two listing requests differ only by upstream selection
- **WHEN** their listing counts are served through the cache
- **THEN** each request uses its own cache entry and filtered total

### Requirement: Unfiltered upstream facet uses indexed probes

When `GET /api/request-logs/options` is requested without user-supplied filters, the upstream facet MUST traverse distinct non-NULL `model_source_id` values with index probes rather than a full `DISTINCT` pass, and MUST detect `subscription_pool` with one bounded probe for a visible row whose `model_source_id` is NULL. The returned upstream set MUST equal the set produced by the filtered `DISTINCT` path over the same visible rows.

#### Scenario: Unfiltered upstream facet matches the DISTINCT path
- **GIVEN** visible request logs with no model source and with several model sources, plus soft-deleted rows from another source
- **WHEN** the options endpoint is called with no filters and with a time bound that covers every row
- **THEN** both responses return the same `upstreams`
- **AND** the unfiltered call issues no `DISTINCT` statement

### Requirement: PostgreSQL upstream options use indexed probes for success-only requests

When a PostgreSQL options request selects success status without other filters that narrow the upstream facet, the upstream query MUST traverse the source index with filtered probes. Results MUST include only sources with visible success rows.

#### Scenario: Success status does not require a DISTINCT pass on PostgreSQL
- **GIVEN** two sources with request logs, one with a visible success row and one with only failed or soft-deleted rows
- **WHEN** upstream options are requested with only success status selected
- **THEN** the upstream facet finds the visible success source using index probes
- **AND** the query does not issue a DISTINCT pass
