# Scope transient backoff fallback to hard owners

## Why

A hard continuation can only use its resolved upstream owner. The proposed
fallback lets an otherwise eligible owner in transient error-count backoff
serve that continuation. An account restriction also appears on soft
preferences and single-account routes, so it cannot prove continuity.

## What changes

Carry proven ownership into sticky and unbound selection. Keep ordinary
error-count backoff on soft preferences and configured single-account routes.
Existing hard-owner eligibility, admission limits, and mapping identity apply.

## Maintainer decision

Approve or decline the proposed fallback for an otherwise eligible hard
owner in transient error-count backoff.
