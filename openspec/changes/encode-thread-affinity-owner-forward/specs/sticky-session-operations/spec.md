## MODIFIED Requirements

### Requirement: Owner forwarding rejects illegal reconstructed header metadata

Owner-forwarded HTTP bridge requests MUST validate reconstructed bridge
metadata before building signatures or posting headers to another owner.
Metadata values that become signed bridge headers MUST NOT contain illegal HTTP
header control characters. If original affinity, downstream turn-state,
file-owner, client-IP, origin/target instance, or reservation metadata contains
such a character, the proxy MUST fail closed with the structured
`bridge_forward_invalid` error instead of sending the owner request. Ordinary
client headers with illegal HTTP control characters MUST be omitted from the
forwarded header map.

The proxy's own thread selection key is the one exception: an original
affinity key of kind `thread_header` in the exact format the proxy derives
(`\ncodex-lb-affinity-v1:thread_header:<scope>:<sha256 hex>`). The origin MUST
send it in `x-codex-bridge-affinity-key-b64` as the padded URL-safe Base64 of
its UTF-8 bytes and MUST NOT send `x-codex-bridge-affinity-key` for it. Every
other affinity key MUST be sent in `x-codex-bridge-affinity-key` unchanged; its
text, including a `b64:` prefix, has no special meaning. Forward signatures
MUST cover the decoded key. The owner MUST answer 400 `bridge_forward_invalid`,
never a 500, when `x-codex-bridge-affinity-key-b64` is not canonical padded
URL-safe Base64 of UTF-8 text, when it does not decode to a thread selection
key of kind `thread_header`, when both affinity-key headers are present, or
when the forward signature does not cover the decoded key. The key the owner
reads MUST equal the origin's key byte for byte, leading line feed included.

#### Scenario: Unsafe reservation metadata fails closed

- **GIVEN** an owner-forward request carries API-key reservation metadata
- **AND** one reservation field contains an illegal HTTP header control
  character
- **WHEN** the origin builds the owner-forward request
- **THEN** it returns `bridge_forward_invalid`
- **AND** it does not omit only the reservation headers while keeping the owner
  as reservation-settlement authority

#### Scenario: Unsafe client header is omitted

- **GIVEN** an owner-forward request includes an ordinary client header with an
  illegal HTTP header control character
- **WHEN** the origin builds the owner-forward request
- **THEN** that client header is not forwarded
- **AND** the signed bridge-forward metadata remains valid

#### Scenario: Thread selection key reaches the owner

- **GIVEN** an owner forward whose original affinity is the proxy's thread
  selection key of kind `thread_header`, anchored or unanchored
- **WHEN** the origin forwards the request to the owner
- **THEN** the forward carries the key in `x-codex-bridge-affinity-key-b64` and
  carries no `x-codex-bridge-affinity-key`
- **AND** the owner authenticates the forward
- **AND** the affinity key the owner hands to bridge session selection equals
  the origin's key byte for byte

#### Scenario: Header-safe affinity key keeps its header

- **GIVEN** an owner forward whose original affinity key has no illegal control
  character, such as `sid-123` or `b64:c2lkLTEyMw==`
- **WHEN** the origin forwards the request to the owner
- **THEN** `x-codex-bridge-affinity-key` holds the key unchanged
- **AND** the owner reads the key unchanged

#### Scenario: Other control-character affinity key fails closed

- **GIVEN** an owner forward whose original affinity key contains an illegal
  control character and is not the proxy's thread selection key of kind
  `thread_header`
- **WHEN** the origin builds the owner-forward request
- **THEN** it returns `bridge_forward_invalid`
- **AND** nothing is sent to the owner

#### Scenario: Corrupt encoded affinity key is refused

- **GIVEN** a forward whose `x-codex-bridge-affinity-key-b64` is not canonical
  padded URL-safe Base64 of UTF-8 text, or does not decode to a thread
  selection key
- **WHEN** the owner parses the forward
- **THEN** it answers 400 with code `bridge_forward_invalid`

#### Scenario: Encoded affinity key the signature does not cover is refused

- **GIVEN** a forward signed for one affinity key
- **AND** `x-codex-bridge-affinity-key-b64` names a different thread selection
  key, with or without `x-codex-bridge-affinity-key`
- **WHEN** the owner parses the forward
- **THEN** it answers 400 with code `bridge_forward_invalid`
