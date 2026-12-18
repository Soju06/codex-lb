## 1. Implementation

- [x] 1.1 Accept self-contained `tool_search_call` / `tool_search_output`
  pairs in replay-safety validation and keep them in the owner-unavailable
  projection with ids stripped.
- [x] 1.2 Require portable tool-search calls and outputs to be client-executed
  when an execution owner is present.
- [x] 1.3 Run every `tool_search_output.tools` element through the declared-tool
  rules, with a `namespace` branch for grouped declarations, and reject the
  string `output` shape.
- [x] 1.4 Reject duplicate or non-terminal compact triggers before upstream
  forwarding while preserving one terminal trigger, including the V1
  pre-hoist check.


- [x] 1.5 Use one canonical anchor-free client fingerprint for recovery lookup and dispatch recording, preserving original tool-search IDs before outbound projection.
- [x] 1.6 Preserve the original client-history fingerprint across sanitized WebSocket retries.
- [x] 1.7 Enforce unique one-to-one tool-search call/output matching without repeated suffix scans.
- [x] 1.8 Treat malformed status values as non-completion markers and fail closed.
- [x] 1.9 Preserve original client-history count and fingerprint for retry-safe full resends under client-supplied and proxy-injected anchors; keep raw identity separate from anchor-free, ID-sanitized fresh retry bodies.
- [x] 1.10 Check full-input tool-search IDs before trimming.
  A removable-prefix call ID must be unique across every tool-search call;
  if ambiguous, retain the full input and do not trim.
- [x] 1.11 Enforce nonblank tool-search IDs and presence-aware fields.
  Matching outputs must follow their calls in input order; a present
  `execution` must equal `"client"`; present `defer_loading` must be boolean.
  Preserve replay rules for every other item kind.
## 2. Regression coverage

- [x] 2.1 Cover tool-search replay in account-neutral predicates with the
  upstream `LoadableToolSpec` JSON shape.
- [x] 2.2 Cover HTTP bridge and WebSocket trimming of replayed tool-search
  calls.
- [x] 2.3 Cover nested encrypted compaction inside tool-search arguments.
- [x] 2.4 Cover server-executed, failed, string-`output`, MCP, container-bound,
  and nested-namespace tool-search outputs failing closed.
- [x] 2.5 Cover compact-trigger duplicate rejection, single-trigger
  forwarding, and the V1 hidden non-terminal trigger.
- [x] 2.6 Cover WebSocket owner-loss failover delivering the upstream-shaped
  tool-search pair to the replacement account.

- [x] 2.7 Cover recovery lookup and recording with one raw client key before outbound tool-search ID stripping.
- [x] 2.8 Cover HTTP bridge and WebSocket continuity after sanitized retries; a next-turn resend with original IDs matches under client-supplied and proxy-injected anchors.
- [x] 2.9 Cover duplicate/unmatched tool-search pairs and explicit null/non-string status without exceptions.
- [x] 2.10 Correct trim-test fixtures to include dictionary call arguments; preserve the accepted `tools` list, expected output, and following input.

## 3. Validation

- [x] 3.1 Run focused proxy replay and compact-trigger tests.
- [x] 3.2 Run strict OpenSpec validation for this change.

- [x] 3.3 Run the targeted safe tests, including the two previously hosted-failing trim tests locally, and strict changed-folder OpenSpec validation; do not rerun the hosted CI workflow.
- [x] 3.4 Run existing focused ordinary replay and WebSocket continuity tests without adding adversarial fixtures.
