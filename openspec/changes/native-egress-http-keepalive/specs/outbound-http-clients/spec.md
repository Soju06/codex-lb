# outbound-http-clients delta

## MODIFIED Requirements

### Requirement: Native HTTP/2 startup profile matches measured Codex

Every persistent native HTTP client pool entry MUST use the measured Codex
initial HTTP/2 stream receive window, connection receive window, maximum frame
size, and maximum header-list size. It MUST NOT enable adaptive startup flow
control when that would replace the explicit profile. The maintained profile is
2,097,152 bytes for the stream receive window, 5,242,880 bytes for the
connection receive window, 16,384 bytes for maximum frame size, and 16,384
bytes for maximum header-list size.

#### Scenario: Native helper starts a new HTTP/2 connection

- **WHEN** a direct or routed native HTTP request creates a fresh connection
- **THEN** its ordered initial SETTINGS and pre-request connection-control shape
  match the maintained direct-Codex profile
- **AND** the route choice does not select a different HTTP/2 profile

## ADDED Requirements

### Requirement: Native HTTP client keepalive during quiet streams

Every pooled native HTTP client MUST use TCP keepalive with a 15-second idle
time. On HTTP/2 connections with active streams, it MUST arm a 20-second
connection-level inactivity keepalive interval (scheduled from the last read,
matching `hyper` 1.8.1) with a 20-second acknowledgement timeout. HTTP/2
keepalive MUST be disabled while the connection is idle.

#### Scenario: Native HTTP client pool configures TCP and HTTP/2 keepalive probes

- **GIVEN** the packaged native egress helper is building an HTTP client
- **WHEN** `ClientPool::get` creates a `reqwest::Client`
- **THEN** TCP keepalive is enabled on upstream sockets with a 15-second idle time
- **AND** HTTP/2 keepalive is configured with a 20-second connection-level inactivity interval (reset on connection reads) and a 20-second acknowledgement timeout while streams are active, and disabled on idle connections
