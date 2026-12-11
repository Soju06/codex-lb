## ADDED Requirements

### Requirement: OAuth account-add reachability failures finalize the flow as an error

When an outbound transport failure prevents the auth server from being reached during account add, the flow SHALL finalize with a usable error instead of an unhandled server error. A browser callback MUST answer with the OAuth error page and durably record `error`, so `/api/oauth/status` reports it and the dashboard stops polling. Device start MUST answer with the dashboard error envelope and a non-500 status, and device-token polling MUST record `error` instead of leaving the flow `pending`.

#### Scenario: Browser callback cannot reach the auth server

- **GIVEN** a pending browser OAuth flow and a callback carrying a valid `code` and `state`
- **WHEN** the token exchange cannot reach the auth server
- **THEN** the callback response is the OAuth error page (not an unhandled server error)
- **AND** the flow status becomes `error` with the reachability message, so status polling reports the error and stops

#### Scenario: Device start cannot reach the auth server

- **GIVEN** a dashboard `POST /api/oauth/start` with `forceMethod=device`
- **WHEN** the device-code request cannot reach the auth server
- **THEN** the response uses the dashboard error envelope with a non-500 status
- **AND** the reported status is the sanitized reachability error

#### Scenario: Device-token polling cannot reach the auth server

- **GIVEN** a started device flow whose poller is exchanging the device code
- **WHEN** the poll cannot reach the auth server
- **THEN** the flow is finalized as `error` with the sanitized message
- **AND** the poll task does not die with an unretrieved exception

### Requirement: OAuth reachability failures do not leak handshake credentials

The response, the stored flow error, and the log for an OAuth reachability failure MUST NOT contain the authorization code, the `state` token, the PKCE verifier, tokens, or proxy credentials.

#### Scenario: Transport error text carries the request URL and proxy credentials

- **GIVEN** a pending browser OAuth flow and a callback carrying a `code` and `state`
- **AND** a token exchange that fails with a transport error whose message holds the request URL and a `user:password@` proxy URL
- **WHEN** the callback is handled
- **THEN** none of the code, state, PKCE verifier, proxy credentials, or URLs appear in the callback page, the status payload, the stored flow error, or the logs
