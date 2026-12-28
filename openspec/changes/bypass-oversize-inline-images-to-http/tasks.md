## Tasks

- [x] Route `image_too_large` inline-image admissions to bypass the HTTP responses bridge and force upstream HTTP in `app/modules/proxy/_service/http_bridge/streaming.py`.
- [x] Remove the unused `_inline_image_too_large_error_envelope` helper and align comments/docs in `helpers.py`, `settings.py`, and `docs/routing.md`.
- [x] Update unit and integration tests for oversize inline images (top-level, `function_call_output`, `custom_tool_call_output`, replayed history, `> 14 MiB` `payload_size`, `/v1/responses` and `/backend-api/codex/responses` under `always_websocket`, and follow-up bridge reuse).
- [x] Verify focused pytest suites, `make lint`, `make typecheck`, OpenSpec strict validation, and pairwise `git merge-tree` against live PRs `#2875` and `#2876`.
