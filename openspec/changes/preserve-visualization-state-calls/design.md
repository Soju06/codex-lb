## Context

The first tool output normally belongs to a call in the anchored response. A new client visualization is different: the earlier response contains neither half of the pair.

## Decision

Share the final slice decision between the two transports, after their existing replay and tool-search checks. Move the boundary back one item only for an adjacent `untrusted_input` function call and function output with the same `visualization_state_`-prefixed ID. Leave sanitization and ownership checks where they are.

## Alternatives and risks

Keeping every matching pair would resend genuine upstream calls. Disabling trimming for the whole turn would also resend earlier reasoning. A narrow match avoids both, but a future client using a different marker will need separate evidence and coverage.
