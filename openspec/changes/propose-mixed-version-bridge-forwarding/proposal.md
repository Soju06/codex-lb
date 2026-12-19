## Decision requested

Should the bridge support forwarding between mixed classifier versions during
rolling upgrades? Please agree on the supported predecessor versions and the
handling of a peer that cannot prove support for the new classifier before
any forwarding contract is implemented.

## Why

The standalone classifier fix for #2269 preserves the continuation anchor on
a current owner. An older owner may still interpret parallel tool outputs or
a normalized short string as a full resend. #2277 contains a candidate contract
for this compatibility window, including authenticated input shape, owner epoch
and peer capability evidence. That contract needs its own review.

## Proposed Scope

- Preserve authentication of the exact posted body and any required owner-epoch
  fence. Retain #2088's end-to-end generated turn-state provenance.
- Consider a safe pre-dispatch refusal on classification disagreement when
  capability cannot be established. Decide which refusals may use existing
  recovery without changing account or durable ownership guarantees.
- If extra input metadata is still necessary after the classifier lands,
  capture it at the HTTP bridge boundary and measure request parsing before and
  after. Keep the shared Responses model's validation path unchanged.

## Sequence

This proposal is based on upstream main. Implementation starts from current
main after the classifier and #2088 land. Owner compatibility and the rollout
policy are decisions for this proposal.
