## Decisions
Use fixed paths and validated fields. Use the existing account selector, OAuth refresh and bounded unary transport, without control-plane budget relaxation. Do not retry via another API after possible image creation. Preserve SSE and legacy compatibility on Responses.

## Risks
Account entitlement can vary; surface native errors. Revert this change to restore adapter-only routing.
