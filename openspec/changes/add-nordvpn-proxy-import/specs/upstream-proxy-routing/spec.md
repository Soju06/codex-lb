## ADDED Requirements

### Requirement: NordVPN catalog exposes only compatible online proxy servers

The upstream proxy dashboard API SHALL expose `GET
/api/settings/upstream-proxy/nordvpn/catalog` returning online NordVPN servers
that advertise `HTTP Proxy (SSL)` and a valid NordVPN-owned
`*.proxy.nordvpn.com` hostname, grouped by country and ordered by load.
Unsupported, malformed, non-NordVPN, duplicate-host, and offline entries MUST
be excluded, and failures MUST return `nordvpn_catalog_unavailable` without
upstream body content.

#### Scenario: Catalog lists compatible servers by country

- **GIVEN** the NordVPN catalog contains online servers with the
  `HTTP Proxy (SSL)` technology and valid proxy hostnames across multiple
  countries
- **WHEN** an operator requests the NordVPN catalog
- **THEN** the response groups those servers by country
- **AND** countries are ordered by name
- **AND** each country's servers are ordered by load and identify their
  `proxyHost`, country code, city, and numeric load

#### Scenario: Incompatible and malformed servers are excluded

- **GIVEN** the catalog contains offline servers, servers with an offline
  proxy technology, non-proxy technologies, non-NordVPN hostnames, malformed
  hostnames, and duplicate proxy hosts
- **WHEN** the catalog is parsed
- **THEN** none of those entries appear in the response
- **AND** duplicate proxy hosts are counted once

#### Scenario: Catalog failure is sanitized

- **GIVEN** fetching or parsing the NordVPN catalog fails
- **WHEN** an operator requests the NordVPN catalog
- **THEN** the API returns an error coded `nordvpn_catalog_unavailable`
- **AND** the response does not include the upstream error detail

### Requirement: NordVPN detection reports saved credentials without disclosure

`GET /api/settings/upstream-proxy/nordvpn/detection` SHALL report
`credentialsSource: "saved"` when an existing active-preferring `https` port
`89` NordVPN endpoint has usable credentials, or `"none"` otherwise. It MUST
NOT return the username or password.

#### Scenario: Saved credentials are detected without disclosure

- **GIVEN** an existing usable `https` port `89` NordVPN endpoint stores a
  username and encrypted password
- **WHEN** an operator requests NordVPN detection
- **THEN** the response reports `credentialsSource: "saved"`
- **AND** neither the username nor password appears in the response

### Requirement: NordVPN probe uses allowlisted proxy hosts and resolved credentials

`POST /api/settings/upstream-proxy/nordvpn/test` SHALL use an explicit complete
credential pair, otherwise saved credentials, and reject partial or missing
credentials with `nordvpn_credentials_required`. It MUST accept only normalized
`*.proxy.nordvpn.com` hosts and probe `https://<host>:89` to a fixed exit-IP
URL through the selected or lowest-load server, returning no credentials or
upstream error text.

#### Scenario: Probe uses explicit or saved credentials through the selected server

- **GIVEN** a valid NordVPN proxy hostname
- **WHEN** an operator tests with an explicit credential pair or, with no typed
  credentials, saved endpoint credentials
- **THEN** the probe uses `https` port `89` and the resolved credentials
- **AND** a successful probe returns the selected server, exit IP, and elapsed
  time without credentials

#### Scenario: Invalid host is rejected before probing

- **WHEN** a test request names a host outside `*.proxy.nordvpn.com` or with
  invalid DNS labels
- **THEN** the route returns `nordvpn_invalid_proxy_host`
- **AND** no network probe is opened

#### Scenario: Proxy authentication and reachability failures are distinct

- **GIVEN** the NordVPN proxy answers with `401`, `403`, or `407`
- **WHEN** an operator tests the server
- **THEN** the route returns `nordvpn_proxy_auth_failed`
- **AND** a transport or non-authentication status failure returns
  `nordvpn_unreachable`

### Requirement: NordVPN import creates encrypted endpoints and skips duplicates

`POST /api/settings/upstream-proxy/nordvpn/import` SHALL validate credentials,
every selected host, and any supplied pool name before writing rows. It SHALL
skip exact `(host, https, 89)` duplicates already configured or repeated in
the request, store passwords encrypted, and return endpoint metadata with
imported and skipped counts and no password values.

#### Scenario: Selected servers become encrypted HTTPS endpoints

- **WHEN** an operator imports valid selected NordVPN servers with a service
  credential pair or saved credentials
- **THEN** each non-duplicate server becomes an active `https` port `89`
  endpoint whose password is stored encrypted
- **AND** the response omits passwords and reports imported endpoint metadata

#### Scenario: Existing and repeated servers are skipped

- **GIVEN** an endpoint already exists for one selected server
- **WHEN** an operator imports a list containing that server twice and another
  new server
- **THEN** the new server is imported once
- **AND** the other selections increment `skippedCount`
- **AND** no duplicate transport row is created

#### Scenario: Invalid input writes nothing

- **WHEN** an import contains a non-NordVPN host, blank pool name, or unusable
  credentials
- **THEN** the route rejects the request with the matching validation code
- **AND** no endpoint or pool row is created

### Requirement: NordVPN optional pool creation is atomic and routing-neutral

When a non-empty pool name is supplied and at least one endpoint is imported,
the NordVPN import route MUST create an active proxy pool with ordered
memberships for the imported endpoints in the same transaction. It MUST NOT
change account bindings, the default pool, or routing enablement, and MUST NOT
create an empty pool when nothing is imported.

#### Scenario: Optional pool is created atomically with imported endpoints

- **WHEN** an import includes a pool name and imports at least one endpoint
- **THEN** a new active proxy pool contains those endpoints in import order
- **AND** the response returns the new `poolId`
- **AND** account bindings, the default pool, and routing enablement remain
  unchanged

### Requirement: NordVPN dashboard controls enforce proxy endpoint permissions

NordVPN detection and catalog reads MUST require `ops:write`; the test route
MUST require dashboard write access, matching existing endpoint tests; import
MUST require `security:write` and inherit its step-up requirement. The
dashboard SHALL show **Import NordVPN** only to principals who can create proxy
endpoints, opening a dialog for detection, country selection, search,
selection, testing, optional pool naming, and import with credential-free
feedback.

#### Scenario: Principal without security:write cannot import

- **GIVEN** a dashboard principal lacks `security:write`
- **WHEN** the principal calls the NordVPN import route
- **THEN** the API rejects it with `permission_required`
- **AND** the dashboard shows the **Import NordVPN** trigger disabled

#### Scenario: Read-only principal cannot read or test NordVPN routes

- **GIVEN** a dashboard principal lacks `ops:write`
- **WHEN** the principal requests NordVPN detection, catalog, or test
- **THEN** the API rejects the request with `permission_required` or
  `read_only_access`

#### Scenario: Dialog imports and refreshes the proxy admin view

- **GIVEN** a principal with `security:write` opens the NordVPN dialog
- **WHEN** the import succeeds
- **THEN** the dialog closes and reports imported and skipped counts
- **AND** the upstream proxy admin query is invalidated so new endpoints and
  the optional pool appear without a page reload
