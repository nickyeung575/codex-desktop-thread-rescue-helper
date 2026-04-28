import unittest
from pathlib import Path

from tool import rescue_gui


ROOT = Path(__file__).resolve().parents[1]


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
        self.assertNotIn("sk-test-secret", text)
        self.assertNotIn("secret-token", text)
        self.assertNotIn("Bearer secret", text)
        self.assertIn("[REDACTED]", text)


if __name__ == "__main__":
    unittest.main()
