<!--
About
ChatGPT and Claude account load balancer & proxy with usage tracking, dashboard, and OpenAI/Anthropic-compatible endpoints

Topics
python oauth sqlalchemy dashboard load-balancer openai anthropic claude rate-limit api-proxy codex fastapi usage-tracking chatgpt opencode openclaw

Resources
Homepage https://github.com/rails-so/agent-lb
Repository https://github.com/rails-so/agent-lb
Issues https://github.com/rails-so/agent-lb/issues
Releases https://github.com/rails-so/agent-lb/releases
Discussions https://github.com/rails-so/agent-lb/discussions
Security https://github.com/rails-so/agent-lb/security/advisories/new
-->

# agent-lb

Load balancer for ChatGPT and Claude accounts. Pool multiple accounts, track usage, manage API keys, view everything in a dashboard.

## 🤖 Agents look here

**Humans:** don't read further — paste this into your coding agent (Claude Code, Codex
CLI, Cursor, …) and let it drive. **Agents:** your entrypoints are
[GETTING-STARTED.md](GETTING-STARTED.md) (setup runbook) and [AGENTS.md](AGENTS.md)
(working on the codebase); setup and operations never require the dashboard.

```text
Clone https://github.com/rails-so/agent-lb into ~/repos/agent-lb, cd into it, and read
GETTING-STARTED.md. Follow it top to bottom to set me up:

1. Install dependencies and start the local agent-lb service.
2. Walk me through connecting my Claude/ChatGPT accounts ONE AT A TIME — for each
   account give me the browser URL, wait for me to approve (and paste back the code
   where required), confirm it connected, then move to the next.
3. When wiring Claude Code, never set ANTHROPIC_AUTH_TOKEN or ANTHROPIC_API_KEY;
   use the agent-lb base URL or launcher only so subscription billing stays intact.
4. Wire up my CLI clients (show exact dotfile edits and ask before applying them).
5. Finish by probing every account with a real request and telling me each account's
   state per [docs/account-health.md](docs/account-health.md) (usable / unsubscribed / disconnected),
   plus a short status summary of service, accounts, and wired clients.

If anything is already installed or running, detect it and skip ahead.
```

The full walkthrough lives in [GETTING-STARTED.md](GETTING-STARTED.md). If your agent is
Claude Code or Codex launched inside the repo, saying **"get started"** triggers the
`get-started` skill, which follows the same runbook.

For post-setup account-specific work — quota reset checks, stuck or rate-limited
account triage, billing/subscription changes, pause/reactivate routing,
verification, or browser-profile work — say **"account operator"**. Repo-aware
agents should use the `agent-lb-account-operator` skill and local
`.agent-lb/account-profiles.json` registry for that work.

| ![dashboard](docs/screenshots/dashboard.jpg) | ![accounts](docs/screenshots/accounts.jpg) |
| :------------------------------------------: | :----------------------------------------: |

<details>
<summary>More screenshots</summary>

|                  Settings                  |                Login                 |
| :----------------------------------------: | :----------------------------------: |
| ![settings](docs/screenshots/settings.jpg) | ![login](docs/screenshots/login.jpg) |

|                    Dashboard (dark)                    |                   Accounts (dark)                    |                   Settings (dark)                    |
| :----------------------------------------------------: | :--------------------------------------------------: | :--------------------------------------------------: |
| ![dashboard-dark](docs/screenshots/dashboard-dark.jpg) | ![accounts-dark](docs/screenshots/accounts-dark.jpg) | ![settings-dark](docs/screenshots/settings-dark.jpg) |

</details>

## Features

<table>
<tr>
<td><b>Account Pooling</b><br>Load balance across multiple ChatGPT and Claude accounts</td>
<td><b>Usage Tracking</b><br>Per-account tokens, cost, 28-day trends</td>
<td><b>API Keys</b><br>Per-key rate limits by token, cost, window, model</td>
</tr>
<tr>
<td><b>Dashboard Auth</b><br>Password + optional TOTP</td>
<td><b>Client-compatible</b><br>Codex CLI, Claude Code, OpenCode, OpenClaw, and SDKs</td>
<td><b>Auto Model Sync</b><br>Available models fetched from upstream</td>
</tr>
</table>

## Check quota without making a model call

```bash
agent-lb status
agent-lb status --provider anthropic --model claude-fable-5-1 --thinking --json
```

These commands read the running service; they do not start a server, make inference
calls, or block work. Use the reported windows, resets, and model-specific reasons
to plan work. Low headroom is information, not permission to deny a dispatch.
A successful status read exits 0 even when quota is exhausted; service or telemetry
errors exit 2. Unknown or stale telemetry is not proof that an account is exhausted.
The snapshot is not a reservation or a guarantee that the next request will succeed.
Actual provider limits, authentication, and explicitly configured spending limits
still apply. Set `AGENT_LB_BASE_URL` or pass `--base-url` for a non-default service.
From a checkout without a PATH install, use `.venv/bin/agent-lb status`.
`scripts/install-status-cli.sh` puts `agent-lb` in `~/.local/bin` without restarting
the service or replacing an unmanaged command (set `AGENT_LB_REMOTE_HOST` to query a
remote host over SSH when no local runtime is installed).

## Quick Start (Linux & macOS)

### Source checkout

```bash
git clone https://github.com/rails-so/agent-lb.git
cd agent-lb
uv sync
scripts/install-service.sh
```

`scripts/install-service.sh` installs a `systemd --user` service on Linux or a `launchd`
LaunchAgent on macOS and waits for `/health/ready`. Verify with:

```bash
curl -fsS http://127.0.0.1:2455/health/ready
.venv/bin/agent-lb status --json
```

Source checkout starts the API/service. A git clone does not include built
dashboard assets; connect accounts from the CLI with
[`GETTING-STARTED.md` step 4](GETTING-STARTED.md#4-connect-accounts--one-at-a-time):

```bash
scripts/anthropic-auth.sh start
scripts/openai-auth.sh start
```

To use the dashboard from a source checkout, build the frontend and restart the
service:

```bash
cd frontend && bun install && bun run build
cd ..
scripts/install-service.sh
```

## Remote Setup

When accessing the dashboard remotely for the first time, a bootstrap token is required to set the initial password.

**Auto-generated (default):** On first startup (no password configured), the server generates a one-time token and prints it to logs:

```bash
docker logs agent-lb
# ============================================
#   Dashboard bootstrap token (first-run):
#   <token>
# ============================================
```

Open the dashboard → enter the token + new password → done. The token is shared across replicas and remains valid until a password is set. In multi-replica setups, replicas must share the same encryption key (the Helm chart default) for restart recovery to work.

**Manual token:** To use a fixed token instead, set the env var before starting:

```bash
docker run -d --name agent-lb \
  -e AGENT_LB_DASHBOARD_BOOTSTRAP_TOKEN=your-secret-token \
  -p 2455:2455 -p 1455:1455 \
  -v agent-lb-data:/var/lib/agent-lb \
  ghcr.io/rails-so/agent-lb:1.20.0-beta.3
```

**Local access** (localhost) bypasses bootstrap entirely — no token needed.

## Client Setup

[Client setup](CLIENT-SETUP.md) covers Codex CLI, Claude Code, SDKs, OpenCode, and OpenClaw.

## macOS Menu Bar App

A native macOS 26 menu bar companion (`clients/macos-menubar/`) puts the
dashboard's vitals one click away: a status-bar ring gauge that drains with
the pool's 5-hour window, a compact pool strip with 5-hour / weekly gauges and
burn pace, a provider scope control that filters every stat like the
dashboard, a one-line-per-account list with status/sort/search filtering and
pause/reactivate, a collapsible recent-request ticker, and
service start/restart/stop via launchd.

```bash
cd clients/macos-menubar
make install   # build, bundle, and register as a login LaunchAgent (starts now + at every login)
```

`make install` is the supported way to run it: it copies the bundle to
`~/Applications/AgentLB.app` (internal disk, and the folder Raycast and
Spotlight index, so "AgentLB" opens from either) and registers that copy in
the GUI launchd domain, which makes startup automatic at login. The
LaunchAgent waits for ControlCenter before starting the app: launched too
early at login, or with `open` from an SSH session, the process runs but the
menu bar item never registers on macOS 26. As a second guard the app checks
for its own status item 15 s and 45 s after launch and exits 3 when it is
missing, and launchd (`KeepAlive` on non-zero exit) relaunches it; a counter
in `~/Library/Application Support/AgentLB/` caps this at five consecutive
relaunches. If the icon ever vanishes:

```bash
launchctl kickstart -k gui/$(id -u)/so.rails.agent-lb.menubar
```

Build notes: the bundle carries an ad-hoc signature (`codesign --sign -`), valid
only on the machine that built it; Gatekeeper elsewhere rejects it, and any
entitlement needs a real signing identity. Notarized distribution would mean an
Xcode project with a Developer ID certificate and `xcrun notarytool submit`.
`CFBundleExecutable` must match the binary name exactly. Launch at login
(`SMAppService.mainApp`) works only from `AgentLB.app`, never from a bare
`swift run`, so test it with `make run`. The LaunchAgent runs the copy in
`~/Applications` because launchd cannot reliably exec from an external volume at
login; `make install-agent APP_PATH=/some/other/AgentLB.app` overrides it.

`make uninstall` removes the agent; `make test` runs the unit suite.

**Remote machines (Tailscale):** copy `AgentLB.app` anywhere (e.g.
`~/Applications`), point it at the service host, and register the agent for
the copied path:

```bash
defaults write so.rails.agent-lb.menubar baseURL "https://<host>.<tailnet>.ts.net:2455"
make install-agent APP_PATH=$HOME/Applications/AgentLB.app
```

When the base URL isn't local the app runs in remote mode: the header shows
the host and the launchd service controls hide. If your menu bar is full
(notched MacBooks hide overflow items), nudge the icon right of the notch:

```bash
defaults write so.rails.agent-lb.menubar "NSStatusItem Preferred Position Item-0" -float 220
```

## API Key Authentication

API key auth is **disabled by default**. In that mode, only local requests to the protected proxy routes can
proceed without a key; non-local requests are rejected until proxy authentication is configured. Enable it in
**Settings → API Key Auth** on the dashboard when clients connect remotely or through Docker, VM, or container
networking that appears non-local to the service.

When enabled, clients must pass a valid API key as a Bearer token:

```
Authorization: Bearer sk-clb-...
```

The protected proxy routes covered by this setting are:

- `/v1/*` (except `/v1/usage`, which always requires a valid key)
- `/backend-api/codex/*`
- `/backend-api/transcribe`

**Creating keys**: Dashboard → API Keys → Create. The full key is shown **only once** at creation. Keys support optional expiration, model restrictions, and rate limits (tokens / cost per day / week / month).

## Configuration

Environment variables with `AGENT_LB_` prefix or `.env.local`. See [`.env.example`](.env.example).
SQLite is the default database backend; PostgreSQL is optional via `AGENT_LB_DATABASE_URL` (for example `postgresql+asyncpg://...`).

File-backed SQLite retains **8 foreground and 4 background connections** by default, down from 15 per pool.
Under load, the pools can open 6 extra foreground and 8 extra background connections, for totals of 14 and 12.
The pools reuse these connections across closely spaced bursts.
After 10 seconds without demand for the extra capacity, the pool starts closing excess idle connections.
On Linux with glibc, if both pools are idle when retirement finishes, a worker thread asks glibc to
return unused memory to the operating system.
If you set only `AGENT_LB_DATABASE_POOL_SIZE`, both pools still use that size.
For example, setting it to 4 gives you 4 foreground and 4 background connections.
Set `AGENT_LB_DATABASE_BACKGROUND_POOL_SIZE` to override the background size independently.
Set `AGENT_LB_DATABASE_MAX_OVERFLOW` to override both overflow limits.
`AGENT_LB_DATABASE_BACKGROUND_MAX_OVERFLOW` takes precedence for the background pool.
PostgreSQL pool defaults are unchanged.

`AGENT_LB_DATABASE_SQLITE_CACHE_MIB` sets the SQLite page cache target for each foreground and background
pool connection. The default has dropped from **64 MiB to 1 MiB per connection** to reduce memory use
when multiple connections are active. A smaller cache can increase read traffic on repeated dashboard queries.
To restore the previous target, set `AGENT_LB_DATABASE_SQLITE_CACHE_MIB=64` and restart agent-lb.

Dashboard requests for the same receipt page, receipt summary or usage summary share an in-progress
read when their query strings match within the same app and event loop. The next request after
completion starts a new read. Account and pool lists are read independently. On file-backed SQLite,
latest-window and bulk usage queries use the caller's session connection. Bulk history reads stream
all matching rows in batches of 128.

To keep accounts in reserve, set `AGENT_LB_POOL_RESERVE_ACCOUNT_IDS` in the private environment of each
proxy to a comma-separated list of exact local account IDs. Leave it empty for normal routing.
The load balancer prefers healthy, eligible accounts outside the list, including when a sticky session
returns from reserve. When all other eligible accounts are unavailable or draining (by default at
85% short-window or 90% long-window usage), healthy reserves can take the full load. If neither group
is healthy, normal fallback rules apply. Caller restrictions and explicit single-account scopes still apply.

To keep part of a Claude account for its owner's own apps, set `AGENT_LB_POOL_RESERVE_FLOORS` to
`local-account-id=20`. Agents then use that account only when no other account can serve them, and stop when 20%
of either the short or the weekly window is left. They also stop when the last usage reading is older than 30
minutes. Sticky sessions and thread continuations follow the same rule. Refusals carry the reset time. Requests
whose Claude Code entrypoint is listed in `AGENT_LB_POOL_RESERVE_OWNER_ENTRYPOINTS` (default `local_projects`,
Claude Projects) may use the remainder. Traffic that goes straight to Anthropic never passes the floor. Set the
same value on every proxy that can use the account. The headroom guard for callers without an API key still
applies first; set `AGENT_LB_PROXY_UNAUTHENTICATED_HEADROOM_FLOOR_PERCENT=0` if those callers include the owner.

The Docker Compose `postgres` profile uses the Postgres 18 image and mounts the named data volume at
`/var/lib/postgresql`, the parent of the image's versioned `PGDATA` directory.

Existing Postgres 16 compose volumes must be upgraded before the Postgres 18 container starts:

```bash
docker compose --profile postgres stop postgres
docker run --rm -v agent-lb-postgres-data:/var/lib/postgresql -v "$PWD:/backup" alpine \
  tar -C /var/lib/postgresql -czf /backup/agent-lb-postgres-data-before-pg18.tgz .
docker compose --profile postgres-upgrade run --rm postgres-upgrade
docker compose --profile postgres up -d postgres
```

The `postgres-upgrade` profile runs `pg_upgrade` in one-shot mode against the same named volume and exits after the
data directory has been upgraded to the Postgres 18 layout. Because that helper mounts and rewrites the operator's
database volume, Compose pins the helper image by digest; refresh and review the digest deliberately when changing the
helper image tag. Keep the backup until the application has started and `agent-lb-db check` succeeds against the
upgraded database.

The normal `postgres` service refuses to start when it detects the old root-level `PG_VERSION` file from a pre-18
Compose volume. If that guard fires, run the `postgres-upgrade` profile above before starting Postgres again.
It also refuses nested `/var/lib/postgresql/data` directories that still report a pre-18 major version, because those
layouts need an explicit pg_upgrade before the Postgres 18 container can safely open them.

### Dashboard authentication modes

`agent-lb` supports three dashboard auth modes via environment variables:

- `AGENT_LB_DASHBOARD_AUTH_MODE=standard` — built-in dashboard password with optional TOTP from the Settings page.
- `AGENT_LB_DASHBOARD_AUTH_MODE=trusted_header` — trust a reverse-proxy auth header such as Authelia's `Remote-User`, but only from `AGENT_LB_FIREWALL_TRUSTED_PROXY_CIDRS`. Built-in password/TOTP remain available as an optional fallback, and password/TOTP management still requires a fallback password session.
- `AGENT_LB_DASHBOARD_AUTH_MODE=disabled` — fully bypass dashboard auth. Use only behind network restrictions or external auth. Built-in password/TOTP management is disabled in this mode.

`trusted_header` mode also requires:

```bash
AGENT_LB_FIREWALL_TRUST_PROXY_HEADERS=true
AGENT_LB_FIREWALL_TRUSTED_PROXY_CIDRS=172.18.0.0/16
AGENT_LB_DASHBOARD_AUTH_PROXY_HEADER=Remote-User
```

If the trusted header is missing and no fallback password is configured, the dashboard fails closed and shows a reverse-proxy-required message instead of loading the UI.

### Docker examples

**Authelia / trusted header**

```bash
docker run -d --name agent-lb \
  -p 2455:2455 -p 1455:1455 \
  -e AGENT_LB_DASHBOARD_AUTH_MODE=trusted_header \
  -e AGENT_LB_DASHBOARD_AUTH_PROXY_HEADER=Remote-User \
  -e AGENT_LB_FIREWALL_TRUST_PROXY_HEADERS=true \
  -e AGENT_LB_FIREWALL_TRUSTED_PROXY_CIDRS=172.18.0.0/16 \
  -v agent-lb-data:/var/lib/agent-lb \
  ghcr.io/rails-so/agent-lb:1.20.0-beta.3
```

**Hard override / no app-level dashboard auth**

```bash
docker run -d --name agent-lb \
  -p 2455:2455 -p 1455:1455 \
  -e AGENT_LB_DASHBOARD_AUTH_MODE=disabled \
  -v agent-lb-data:/var/lib/agent-lb \
  ghcr.io/rails-so/agent-lb:1.20.0-beta.3
```

For Helm, pass the same values through `extraEnv`.

## Data

| Environment | Path                 |
| ----------- | -------------------- |
| Local / uvx | `~/.agent-lb/`       |
| Docker      | `/var/lib/agent-lb/` |

Backup this directory to preserve your data.

## Troubleshooting

- [Usage and quota - why does agent-lb still say `rate_limited` when Codex Desktop says reset?](openspec/specs/usage-refresh-policy/context.md)

## Development & Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) and [docs/KEEP-LIST.md](docs/KEEP-LIST.md).

```bash
# Docker
docker compose watch

# Local
uv sync --dev --frozen && cd frontend && bun install --frozen-lockfile && cd ..
./check
uv run fastapi run app/main.py --reload        # backend :2455
cd frontend && bun run dev                     # frontend :5173
```
