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

Pooled native HTTP clients MUST use 15-second TCP keepalive and, when HTTP/2
streams are active, a 20-second inactivity keepalive interval and 20-second ack
timeout. Per `hyper` 1.8.1, DATA, response headers, trailers, and client PING
acks reset the timer; server PING and WINDOW_UPDATE frames do not. New idle
PINGs MUST be disabled while idle, without cancelling a pending PING ack
timeout from an earlier active stream.

#### Scenario: Native HTTP client pool configures TCP and HTTP/2 keepalive probes

- **GIVEN** the packaged native egress helper is building an HTTP client
- **WHEN** `ClientPool::get` creates a `reqwest::Client`
- **THEN** TCP keepalive is enabled on upstream sockets with a 15-second idle time
- **AND** HTTP/2 keepalive is configured with a 20-second inactivity interval (reset on DATA, response headers, trailers, and client PING acks; control frames alone such as server PING or WINDOW_UPDATE do not prevent a client PING after 20 seconds) and a 20-second acknowledgement timeout while streams are active
- **AND** new HTTP/2 keepalive PINGs are disabled when idle while any already-pending PING acknowledgement timeout continues until acknowledged or expired (which may close the idle connection)
