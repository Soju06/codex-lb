## Why

The API key table prints each limit as plain text, such as `Tokens: 950K/1M weekly`. A key that is about to be refused looks like any other key, so operators notice only when its clients start failing. The APIs page already colors its limit bars red at 90%, but Settings has no such signal.

## What Changes

- Show a `Near limit` badge in the limit column when any limit of an active key is at 90% or more, and `Limit reached` at 100%.
- Translate both labels for all four dashboard languages.
- No API, setting or enforcement change.

## Decisions

- **90%** matches the existing red threshold on the APIs page.
- **The most severe limit wins**, because one exhausted limit is enough to refuse a request.
- **Elapsed windows are ignored.** The stored counter can belong to the previous window until the next request or reset sweep.
- **Disabled keys have no badge.** They are refused for another reason.

## Impact

- Affected specs: `api-keys` (ADDED requirement).
