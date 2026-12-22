## Decision

Use the existing HTTP bridge owner-unavailable full-resend projection. Remove only a nonblank string `encrypted_content` field on a completed, direct `function_call` or `custom_tool_call` with nonblank plaintext call identity, name, and arguments or input. Verify the raw durable prefix and raw response-owned tool-output guard before considering cross-account replay. The existing final validators still require complete history and exactly one matching portable output for each retained call.

This change preserves the full plaintext invocation and result. Incomplete calls, encrypted output payloads, and unsupported or account-scoped input still use the existing failure path. The replacement is selected through the ordinary authorized pool. The HTTP bridge's existing retry, output-visibility and settlement boundaries govern the single replay.

For an existing `502` with a positively identified durable owner and `account_scoped_input` classification, update only the error message. The client can wait for owner availability or choose a separate conversation fork. The proxy does not infer a quota cause or advertise a reset time from this failure.
