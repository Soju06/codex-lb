## ADDED Requirements

### Requirement: The Compose PostgreSQL 18 service protects PostgreSQL 19 data

The normal Compose PostgreSQL service SHALL refuse to start PostgreSQL 18 when the mounted volume contains `/var/lib/postgresql/19/docker/PG_VERSION`. The error SHALL direct the operator to the PostgreSQL 19 Compose volume recovery procedure.

#### Scenario: A PostgreSQL 19 cluster is present

- **WHEN** the operator starts the normal `postgres` service with a PostgreSQL 19 cluster in the named volume
- **THEN** startup fails before initialization or opening a PostgreSQL 18 cluster
- **AND** startup fails even if the volume also contains a PostgreSQL 18 cluster

#### Scenario: Only a PostgreSQL 18 cluster is present

- **WHEN** the operator starts the normal `postgres` service with only a PostgreSQL 18 cluster in the named volume
- **THEN** the service opens the PostgreSQL 18 cluster normally
