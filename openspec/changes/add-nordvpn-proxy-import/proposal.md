# Change: add NordVPN proxy import

## Why

Operators routing account-bound ChatGPT traffic through NordVPN's HTTPS proxy
endpoints currently have to transcribe hosts, port, and service credentials by
hand for every server. The upstream proxy dashboard already owns credential
encryption, pool membership, and routing, so it should be able to discover
compatible NordVPN servers and import them through the same security boundary.

## What Changes

- Add NordVPN catalog, detection, test, and import dashboard API routes under
  `/api/settings/upstream-proxy/nordvpn`; import requires `security:write`,
  reads use `ops:write`, and test uses dashboard write access.
- Detect reusable credentials from existing NordVPN HTTPS endpoint rows, list
  online NordVPN HTTP Proxy (SSL) servers grouped by country, test a selected
  server through the proxy, and import selected servers as encrypted `https`
  port `89` endpoints with an optional new pool.
- Add an **Import NordVPN** dialog to the upstream proxy settings card that
  supports country selection, search, selection, connection testing, and pool
  creation.
- Document the upstream proxy and NordVPN import workflow in
  `docs/upstream-proxies.md`.

## Capabilities

### Modified Capabilities

- `upstream-proxy-routing`

## Impact

- No migration, new setting, environment variable, or default behavior change.
  Existing proxy endpoints, pools, bindings, and routing decisions are
  unchanged.
- New endpoints and imported rows reuse the existing encrypted proxy
  credential storage; the API never returns passwords.
