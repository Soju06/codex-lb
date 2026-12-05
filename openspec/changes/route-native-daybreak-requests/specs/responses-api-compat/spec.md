## ADDED Requirements

### Requirement: Compact local budget refusals do not penalize accounts

When a compact request exhausts its budget before upstream dispatch, the proxy
MUST return the existing `upstream_request_timeout` error, settle any API-key
reservation, and MUST NOT update account health for that local refusal.
This requirement applies to ordinary and Daybreak requests, including terminal
HTTP compaction.

#### Scenario: Local waits exhaust the compact budget
- **WHEN** admission or a successful Trusted Cyber grant read exhausts the budget before compact dispatch
- **THEN** no compact upstream request is sent
- **AND** the selected account receives no error or unhealthy mark
- **AND** the API-key reservation is settled

### Requirement: Automatic Daybreak request recognition
Enabled keys MUST recognize legacy/enforced `gpt-daybreak-blue-latest` and native `access_programs.cyber = "daybreak_blue"` across Responses WebSocket, HTTP Responses and compact, including aliases/slashes. Requests/retries MUST preserve native fields, scope, ownership and lineage. Required HTTP traffic MUST use direct subscriptions without external-source/bridge fallback. Disabled keys and unrelated WebSocket control frames MUST keep existing behavior.

#### Scenario: One key serves ordinary and Daybreak work
- **WHEN** an enabled key sends a legacy, enforced-model or native Blue request
- **THEN** selection and retries require Trusted Cyber eligibility and forward native fields unchanged
- **AND** ordinary requests without an inherited restriction retain normal routing

#### Scenario: Invalid selectors fail before dispatch
- **WHEN** an enabled key sends malformed, duplicate, conflicting or unsupported selectors
- **THEN** the proxy rejects the request before dispatch
- **AND** explicit standard conflicts with legacy or custom required intent; Red does not imply Blue

#### Scenario: Safe replay remains constrained
- **WHEN** a request contains a supported selector and otherwise account-neutral data
- **THEN** it can retry another eligible account
- **AND** account-owned continuation data still prevents cross-account replay

#### Scenario: Terminal compaction preserves conversation identity
- **WHEN** a Responses request identifies its conversation only in `client_metadata` and ends with `compaction_trigger`
- **THEN** the local compact request MUST preserve that metadata for affinity classification
- **AND** a shared process preference MUST NOT be seeded by the DBB child

#### Scenario: A DBB child does not restrict its ordinary parent
- **WHEN** a DBB child cites an ordinary response as `previous_response_id`
- **THEN** the parent ID MUST be used only to look up an existing restriction
- **AND** the child MUST NOT mark that parent as restricted or restrict its ordinary sibling continuations

## MODIFIED Requirements

### Requirement: A late capability cannot reuse an ordinary upstream socket

A later REQUIRED frame MUST NOT reuse an upstream socket selected for an
ordinary request on the same downstream WebSocket. An idle ordinary socket
MUST be retired before capable
reselection. If another frame is still pending, the proxy MUST fail closed
rather than change the account requirement beneath in-flight work. The socket's
selection contract, not whether its account happened to have the capability
grant, MUST determine whether it was selected as ordinary. Before reusing a
REQUIRED-selected socket, the proxy MUST revalidate the pinned account and its
current capability grant through the canonical selector.

#### Scenario: Idle ordinary socket is replaced
- **WHEN** an idle downstream session previously selected an ordinary account
  and a later frame establishes REQUIRED
- **THEN** the ordinary upstream is retired before the frame is sent
- **AND** the replacement selection requires a security-work-authorized account

#### Scenario: Pending ordinary work blocks a requirement change
- **WHEN** ordinary work is still pending and a later frame establishes REQUIRED
- **THEN** the later frame fails before upstream send
- **AND** the pending frame's account and request state are not rewritten

#### Scenario: Revoked capability grant prevents socket reuse
- **WHEN** a socket was selected for REQUIRED but its pinned account's grant is
  no longer valid at canonical revalidation
- **THEN** the stale socket does not receive the next REQUIRED frame
- **AND** an idle socket is retired before constrained reselection

#### Scenario: Revalidation uncertainty fails closed
- **WHEN** canonical account revalidation cannot complete for a REQUIRED socket
- **THEN** the frame receives a typed capability-routing-unavailable error
- **AND** its reservation is settled without forwarding the frame upstream

Required-to-ordinary transitions MUST obey the same idle-retirement and pending-work rules. Both directions MUST preserve explicit ownership and opaque replay constraints. Inferred response anchors MUST match the incoming conversation. When a window or thread identity is present, matching input alone MUST NOT establish continuity across different identities. Without either identity, legacy inferred continuity MAY be restored across downstream sockets through an existing session or exact client turn-state alias within the same API-key scope. An exact client turn-state alias MUST retain its existing precedence over broader session fallback.

#### Scenario: A separate ordinary conversation follows DBB work
- **WHEN** a separate ordinary frame follows a DBB frame, even with a matching list input prefix
- **THEN** an idle upstream is retired before normal selection, without transferring synthesized turn state or an inferred DBB response anchor
- **AND** pending work instead causes the new frame to fail without changing the active socket
