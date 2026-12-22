# Thesis reproduction

## Purpose

Rebuild the reported experiments from a public checkout and immutable recorded observations, while leaving agent installation independent of the study data.

## Requirements

### Requirement: Public thesis reproduction
The repository SHALL provide versioned, checksum-verified research inputs and a documented path from recorded model observations to the compact thesis results without paid inference.

#### Scenario: An independent reader reproduces the reported results
- **WHEN** a reader starts with a fresh public checkout and documented dependencies
- **THEN** the reader can obtain the pinned evidence, compare the empirical tables and figures, check SQL outcomes and exercise the public adapter on historical inputs.

#### Scenario: Missing or altered evidence
- **WHEN** the archive cannot be verified
- **THEN** verification stops with a diagnostic and no unverified research code is run.
