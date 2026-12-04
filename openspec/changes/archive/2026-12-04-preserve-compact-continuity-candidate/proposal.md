## Why

An account can own a previous response while temporarily ineligible for routing. Compact must determine whether the request has a unique possible owner before applying model and availability filters.

## What Changes

Use the continuity candidate list within the API key's account scope on a compact owner lookup miss. Pass its sole member to the existing owner-constrained selection path.
