## ADDED Requirements

### Requirement: Internal drain control authorizes the raw socket peer

The unauthenticated internal drain endpoints MUST require both a launcher-preserved loopback socket peer and a resolved loopback client. A forwarded-client projection MUST NOT substitute for the raw peer. Missing or non-loopback addresses MUST yield 403 without disclosing or mutating drain state.

#### Scenario: Spoofed loopback from a remote peer is rejected

- **WHEN** forwarding projection trusts every peer
- **AND** a request from a remote transport peer supplies a loopback forwarded client address
- **AND** it posts to the drain-start endpoint with a drain-deadline header
- **THEN** the response is 403
- **AND** the process is not draining
- **AND** the one-way shutdown barrier is not committed

#### Scenario: Spoofed loopback cannot read or stop drain

- **WHEN** forwarding projection trusts every peer
- **AND** a request from a remote transport peer supplies a loopback forwarded client address
- **THEN** the drain-stop endpoint responds 403
- **AND** the drain-status endpoint responds 403

#### Scenario: Drain access requires local peer and client

- **WHEN** a loopback socket peer carries a resolved non-loopback client address
- **THEN** the drain endpoints respond 403 without disclosing or mutating drain state

#### Scenario: Local client stays authorized

- **WHEN** both the socket peer and resolved client are loopback
- **THEN** drain status reports current drain state

#### Scenario: Missing raw-peer capture fails closed

- **WHEN** an internal drain endpoint receives a request without preserved raw socket provenance
- **THEN** the response is 403
