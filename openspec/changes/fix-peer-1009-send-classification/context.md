# Context
Received peer 1009 is distinct from a locally sent 1009 with no peer close. Only the former is changed. Example: a send raising ConnectionClosedError with received Close(1009) returns payload_too_large. Existing settlement and no-replay protections remain. B/C and Native are outside this repair. Offline success is not production recovery.

## Open design question: local receive limits

Local adapter receive overflow proves an oversized upstream response, not an oversized client request. The existing 1009 contract conflates these directions.

### Proposed change
Track close provenance and distinguish a received peer CLOSE1009 from locally generated receive-limit failure. Define a truthful server/upstream error envelope for local receive overflow, preserving no automatic replay after ambiguous image submission, account neutrality, reservation settlement, and stream finalization. The exact external code/status requires review before implementation.

### Pending work
- [ ] Approve direction-aware error code/status and SSE contract.
- [ ] Specify normative delta without weakening existing safeguards.
- [ ] Reproduce local receive overflow independently of peer CLOSE1009.
- [ ] Implement provenance and regression coverage for pre/post stream commitment, settlement and account neutrality.
- [ ] Validate the proposed delta after the error contract is agreed.
