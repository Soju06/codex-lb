## 1. Reservation growth

- [x] 1.1 Add `ApiKeysService.extend_usage_reservation`, which grows live
  reservation items within the remaining limit room and never shrinks them.
- [x] 1.2 Grow the HTTP bridge request's reservation after anchor injection and
  before dispatch, and refresh the in-memory budget at the submit-time anchor
  advances.
- [x] 1.3 Roll back the request's recorded pre-dispatch operation when the
  request is cancelled while its reservation grows.

## 2. Validation

- [x] 2.1 Add an integration regression proving a bridge-injected anchor grows
  the persisted reservation before the frame goes upstream.
- [x] 2.2 Add unit coverage for growth and settlement, the remaining-room bound,
  no shrinking, settled reservations, the bridge hook and a cancellation during
  growth.
- [x] 2.3 Validate the OpenSpec delta strictly.
