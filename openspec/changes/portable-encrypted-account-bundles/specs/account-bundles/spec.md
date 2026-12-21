## ADDED Requirements

### Requirement: Portable account bundles are encrypted, bounded, and complete

The system MUST export zero, one, all, or an explicit subset of accounts in a documented v1 envelope encrypted using scrypt and AES-256-GCM with fresh salt and nonce and authenticated envelope metadata.

#### Scenario: Portable export fields

- **WHEN** the system collects the selected account records
- **THEN** It MUST include only usable credentials, stable identity/workspace claims, alias, plan type, routing policy, limit-warmup enabled, and security-work authorization.
- **AND** It MUST exclude installation encryption material and destination-local or transient account state.
- **AND** Missing or incomplete selected credentials MUST fail safely per account and MUST NOT be silently omitted.

#### Scenario: Authorize export before body processing

- **WHEN** the export endpoint receives a request
- **THEN** Export MUST authenticate and require write access before reading or parsing its request body.

#### Scenario: Enforce bundle size limits

- **WHEN** the service processes a bundle request or its payload
- **THEN** The configured account-bundle byte limit MUST be enforced against declared, streamed, encrypted, and decrypted sizes; a streamed request chunk that would make the accumulated body exceed the limit MUST be rejected before that chunk is appended to or retained by the body buffer.

#### Scenario: Bundle moves between different installation keys

- **WHEN** an operator exports selected accounts with a passphrase and imports the bundle into an installation with a different at-rest encryption key
- **THEN** the selected credentials and portable metadata are restored
- **AND** destination credential ciphertext is encrypted with the destination key
- **AND** excluded source-local state is not restored

### Requirement: Bundle import validates before writing and uses existing identity semantics

Import preflight and commit MUST authenticate and require write access before body processing. Each operation MUST independently decrypt and validate the complete upload, account count, required identities, credentials, metadata, and size before the first write.

#### Scenario: Preflight and commit use the same upload

- **WHEN** an operator previews an upload and then commits it
- **THEN** Preflight MUST return only masked identities, portable metadata, new/matching state, and an integrity token for the exact opaque upload.
- **AND** It MUST retain neither passphrase nor plaintext.
- **AND** Commit MUST require the same upload and integrity token, support `skip` and `replace`, require explicit replace confirmation, ignore source row ids as destination authority, and match accounts using the existing account-slot identity semantics.
- **AND** Skip re-import MUST be idempotent.

#### Scenario: Workspace identity and legacy labels

- **WHEN** the importer compares source and destination account identities
- **THEN** Bundle duplicate detection MUST lowercase email without changing any other characters and MUST define the workspace-slot key as `workspace_id` when non-null, otherwise `workspace_label` when non-null, otherwise no workspace key; equal non-null bundle keys from either field are equivalent across destination columns, and multiple equivalent destination candidates MUST fail as an identity conflict.
- **AND** When a canonical source record has both fields, its `workspace_label` MUST additionally act as an alias only when compared with a legacy label-only record; two source records with distinct non-null `workspace_id` values MUST remain distinct even when their human-readable labels are equal.
- **AND** This portable cross-column equivalence MUST apply only to bundle matching; ordinary single-account `auth.json` import MUST retain its legacy exact-column workspace matching.

#### Scenario: Duplicate and oversized batches

- **WHEN** the importer checks source records for duplicates
- **THEN** Each duplicate-detection pass MUST run in O(N) time over no more than N = 10,000 source records.
- **AND** A payload exceeding that bound MUST fail as `invalid_account_bundle` before any write, and a duplicate or two records targeting the same destination MUST also fail without writing.

#### Scenario: Destination matching and concurrent imports

- **WHEN** the importer resolves destination accounts and acquires membership locks
- **THEN** Destination email fallback MUST use the predicate `lower(accounts.email) = lowercased_source_email`, backed by the `idx_accounts_email_lower` expression index on `accounts (lower(email))`.
- **AND** PostgreSQL commit MUST serialize with ordinary imports using the configured merge-email behavior and identity membership locks, recheck no more than N candidate memberships per lock attempt, retry the whole lock acquisition at most once if membership changed, and fail without writing if membership is unstable after the second attempt.

#### Scenario: Atomic account replacement

- **WHEN** the importer commits the validated batch
- **THEN** The bundle batch MUST commit atomically.
- **AND** Replace MUST update only credentials, portable metadata, and stable identity fields while preserving destination-local lifecycle and transient routing state.

#### Scenario: Replace requires exact confirmed upload

- **GIVEN** preflight reports a matching destination account
- **WHEN** commit uses replace mode without explicit confirmation or with a different upload
- **THEN** no account is written
- **AND** the system returns a safe conflict or validation error

#### Scenario: Complete validation precedes persistence

- **GIVEN** a bundle contains valid records followed by an invalid record
- **WHEN** it is preflighted or committed
- **THEN** no account record is changed

### Requirement: Bundle operations protect secrets and preserve existing single-account flows

Bundle export, preflight, commit, and failures MUST be audited with only counts, mode, safe outcomes, and established destination ids. Responses, logs, audit details, and UI MUST NOT expose passphrases, decrypted payloads, tokens, or raw identities.

#### Scenario: Bundle response handling

- **WHEN** the service responds to a bundle request
- **THEN** Wrong-passphrase, corruption, malformed data, unsupported format/version, and oversize inputs MUST return safe errors.
- **AND** Export responses MUST be attachments with no-store headers and import responses MUST be no-store.

#### Scenario: Single-account flows remain separate

- **WHEN** an operator imports or exports a single account
- **THEN** Existing single-account `auth.json` import and selected-account export APIs and UI MUST remain distinct and unchanged.

#### Scenario: Cache control covers framework errors

- **WHEN** any bundle route returns a response
- **THEN** Every bundle route response, including framework-generated parsing, validation, encoding, and size failures, MUST carry a `Cache-Control` header containing the `no-store` directive.

#### Scenario: Quarantine during credential commit

- **WHEN** a bundle commit creates or replaces credentials
- **THEN** The atomic credential commit MUST quarantine every new slot and every replacement whose prior status was `ACTIVE`, `RATE_LIMITED`, or `QUOTA_EXCEEDED` as durably routing-unavailable and MUST publish routing/selection invalidation in the same transaction.
- **AND** A replacement already `PAUSED`, `REAUTH_REQUIRED`, or `DEACTIVATED` MUST preserve its lifecycle.

#### Scenario: Bounded post-commit validation

- **WHEN** the service validates committed accounts
- **THEN** After commit, for `N > 0` non-skipped accounts, the system MUST assign each account a separate deadline of `45 / N` seconds from one 45-second batch budget for waiting for or running one proxy-aware validation/usage refresh using only independently owned database sessions and secret-redacted logging.
- **AND** Timed-out singleflight work MUST retain the commit's sequential validation slot until it finishes; a record whose slot-wait deadline expires MUST remain quarantined, and one commit MUST NOT accumulate more than one waiter-detached validation.
- **AND** During the validation refresh, bundle mode MUST suppress usage-derived metadata and usage-refresh lifecycle-status or routing mutations while preserving guarded credential rotation.
- **AND** This suppression MUST NOT apply to mandatory post-validation activation, restoration, or routing/selection invalidation for a successfully validated committed credential version.

#### Scenario: Restore validated credentials

- **WHEN** the service completes validation and checks which credential version is current
- **THEN** After successful validation of the exact committed credential version, a newly imported slot MUST be activated and an eligible quarantined replacement MUST be restored to its exact prior status, deactivation reason, reset time, and blocked time.
- **AND** Activation or restoration MUST compare against the credential version actually used by successful validation, including a guarded rotation used for a successful retry, and MUST publish routing/selection invalidation atomically.
- **AND** A concurrent unrelated credential replacement that validation did not use MUST cause that compare-and-set to miss and MUST NOT be activated by the validation.
- **AND** Bundle validation MUST NOT activate a replacement whose prior status was `PAUSED`, `REAUTH_REQUIRED`, or `DEACTIVATED`.

#### Scenario: Incomplete validation

- **WHEN** the service cannot finish validation or restore the validated version
- **THEN** A refresh failure, deadline expiry, cancellation, or lost compare-and-set MUST NOT roll back a committed row, MUST leave any slot quarantined by commit durably paused and unroutable, and MUST preserve an already unavailable replacement's lifecycle.
- **AND** When the request remains connected, each affected result MUST use the exact warning `Account validation could not be completed.` and the response MUST contain the single aggregate warning `Some imported accounts could not be validated.`

#### Scenario: Bundle dialog state

- **WHEN** an operator uses the export or import dialog
- **THEN** The export dialog MUST honor privacy mode for email-derived labels, and bundle passphrase inputs MUST NOT identify the secret as the dashboard login password.
- **AND** The import dialog MUST clear replace mode and confirmation when returning to file selection or starting another preflight, MUST present a successful commit independently of later account-query refresh failure, and MUST clear the committed passphrase.
- **AND** Dialog selection MUST reconcile asynchronous account loading without undoing deliberate edits, and late operation completions after close/reopen MUST NOT restore sensitive state.

#### Scenario: Concurrent unvalidated replacement loses restoration

- **GIVEN** post-commit validation succeeds with one credential version, including any guarded rotation used by its successful retry
- **AND** an unrelated credential replacement commits before lifecycle restoration
- **WHEN** restoration compares the validated credential version with the current row
- **THEN** the compare-and-set misses and the unrelated replacement remains unroutable

#### Scenario: Successful validation activates only eligible slots

- **GIVEN** a newly imported slot, an active-before-import replacement, a rate-limited replacement, and an already paused replacement have committed valid credentials
- **WHEN** validation succeeds for each exact committed credential version
- **THEN** the new slot is activated, the active-before-import replacement is reactivated, and the rate-limited replacement is restored to its prior lifecycle with atomic invalidation
- **AND** the already paused replacement preserves its destination lifecycle and is not activated

#### Scenario: Wrong passphrase is secret-free

- **WHEN** an operator submits the wrong passphrase
- **THEN** import fails without a write
- **AND** no response, log, or audit record contains the passphrase, ciphertext plaintext, tokens, or raw identity
