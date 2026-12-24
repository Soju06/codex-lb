# Upstream Proxies

Upstream proxy routing sends account-bound ChatGPT traffic through proxy
endpoints grouped into pools. A route is used only when upstream proxy routing
is enabled (`Settings → Show advanced settings → Upstream proxy routing`) or
when an account has an explicit active proxy binding. Without those settings,
existing direct routing and environment-proxy behavior stay unchanged.

## Endpoints, pools, and bindings

In the upstream proxy section:

- **Endpoints** define the transport, host, port, and optional credentials.
  Passwords are encrypted and never returned by the API.
- **Pools** group endpoints and order them. The first active endpoint is tried
  first; remaining active endpoints in the same pool are available according to
  the existing route fallback rules.
- **Default pool** applies when routing is enabled and an account has no
  explicit binding. On an account's details page, **Proxy binding** (saved with
  **Save binding**) chooses a pool for that account specifically.
- A credential-bearing `http`, `socks5`, or `socks5h` endpoint shows a
  plaintext-credential warning because those hops send credentials unencrypted.
  Use an `https` proxy or an IP allowlist without credentials instead.

## Import NordVPN servers

With `security:write` permission, open **Settings → Show advanced settings →
Upstream proxy routing** and choose **Import NordVPN**. The dialog has four
parts:

1. **Saved credentials** — if an existing `https` port `89` NordVPN endpoint has
   usable credentials, the dialog reports that saved credentials were found.
   Leave the username and password blank to reuse them, or type a different
   complete pair to override them.
2. **Service credentials** — enter the NordVPN service username and password,
   not your NordVPN login email and password. The dialog links to NordVPN's
   service-credentials page. A partial pair is rejected; clearing both fields
   uses saved credentials when available.
3. **Servers** — choose a country, optionally search by server, city, or
   hostname, and select individual servers or all servers in the chosen
   country. The list shows up to 250 matching servers at a time; search to
   reach the rest. It contains online NordVPN `HTTP Proxy (SSL)` servers and
   excludes unsupported, malformed, or non-NordVPN hosts. **Test connection**
   probes the first selected server, or the first server in the current
   country when none is selected, and reports its exit IP.
4. **Pool** — leave **Create a pool from imported endpoints** enabled to create
   a pool with the imported servers, and edit **Pool name** if needed. Clear
   the checkbox to import only endpoints.

![Import NordVPN dialog listing compatible servers by country](screenshots/nordvpn-import-dialog.jpg)

Choose **Import selected**. Already-configured endpoints and repeated selections
are skipped, and the dialog reports how many endpoints were imported or skipped.
New endpoints use `https` port `89` and encrypted credentials. Importing does
not change account bindings, the default pool, or routing enablement. After
import, select the new pool as the default pool or bind it to accounts on the
**Accounts** page.

## Configuration surface

The dialog uses the existing dashboard proxy endpoints, pools, and bindings.
It adds no environment variable or required configuration, and the NordVPN API
addresses are fixed by the server implementation. Catalog fetches occur while
the dialog is open and can be retried without reloading the page.

---

*Specs: [upstream-proxy-routing](https://github.com/Soju06/codex-lb/tree/main/openspec/specs/upstream-proxy-routing)*
