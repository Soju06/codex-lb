## ADDED Requirements

### Requirement: Dashboard memoizes per-account depletion rates

The dashboard projections endpoint MUST cache per-account observed depletion rates in memory so repeated polls do not re-walk the full in-window `usage_history` slice in the depletion cache check when its content is unchanged. The attached compact content signature MUST be fixed-width regardless of history length (row count, first and latest row edge tuples, and one fixed-width content hash over every row's value-bearing fields); it MAY be process-local because the cache it guards is process memory only, and the cache MUST NOT retain a per-row signature structure. SQLite bulk history cache hits MUST avoid rebuilding or materializing the full cached history window when compact digest metadata proves older rows are unchanged; they MUST append newly inserted rows by monotonic row ID and reuse the cached grouped history for older rows. Repository-owned mutations that reassign or delete usage-history rows MUST clear the SQLite bulk history cache.

#### Scenario: Repeated polls with unchanged history reuse cached rate
- **GIVEN** the dashboard service has previously computed depletion for an account
- **AND** a subsequent request supplies the same in-window history slice for that account with the same attached compact content signature
- **WHEN** depletion is recomputed for the dashboard response
- **THEN** the service MUST reuse the cached rate for that account instead of replaying every history row
- **AND** the depletion metrics for that account MUST match the previously returned values for the observed rate at the same instant
- **AND** the cache hit check MUST compare fixed-width signature metadata and MUST NOT retain a per-row signature structure
- **AND** the service MUST prune cached depletion state for account/window keys that are absent from the current dashboard history set

#### Scenario: Memoized rate is invalidated when a new usage row is appended
- **WHEN** a later dashboard request supplies the same account's in-window history with an additional row appended (a new `recorded_at` past the previous latest)
- **THEN** the service MUST rebuild the observed rate from the new history slice
- **AND** the recomputed rate MUST reflect the newly observed sample

#### Scenario: Memoized rate is invalidated when an older row ages out of the window
- **WHEN** a later dashboard request supplies the same account's in-window history with the earliest row dropped (because it has aged past the window cutoff)
- **THEN** the service MUST rebuild the observed rate from the narrowed history slice
- **AND** the cached state from the wider window MUST NOT influence the recomputed rate

#### Scenario: Memoized rate is invalidated when an existing usage row is corrected
- **WHEN** a later dashboard request supplies the same account's in-window history with the same row count and endpoints but a corrected `used_percent`, `reset_at`, or `window_minutes` value on an existing row (including a value becoming or ceasing to be absent)
- **THEN** the service MUST rebuild the observed rate from the corrected history slice
- **AND** the recomputed rate-bearing metrics MUST reflect the corrected row content

#### Scenario: SQLite bulk history cache hit appends only new rows
- **GIVEN** a SQLite bulk usage-history query has already cached rows for an account/window set
- **WHEN** a later query uses a narrower `since` timestamp and the database only has new rows with IDs greater than the cached max ID
- **THEN** the repository fetches the new rows and appends them to the cached grouped history
- **AND** it does not materialize the older cached rows as snapshots when compact digest metadata proves they are unchanged

#### Scenario: Usage-history ownership mutation clears SQLite bulk history cache
- **WHEN** an account merge or delete operation updates or deletes `usage_history` rows
- **THEN** the repository clears the SQLite bulk history cache before serving future cached dashboard history reads

### Requirement: Projection history reads cover the burn window

Overview and projections MUST measure account depletion and the weekly forecast from positive quota movement over the last six hours, so the result does not depend on how often usage is polled. Only intervals inside one quota period and of the current window length count, both for the movement and for the elapsed time, and an account without such an interval MUST report no depletion. They MUST read every sample within the account quota window and the wider of the six-hour burn and configured smoothing windows, ordered oldest first. Both PostgreSQL and SQLite MUST bound the fetched history by time. A fixed number of recent rows MUST NOT truncate this interval.

#### Scenario: Poll frequency does not change the measured rate
- **GIVEN** a whole-percent counter that rises six times in six hours
- **WHEN** usage is recorded once an hour or once a minute
- **THEN** both histories MUST report one percent per hour

#### Scenario: Weekly-only account records dense samples in the primary stream
- **WHEN** the primary stream carries a weekly quota with more than 64 samples in the recent burn window
- **THEN** both endpoints MUST use the full time window including flat rows and earlier changes
- **AND** a five-hour account in the same batch MUST remain bounded by its own quota window

#### Scenario: Capped probes stay index-only
- **GIVEN** usage history rows for multiple accounts and a populated visibility map
- **WHEN** the capped per-account probe shape is EXPLAINed on PostgreSQL with sequential and bitmap scans disabled
- **THEN** the plan MUST serve each probe as an Index Only Scan over the covering indexes with no sequential scan of `usage_history`

#### Scenario: SQLite snapshot cache keeps the shared floor
- **GIVEN** an uncapped history fetch on the SQLite backend served through its snapshot cache
- **WHEN** per-account cutoffs are supplied without a per-account row cap
- **THEN** the SQLite snapshot-cache read MAY keep the shared floor and MAY ignore cutoffs
- **AND** per-account trimming in the caller MUST still bound each account's slice

#### Scenario: SQLite capped probes use composite index without temporary B-tree
- **GIVEN** usage history rows for multiple accounts in a SQLite database
- **WHEN** the capped per-account probe shape is EXPLAINed on SQLite
- **THEN** the plan MUST serve each probe using `idx_usage_window_account_latest` or `idx_usage_window_account_time_covering` (or raw-window twins) and MUST NOT use a temporary B-tree for sorting

## REMOVED Requirements

### Requirement: Dashboard overview memoizes per-account depletion EWMA state

**Reason**: Depletion no longer uses an EWMA.

**Migration**: Replaced by "Dashboard memoizes per-account depletion rates", with the same caching rules.

### Requirement: Projection history reads are bounded per account

**Reason**: The row cap and its residual bounds existed only for the EWMA tail.

**Migration**: Replaced by "Projection history reads cover the burn window", which bounds the reads by time.
