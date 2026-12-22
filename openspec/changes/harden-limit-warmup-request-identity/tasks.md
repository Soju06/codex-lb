## 1. Implement

- [x] 1.1 Remove warm-up-only outbound headers, custom User-Agent, and request-ID prefix from the limit warm-up sender.
- [x] 1.2 Parse and randomly select prompt choices from the existing `limit_warmup_prompt` setting behind an explicit `choices:` prefix while preserving legacy literal prompts, single-choice behavior, and fallback.
- [x] 1.3 Document prompt choices and upstream header behavior in `docs/routing.md`.

## 2. Verify

- [x] 2.1 Add unit coverage for outbound headers, request-ID shape, prompt parsing/selection, and warm-up request-log provenance.
- [x] 2.2 Run focused limit warm-up tests, lint/format, type check, and strict OpenSpec validation.
