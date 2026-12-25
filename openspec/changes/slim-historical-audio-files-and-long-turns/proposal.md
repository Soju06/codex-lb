# Proposal: Slim historical inline audio/files and unanchored long-turn tool outputs

## Why

Large historical inline audio attachments, oversized inline files, and long unanchored single-turn agentic loops can push `response.create` frames past the upstream WebSocket payload budget even after historical inline-image and tool-output slimming (originated in #2825, salvaged into #2869).

## What changes

- Extend Pass 1 historical slimming across all three upstream `response.create` slimmers (`app/core/clients/proxy.py`, `app/modules/proxy/_service/response_create.py`, `app/modules/proxy/_service/streaming/helpers.py`) to replace:
  - historical inline `input_audio` items/parts (`data:audio/` URLs, `input_audio.data`, raw `data`) with a textual audio omission notice,
  - historical string tool outputs containing `"data:audio/"` with the tool-output omission notice,
  - historical inline `input_file` items/parts whose `file_data` exceeds 64 KiB (UTF-8) with a textual file omission notice (leaving remote audio URLs, `file_id` references, and `<= 64 KiB` inline files untouched).
- Add a Pass 2 fallback strictly for unanchored long single-turn loops (no `previous_response_id`, at least one `role == "user"` item in `input`, and `len(recent) > 4`): when Pass 1 still exceeds `max_bytes`, slim eligible older tool outputs in `recent[:-4]` with `slim_media=False`, preserving the last 4 items, current-turn user media attachments, and namespaced `collaboration` / `multi_agent_v1` agent-control outputs.
- Scan the full `input` list in `_historical_agent_control_output_occurrences` and default occurrence calculation so namespaced agent-control outputs in `recent[:-4]` stay protected even after `namespace` is stripped during serialization.
- Reject anchored incremental deltas (`previous_response_id` set) and output-only batches (no `role == "user"` item) without running Pass 2 when over budget.

## Impact

- Reuses existing omission-notice summary keys (`historical_tool_outputs_slimmed`, `historical_images_slimmed`) for backward compatibility.
- Preserves fail-closed `400 payload_too_large` rejection for unslimmable payloads, anchored incremental deltas, and output-only batches.
- Does not modify `x-codex-turn-state`, failover, or `replay_safety.py`.
