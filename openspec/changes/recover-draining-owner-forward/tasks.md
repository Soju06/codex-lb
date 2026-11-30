## 1. Drain Recovery

- [x] 1.1 Require trusted pre-dispatch refusal evidence for a receiver's drain rejection.
- [x] 1.2 Rebind only session/thread bootstrap without an incoming turn-state header. Refuse a live foreign lease at claim time.
- [x] 1.3 Keep previous-response continuations out of the bootstrap rebind path.

## 2. Validation

- [x] 2.1 Add regression coverage for drain rejection classification and rebind bounding.
- [x] 2.2 Validate the OpenSpec delta strictly.
