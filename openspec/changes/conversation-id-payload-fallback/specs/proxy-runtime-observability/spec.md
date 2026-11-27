## MODIFIED Requirements

### Requirement: Supported harnesses provide observational conversation metadata

The proxy request-log metadata helper MUST detect a conversation ID only for
the first matching user-agent rule in this ordered table:

- `opencode` uses `x-parent-session-id`, then `x-opencode-session`, then
  `x-session-id`, then `x-session-affinity`.
- `codex` uses `thread-id`.

User-agent prefix matching MUST ignore surrounding whitespace and case. Header
name matching MUST be case-insensitive. The helper MUST use the first configured
header whose value is non-empty after trimming surrounding whitespace, and MUST
preserve the remaining conversation ID exactly. Detection MUST NOT reject,
rewrite, route, or otherwise alter the proxied request. If
`x-parent-session-id` is blank, detection MUST fall through to the next
configured header rather than producing a null conversation ID.

When no user-agent rule matches — or a matching rule finds no non-empty header —
and the caller supplies the typed Responses payload for the request, the helper
MUST fall back to the payload-derived bridge key
(`inferred_http_bridge_key`: `http-conversation:<sha256>` when the payload
carries a `conversation`, otherwise `http-history:<sha256>` over
`(model, instructions, initial context up to and including the first user
message)`) instead of returning a null conversation ID. The fallback MUST be
skipped when no payload is supplied, and it MUST NOT replace a header-detected
ID. Because the derived key is namespace-prefixed, it MUST NOT be able to
collide with a client-supplied conversation ID. The fallback MUST produce a
key only when the payload carries a non-empty `conversation` field or a
transcript that already contains a prior assistant turn: a single-turn payload
MUST yield a null conversation ID, because one lone request is not a
conversation. Detection MUST NOT reject, rewrite, route, or otherwise alter the
proxied request.

#### Scenario: Codex uses thread-id
- **GIVEN** a request has user-agent `codex/1.2` and `thread-id: " conv-a "`
- **WHEN** request-log client metadata is derived
- **THEN** the conversation ID is `conv-a`

#### Scenario: OpenCode uses ordered fallback headers
- **GIVEN** a request has user-agent `opencode/1.0`, an empty
  `x-parent-session-id`, an empty `x-opencode-session`, `x-session-id: fallback`,
  and `x-session-affinity: affinity`
- **WHEN** request-log client metadata is derived
- **THEN** the conversation ID is `fallback`

#### Scenario: OpenCode parent session takes precedence
- **GIVEN** a request has user-agent `opencode/1.0`,
  `x-parent-session-id: parent`, `x-opencode-session: child`, `x-session-id: fallback`, and `x-session-affinity: affinity`
- **WHEN** request-log client metadata is derived
- **THEN** the conversation ID is `parent`

#### Scenario: Prefix and header matching ignore case
- **GIVEN** a request has user-agent ` CODEX/1.2 ` and header `Thread-Id:
  conv-b`
- **WHEN** request-log client metadata is derived
- **THEN** the conversation ID is `conv-b`

#### Scenario: Unsupported harnesses produce null metadata
- **GIVEN** a request has no user-agent or has an unsupported user-agent and
  includes a configured conversation header
- **AND** no Responses payload is supplied to the metadata helper
- **WHEN** request-log client metadata is derived
- **THEN** the conversation ID is null
- **AND** the request continues through the proxy unchanged

#### Scenario: Header detection wins over the payload-derived key
- **GIVEN** a request has user-agent `codex/1.2`, `thread-id: conv-header`, and a
  Responses payload whose initial context would derive a different key
- **WHEN** request-log client metadata is derived
- **THEN** the conversation ID is `conv-header`

#### Scenario: Payload history yields a derived conversation ID
- **GIVEN** a request has an unsupported user-agent (for example
  `deepseek-harness`) and a Responses payload whose input contains a prior
  assistant turn followed by a user turn
- **WHEN** request-log client metadata is derived with that payload
- **THEN** the conversation ID is `http-history:` followed by the SHA-256 of
  `(model, instructions, initial context up to and including the first user
  message)`
- **AND** the request continues through the proxy unchanged

#### Scenario: Derived key is stable across appended turns of one conversation
- **GIVEN** two Responses payloads from the same conversation that share model,
  instructions, and initial context, where the second appends turns to the
  first
- **WHEN** request-log client metadata is derived for both
- **THEN** both derive the same conversation ID

#### Scenario: Payload conversation field yields a conversation-kind derived ID
- **GIVEN** a request has an unsupported user-agent and a Responses payload with
  a non-empty `conversation` field
- **WHEN** request-log client metadata is derived with that payload
- **THEN** the conversation ID is `http-conversation:` followed by the SHA-256
  of `(model, conversation)`

#### Scenario: Unanchorable payload keeps null metadata
- **GIVEN** a request has an unsupported user-agent and a Responses payload with
  no history signal and no `conversation` field (for example a single user
  turn with no prior assistant message)
- **WHEN** request-log client metadata is derived with that payload
- **THEN** the conversation ID is null
