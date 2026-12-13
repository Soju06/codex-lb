# Reset drain hour buckets

Reset drain consumes quota near its reset before considering later reset buckets.
Whole-hour buckets distinguish accounts resetting in 2 hours and 20 hours while
retaining remaining-quota preference for close resets. Exact timestamp ordering
would remove that established same-bucket preference; a configurable bucket size
would add setup without helping this fix.

Buckets are relative to selection time: 3599 and 3600 seconds fall in different
buckets, while 5 and 30 minutes share a bucket. Secondary reset remains preferred,
with a future primary reset as fallback. Unknown resets remain behind known
resets, and eligibility and quota gates still exclude unusable accounts.

The separate earlier-reset preference retains day buckets for the secondary
window (while the primary window uses remaining seconds). No operator
configuration or migration is needed. The normative contract is in
[account-routing](../../../specs/account-routing/spec.md).
