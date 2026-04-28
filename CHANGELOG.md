# Changelog

## 0.2.0-fork

### Added

- Added `Start-Rescue.bat` for double-click startup.
- Added startup checks for Python + tkinter, Node.js, Codex CLI, and Codex Home.
- Added GUI environment diagnostics and `Copy Diagnostics`.
- Added per-thread recommended next actions in the details panel and diagnostic copy output.
- Added preflight safety checks, post-action verification summaries, patch repair guards, and rollout fixture tests.
- Added diagnostic redaction for common secret fields.
- Added confirmation before the main repair flow, including fallback patch repair warnings.
- Added unit tests for script productization and diagnostic redaction.

### Changed

- Improved GUI layout for smaller screens.
- Reworked the GUI control area with flatter custom panels and shorter labels so recovery actions, diagnostics, and advanced options remain visible.
- Split the controls into filter, option, runtime, action, and diagnostics areas.
- Added horizontal scrolling to the thread list.
- Hid the `Thread ID` column from the main list while keeping copy/details access.
- Rewrote README for normal Codex Desktop users.

## 2026-04-24

### Changed

- Reframed the repair strategy around chats stuck on `Automatically compacting context`.
- Stopped treating `interrupt` as the default first action.
- Prioritized `Manual Compact (Same Model First)`.
- Kept `5.4 Fallback Compact` as a separate recovery path for compact-specific failures, especially around `gpt-5.5`.
- Added clearer frontend sync guidance:
  - `Soft Reload UI`
  - `Restart Renderer Only`

### Fixed

- Corrected the tool logic so manual compact and 5.4 fallback compact are treated as different paths.
- Improved detection for cases where backend compaction succeeded but the chat page stayed stale.
- Updated the GUI wording to better reflect the newer `gpt-5.5` behavior.
