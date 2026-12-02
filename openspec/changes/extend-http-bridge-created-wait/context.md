# Context

A local DSH image request (request-log 6774) failed after 60.058 seconds without response.created. The selected change raises the existing shared cap to 100 seconds instead of adding an image-only configuration or replay branch.

Silence through the deadline leaves upstream acceptance uncertain. The [Responses compatibility delta](../allow-bounded-inline-images-on-bridge/specs/responses-api-compat/spec.md#requirement-unacknowledged-image-sends-are-not-blindly-replayed) defines replay eligibility. A send at t=100 with a 300-second stuck threshold gives a deadline of t=200. With a 30-second threshold the deadline stays t=130.
