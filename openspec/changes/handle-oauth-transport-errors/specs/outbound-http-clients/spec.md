## ADDED Requirements

### Requirement: Direct-egress OAuth transport failures surface as OAuthError

The OAuth client SHALL translate an `aiohttp.ClientError` (connector, proxy, TLS, or response-read failure), an `asyncio.TimeoutError`, or a SOCKS proxy connection or negotiation error from `python-socks` raised during a direct-egress authorization-code exchange, device-code request, or device-token poll into `OAuthError` with the existing `transport_error` code. Such a failure MUST NOT escape the OAuth client as an unhandled exception, and the client MUST NOT catch broader exception types.

#### Scenario: Timeout during the device-token poll

- **GIVEN** a direct-egress device-token poll whose `POST` raises `asyncio.TimeoutError`
- **WHEN** the poll is attempted
- **THEN** it raises `OAuthError` with code `transport_error` instead of letting the timeout escape

#### Scenario: Routed and direct egress share one error contract

- **GIVEN** the same transport failure occurring on the routed egress path
- **WHEN** the routed exchange fails
- **THEN** it still raises `OAuthError` with the same `transport_error` code through the existing `_codex_post` translation

### Requirement: Direct-egress OAuth transport errors carry a fixed credential-free message

On direct egress, the translated `transport_error` SHALL carry a fixed message telling the operator the auth server could not be reached and to check network or proxy egress. Neither that message, the log record for the failure, nor the raised error's exception chain MAY include text from the transport exception, which can embed the request URL and proxy credentials; the client SHALL log the exception class instead. The routed `_codex_post` translation keeps its existing message.

#### Scenario: Unreachable auth host during the token exchange

- **GIVEN** a direct-egress authorization-code exchange whose `POST` fails before any response with `aiohttp.ClientConnectorError`
- **WHEN** the exchange is attempted
- **THEN** it raises `OAuthError` with code `transport_error` and the fixed reachability message
- **AND** the raised error, its formatted traceback, and the emitted log record contain no URL, host, proxy credential, authorization code, or code verifier from the request

### Requirement: Non-transport OAuth failures keep their existing handling

HTTP status failures, invalid or missing payload fields, the `device_auth_unavailable` 404 signal, and the `authorization_pending` / `slow_down` pending signals MUST keep their existing handling and error codes.

#### Scenario: Pending device-token poll is not treated as a transport failure

- **GIVEN** a direct-egress device-token poll that receives the `authorization_pending` signal
- **WHEN** the poll is attempted
- **THEN** it reports the pending state as before, not `transport_error`

#### Scenario: SOCKS proxy refuses the connection

- **GIVEN** a direct-egress authorization-code exchange through a SOCKS proxy that refuses the connection or fails negotiation
- **WHEN** the exchange is attempted
- **THEN** it raises `OAuthError` with code `transport_error` and the fixed reachability message
