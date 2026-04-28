# Codex Desktop Thread Rescue

A local Windows helper for one specific Codex Desktop problem:

> the conversation gets stuck on `Automatically compacting context` and stops responding.

This is a community workaround, not an official OpenAI/Codex fix. It tries to recover the original desktop thread without restarting the whole app.

## What This Fork Adds

This fork keeps the original recovery logic and adds a more user-friendly script release flow:

- double-click launcher: `Start-Rescue.bat`
- stronger startup checks for Python + tkinter, Node.js, Codex CLI, and Codex Home
- adaptive GUI layout for smaller screens
- environment/diagnostics panel in the GUI
- one-click diagnostic copy for GitHub issue reports
- clearer confirmation before risky repair actions
- README and changelog written for normal Codex Desktop users

Upstream project:

<https://github.com/wangcangshu/codex-desktop-thread-rescue>

## When To Use It

Use this tool when a Codex Desktop thread:

- stays on `Automatically compacting context`
- looks frozen for several minutes
- has terminal work that may already be finished, but the desktop page is stale
- does not reliably recover after switching model, branching, or restarting

Do not use this tool for normal slow responses. Wait a few minutes first.

## Quick Start

1. Download or clone this project.
2. Keep Codex Desktop open.
3. Double-click:

```text
Start-Rescue.bat
```

If double-click does not work, run this from PowerShell in the project folder:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\tool\run_rescue_gui.ps1
```

If Python auto-detection picks the wrong Python, specify one:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\tool\run_rescue_gui.ps1 -PythonCommand python
```

## Recommended Repair Order

In the GUI:

1. Click `Refresh`.
2. Select the stuck thread.
3. Try `Manual Compact`.
4. If it still does not recover, try `5.4 Fallback`.
5. If the backend looks healed but the page is stale, try `Soft Reload`.
6. If the page still does not update, try `Restart UI`.
7. Use `Repair` only after the safer actions fail.

The heavier repair path can write local action reports and may append local recovery events when patch repair is enabled. The tool backs up local state before fallback patch repair.

## Environment Checks

The launcher and GUI check:

- Python with `tkinter`
- Node.js
- Codex CLI
- `%USERPROFILE%\.codex`
- whether Codex Desktop is running

If something is missing, the GUI diagnostics area shows what needs attention.

## Copy Diagnostics

When reporting a problem:

1. Select the relevant thread.
2. Click `Copy Diagnostics`.
3. Paste the text into your GitHub issue.

The diagnostic text is plain text and redacts common sensitive keys such as API keys, tokens, authorization headers, passwords, secrets, and cookies.

## Files

- `Start-Rescue.bat` - normal user launcher
- `tool/run_rescue_gui.ps1` - PowerShell launcher with dependency checks
- `tool/rescue_gui.py` - GUI
- `tool/auto_repair.py` - repair orchestration helpers
- `tool/external_compact_fallback.py` - fallback compact helper
- `tool/unstick_thread.py` - local rollout/state inspection and fallback patch repair
- `tool/codex_ipc_control.js` - Codex Desktop IPC helper

## Generated Files

The tool may create:

- `reports/gui_actions.jsonl`
- `reports/external_compact_fallback.jsonl`
- `reports/backups/...`
- `tool/__pycache__/...`

These are ignored by `.gitignore` and should not be included in a release package.

## Limitations

- Windows only.
- Not an official Codex Desktop fix.
- Does not patch the Codex application itself.
- May not recover every stuck thread.
- Some actions require Codex Desktop to be running.
- Fallback compaction requires Codex CLI access.

## License / Attribution Note

This helper is a repackaged fork based on:

<https://github.com/wangcangshu/codex-desktop-thread-rescue>

The upstream project attribution should stay visible in any copy of this repository. At the time this package was prepared, the local copy did not include a `LICENSE` file, so this repository intentionally does not add a new open-source license or claim relicensing rights over the upstream work. For a public release or a renamed independent project, confirm the licensing terms with the upstream author first.
