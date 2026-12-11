## Compatibility

A loopback client can start new work with a key assigned to one account while its existing clients continue to use their current credentials. A workstation can opt one worker into the key policy without migrating the other clients to global authentication.

The connection check still runs before optional key validation. A bearer that identifies itself as a Codex-LB key fails closed when validation fails. Other bearers retain their existing behavior. The signed bridge forwarding path revalidates the same credential after verifying the envelope so account restrictions survive forwarding.
