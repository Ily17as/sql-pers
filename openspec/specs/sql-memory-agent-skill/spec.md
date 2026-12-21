# SQL memory agent skill

## Purpose

Install and verify SQL Memory v11 in a trusted project using the host agent and project-local storage.

## Requirements

### Requirement: Repository-based agent installation
The standalone repository SHALL provide project installation instructions for Claude Code and Codex, an isolated Python environment and a functional check that needs no API credentials or research data.

#### Scenario: An agent receives a repository link
- **WHEN** a user asks the agent to install the skill into a trusted workspace
- **THEN** the agent can identify the host command, install the skill for that project, verify the result with synthetic inputs and explain how to invoke it.

#### Scenario: Reuse and isolation
- **WHEN** a user corrects a supported expression and later requests a different query
- **THEN** the skill can transfer the relevant preference without carrying over old values or leaking it into another project, and a repeated installation leaves existing memory intact.

### Requirement: MIT distribution
The distribution SHALL include the MIT license, point to `https://github.com/Ily17as/sql-pers` in both installation guides and retain `sql-memory-v11` as the installed skill identifier.

#### Scenario: Installation from the published source
- **WHEN** an agent reads the README and follows INSTALL.md in a new checkout
- **THEN** the clone URL identifies the same public source, the MIT license is present in the checkout and the installed skill and the installed skill passes its functional check for either supported host.
