# Client Setup

Point any OpenAI-compatible client at codex-lb. If [API key auth](api-keys.md) is enabled, pass a key from the dashboard as a Bearer token.

Model availability is discovered from the upstream Codex model catalog and can vary by account plan, workspace, rollout, and upstream deprecation state. Prefer the live `GET /v1/models` or `GET /backend-api/codex/models` response over a copied static table when configuring clients or API-key model allowlists.

Codex non-streaming `gpt-image-2` requests use the native Images endpoints without a text host. Streaming, legacy models and `/v1/images/*` use the Responses adapter. There is no cross-API retry.

Images use a separate compatibility route: `gpt-image-*` models may be absent
from that catalog even when `POST /v1/images/generations` and
`POST /v1/images/edits` are available. Do not use catalog absence alone to
diagnose missing image support. See the
[Images API example and troubleshooting notes](https://github.com/Soju06/codex-lb/blob/main/openspec/specs/images-api-compat/context.md#model-discovery-and-direct-api-example).

The examples use `gpt-6-astra` for complex reasoning and coding, following [OpenAI's model guidance](https://developers.openai.com/api/docs/guides/latest-model). `gpt-5.6-terra` and `gpt-5.6-luna` remain alternative examples. Confirm that your live model catalog includes each selected model before using these configs.

The client budgets below are conservative example settings, not Astra's maximum context or output limits. The [872k opt-in](#opting-into-the-872k-context-window) is an example for models whose live Codex catalog entry reports an 872,000-token `max_context_window` above their default `context_window`. For other models, use their own advertised limits. Existing pinned model IDs remain valid only while your upstream account serves them; retired slugs such as `gpt-5.3-codex`, `gpt-5.3-codex-spark`, and `gpt-5.1-codex-mini` were dropped from the upstream bundled catalog and should no longer be used in new configs.

| Client | Endpoint | Config |
|--------|----------|--------|
| [Codex CLI](#codex-cli-ide-extension) | `http://127.0.0.1:2455/backend-api/codex` | `~/.codex/config.toml` |
| [OpenCode](#opencode) | `http://127.0.0.1:2455/v1` | `~/.config/opencode/opencode.json` |
| [OpenClaw](#openclaw) | `http://127.0.0.1:2455/v1` | `~/.openclaw/openclaw.json` |
| [Hermes Agent](#hermes-agent) | `http://127.0.0.1:2455/v1` | `~/.hermes/config.yaml` |
| [OpenAI Python SDK](#openai-python-sdk) | `http://127.0.0.1:2455/v1` | Code |

## Codex CLI / IDE Extension

`gpt-6-astra` requires Codex CLI **0.153.0 or newer**; this example's `model_catalog_url` setting requires **0.156.0 or newer**. Check `codex --version` before using the example.

For non-Codex clients, codex-lb presents its own Codex version to upstream.
If upstream asks for a newer Codex version for one of these requests, check
the gateway's Codex version lookup and fallback version.

`~/.codex/config.toml`:

```toml
model = "gpt-6-astra"
model_reasoning_effort = "xhigh"
model_provider = "codex-lb"

[features]
api_key_model_discovery = true

[model_providers.codex-lb]
name = "openai"  # required — enables remote /responses/compact. Lowercase since Codex 2026-05-23; older "OpenAI" stops resolving gpt-5.5
base_url = "http://127.0.0.1:2455/backend-api/codex"
model_catalog_url = "http://127.0.0.1:2455/backend-api/codex/models"
wire_api = "responses"
supports_websockets = true
supports_standalone_web_search = true # requires codex-lb >= 1.22.0
requires_openai_auth = true # required for codex app
```

### Model discovery in the Codex app

For a custom provider using API-key authentication through `env_key`, set an
explicit `model_catalog_url` in that provider's table. Keep
`features.api_key_model_discovery` enabled. Codex 0.166.0 enables it by default,
and the example also sets it explicitly for clients such as 0.159.0.
An API key alone leaves discovery on the bundled catalog, which can omit models
codex-lb already advertises. Selecting a model with `model = "..."` does not
refresh the picker. See the
[Codex gateway documentation](https://learn.chatgpt.com/docs/enterprise/roll-out-a-gateway#implement-the-catalog-endpoint).

The examples use loopback HTTP. For a remote installation, use HTTPS for
both URLs and keep them on the same origin (scheme, host, and port). Merge
these keys into existing `[features]` and provider
tables rather than duplicating the tables, then fully quit and reopen the
Codex app. See the [model discovery context](https://github.com/Soju06/codex-lb/blob/main/openspec/specs/model-catalog-compat/context.md#codex-client-discovery)
for the client-side conditions and verification scope.
### Native web search

`supports_standalone_web_search = true` declares that the custom provider supports
Codex's standalone search endpoint; it requires codex-lb >= 1.22.0.
Custom providers default this capability to `false`, so `--search` alone may not
make native search available. Use `codex --search` for live search in one session,
or set `web_search = "live"` at the top level of `config.toml` for a persistent
preference. This provider capability is separate from the experimental
`[features].standalone_web_search` flag; enabling that feature flag is not part
of this setup. The Codex version and selected model must also support standalone
search. See [OpenAI's web-search documentation](https://learn.chatgpt.com/docs/web-search)
and the [standalone search proxy specification](https://github.com/Soju06/codex-lb/blob/main/openspec/specs/responses-api-compat/spec.md#requirement-standalone-codex-web-search-is-forwarded-faithfully).

### Opting into the 872k context window

Check your selected model in `GET /backend-api/codex/models` before using
this example. It assumes `context_window = 272000` and
`max_context_window = 872000`. The Codex CLI uses the advertised default
unless you raise it in `~/.codex/config.toml` (top level, before any
`[section]` header). If your model advertises a different ceiling, use that
model's limit instead:

```toml
model_context_window = 872000
```

- Values above `max_context_window` are clamped to it: `model_context_window =
  1000000` resolves to 872,000 and does not unlock a 1M window.
- Leave `model_auto_compact_token_limit` unset. Codex auto-compacts at 90% of
  the resolved window — 784,800 tokens here — and clamps any larger configured
  value down to that, so setting `900000` is a no-op. Set it only to compact
  *earlier*.
- Cost: input beyond the 272,000-token threshold is metered at the upstream
  long-context rate. That threshold is why 272,000 stays the default.

These keys are Codex-CLI-only. `/v1/models` reports the default
input budget, not the ceiling. The OpenCode and OpenClaw examples below use
conservative client budgets; adjust them against your selected model's live catalog entry.

### Daybreak Blue profile (Trusted Access)

Use a separate provider for authorized defensive cybersecurity work. The
ordinary `codex-lb` provider above must remain free of the capability header;
adding it there would classify every request as requiring the restricted pool.

First add this opt-in provider to the same machine-local
`~/.codex/config.toml`:

```toml
[model_providers.codex-lb-daybreak-blue]
name = "openai"
base_url = "http://127.0.0.1:2455/backend-api/codex"
model_catalog_url = "http://127.0.0.1:2455/backend-api/codex/models"
wire_api = "responses"
env_key = "CODEX_LB_API_KEY"
supports_websockets = true
requires_openai_auth = true
http_headers = { "X-Codex-LB-Required-Capability" = "trusted_cyber" }
```

Then create `~/.codex/daybreak-blue.config.toml`:

```toml
model = "gpt-5.6-sol"
model_provider = "codex-lb-daybreak-blue"
```

Activate it explicitly for the task or orchestration root that needs the
restricted route:

```bash
export CODEX_LB_API_KEY="sk-clb-..." # key from the dashboard
codex --profile daybreak-blue
codex exec --profile daybreak-blue "<authorized defensive task>"
```

Current Codex versions load named profiles from sibling
`<profile>.config.toml` files; legacy `[profiles.<name>]` tables are no longer
selected. Provider and profile keys are machine-local, so a project
`.codex/config.toml` cannot activate this route. See the official
[Codex profile documentation](https://learn.chatgpt.com/docs/config-file/config-advanced#profiles).

The static header is an authenticated routing requirement, not a grant. Use
this profile only when the selected identity and ChatGPT workspace or API
organization/project are already approved for the intended Codex product
surface. The dedicated provider always supplies a Codex LB API key because
unauthenticated capability carriers are rejected even on a local deployment.
When the capability header is present, Codex LB validates that key for the
request even if global API-key auth is disabled; ordinary requests without the
header keep the deployment's normal auth behavior. Current Codex clients may
fall back from WebSocket to HTTP even when `supports_websockets = true`, and
static provider headers also accompany control and Images requests. Codex LB
authenticates capability-bearing HTTP and non-Responses WebSocket requests and
then rejects them with `required_capability_transport_unsupported` before
account selection or upstream dispatch. This includes Responses/compact HTTP
fallback, Codex control, admission, warmup, files, transcription, Chat
Completions, Images, reset-credit consume, and Live WebSockets; Chat Completions
is guarded defensively if a provider client reaches that equivalent routing
sink. Authenticated `/models` initialization and local API-key usage or
reset-credit listings remain available because they do not route an upstream
account. Restore direct Responses WebSocket availability
instead of removing the carrier or retrying through ordinary HTTP. Codex LB
narrows a direct WebSocket turn's first and later account selections to eligible accounts already marked
`security_work_authorized`; if none are available, it fails closed without
ordinary fallback. Selecting `gpt-6-astra` by itself does not activate this
path. A model name or alias does not grant Trusted Access authorization. See
OpenAI's
[Trusted Access guidance](https://developers.openai.com/api/docs/guides/safety-checks/cybersecurity#authorized-access-and-agentic-workflows).

Complete inert examples are available as
[`config.toml`](examples/codex/config.toml) and
[`daybreak-blue.config.toml`](examples/codex/daybreak-blue.config.toml). To
roll back, stop using `--profile daybreak-blue`, remove the profile file, and
optionally remove only the `codex-lb-daybreak-blue` provider block. No server or
database change is required.

This documented `requires_openai_auth = true` setup makes the provider eligible
for Codex's built-in `$imagegen` tool, but the Daybreak carrier is intentionally
rejected on the Images HTTP routes before their ordinary account-routing
pipeline. Consequently `$imagegen` fails closed inside the Daybreak profile;
do not remove the carrier to make it work during a restricted task. Use the
ordinary provider only for separate work that does not require Daybreak
routing. Provider configurations that intentionally skip OpenAI login have a
different eligibility path; see the [Images compatibility context](https://github.com/Soju06/codex-lb/blob/main/openspec/specs/images-api-compat/context.md#codex-provider-eligibility).

### WebSocket transport

Optional: pin native upstream WebSockets for Codex streaming while keeping `codex-lb` pooling.
The upstream stream transport is a dashboard setting: Settings → Routing → Upstream stream
transport (`auto`, `http`, or `websocket`). It applies without a restart and is the only place
this value is configured; there is no environment variable for it.

`auto` is the default and uses native WebSockets for native Codex headers or models that prefer them.

Note: Codex itself does not currently expose a stable documented
`wire_api = "websocket"` or WebSocket-only provider mode.
`supports_websockets = true` enables WebSocket attempts but does not disable
HTTP fallback. Removed `responses_websockets` feature flags are not a
fail-closed transport control.

If HTTP Responses requests can use an outbound WebSocket, set
`WSS_PROXY=http://your-proxy:port` in the codex-lb environment as well as
`HTTPS_PROXY`. The aiohttp path used for HTTP-to-WSS streaming looks up the proxy
by the upstream URL scheme. With only `HTTPS_PROXY` configured it can try to
resolve the upstream host directly and fail in a proxy-only Docker network.
If you also export `wss_proxy`, give it the same value.

Upstream websocket handshakes automatically honor standard proxy environment variables when they are
present. `wss://` handshakes check `wss_proxy`, `socks_proxy`, `https_proxy`, and `all_proxy`;
plain `ws://` handshakes also check `ws_proxy` and `http_proxy`. Set
`CODEX_LB_UPSTREAM_WEBSOCKET_TRUST_ENV=false` only when websocket handshakes must bypass those
environment proxies and connect directly.

### With API key auth

When [API key auth](api-keys.md) is enabled:

```toml
[features]
api_key_model_discovery = true

[model_providers.codex-lb]
name = "openai"
base_url = "http://127.0.0.1:2455/backend-api/codex"
model_catalog_url = "http://127.0.0.1:2455/backend-api/codex/models"
wire_api = "responses"
env_key = "CODEX_LB_API_KEY"
supports_websockets = true
supports_standalone_web_search = true # requires codex-lb >= 1.22.0
requires_openai_auth = true # required for codex app
```

```bash
export CODEX_LB_API_KEY="sk-clb-..."   # key from dashboard
codex
```

### Desktop app: restoring Dot (optional)

Some Codex desktop builds hide the Dot sidebar entry when `model_provider` is set to a custom provider ID such as `codex-lb`. In [issue #2669](https://github.com/Soju06/codex-lb/issues/2669), a user reported that keeping the built-in `openai` provider ID and pointing it at codex-lb brought Dot back while coding requests still routed through codex-lb. See the [Responses API compatibility context](https://github.com/Soju06/codex-lb/blob/main/openspec/specs/responses-api-compat/context.md#codex-desktop-restoring-dot) for the owning capability notes.

Use this only for a trusted, loopback-only proxy with API key auth disabled, with Codex signed in to ChatGPT. It does not carry over an API key or custom headers from the inactive provider block, so if you use [API key auth](api-keys.md), keep your existing configuration and do not disable authentication to apply this.

1. Back up `~/.codex/config.toml`.
2. Set these top-level keys, above any `[table]` header:

   ```toml
   model_provider = "openai"
   openai_base_url = "http://127.0.0.1:2455/backend-api/codex"
   ```

3. Keep your existing `[model_providers.codex-lb]` block so you can roll back.
4. Let active work finish, then fully quit and reopen the desktop app.

To roll back, restore your previous `model_provider` and `openai_base_url` values and restart the app. Changing the provider ID affects provider-filtered history lists: when switching to this `openai` recipe, you can retag prior `codex-lb` sessions with `codex-lb codex-sessions retag --from codex-lb --to openai --dry-run`, review the match count, and then apply with `--yes`. If you roll back to `codex-lb`, note that running the reverse command (`--from openai --to codex-lb`) is not a selective undo: it retags **all** sessions tagged `openai`, including sessions that already had `openai` before this workaround (moving those to `codex-lb` and out of `openai`-filtered history). Always run `--dry-run` first and review the match count; a real `--yes` run creates a backup under `backups/provider-retag/` in the selected Codex home (`~/.codex` by default, or the `--codex-home` directory passed to the command) before changing any files, and restoring that backup undoes the entire run. Restoring the backup overwrites the matched session files, `session_index.jsonl`, and `state_*.sqlite` databases with their pre-retag contents, so any later changes are lost—with Codex stopped, copy the current `sessions/` directory, `session_index.jsonl`, and each `state_*.sqlite`, `state_*.sqlite-wal`, and `state_*.sqlite-shm` file that exists out of the selected Codex home before restoring; after that copy completes, for each `state_*.sqlite` database present in the backup directory, remove only its `state_<name>.sqlite-wal` and `state_<name>.sqlite-shm` files from the selected Codex home before copying that backup database into place so unmatched databases keep their live WAL and SHM sidecars. See [session retagging](#migrating-from-direct-openai-session-retagging) for backups and details.

Reported on the macOS desktop app (build 26.1021.31345) with codex-lb 1.24.0. Not verified on other platforms or builds, and native voice was not tested.

### Verify WebSocket transport

Use a one-off debug run:

```bash
RUST_LOG=debug codex exec "Reply with OK only."
```

Healthy websocket signals:

- CLI logs contain `connecting to websocket` and `successfully connected to websocket`
- `codex-lb` logs show `WebSocket /backend-api/codex/responses`
- `codex-lb` logs do **not** show fallback `POST /backend-api/codex/responses` for the same run

If you run `codex-lb` behind a reverse proxy, make sure it forwards WebSocket upgrades — see [Remote Access](deployment/remote.md).

### Migrating from direct OpenAI (session retagging)

`codex resume` filters by `model_provider`; old sessions won't appear until you re-tag them. Use the built-in retag command instead of editing Codex files by hand; see [Codex session retagging](https://github.com/Soju06/codex-lb/blob/main/openspec/specs/runtime-portability/context.md#codex-session-retagging) for backups, Docker, WSL, and rollback details.

```bash
# Preview what will change first.
codex-lb codex-sessions retag --from openai --to codex-lb --dry-run

# Then close Codex/Codex CLI and apply the retag.
codex-lb codex-sessions retag --from openai --to codex-lb --yes
```

| Dry run (Docker) | Apply (Docker) |
|:---:|:---:|
| ![retag dry run in Docker](screenshots/codex-session-retag-docker-dry-run.png) | ![retag apply in Docker](screenshots/codex-session-retag-docker-apply.png) |

| Dry run (WSL) | Apply (WSL) |
|:---:|:---:|
| ![retag dry run in WSL](screenshots/codex-session-retag-wsl-dry-run.png) | ![retag apply in WSL](screenshots/codex-session-retag-wsl-apply.png) |

## OpenCode

!!! important
    Use the built-in `openai` provider with `baseURL` override — not a custom provider with `@ai-sdk/openai-compatible`. Custom providers use the Chat Completions API which **drops reasoning/thinking content**. The built-in `openai` provider uses the Responses API, which properly preserves `encrypted_content` and multi-turn reasoning state.

Before starting, please ensure that all existing OpenAI credentials are cleared in `~/.local/share/opencode/auth.json`.
You can clean the config by using this one-liner:

```bash
jq 'del(.openai)' ~/.local/share/opencode/auth.json > auth.json.tmp && mv auth.json.tmp ~/.local/share/opencode/auth.json
```

`~/.config/opencode/opencode.json`:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "provider": {
    "openai": {
      "options": {
        "baseURL": "http://127.0.0.1:2455/v1",
        "apiKey": "{env:CODEX_LB_API_KEY}"
      },
      "models": {
        "gpt-6-astra": {
          "name": "GPT-6 Astra",
          "reasoning": true,
          "options": { "reasoningEffort": "xhigh", "reasoningSummary": "detailed" },
          "limit": { "context": 272000, "output": 65536 }
        },
        "gpt-5.6-terra": {
          "name": "GPT-5.6-Terra",
          "reasoning": true,
          "options": { "reasoningEffort": "high", "reasoningSummary": "detailed" },
          "limit": { "context": 272000, "output": 65536 }
        },
        "gpt-5.6-luna": {
          "name": "GPT-5.6-Luna",
          "reasoning": true,
          "options": { "reasoningEffort": "medium", "reasoningSummary": "detailed" },
          "limit": { "context": 272000, "output": 65536 }
        },
        "gpt-5.5": {
          "name": "GPT-5.5",
          "reasoning": true,
          "options": { "reasoningEffort": "high", "reasoningSummary": "detailed" },
          "limit": { "context": 272000, "output": 65536 }
        }
      }
    }
  },
  "model": "openai/gpt-6-astra"
}
```

This overrides the built-in `openai` provider's endpoint to point at codex-lb while keeping the Responses API code path that handles reasoning properly.

```bash
export CODEX_LB_API_KEY="sk-clb-..."   # key from dashboard
opencode
```

## OpenClaw

`~/.openclaw/openclaw.json`:

```jsonc
{
  "agents": {
    "defaults": {
      "model": { "primary": "codex-lb/gpt-6-astra" },
      "models": {
        "codex-lb/gpt-6-astra": { "params": { "cacheRetention": "short" } },
        "codex-lb/gpt-5.6-terra": { "params": { "cacheRetention": "short" } },
        "codex-lb/gpt-5.6-luna": { "params": { "cacheRetention": "short" } }
      }
    }
  },
  "models": {
    "mode": "merge",
    "providers": {
      "codex-lb": {
        "baseUrl": "http://127.0.0.1:2455/v1",
        "apiKey": "${CODEX_LB_API_KEY}",   // or "dummy" if API key auth is disabled
        "api": "openai-responses",
        "models": [
          {
            "id": "gpt-6-astra",
            "name": "gpt-6-astra (codex-lb)",
            "contextWindow": 272000,
            "contextTokens": 272000,
            "maxTokens": 4096,
            "input": ["text"],
            "reasoning": false
          },
          {
            "id": "gpt-5.6-terra",
            "name": "gpt-5.6-terra (codex-lb)",
            "contextWindow": 272000,
            "contextTokens": 272000,
            "maxTokens": 4096,
            "input": ["text"],
            "reasoning": false
          },
          {
            "id": "gpt-5.6-luna",
            "name": "gpt-5.6-luna (codex-lb)",
            "contextWindow": 272000,
            "contextTokens": 272000,
            "maxTokens": 4096,
            "input": ["text"],
            "reasoning": false
          }
        ]
      }
    }
  }
}
```

Set the env var or replace `${CODEX_LB_API_KEY}` with a key from the dashboard. If API key auth is disabled,
local requests can omit the key, but non-local requests are still rejected until proxy authentication is configured.

The `/v1` route is the simplest OpenAI-compatible setup. If your OpenClaw build uses a Codex-native provider path such as `openai-codex-responses` and needs Codex-style usage/accounting behavior, point that provider at `http://127.0.0.1:2455/backend-api/codex` instead. For third-party Codex-compatible backends, the client must allow opaque bearer-token passthrough and should only send `chatgpt-account-id` when it actually decoded one from an official ChatGPT/Codex token.

## Hermes Agent

[Hermes Agent](https://github.com/NousResearch/hermes-agent) works with any model provider; point a named custom provider at codex-lb with the `codex_responses` API mode so multi-turn reasoning state is preserved over the Responses API (the plain `chat_completions` mode drops reasoning content, same caveat as OpenCode).

`~/.hermes/config.yaml`:

```yaml
custom_providers:
  - name: codex-lb
    base_url: http://127.0.0.1:2455/v1
    key_env: CODEX_LB_API_KEY   # omit for local runs without API key auth
    api_mode: codex_responses
```

Then select the model interactively with `hermes model`, or in a session:

```text
/model custom:codex-lb:gpt-6-astra
```

```bash
export CODEX_LB_API_KEY="sk-clb-..."   # key from dashboard
hermes
```

## OpenAI Python SDK

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:2455/v1",
    api_key="sk-clb-...",  # from dashboard, or any non-empty string if auth is disabled
)

response = client.chat.completions.create(
    model="gpt-5.6-terra",
    messages=[{"role": "user", "content": "Hello!"}],
)
print(response.choices[0].message.content)
```

---

*Specs: [responses-api-compat](https://github.com/Soju06/codex-lb/tree/main/openspec/specs/responses-api-compat) · [images-api-compat](https://github.com/Soju06/codex-lb/tree/main/openspec/specs/images-api-compat) · [chat-completions-compat](https://github.com/Soju06/codex-lb/tree/main/openspec/specs/chat-completions-compat) · [realtime-api-compat](https://github.com/Soju06/codex-lb/tree/main/openspec/specs/realtime-api-compat) · [proxy-admission-control](https://github.com/Soju06/codex-lb/tree/main/openspec/specs/proxy-admission-control) · [proxy-warmup](https://github.com/Soju06/codex-lb/tree/main/openspec/specs/proxy-warmup) · [files-upload-protocol](https://github.com/Soju06/codex-lb/tree/main/openspec/specs/files-upload-protocol) · [audio-transcriptions-compat](https://github.com/Soju06/codex-lb/tree/main/openspec/specs/audio-transcriptions-compat) · [model-catalog-compat](https://github.com/Soju06/codex-lb/tree/main/openspec/specs/model-catalog-compat) · [runtime-portability](https://github.com/Soju06/codex-lb/tree/main/openspec/specs/runtime-portability)*
