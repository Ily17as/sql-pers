## Why

Users of Claude Code and Codex need a repository link that their agent can use to install and verify the SQL memory algorithm in a trusted project.

## What Changes

Package only the agent runtime, documentation and tests in an independent repository. Add project-specific setup instructions and a synthetic cross-process check. Keep research data and user stores out of Git.

## Capabilities

- sql-memory-agent-skill

## Impact

The published adapter uses the existing graph. The original source and measurement artifacts remain unchanged.
