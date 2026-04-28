import unittest
import tempfile
from pathlib import Path
from types import SimpleNamespace

from tool import rescue_gui


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"


def thread_row(**overrides):
    defaults = {
        "status_rank": "healthy",
        "status_label": "正常 / Healthy",
        "inspect_status": "no_open_turn",
        "compact_state_kind": "none",
        "compact_state_timestamp_ms": None,
        "compact_state_label": "-",
        "compact_state_detail": "",
        "frontend_sync_label": "",
        "frontend_sync_detail": "",
        "risk_label": "较低复发风险 / Lower recurrence risk",
        "risk_reason": "No strong high-risk signals are visible right now.",
        "open_turns": [],
        "open_turn": None,
        "open_age_text": "-",
        "thread_id": "thread-123",
        "title": "Thread",
        "rollout_path": str(FIXTURES / "rollout_orphan_task_started.jsonl"),
        "raw_thread": {"id": "thread-123", "title": "Thread"},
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

    def test_action_guard_blocks_recovery_when_backend_healed(self):
        row = thread_row(
            status_rank="sync",
            inspect_status="no_open_turn",
            compact_state_kind="success",
            frontend_sync_label="Backend compacted; UI may be stale",
        )

        manual = rescue_gui.determine_action_guard(row, "manual_compact")
        fallback = rescue_gui.determine_action_guard(row, "fallback_compact_gpt54")
        soft_reload = rescue_gui.determine_action_guard(row, "soft_reload")

        self.assertFalse(manual["enabled"])
        self.assertFalse(fallback["enabled"])
        self.assertTrue(soft_reload["enabled"])

    def test_action_guard_allows_fallback_only_for_compact_failures(self):
        normal_stuck = thread_row(status_rank="stuck", inspect_status="orphan_task_started")
        fallback = rescue_gui.determine_action_guard(normal_stuck, "fallback_compact_gpt54")
        self.assertFalse(fallback["enabled"])
        self.assertEqual(fallback["status"], "fallback_not_recommended")

        compact_failed = thread_row(
            status_rank="stuck",
            inspect_status="orphan_task_started",
            compact_state_kind="failure",
            compact_state_label="Latest compact returned 500",
            compact_state_detail="error sending request for url (https://chatgpt.com/backend-api/codex/responses/compact)",
        )
        fallback = rescue_gui.determine_action_guard(compact_failed, "fallback_compact_gpt54")
        self.assertTrue(fallback["enabled"])
        self.assertTrue(fallback["confirm_required"])

    def test_action_guard_blocks_active_not_stuck_thread(self):
        row = thread_row(status_rank="active", inspect_status="orphan_task_started")

        manual = rescue_gui.determine_action_guard(row, "manual_compact")
        repair = rescue_gui.determine_action_guard(row, "repair_selected")

        self.assertTrue(manual["enabled"])
        self.assertTrue(manual["confirm_required"])
        self.assertFalse(repair["enabled"])
        self.assertEqual(manual["status"], "active_confirm")

    def test_compact_success_with_stale_open_turn_allows_frontend_sync(self):
        row = thread_row(
            status_rank="active",
            inspect_status="orphan_task_started",
            compact_state_kind="success",
            compact_state_timestamp_ms=1777370405000,
            compact_state_label="Latest compact succeeded",
            open_turns=[{"turn_id": "turn-open", "started_at": 1777370400}],
        )

        recommendation = rescue_gui.determine_recommended_action(row)
        soft_reload = rescue_gui.determine_action_guard(row, "soft_reload")
        restart = rescue_gui.determine_action_guard(row, "restart_renderer")
        manual = rescue_gui.determine_action_guard(row, "manual_compact")
        fallback = rescue_gui.determine_action_guard(row, "fallback_compact_gpt54")

        self.assertEqual(recommendation["action"], "软刷新")
        self.assertTrue(soft_reload["enabled"])
        self.assertTrue(restart["enabled"])
        self.assertFalse(manual["enabled"])
        self.assertFalse(fallback["enabled"])

    def test_rollout_fixture_detects_no_open_turn(self):
        info = rescue_gui.inspect_thread(
            {"id": "thread-ok", "title": "OK"},
            FIXTURES / "rollout_no_open_turn.jsonl",
        )

        self.assertEqual(info["status"], "no_open_turn")
        self.assertEqual(info["open_turns"], [])

    def test_rollout_fixture_detects_orphan_task_started(self):
        info = rescue_gui.inspect_thread(
            {"id": "thread-open", "title": "Open"},
            FIXTURES / "rollout_orphan_task_started.jsonl",
        )

        self.assertEqual(info["status"], "orphan_task_started")
        self.assertEqual(info["open_turn"]["turn_id"], "turn-open")

    def test_rollout_fixture_detects_compact_model_failure(self):
        state = rescue_gui.load_rollout_compact_state(FIXTURES / "rollout_compact_404.jsonl")

        self.assertEqual(state["kind"], "failure")
        self.assertIn("model gpt-5.5", state["detail"])

    def test_rollout_fixture_detects_compact_http_500(self):
        state = rescue_gui.load_rollout_compact_state(FIXTURES / "rollout_compact_500.jsonl")

        self.assertEqual(state["kind"], "failure")
        self.assertIn("500", state["detail"])

    def test_rollout_fixture_detects_backend_compacted_state(self):
        state = rescue_gui.load_rollout_compact_state(FIXTURES / "rollout_compacted_success.jsonl")

        self.assertEqual(state["kind"], "success")

    def test_rollout_fixture_detects_active_not_stuck_open_turn(self):
        info = rescue_gui.inspect_thread(
            {"id": "thread-active", "title": "Active"},
            FIXTURES / "rollout_active_not_stuck.jsonl",
        )
        recommendation = rescue_gui.determine_recommended_action(
            thread_row(
                inspect_status=info["status"],
                status_rank="active",
                open_turns=info["open_turns"],
                compact_state={"kind": "unknown", "detail": "-"},
            )
        )

        self.assertEqual(info["status"], "orphan_task_started")
        self.assertEqual(recommendation["action"], "等待或刷新")

    def test_preflight_blocks_missing_state_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = rescue_gui.preflight_rescue_action(
                codex_home=Path(tmp),
                thread=thread_row(),
                action="manual_compact",
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "missing_state_db")

    def test_preflight_blocks_missing_rollout(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_db = Path(tmp) / "state_5.sqlite"
            state_db.write_text("", encoding="utf-8")
            result = rescue_gui.preflight_rescue_action(
                codex_home=Path(tmp),
                thread=thread_row(rollout_path=str(Path(tmp) / "missing.jsonl")),
                action="manual_compact",
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "missing_rollout")

    def test_preflight_blocks_already_healthy_thread(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_db = Path(tmp) / "state_5.sqlite"
            state_db.write_text("", encoding="utf-8")
            result = rescue_gui.preflight_rescue_action(
                codex_home=Path(tmp),
                thread=thread_row(rollout_path=str(FIXTURES / "rollout_no_open_turn.jsonl")),
                action="manual_compact",
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "already_healthy")

    def test_preflight_blocks_backend_healed_thread(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_db = Path(tmp) / "state_5.sqlite"
            state_db.write_text("", encoding="utf-8")
            result = rescue_gui.preflight_rescue_action(
                codex_home=Path(tmp),
                thread=thread_row(rollout_path=str(FIXTURES / "rollout_compacted_success.jsonl")),
                action="manual_compact",
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "backend_healed")

    def test_preflight_allows_open_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_db = Path(tmp) / "state_5.sqlite"
            state_db.write_text("", encoding="utf-8")
            result = rescue_gui.preflight_rescue_action(
                codex_home=Path(tmp),
                thread=thread_row(rollout_path=str(FIXTURES / "rollout_orphan_task_started.jsonl")),
                action="manual_compact",
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["open_turn_ids"], ["turn-open"])

    def test_preflight_blocks_compacted_stale_open_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_db = Path(tmp) / "state_5.sqlite"
            state_db.write_text("", encoding="utf-8")
            result = rescue_gui.preflight_rescue_action(
                codex_home=Path(tmp),
                thread=thread_row(rollout_path=str(FIXTURES / "rollout_compacted_but_stale_open_turn.jsonl")),
                action="manual_compact",
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "backend_healed_stale_open_turn")

    def test_patch_repair_requires_same_open_turn_after_failures(self):
        before = [{"turn_id": "turn-open"}]
        after = [{"turn_id": "turn-open"}]

        allowed = rescue_gui.can_patch_repair(
            before_open_turns=before,
            after_open_turns=after,
            compact_ok=False,
            live_interrupt_ok=False,
        )

        self.assertTrue(allowed["ok"])

    def test_patch_repair_blocks_changed_open_turn(self):
        allowed = rescue_gui.can_patch_repair(
            before_open_turns=[{"turn_id": "old"}],
            after_open_turns=[{"turn_id": "new"}],
            compact_ok=False,
            live_interrupt_ok=False,
        )

        self.assertFalse(allowed["ok"])
        self.assertEqual(allowed["status"], "open_turn_changed")

    def test_post_action_classifies_success_unresolved_and_manual_confirm(self):
        success = rescue_gui.classify_post_action_result({"after_status": "no_open_turn", "result": {"ok": True}})
        unresolved = rescue_gui.classify_post_action_result(
            {"after_status": "orphan_task_started", "after_open_turns": [{"turn_id": "t"}], "result": {"ok": False}}
        )
        manual = rescue_gui.classify_post_action_result(
            {"after_status": "orphan_task_started", "result": {"ok": True}}
        )

        self.assertEqual(success["status"], "success")
        self.assertEqual(unresolved["status"], "unresolved")
        self.assertEqual(manual["status"], "needs_manual_confirm")


if __name__ == "__main__":
    unittest.main()
