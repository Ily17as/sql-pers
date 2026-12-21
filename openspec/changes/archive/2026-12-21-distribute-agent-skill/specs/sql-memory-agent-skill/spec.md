## ADDED Requirements

### Requirement: Repository-based agent installation
The standalone repository SHALL provide project installation instructions for Claude Code and Codex, an isolated Python environment and a functional check that needs no API credentials or research data.

#### Scenario: An agent receives a repository link
- **WHEN** a user asks the agent to install the skill into a trusted workspace
- **THEN** the agent can identify the host command, install the skill for that project, verify the result with synthetic inputs and explain how to invoke it.

#### Scenario: Reuse and isolation
- **WHEN** a user corrects a supported expression and later requests a different query
- **THEN** the skill can transfer the relevant preference without carrying over old values or leaking it into another project, and a repeated installation leaves existing memory intact.
