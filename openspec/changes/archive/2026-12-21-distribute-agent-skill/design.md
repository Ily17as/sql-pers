## Context

The earlier installation was distributed as a local archive. Linking directly to a folder without provisioning Python would leave an unusable skill.

## Decisions

Use a canonical skills/sql-memory-v11 directory. A project installer creates a separate Python environment and checks the skill and the complete edit-to-answer path. Keep the two hosts on the same state only inside one workspace. Distinguish the versioned research code from its distribution adapter. Provide install instructions that an agent can discover directly from the repository root.

## Risks

Guard against accidental replacement and cross-project data mixing. Test fresh, repeated and conflicting installation and compare adapter output with the original study. Exclude local paths, private files and model credentials.
