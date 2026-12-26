## Tasks

- [x] Accept benign Codex `reasoning.context == "all_turns"` wire shapes in `replay_safety.py` without relaxing non-`all_turns` or genuinely account-scoped checks.
- [x] Thread `codex_context_all_turns` through `_VerifiedDurableFullResend._verify`, `classify_durable_full_resend`, and `durable_full_resend_retains_required_context` in `streaming.py`.
- [x] Add unit and integration regression tests (including negative controls).
- [x] Validate OpenSpec, Ruff, architecture checks, focused pytest suites, and real rollout payloads.
