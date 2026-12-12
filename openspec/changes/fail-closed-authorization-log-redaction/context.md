# Fail-closed authorization log redaction -- change context

## Purpose / scope

Stop auth-param lists (Digest, AWS SigV4) from leaking their later members in
rendered log text. Resolves the auth-param-list and quoted-key classes of
#2028. Class 3 (a whitespace tail after a Bearer token) is out of scope.

## Decisions

- Policy chosen by the maintainer: fail closed. For an authorization value
  whose scheme is not Bearer or Basic, redact to the end of the current line.
  Patterns already run per CR/LF line, so a following line is never consumed.
- A grammar-aware parser of auth-param lists was rejected. The earlier
  attempt in #2009 grew to about 900 lines without converging.
- Basic keeps the `,`/`&` bound from the existing pattern. That behavior is
  pinned by existing tests (`Authorization: Basic dXNlcjpwYXNz, status=failed`
  keeps `, status=failed`), and Basic has no auth-param list to protect.
- A value is exempt only when the Bearer or Basic pass already replaced its
  token with `[REDACTED]`. A value that merely begins with `Bearer` (such as
  `Bearer-x a, response=...`, `Bearer, ...` or `Bearer "..."`) was never
  redacted by the Bearer pass and previously leaked whole; it now fails
  closed too.
- A value that arrives already reading `[REDACTED]`, quoted or not, is not
  exempt: nothing tells it apart from text an upstream wrote, so
  `Authorization: "[REDACTED]", response=...` renders as
  `Authorization: [REDACTED]`. The one exemption is the exact
  `"authorization": "[REDACTED]"` shape the JSON pass writes. That pass rewrites
  every quoted value under that key, so the shape always holds its own output.
- Classification sees the value as it arrived. At WARNING and above the outer
  Basic-token pass in `redact_rendered_log_text` is skipped because the keyed
  passes include it; otherwise `Authorization: Basic <token>, request_id=123`
  would reach the fail-closed pattern as `Basic [REDACTED], ...` and lose
  `request_id=123`. Records below WARNING still get the standalone Basic pass.
- Whitespace after the separator is matched possessively. The value must start
  with a non-space character, so backtracking into that run can never match,
  and without it a long blank run cost quadratic time inside a logging call.
- Only a double quote may sit between the key and the separator. Single-quoted
  Python-repr keys stay with the Python-repr pattern.

## Trade-off

Same-line diagnostic text after a non-Basic, non-Bearer authorization value is
dropped, for example `authorization='Digest ...', status=failed` renders as
`authorization=[REDACTED]`.

## Example

Before:

```text
Authorization: Digest username="svc", realm="api", nonce="n1", response="6629fae4"
-> Authorization: [REDACTED], realm="api", nonce="n1", response="6629fae4"
{"authorization": Digest username="public", malformed, response="QA_SECRET"}
-> unchanged
```

After:

```text
Authorization: [REDACTED]
{"authorization": [REDACTED]
```

Unchanged: `Authorization: Basic dXNlcjpwYXNz, status=failed` renders as
`Authorization: [REDACTED], status=failed`.

## Related

- Fixes #2028 (classes 1 and 2).
- Builds on the line-scoped redaction change.
