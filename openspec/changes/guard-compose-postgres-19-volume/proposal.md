# Guard Compose PostgreSQL 18 startup against PostgreSQL 19 data

## Why

A Compose volume may already contain PostgreSQL 19 data from the temporary image bump. PostgreSQL 18 could otherwise open a stale sibling cluster or initialize an empty one.

## What Changes

Detect the PostgreSQL 19 cluster before PostgreSQL 18 starts and point operators to the recovery procedure.

## Impact

The Compose PostgreSQL service stops before initialization when the versioned PostgreSQL 19 cluster is present.
