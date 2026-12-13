## ADDED Requirements

### Requirement: Native history and notes v2 operations proxy through Codex control

Under `/backend-api/codex/alpha/`, the system MUST expose authenticated `POST`
routes requiring a valid proxy API key even when global proxy API-key
authentication is disabled. Supported `history/v2/` operations are `list_windows`, `list_items`, `read_item`,
`search_contents`. Supported `notes/v2/` operations are `thread_hint`, `list_files_by_prefix`,
`read_file`, `search_contents`, `append_to_file`, `write_file`. The proxy MUST
forward the body and accepted native headers unchanged.

#### Scenario: Encrypted notes search reaches the selected upstream account

- **WHEN** an authenticated client posts `alpha/notes/v2/search_contents` with
  encrypted tool arguments, an output truncation policy header, and a valid
  `context.session_id`
- **THEN** the proxy forwards the same body and both headers upstream
- **AND** returns the upstream response without local notes storage or
  decryption

#### Scenario: Native operation under an ASGI mount

- **WHEN** an authenticated client calls a registered native route through an ASGI mount
- **THEN** the proxy forwards the mount-independent operation and applies body-session affinity

#### Scenario: Unsupported native operation is not relayed

- **WHEN** an authenticated client posts an `alpha/notes/v2/` or
  `alpha/history/v2/` operation name that is not one of the ten above
- **THEN** the proxy does not forward it upstream and answers as it did before
  these routes existed

### Requirement: Native history and notes use the body session for account affinity

The proxy MUST use a nonblank body `context.session_id` as a hard
`history_session` identity for native history and notes v2. It MUST preserve
API-key account scope, never interpret legacy raw rows or spill over an account
cap, and not alter the forwarded body to synthesize a header. If no history
owner exists, it MUST prefer the available soft process-session owner from
Responses for the same ID and persist a separate `history_session` row.

#### Scenario: First native call follows the process-session owner

- **GIVEN** an ordinary Responses turn for process session `S` ran on
  account A and recorded the soft process-session owner
- **AND** no `history_session` owner exists for `S`
- **WHEN** an authenticated `thread_hint` call arrives with
  `context.session_id = S`
- **THEN** the proxy selects account A
- **AND** persists account A as the `history_session` owner of `S`

#### Scenario: Concurrent first calls cannot split ownership

- **GIVEN** two first calls for the same session select different accounts
- **WHEN** one call claims the history owner before dispatch
- **THEN** the other call MUST NOT overwrite the claim or dispatch to a different account
- **AND** the other call may dispatch only if selection admits the winning account within its scope
- **AND** a losing candidate MUST release any provisional recovery probe without consuming its quiet interval
- **AND** no call retries upstream on another account

#### Scenario: History owner is unavailable

- **GIVEN** account A owns the `history_session` row for `S` and is paused
- **AND** account B is eligible
- **WHEN** stale-session cleanup runs and a native notes or history call then arrives for `S`
- **THEN** it fails without selecting account B
- **AND** the stored `history_session` owner remains account A

#### Scenario: An older replica leaves a history-owner tombstone

- **GIVEN** an older replica retired the history owner and a tombstone remains
- **WHEN** a native history or notes call arrives for that session
- **THEN** the proxy MUST refuse the call without selecting a replacement account

### Requirement: Responses and compact keep their existing affinity

Ordinary Responses and compact affinity MUST remain unchanged. The
`history_ingest_requested` turn-metadata marker MUST NOT change their sticky
kind, source, or key.

#### Scenario: History-marked Responses keep ordinary soft affinity

- **GIVEN** account A owns the `history_session` row for `S` and is paused
- **AND** account B is eligible
- **WHEN** a Responses request for `S` with
  `history_ingest_requested: true` in its turn metadata arrives
- **THEN** it is routed exactly as an unmarked request would be, so it may
  run on account B
- **AND** the `history_session` owner of `S` is not replaced

### Requirement: Native history and notes stay on the selected account

The proxy MUST NOT fail over or retry on a different account, even without
a usable identity, and MUST preserve the selected account's upstream error.
A body that is not a JSON object MUST be rejected with `400`. A JSON object
without a nonblank `context.session_id` MUST be forwarded once with ordinary
control-request affinity; the upstream protocol remains authoritative for
payload validation and error shape.

#### Scenario: Notes write does not cross account boundaries after failure

- **GIVEN** an API-key-scoped native `write_file` call resolves to account A
- **AND** account A returns an upstream error
- **AND** account B is otherwise eligible
- **WHEN** the proxy handles the error
- **THEN** the proxy returns account A's error
- **AND** it does not send the write to account B

#### Scenario: Body without a session identity is forwarded once

- **GIVEN** an authenticated `thread_hint` body that is a JSON object without
  `context.session_id`
- **WHEN** the proxy handles it
- **THEN** it forwards the body unchanged to one selected account without
  a `history_session` pin
- **AND** it does not retry on another account
