# Images API compatibility context

## Purpose and scope

codex-lb exposes OpenAI-compatible `/v1/images/*` endpoints and Codex-native
aliases below `/backend-api/codex/images/*`. The native aliases let Codex's
built-in `$imagegen` tool use the same account selection, validation, usage
accounting and validation as other image clients. For non-streaming GPT Image 2 the proxy calls Codex Images directly. Streaming and legacy requests still use Responses.

Codex client setup is part of this compatibility boundary. A working server
route is insufficient when a custom-provider gateway hides the image tool
before it makes an HTTP request.

## Model discovery and direct API example

`GET /v1/models` and `GET /backend-api/codex/models` expose catalog models;
they do not enumerate every model accepted by the Images compatibility
adapter. An absent `gpt-image-2` entry therefore does not, by itself, mean
that image generation is unavailable. The public Images model defaults to
`gpt-image-2`; the internal Responses host model is selected separately.

For a deployment exposing the Images routes, this direct request generates
one image and saves the JSON response (including `data[0].b64_json`):

```bash
curl --fail-with-body http://127.0.0.1:2455/v1/images/generations \
  -H "Authorization: Bearer ${CODEX_LB_API_KEY}" \
  -H 'Content-Type: application/json' \
  -d '{"model":"gpt-image-2","prompt":"A blue ceramic mug on a wooden table","n":1,"size":"1024x1024","quality":"medium"}' \
  -o image-response.json
```

Use a key issued by your deployment when API-key authentication is enabled;
omit the Authorization header when authentication is disabled. Successful
requests consume upstream quota. A catalog entry is not proof of account
entitlement, and a key's model allowlist still applies to Images requests.

When diagnosing failures, distinguish an unavailable route in an older
deployment from authentication/model-policy errors and upstream host or account
errors. If the direct API works but Codex does not expose `$imagegen`, check
the provider eligibility and session initialization notes below instead of
adding a catalog model or hardcoding the internal host.

## Codex provider eligibility

Codex has two distinct provider-authentication paths that can make built-in
image generation eligible:

1. A provider with `requires_openai_auth = true` and current authentication
   backed by Codex. This is the path used by the standard codex-lb examples in
   the README; it does not require an actor-authorization header.
2. A provider that deliberately skips OpenAI login with
   `requires_openai_auth = false` and supplies a non-empty
   `x-openai-actor-authorization` entry in `http_headers`.

For the second path, a minimal provider fragment is:

```toml
base_url = "http://127.0.0.1:2455/backend-api/codex"
wire_api = "responses"
requires_openai_auth = false
http_headers = { "x-openai-actor-authorization" = "codex-lb" }
```

The static `codex-lb` value is a non-secret client capability marker. It does
not authenticate requests to codex-lb. A deployment that requires codex-lb API
key authentication must still configure `env_key = "CODEX_LB_API_KEY"` and
provide that credential independently.

## Verified upstream behavior

This contract was checked against `openai/codex` commit
[`0d1733b5e9ea027a0ff9d75cc3e11103f045f1ce`](https://github.com/openai/codex/commit/0d1733b5e9ea027a0ff9d75cc3e11103f045f1ce)
(2026-07-10):

- Codex recognizes the actor-authorized path only when
  `requires_openai_auth` is false and `http_headers` contains a
  case-insensitive, non-empty `x-openai-actor-authorization` entry
  ([source](https://github.com/openai/codex/blob/0d1733b5e9ea027a0ff9d75cc3e11103f045f1ce/codex-rs/model-provider-info/src/lib.rs#L400-L408)).
- Image-tool planning accepts either that actor-authorized path or
  `requires_openai_auth = true` with current Codex-backend authentication. It
  also checks provider image-generation capability and model image input
  modality before exposing the tool
  ([source](https://github.com/openai/codex/blob/0d1733b5e9ea027a0ff9d75cc3e11103f045f1ce/codex-rs/core/src/tools/spec_plan.rs#L372-L399)).
- The standalone image extension applies the corresponding provider eligibility
  checks before registering its tool
  ([source](https://github.com/openai/codex/blob/0d1733b5e9ea027a0ff9d75cc3e11103f045f1ce/codex-rs/ext/image-generation/src/extension.rs#L36-L45)).
- The published Codex configuration schema supports provider `http_headers` as
  a string-to-string map in `config.toml`
  ([configuration reference](https://developers.openai.com/codex/config-reference/)).

These conditions are alternatives. Adding the actor marker to a provider that
keeps `requires_openai_auth = true` does not activate the actor-authorized path.

## Constraints and security boundary

- The marker MUST NOT be described as authentication accepted by codex-lb.
- The marker does not replace `Authorization: Bearer ...` when API-key auth is
  enabled.
- The header value must be non-empty. No secret storage or rotation mechanism is
  appropriate for the static `codex-lb` value.
- The provider `base_url` remains the Codex base, not `/v1`, because the built-in
  image client joins `images/generations` and `images/edits` directly onto it.

## Failure modes and operations

- A `requires_openai_auth = false` provider without the marker does not satisfy
  the actor-authorized eligibility path.
- Provider capability state is initialized for a thread. Start a new Codex
  session after changing provider eligibility settings.
- A missing or invalid codex-lb API key still produces the normal proxy
  authentication error even when the actor marker is present.
- Route-level validation and upstream errors remain governed by the normative
  requirements in [spec.md](./spec.md).

## Example user flow

1. Choose the Codex-backed authentication path documented in the README, or
   configure both `requires_openai_auth = false` and the actor marker.
2. Preserve `env_key = "CODEX_LB_API_KEY"` when the deployment requires it.
3. Start a new CLI or IDE session and invoke `$imagegen`.
4. When the remaining model and feature gates allow the tool, Codex posts to
   `/backend-api/codex/images/generations` or
   `/backend-api/codex/images/edits`; codex-lb handles the request through the
   existing Images compatibility pipeline.

## Internal host compatibility

Non-streaming Codex `gpt-image-2` requests do not select a text host.
Only the Responses adapter selects a host. It prefers `gpt-5.6-sol`, then
`gpt-6-astra` and `gpt-5.5`, using registry plan visibility and suppression.
For account-scoped API keys, host selection considers only candidates
compatible with the key's selectable assigned accounts. With no candidate
visible, they default to Sol. Default account probes retain their separate
Luna-then-5.5 selection. Visibility does not establish account entitlement.
Existing errors are preserved; no host retry is performed. Public image models
and explicit account-probe models are unchanged.
