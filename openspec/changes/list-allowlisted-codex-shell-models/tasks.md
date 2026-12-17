# Tasks

- [x] Let `is_public_model()` admit an API-unsupported Codex shell-command model
      only when the key's allowlist names it.
- [x] Use the same predicate for the `/backend-api/codex/models.data` alias.
- [x] Offer such models in `/api/models` with `apiUnsupported: true`. Label them
      in the API-key picker and keep them out of the automations picker.
- [x] Cover `/v1/models`, `/v1/models?client_version=`, `/backend-api/codex/models`
      and `/api/models` with allowlisted, unrestricted and non-shell cases.
- [ ] Sync the delta into `openspec/specs/api-keys/spec.md` and archive the change.
