# Tasks

- [x] Extend historical `response.create` slimming with inline `input_audio` (`data:audio/`, `input_audio.data`, raw `data`), `"data:audio/"` tool outputs, and inline `input_file` (`file_data > 64 KiB`) omission notices.
- [x] Add Pass 2 tool-output-only (`slim_media=False`) slimming on `recent[:-4]` across all three upstream slimmers, gated strictly to unanchored requests containing a `role == "user"` item (`_response_create_allows_pass2_slimming`).
- [x] Compute agent-control output protection across the full `input` list so Pass 2 preserves namespaced `collaboration` / `multi_agent_v1` outputs after namespace stripping.
- [x] Re-export `_RESPONSE_CREATE_AUDIO_OMISSION_NOTICE` and `_RESPONSE_CREATE_FILE_OMISSION_NOTICE` from `app/modules/proxy/service.py`.
- [x] Sync the updated requirement and scenarios into `openspec/specs/responses-api-compat/spec.md` and validate with `openspec validate --strict`.
- [x] Add regression tests through the public size guards (`_prepare_websocket_response_create_payload` and `_response_create_text_with_size_guard`) covering sendable historical media slimming, sendable unanchored Pass 2 slimming, and fail-closed `400 payload_too_large` rejection for anchored deltas and output-only batches.
