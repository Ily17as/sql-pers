## 1. Build
- [x] 1.1 Prepare a standalone source tree for agent installation.
- [x] 1.2 Document the algorithm, data boundaries, supported SQL and host-specific commands.
## 2. Verify
- [x] 2.1 Check installation, persistence, rejection paths, replay and package contents.
- [x] 2.2 Verify a clean checkout and synchronize the specification.

## Verification

- All 14 tests passed in a clean copy of the Git index on Apple Silicon with Python 3.12. The installer passed with PyPI wheels and with offline wheels.
- Codex CLI 0.144.1 reported the installed project skill as enabled. Claude Code 2.1.170 listed the skill on initialization. These checks used no live model completions.
- A deterministic graph replay with recorded decisions matched the reference across 12 histories, 51 updates and 72 subsequent SQL requests. Private replay fixtures are excluded.
- Verified skill metadata, Python syntax, file checksums and the specification delta. OpenSpec CLI was unavailable, so the change structure and spec synchronization were checked manually.
