## Why

Recorded Responses ownership precedes disabled-source denial. A model source can claim the same model as a subscription-backed conversation.

## What Changes

The HTTP Responses endpoints MUST preserve a recorded subscription owner for a previous response before returning model_source_disabled. If ownership lookup fails, they MUST return the ordinary sanitized owner lookup error.
