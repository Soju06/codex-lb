## ADDED Requirements

### Requirement: Guarded recovery guidance for unknown revisions

Upgrade and migration-disabled startup MUST explain metadata-only stamping when they reject an unknown revision. The diagnostic MUST offer a matching or newer image, require verified compatibility, ended migration transactions, a recoverable database backup and encryption key, and explain the need for a build containing both revisions. Failed upgrade MUST leave migration metadata and application data untouched. Guidance MUST be available from published documentation.

#### Scenario: Upgrade against a newer revision

- **GIVEN** a database records a revision unknown to the running build
- **WHEN** the operator runs the migration upgrade CLI
- **THEN** the command fails with the unknown-revision diagnostic and guarded stamp guidance
- **AND** the recorded revision, schema and application data remain unchanged

#### Scenario: Unknown revision cannot be stamped by the old build

- **GIVEN** the current revision is absent from the running build
- **WHEN** the operator runs the existing stamp CLI to a locally known revision
- **THEN** the command fails without changing the revision
- **AND** documentation directs the operator to a build containing both revisions instead of deleting or purging migration metadata

#### Scenario: Rollback image reports expected schema drift

- **GIVEN** a disposable copy proved read and write compatibility with the rollback image
- **WHEN** checks after stamping report exactly the schema drift seen in rehearsal
- **THEN** the runbook explains the temporary override allowed by the Startup schema drift guard, including the effect on migration failures
- **AND** it requires startup and read/write verification before traffic resumes and restores fail-fast after a matching image is redeployed and schema alignment is verified
