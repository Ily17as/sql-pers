## Context

The public repository name is shorter than the installed skill name. The installer, launcher and memory paths depend on the latter.

## Decisions

Use the GitHub URL in both installation entry points. Keep `sql-memory-v11` as the installed identifier. Include the MIT text and the author's notice at the repository root and in the installed copy.

## Risks

Verify that the source tree contains only distribution files. Compare the packaged skill with its manifest and check both installation targets from a fresh checkout.
