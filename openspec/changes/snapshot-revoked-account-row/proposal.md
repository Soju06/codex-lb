## Why

`_clear_revoked_routing_block_if_repaired` read ORM attributes on `latest` after leaving `async with repo_factory() as repos:`, raising `DetachedInstanceError` when the session detached the row. When forced refresh wrote `refresh_token_invalidated` before a `401 token_revoked` stream error settled, unchanged `reauth_required` rows also stayed routable because `refresh_token_invalidated` does not block routing.

## What Changes

- Read the needed columns off `latest` inside the `repo_factory()` session before it closes.
- When `latest` is `reauth_required` with unchanged credentials on a `token_revoked` failure path, CAS-update `deactivation_reason` to `token_revoked` via `update_status_if_current`, mark routing unavailable, and invalidate `_selection_inputs_cache` only if the CAS wins.
- Keep concurrent credential repairs routable by skipping the block when credentials rotated or the CAS loses.

## Impact

Limited to `_clear_revoked_routing_block_if_repaired` in `app/modules/proxy/_service/streaming/helpers.py`, generation-fenced routing updates in `app/modules/proxy/account_cache.py`, `openspec/specs/account-routing/spec.md`, and regression tests. Adds no settings, schema changes, or new dependencies.
