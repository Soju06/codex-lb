# Design: NordVPN proxy import

## Context

codex-lb already stores upstream proxy endpoints with encrypted passwords,
groups them into pools, and resolves account-bound routes fail-closed. NordVPN
sells separate service credentials for its HTTPS proxy servers, and the public
NordVPN server catalog identifies compatible servers with technology id `21`
(`HTTP Proxy (SSL)`) and metadata key `proxy_hostname` on port `89`.

Operators who already configured a NordVPN endpoint should not have to paste the
same service credentials again. Operators without one need a one-time entry,
server discovery, an optional connection probe, and a way to turn selected
servers into usable proxy endpoints and a pool without changing routing by
itself.

## Decisions

- **Dashboard-managed configuration, no new settings.** The feature adds no
  `CODEX_LB_*` environment variable and reads no ambient credential variables,
  preserving the dashboard as the configuration surface and keeping the
  settings ratchet unchanged. Saved credentials are detected only from usable
  existing `https` port `89` NordVPN endpoint rows.
- **Fixed transport for compatible servers.** Imported endpoints use scheme
  `https` and port `89`. The catalog parser accepts only online servers whose
  `HTTP Proxy (SSL)` technology metadata provides a normalized
  `*.proxy.nordvpn.com` hostname. Duplicate proxy hosts are collapsed before
  rows are counted.
- **Strict outbound destinations.** The catalog URL and exit-IP probe URL are
  fixed constants. A test request may name only a normalized NordVPN proxy host
  matching the strict suffix and DNS-label rules, so the dashboard cannot be
  used to probe arbitrary hosts. When no server is supplied, the test route
  chooses the lowest-load catalog server.
- **Credentials resolve dashboard-first.** Explicit username and password
  override saved credentials. A partial pair is rejected rather than silently
  mixed with saved credentials. Saved lookup ignores rows with undecryptable or
  blank stored passwords, and all errors and logs are credential-free. Passwords
  are encrypted once and reused across the imported endpoint rows.
- **Import validates before writing.** Every selected server host and the
  optional pool name are validated before any row is added. Exact transport
  duplicates `(host, https, 89)` already present or repeated in the same request
  are skipped. One transaction adds the endpoints, creates an optional pool,
  and attaches the imported endpoints in order. Import never changes account
  bindings, the default pool selection, or routing enablement, so no route
  input changes and no route-cache invalidation is needed.
- **Existing authorization boundary.** Detection and catalog reads declare
  `ops:write`, matching the existing upstream-proxy admin read; the test route
  requires dashboard write access like the existing endpoint test route. The
  import route declares `security:write` and therefore inherits the existing
  step-up requirement for security mutations, and the dashboard trigger stays
  disabled for principals without endpoint-management permission.

## Non-goals

- No automatic account binding or default-pool selection after import.
- No NordVPN CLI detection, VPN tunnel management, or environment credential
  lookup.
- No server-catalog persistence or background refresh; the dialog fetches the
  public catalog when opened and offers an explicit retry.
- No changes to endpoint transport rules, pool membership validation, or
  account-routing behavior.

## Failure modes

- Catalog network or parse failure returns `nordvpn_catalog_unavailable`
  without echoing upstream response content.
- Proxy `401`, `403`, or `407` returns `nordvpn_proxy_auth_failed`; other
  non-success statuses or transport errors return `nordvpn_unreachable`.
- Missing credentials or a partial pair returns
  `nordvpn_credentials_required`.
- A non-NordVPN proxy host returns `nordvpn_invalid_proxy_host` before any
  probe or write. An invalid host anywhere in an import list rejects the whole
  request before rows are created.
- An all-duplicate import succeeds with an empty `imported` list and does not
  create a pool.

## Example

An operator opens **Settings → Show advanced settings → Upstream proxy
routing → Import NordVPN**, selects **United States**, checks `us101`, and
presses **Test connection**. The server responds with exit IP
`203.0.113.10`. The operator keeps the default **Create a pool from imported
endpoints** option with pool name `NordVPN` and presses **Import selected**.
codex-lb adds `us101.proxy.nordvpn.com:89` with encrypted credentials, creates
the `NordVPN` pool containing it, and returns only endpoint metadata. The
operator still chooses whether to bind accounts or make that pool the default.
