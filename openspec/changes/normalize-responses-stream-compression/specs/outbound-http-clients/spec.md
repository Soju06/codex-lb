## ADDED Requirements

### Requirement: Streamed Responses requests use identity response encoding

The Codex client MUST normalize inbound `Accept-Encoding` headers to `identity`
before dispatching an account-routed streamed Responses request through native
egress or the aiohttp fallback. The native helper preserves the negotiation
received from its caller. Compact and other HTTP requests MUST retain their
existing compression negotiation.

#### Scenario: Compressed inbound header on a streamed request

- **WHEN** a streamed Responses request includes `Accept-Encoding: gzip, br,
  zstd`
- **THEN** the upstream request contains `Accept-Encoding: identity`
- **AND** both native and fallback transports receive the same normalized
  headers

#### Scenario: Compact retains its existing response negotiation

- **WHEN** an account-routed Compact request includes `Accept-Encoding: gzip`
- **THEN** the Codex client preserves the original negotiation even if the
  native helper may collect event-stream frames for its response
