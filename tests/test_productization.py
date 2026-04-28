import unittest
from pathlib import Path
from types import SimpleNamespace

from tool import rescue_gui


ROOT = Path(__file__).resolve().parents[1]


def thread_row(**overrides):
    defaults = {
        "status_rank": "healthy",
        "status_label": "正常 / Healthy",
        "inspect_status": "no_open_turn",
        "compact_state_kind": "none",
        "compact_state_label": "-",
        "compact_state_detail": "",
        "frontend_sync_label": "",
        "frontend_sync_detail": "",
        "risk_label": "较低复发风险 / Lower recurrence risk",
        "risk_reason": "No strong high-risk signals are visible right now.",
        "open_turns": [],
        "open_age_text": "-",
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


class ProductizationTests(unittest.TestCase):
    def test_start_rescue_bat_exists_and_uses_bypass_launcher(self):
        start_script = ROOT / "Start-Rescue.bat"
        self.assertTrue(start_script.exists())
        text = start_script.read_text(encoding="utf-8")
        self.assertIn("-NoProfile", text)
        self.assertIn("-ExecutionPolicy Bypass", text)
        self.assertIn("tool\\run_rescue_gui.ps1", text)
        self.assertIn("pause", text.lower())

    def test_powershell_launcher_checks_python_tkinter_and_dependencies(self):
        launcher = (ROOT / "tool" / "run_rescue_gui.ps1").read_text(encoding="utf-8")
        self.assertIn("Test-PythonTkinter", launcher)
        self.assertIn("import tkinter", launcher)
        self.assertIn("Get-Command node", launcher)
        self.assertIn("Get-Command codex", launcher)
        self.assertIn(".codex", launcher)

    def test_diagnostic_text_has_core_fields_and_redacts_secrets(self):
        text = rescue_gui.build_diagnostic_text(
            env={
                "python": {"ok": True, "command": "python", "detail": "Python 3.12.3"},
                "node": {"ok": True, "command": "node", "detail": "v24.14.0"},
                "codex_cli": {"ok": True, "command": "codex", "detail": "codex-cli 0.125.0-alpha.3"},
                "codex_home": {"ok": True, "path": r"C:\\Users\\Nick\\.codex", "detail": "found"},
                "codex_desktop": {"ok": False, "detail": "not running"},
            },
            selected_thread={
                "thread_id": "thread-123",
                "title": "检查参考文献",
                "status": "Open Turn",
                "model": "gpt-5.5 high",
                "workspace": r"D:\\VibeCoding\\codex-desktop-thread-rescue-Helper",
                "updated": "2026-04-28 22:54:13",
                "inspect_status": "orphan_task_started",
                "compact_state": "Latest compact failed remotely",
                "compact_detail": "Remote compact returned 500.",
                "risk": "High recurrence risk",
                "recommended_action": "5.4 回退",
                "recommended_reason": "最近 compact 返回 HTTP 500。",
                "open_turn_count": 1,
            },
            last_action={
                "status": "failed",
                "api_key": "sk-test-secret",
                "token": "secret-token",
                "nested": {"authorization": "Bearer secret"},
            },
        )

        self.assertIn("Codex Thread Rescue Diagnostics", text)
        self.assertIn("python: OK", text)
        self.assertIn("node: OK", text)
        self.assertIn("codex_cli: OK", text)
        self.assertIn("codex_home: OK", text)
        self.assertIn("codex_desktop: MISSING", text)
        self.assertIn("thread-123", text)
        self.assertIn("recommended_action: 5.4 回退", text)
        self.assertIn("compact_detail: Remote compact returned 500.", text)
        self.assertIn("risk: High recurrence risk", text)
        self.assertNotIn("sk-test-secret", text)
        self.assertNotIn("secret-token", text)
        self.assertNotIn("Bearer secret", text)
        self.assertIn("[REDACTED]", text)

    def test_recommended_action_for_healthy_thread_is_noop(self):
        recommendation = rescue_gui.determine_recommended_action(thread_row())

        self.assertEqual(recommendation["action"], "不操作")
        self.assertIn("正常", recommendation["reason"])

    def test_recommended_action_for_backend_healed_thread_is_soft_reload(self):
        recommendation = rescue_gui.determine_recommended_action(
            thread_row(
                status_rank="sync",
                frontend_sync_label="后台已压好，前端可能没刷新",
                frontend_sync_detail="Try Soft Reload UI first.",
            )
        )

        self.assertEqual(recommendation["action"], "软刷新")
        self.assertIn("重载界面", recommendation["reason"])

    def test_recommended_action_for_stuck_thread_is_manual_compact(self):
        recommendation = rescue_gui.determine_recommended_action(
            thread_row(status_rank="stuck", inspect_status="orphan_task_started")
        )

        self.assertEqual(recommendation["action"], "手动压缩")
        self.assertIn("open turn", recommendation["reason"])

    def test_recommended_action_for_compact_remote_failure_is_gpt54_fallback(self):
        recommendation = rescue_gui.determine_recommended_action(
            thread_row(
                status_rank="stuck",
                inspect_status="orphan_task_started",
                compact_state_kind="failure",
                compact_state_label="Latest compact returned 404",
                compact_state_detail="Remote compact failed: model gpt-5.5 is unavailable.",
            )
        )

        self.assertEqual(recommendation["action"], "5.4 回退")
        self.assertIn("模型", recommendation["reason"])

    def test_recommended_action_for_active_thread_is_wait_and_refresh(self):
        recommendation = rescue_gui.determine_recommended_action(
            thread_row(status_rank="active", inspect_status="orphan_task_started", open_age_text="42s")
        )

        self.assertEqual(recommendation["action"], "等待或刷新")
        self.assertIn("不要立刻 patch", recommendation["reason"])


if __name__ == "__main__":
    unittest.main()
