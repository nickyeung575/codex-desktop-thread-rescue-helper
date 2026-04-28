from __future__ import annotations

import json
import os
import platform
import queue
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import traceback
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import messagebox, ttk

try:
    from .auto_repair import (
        classify_live_interrupt_failure,
        is_codex_running,
        live_failure_can_fallback,
        run_live_compact,
        run_live_interrupt_until_stable,
    )
    from .external_compact_fallback import run_external_compact_fallback
    from .unstick_thread import (
        append_abort_events_many,
        backup_files,
        connect_sqlite,
        inspect_thread,
        normalize_path,
        update_thread_timestamp,
    )
except ImportError:
    from auto_repair import (
        classify_live_interrupt_failure,
        is_codex_running,
        live_failure_can_fallback,
        run_live_compact,
        run_live_interrupt_until_stable,
    )
    from external_compact_fallback import run_external_compact_fallback
    from unstick_thread import (
        append_abort_events_many,
        backup_files,
        connect_sqlite,
        inspect_thread,
        normalize_path,
        update_thread_timestamp,
    )


def bi(zh: str, en: str) -> str:
    if any("\ue000" <= char <= "\uf8ff" for char in zh) or "\ufffd" in zh:
        return en
    return f"{zh} / {en}"


APP_TITLE = bi("Codex 线程修复器", "Codex Thread Rescue")
DEFAULT_LIMIT = 25
DEFAULT_STUCK_SECONDS = 180
DEFAULT_SETTLE_SECONDS = 6
DEFAULT_TIMEOUT_MS = 12000
DEFAULT_COMPACT_SETTLE_SECONDS = 45
FRONTEND_SYNC_WINDOW_SECONDS = 900

FRONTEND_REFRESH_TIP = bi(
    "重要：只有在工具已经修复成功，并且重新检查后确认这条线程已经没有 open turn 时，才适合回到原聊天里发一句很短的话，例如“继续”，来刷新前端显示。如果线程仍然显示 open turn，或者你一发消息它又开始压缩，就不要把发消息当成刷新手段。",
    "Important: only use a short follow-up message such as 'continue' when the tool has already repaired the thread and a fresh re-check shows no open turn. If the thread still shows an open turn, or a new message immediately starts compaction again, do not use a new message as a refresh trick.",
)

STATUS_TEXT = {
    "healthy": bi("正常", "Healthy"),
    "sync": bi("后台已好", "Backend Healed"),
    "stuck": bi("可能卡死", "Likely Stuck"),
    "active": bi("有未完成回合", "Open Turn"),
    "error": bi("检查失败", "Inspect Error"),
}

COMPACT_HTTP_STATUS_RE = re.compile(r"http\.response\.status_code=(\d+)")
COMPACT_SEND_ERROR_TEXT = "error sending request for url (https://chatgpt.com/backend-api/codex/responses/compact)"
APP_VERSION = "0.2.0-fork"
SENSITIVE_KEY_RE = re.compile(r"(api[_-]?key|token|authorization|password|secret|cookie)", re.IGNORECASE)

COLORS = {
    "app_bg": "#eef3f8",
    "panel": "#ffffff",
    "panel_alt": "#f7fafc",
    "ink": "#162033",
    "muted": "#627089",
    "border": "#d8e1ec",
    "hero": "#10243e",
    "hero_2": "#19385f",
    "hero_text": "#ffffff",
    "hero_muted": "#c9d8ec",
    "accent": "#1d70b8",
    "accent_hover": "#155d9c",
    "safe": "#1b7f52",
    "warning": "#9a6700",
    "danger": "#b3261e",
    "status_bg": "#dbeafe",
    "tip_bg": "#fff8e6",
    "tip_border": "#e8cf8a",
}


def utc_timestamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def pretty_path(value: str) -> str:
    value = value or ""
    if value.startswith("\\\\?\\"):
        value = value[4:]
    return value


def basename_or_path(value: str) -> str:
    clean = pretty_path(value)
    if not clean:
        return ""
    return os.path.basename(clean.rstrip("\\/")) or clean


def format_local_timestamp(timestamp_ms: int | None) -> str:
    if not timestamp_ms:
        return ""
    return datetime.fromtimestamp(timestamp_ms / 1000).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def format_age(seconds: int | None) -> str:
    if seconds is None:
        return "-"
    if seconds < 60:
        return f"{seconds}s"
    minutes, remain = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {remain}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m"


def now_seconds() -> int:
    return int(time.time())


def ensure_output_dir() -> Path:
    output_dir = Path(__file__).resolve().parent.parent / "reports"
    output_dir.mkdir(parents=True, exist_ok=True)
    return output_dir


def append_jsonl(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")


def run_version_probe(command: str, *args: str, timeout_seconds: int = 5) -> dict:
    executable = shutil.which(command)
    if not executable:
        return {"ok": False, "command": command, "detail": "not found"}
    try:
        result = subprocess.run(
            [command, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            check=False,
        )
    except Exception as exc:
        return {"ok": False, "command": command, "path": executable, "detail": str(exc)}

    output = (result.stdout or result.stderr or "").strip().splitlines()
    detail = output[0] if output else f"exit {result.returncode}"
    return {
        "ok": result.returncode == 0,
        "command": command,
        "path": executable,
        "detail": detail,
    }


def collect_environment_status(codex_home: Path, node_command: str = "node") -> dict:
    python_status = {
        "ok": True,
        "command": "python",
        "path": shutil.which("python") or "",
        "detail": platform.python_version(),
    }
    node_status = run_version_probe(node_command, "--version")
    codex_status = run_version_probe("codex", "--version")
    codex_home_status = {
        "ok": codex_home.exists(),
        "path": str(codex_home),
        "detail": "found" if codex_home.exists() else "missing",
    }
    return {
        "app_version": APP_VERSION,
        "system": platform.platform(),
        "python": python_status,
        "node": node_status,
        "codex_cli": codex_status,
        "codex_home": codex_home_status,
        "codex_desktop": {
            "ok": is_codex_running(),
            "detail": "running" if is_codex_running() else "not running",
        },
    }


def redact_sensitive(value):
    if isinstance(value, dict):
        return {
            key: ("[REDACTED]" if SENSITIVE_KEY_RE.search(str(key)) else redact_sensitive(child))
            for key, child in value.items()
        }
    if isinstance(value, list):
        return [redact_sensitive(item) for item in value]
    if isinstance(value, str) and re.search(r"\b(sk-[A-Za-z0-9_-]{8,}|Bearer\s+\S+)", value):
        return "[REDACTED]"
    return value


def build_diagnostic_text(
    *,
    env: dict,
    selected_thread: dict | None = None,
    last_action: dict | None = None,
) -> str:
    lines = [
        "Codex Thread Rescue Diagnostics",
        f"version: {env.get('app_version', APP_VERSION)}",
        f"system: {env.get('system', platform.platform())}",
        "",
        "Environment:",
    ]
    for key in ("python", "node", "codex_cli", "codex_home", "codex_desktop"):
        status = env.get(key) or {}
        state = "OK" if status.get("ok") else "MISSING"
        detail = status.get("detail") or status.get("path") or "-"
        command = status.get("command") or status.get("path") or ""
        suffix = f" ({command})" if command else ""
        lines.append(f"- {key}: {state}{suffix} - {detail}")

    if selected_thread:
        lines.extend(["", "Selected Thread:"])
        for key in (
            "thread_id",
            "title",
            "status",
            "model",
            "workspace",
            "updated",
            "inspect_status",
            "compact_state",
            "compact_detail",
            "risk",
            "recommended_action",
            "recommended_reason",
            "open_turn_count",
        ):
            if key not in selected_thread:
                continue
            lines.append(f"- {key}: {selected_thread.get(key, '-')}")

    if last_action:
        lines.extend(["", "Last Action:"])
        lines.append(json.dumps(redact_sensitive(last_action), ensure_ascii=False, indent=2))

    return "\n".join(lines)


@dataclass
class ThreadSummary:
    thread_id: str
    title: str
    cwd: str
    cwd_display: str
    updated_at_ms: int
    updated_text: str
    model: str
    reasoning_effort: str
    rollout_path: str
    inspect_status: str
    status_label: str
    status_rank: str
    open_age_seconds: int | None
    open_age_text: str
    rollout_idle_seconds: int | None
    open_turn: dict | None
    open_turns: list[dict]
    compact_event_count: int
    compact_http_500_count: int
    compact_send_error_count: int
    compact_state_kind: str
    compact_state_timestamp_ms: int | None
    compact_state_label: str
    compact_state_time_text: str
    compact_state_detail: str
    frontend_sync_label: str
    frontend_sync_detail: str
    risk_label: str
    risk_rank: str
    risk_reason: str
    raw_thread: dict


def load_thread_compact_stats(codex_home: Path, thread_id: str) -> dict:
    logs_db = codex_home / "logs_2.sqlite"
    stats = {
        "compact_event_count": 0,
        "compact_http_500_count": 0,
        "compact_send_error_count": 0,
    }
    if not logs_db.exists():
        return stats

    conn = sqlite3.connect(str(logs_db))
    try:
        conn.row_factory = sqlite3.Row
        stats["compact_event_count"] = int(
            (
                conn.execute(
                    "select count(*) as n from logs where thread_id = ? and feedback_log_body like ?",
                    (thread_id, '%api.path="responses/compact"%'),
                ).fetchone()
                or {"n": 0}
            )["n"]
        )
        stats["compact_http_500_count"] = int(
            (
                conn.execute(
                    "select count(*) as n from logs where thread_id = ? and feedback_log_body like ?",
                    (thread_id, "%http.response.status_code=500%"),
                ).fetchone()
                or {"n": 0}
            )["n"]
        )
        stats["compact_send_error_count"] = int(
            (
                conn.execute(
                    "select count(*) as n from logs where thread_id = ? and feedback_log_body like ?",
                    (
                        thread_id,
                        "%error sending request for url (https://chatgpt.com/backend-api/codex/responses/compact)%",
                    ),
                ).fetchone()
                or {"n": 0}
            )["n"]
        )
    except Exception:
        return stats
    finally:
        conn.close()

    return stats


def format_log_timestamp(ts: int | None) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def iso_to_timestamp_ms(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)
    except Exception:
        return None


def summarize_compact_error_message(message: str) -> str:
    message = (message or "").strip()
    if not message:
        return "-"
    if "does not exist or you do not have access to it" in message:
        match = re.search(r"The model `([^`]+)` does not exist or you do not have access to it", message)
        if match:
            return bi(
                f"远端 compact 失败：模型 {match.group(1)} 不可用，或当前账号无权限。",
                f"Remote compact failed: model {match.group(1)} is unavailable or not accessible for this account.",
            )
        return bi(
            "远端 compact 失败：模型不可用，或当前账号无权限。",
            "Remote compact failed: the model is unavailable or not accessible for this account.",
        )
    if "unexpected status 404 Not Found" in message:
        return bi(
            "远端 compact 返回 404。",
            "Remote compact returned 404.",
        )
    if "unexpected status 403 Forbidden" in message:
        return bi(
            "远端 compact 返回 403。",
            "Remote compact returned 403.",
        )
    if "unexpected status 500" in message or "http 500" in message:
        return bi(
            "远端 compact 返回 500。",
            "Remote compact returned 500.",
        )
    return message.split(", url:", 1)[0].strip()


def load_rollout_compact_state(rollout_path: Path) -> dict | None:
    if not rollout_path.exists():
        return None

    tail: deque[str] = deque(maxlen=400)
    try:
        with rollout_path.open("r", encoding="utf-8", errors="ignore") as handle:
            for line in handle:
                text = line.rstrip("\n")
                if text:
                    tail.append(text)
    except Exception:
        return None

    for text in reversed(tail):
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            continue

        if obj.get("type") == "compacted":
            timestamp_ms = iso_to_timestamp_ms(obj.get("timestamp"))
            return {
                "kind": "success",
                "timestamp_ms": timestamp_ms,
                "label": bi("最近一次 compact 成功", "Latest compact succeeded"),
                "time_text": format_local_timestamp(timestamp_ms),
                "detail": bi(
                    "后端已经完成了一次上下文压缩。",
                    "The backend has already completed a context compaction.",
                ),
            }

        if obj.get("type") != "event_msg":
            continue

        payload = obj.get("payload") or {}
        if payload.get("type") != "error":
            continue

        message = (payload.get("message") or "").strip()
        if "compact" not in message.lower():
            continue

        return {
            "kind": "failure",
            "timestamp_ms": iso_to_timestamp_ms(obj.get("timestamp")),
            "label": bi("最近一次 compact 远端失败", "Latest compact failed remotely"),
            "time_text": format_local_timestamp(iso_to_timestamp_ms(obj.get("timestamp"))),
            "detail": summarize_compact_error_message(message),
        }

    return None


def load_thread_compact_state(codex_home: Path, thread_id: str, rollout_path: Path) -> dict:
    rollout_state = load_rollout_compact_state(rollout_path)
    if rollout_state:
        return rollout_state

    logs_db = codex_home / "logs_2.sqlite"
    default_state = {
        "kind": "unknown",
        "timestamp_ms": None,
        "label": bi("未发现最近 compact 结果", "No recent compact result"),
        "time_text": "-",
        "detail": bi("最近没有看到明确的 compact 成功或失败记录。", "No recent compact success or failure record was found."),
    }
    if not logs_db.exists():
        return default_state

    conn = sqlite3.connect(str(logs_db))
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            select ts, feedback_log_body
            from logs
            where thread_id = ?
              and (
                feedback_log_body like ?
                or feedback_log_body like ?
                or feedback_log_body like ?
              )
            order by ts desc, id desc
            limit 20
            """,
            (
                thread_id,
                '%api.path="responses/compact"%',
                "%http.response.status_code=%",
                f"%{COMPACT_SEND_ERROR_TEXT}%",
            ),
        ).fetchall()
    except Exception:
        conn.close()
        return default_state
    finally:
        try:
            conn.close()
        except Exception:
            pass

    for row in rows:
        body = row["feedback_log_body"] or ""
        ts = int(row["ts"])
        time_text = format_log_timestamp(ts)
        timestamp_ms = ts * 1000
        if COMPACT_SEND_ERROR_TEXT in body:
            return {
                "kind": "failure",
                "timestamp_ms": timestamp_ms,
                "label": bi("最近一次 compact 发送失败", "Latest compact send failed"),
                "time_text": time_text,
                "detail": bi(
                    "请求已经发起，但到 chatgpt.com 的 compact 请求没有成功发出去。",
                    "The compact request was started but was not sent successfully to chatgpt.com.",
                ),
            }

        match = COMPACT_HTTP_STATUS_RE.search(body)
        if match:
            status_code = int(match.group(1))
            if status_code == 200:
                return {
                    "kind": "success",
                    "timestamp_ms": timestamp_ms,
                    "label": bi("最近一次 compact 成功", "Latest compact succeeded"),
                    "time_text": time_text,
                    "detail": bi("最近一次 compact 请求返回了 200。", "The latest compact request returned 200."),
                }
            return {
                "kind": "failure",
                "timestamp_ms": timestamp_ms,
                "label": bi(f"最近一次 compact 返回 {status_code}", f"Latest compact returned {status_code}"),
                "time_text": time_text,
                "detail": bi(
                    f"最近一次 compact 请求返回了 HTTP {status_code}。",
                    f"The latest compact request returned HTTP {status_code}.",
                ),
            }

    if rows:
        return {
            "kind": "activity",
            "timestamp_ms": int(rows[0]["ts"]) * 1000,
            "label": bi("最近触发过 compact", "Recent compact activity"),
            "time_text": format_log_timestamp(int(rows[0]["ts"])),
            "detail": bi(
                "看到了 compact 链路活动，但最近几条日志里没有明确成功或失败结果。",
                "Compact activity was seen, but the latest log entries did not contain a clear success or failure outcome.",
            ),
        }

    return default_state


def determine_frontend_sync_hint(
    *,
    inspect_status: str,
    compact_state_kind: str,
    compact_state_timestamp_ms: int | None,
    now_ms: int,
) -> tuple[str, str]:
    if inspect_status != "no_open_turn":
        return "", ""
    if compact_state_kind != "success":
        return "", ""
    if compact_state_timestamp_ms and (now_ms - compact_state_timestamp_ms) > FRONTEND_SYNC_WINDOW_SECONDS * 1000:
        return "", ""
    return (
        bi("后台已经压好，前端可能没刷新", "Backend compacted; UI may be stale"),
        bi(
            "先点“软刷新前端”。如果聊天页还是旧画面，再点“只重载界面层”。这两步只应该在没有 open turn 的前提下做。",
            "Try Soft Reload UI first. If the chat page is still stale, use Restart Renderer Only. Only do this when the thread has no open turn.",
        ),
    )


def compact_success_covers_open_turns(
    *,
    compact_state_kind: str,
    compact_state_timestamp_ms: int | None,
    open_turns: list[dict],
) -> bool:
    if compact_state_kind != "success" or not compact_state_timestamp_ms or not open_turns:
        return False
    latest_open_turn_ms = 0
    for turn in open_turns:
        started_at = turn.get("started_at")
        if isinstance(started_at, (int, float)):
            latest_open_turn_ms = max(latest_open_turn_ms, int(started_at * 1000))
    return bool(latest_open_turn_ms and compact_state_timestamp_ms >= latest_open_turn_ms)


def determine_recommended_action(row) -> dict[str, str]:
    status_rank = (getattr(row, "status_rank", "") or "").lower()
    inspect_status = (getattr(row, "inspect_status", "") or "").lower()
    compact_kind = (getattr(row, "compact_state_kind", "") or "").lower()
    compact_label = getattr(row, "compact_state_label", "") or ""
    compact_detail = getattr(row, "compact_state_detail", "") or ""
    compact_text = f"{compact_label} {compact_detail}".lower()
    frontend_sync_label = getattr(row, "frontend_sync_label", "") or ""

    if compact_success_with_stale_open_turn(row):
        return {
            "action": "软刷新",
            "reason": "compact 已经成功，但 rollout 仍残留 open turn；这通常是状态/前端未同步，先软刷新，再重载界面。",
        }

    if compact_kind == "failure":
        if any(marker in compact_text for marker in ("404", "403", "model", "access", "unavailable", "does not exist")):
            return {
                "action": "5.4 回退",
                "reason": "最近 compact 像是模型权限、404 或 403 问题；先只给 compact 临时使用 5.4。",
            }
        if any(marker in compact_text for marker in ("500", "send error", "sending request", "failed")):
            return {
                "action": "5.4 回退",
                "reason": "最近 compact 返回 HTTP 500 或发送失败；先试 5.4 回退，失败后再考虑修复选中。",
            }

    if status_rank == "sync" or (inspect_status == "no_open_turn" and frontend_sync_label):
        return {
            "action": "软刷新",
            "reason": "后台已经没有 open turn；先软刷新，如果聊天页仍不同步，再重载界面。",
        }

    if status_rank == "stuck":
        return {
            "action": "手动压缩",
            "reason": "线程已经像是卡在 open turn；先用手动压缩推进，不要一开始就 patch。",
        }

    if status_rank == "active":
        return {
            "action": "等待或刷新",
            "reason": "线程还有 open turn，但未达到卡死判断；先等待或刷新列表，不要立刻 patch。",
        }

    if inspect_status == "no_open_turn" or status_rank == "healthy":
        return {
            "action": "不操作",
            "reason": "当前状态正常，没有看到需要修复的 open turn。",
        }

    if inspect_status == "orphan_task_started":
        return {
            "action": "手动压缩",
            "reason": "检测到悬空 open turn；先尝试手动压缩。",
        }

    return {
        "action": "查看详情",
        "reason": "状态不够明确；先查看 compact 状态、rollout 和最近动作结果。",
    }


def compact_failure_suggests_gpt54_fallback(row) -> bool:
    compact_kind = (getattr(row, "compact_state_kind", "") or "").lower()
    compact_label = getattr(row, "compact_state_label", "") or ""
    compact_detail = getattr(row, "compact_state_detail", "") or ""
    compact_text = f"{compact_label} {compact_detail}".lower()
    failure_markers = (
        "404",
        "403",
        "500",
        "model",
        "access",
        "unavailable",
        "does not exist",
        "send error",
        "sending request",
        "failed",
    )
    return compact_kind == "failure" and any(marker in compact_text for marker in failure_markers)


def compact_success_with_stale_open_turn(row) -> bool:
    inspect_status = (getattr(row, "inspect_status", "") or "").lower()
    return inspect_status == "orphan_task_started" and compact_success_covers_open_turns(
        compact_state_kind=(getattr(row, "compact_state_kind", "") or "").lower(),
        compact_state_timestamp_ms=getattr(row, "compact_state_timestamp_ms", None),
        open_turns=getattr(row, "open_turns", []) or [],
    )


def determine_action_guard(row, action: str) -> dict:
    if row is None:
        return {
            "enabled": False,
            "status": "no_selection",
            "reason": "先选中一条线程。",
        }

    status_rank = (getattr(row, "status_rank", "") or "").lower()
    inspect_status = (getattr(row, "inspect_status", "") or "").lower()
    has_open_turn = inspect_status == "orphan_task_started"
    recommendation = determine_recommended_action(row)
    recommended_action = recommendation["action"]

    if action in {"manual_compact", "fallback_compact_gpt54", "repair_selected"}:
        if not has_open_turn:
            return {
                "enabled": False,
                "status": "no_open_turn",
                "reason": "这条线程没有 open turn；不要运行修复动作。若页面旧，使用软刷新或重载界面。",
                "recommended_action": recommended_action,
            }
        if compact_success_with_stale_open_turn(row):
            return {
                "enabled": False,
                "status": "backend_compacted_but_stale",
                "reason": "compact 已经覆盖这个 open turn；不要再重复压缩或回退，必要时重启 Codex Desktop。",
                "recommended_action": recommended_action,
            }

    if action == "manual_compact":
        if status_rank == "active":
            return {
                "enabled": True,
                "status": "active_confirm",
                "reason": "线程还有 open turn，但未达到卡死阈值；通常先等待或刷新。若你确认页面长时间停住，可以手动压缩。",
                "recommended_action": recommended_action,
                "confirm_required": True,
            }
        return {
            "enabled": True,
            "status": "ready",
            "reason": "当前有 open turn，且已经达到救援条件；可先手动压缩。",
            "recommended_action": recommended_action,
        }

    if action == "fallback_compact_gpt54":
        if not compact_failure_suggests_gpt54_fallback(row) or recommended_action != "5.4 回退":
            return {
                "enabled": False,
                "status": "fallback_not_recommended",
                "reason": "只有 compact 明确出现模型权限、404/403/500 或发送失败时，才建议点 5.4 回退。",
                "recommended_action": recommended_action,
            }
        return {
            "enabled": True,
            "status": "ready_with_confirm",
            "reason": "5.4 回退只用于本次 compact，不应当作刷新按钮；执行前会再次确认。",
            "recommended_action": recommended_action,
            "confirm_required": True,
        }

    if action == "repair_selected":
        if status_rank != "stuck":
            return {
                "enabled": False,
                "status": "repair_not_recommended",
                "reason": "一键修复只给明确卡死的 open turn 使用；普通 active 状态先等待或刷新。",
                "recommended_action": recommended_action,
            }
        return {
            "enabled": True,
            "status": "ready",
            "reason": "线程已符合卡死救援条件；仍会先走 preflight。",
            "recommended_action": recommended_action,
        }

    if action in {"soft_reload", "restart_renderer"}:
        if has_open_turn and not compact_success_with_stale_open_turn(row):
            return {
                "enabled": False,
                "status": "open_turn_present",
                "reason": "仍有 open turn 时不要用前端刷新当修复手段；先处理后端 open turn。",
                "recommended_action": recommended_action,
            }
        if has_open_turn:
            return {
                "enabled": True,
                "status": "backend_compacted_but_stale",
                "reason": "compact 已成功但 rollout 仍残留 open turn；允许同步前端/界面状态。",
                "recommended_action": recommended_action,
            }
        return {
            "enabled": True,
            "status": "ready",
            "reason": "后端没有 open turn；如果页面旧，可以同步前端。",
            "recommended_action": recommended_action,
        }

    return {
        "enabled": True,
        "status": "ready",
        "reason": "动作可用。",
        "recommended_action": recommended_action,
    }


def turn_ids(open_turns: list[dict]) -> list[str]:
    return [str(turn.get("turn_id")) for turn in (open_turns or []) if turn.get("turn_id")]


def can_patch_repair(
    *,
    before_open_turns: list[dict],
    after_open_turns: list[dict],
    compact_ok: bool,
    live_interrupt_ok: bool,
) -> dict:
    before_ids = turn_ids(before_open_turns)
    after_ids = turn_ids(after_open_turns)
    if compact_ok:
        return {"ok": False, "status": "compact_succeeded", "detail": "Compact already succeeded; do not patch."}
    if live_interrupt_ok:
        return {"ok": False, "status": "live_interrupt_succeeded", "detail": "Live interrupt already cleared the thread; do not patch."}
    if not before_ids or not after_ids:
        return {"ok": False, "status": "missing_open_turn", "detail": "No stable open turn is available for patch repair."}
    if before_ids != after_ids:
        return {
            "ok": False,
            "status": "open_turn_changed",
            "detail": "The open turn changed during repair; refusing patch repair.",
            "before_turn_ids": before_ids,
            "after_turn_ids": after_ids,
        }
    return {
        "ok": True,
        "status": "ready",
        "detail": f"Patch repair is limited to the same open turn(s): {', '.join(after_ids)}.",
        "turn_ids": after_ids,
    }


def preflight_rescue_action(*, codex_home: Path, thread: ThreadSummary, action: str) -> dict:
    state_db = codex_home / "state_5.sqlite"
    rollout_path = Path(thread.rollout_path)
    if not state_db.exists():
        return {
            "ok": False,
            "status": "missing_state_db",
            "detail": f"Codex state database was not found: {state_db}",
        }
    if not rollout_path.exists():
        return {
            "ok": False,
            "status": "missing_rollout",
            "detail": f"Rollout file was not found: {rollout_path}",
        }

    info = inspect_thread(thread.raw_thread, rollout_path)
    compact_state = load_thread_compact_state(codex_home, thread.thread_id, rollout_path)
    if compact_success_covers_open_turns(
        compact_state_kind=compact_state.get("kind") or "",
        compact_state_timestamp_ms=compact_state.get("timestamp_ms"),
        open_turns=info.get("open_turns") or [],
    ):
        return {
            "ok": False,
            "status": "backend_healed_stale_open_turn",
            "detail": "Compact already succeeded after this open turn started. Do not run another rescue action; restart Codex Desktop if the UI still shows the stale turn.",
            "inspect": info,
            "compact_state": compact_state,
        }
    if info["status"] != "orphan_task_started":
        if compact_state.get("kind") == "success":
            return {
                "ok": False,
                "status": "backend_healed",
                "detail": "Backend already looks healed. Refresh the list, then use Soft Reload if the chat page is stale.",
                "inspect": info,
                "compact_state": compact_state,
            }
        return {
            "ok": False,
            "status": "already_healthy",
            "detail": "This thread no longer has an open turn. Refresh the list before running a rescue action.",
            "inspect": info,
            "compact_state": compact_state,
        }

    return {
        "ok": True,
        "status": "ready",
        "detail": f"{action} can run against the current open turn state.",
        "inspect": info,
        "compact_state": compact_state,
        "open_turn_ids": turn_ids(info.get("open_turns") or []),
    }


def classify_post_action_result(payload: dict) -> dict[str, str]:
    result = payload.get("result") if isinstance(payload.get("result"), dict) else payload
    after_status = payload.get("after_status") or result.get("after_status") or result.get("after_live_status") or "-"
    open_turns = payload.get("after_open_turns") or result.get("after_open_turns") or result.get("after_live_open_turns") or []
    compact_ok = bool(result.get("ok") or result.get("compact_succeeded") or result.get("status") == "compact_succeeded")
    if after_status == "no_open_turn":
        return {
            "status": "success",
            "label": "成功",
            "detail": "Post-check found no open turn.",
        }
    if compact_ok and after_status == "orphan_task_started":
        return {
            "status": "needs_manual_confirm",
            "label": "需要手动确认",
            "detail": "Compact appears to have succeeded, but the rollout still shows an open turn. Refresh or inspect the chat page.",
        }
    if open_turns or after_status == "orphan_task_started":
        return {
            "status": "unresolved",
            "label": "未解决",
            "detail": f"Post-check still sees open turn(s): {', '.join(turn_ids(open_turns)) or after_status}.",
        }
    return {
        "status": "needs_manual_confirm",
        "label": "需要手动确认",
        "detail": "The action finished, but the final thread state is not conclusive.",
    }


def run_powershell(script: str, timeout_seconds: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
    )


def soft_reload_codex_ui() -> dict:
    script = r"""
Add-Type -AssemblyName System.Windows.Forms
$ws = New-Object -ComObject WScript.Shell
if (-not $ws.AppActivate('Codex')) {
  throw 'Could not focus a Codex window.'
}
Start-Sleep -Milliseconds 200
[System.Windows.Forms.SendKeys]::SendWait('^r')
'soft_reload_sent'
"""
    result = run_powershell(script, timeout_seconds=20)
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout or "Soft reload failed.").strip())
    return {
        "mode": "soft_reload_ui",
        "stdout": (result.stdout or "").strip(),
        "stderr": (result.stderr or "").strip(),
    }


def restart_codex_renderer_only() -> dict:
    script = r"""
$before = @(Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'Codex.exe' -and $_.CommandLine -match '--type=renderer' } | ForEach-Object { $_.ProcessId })
if (-not $before -or $before.Count -eq 0) {
  throw 'No Codex renderer process found.'
}
$before | ForEach-Object { Stop-Process -Id $_ -Force }
Start-Sleep -Seconds 2
$after = @(Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'Codex.exe' -and $_.CommandLine -match '--type=renderer' } | ForEach-Object { $_.ProcessId })
@{ before = $before; after = $after } | ConvertTo-Json -Compress
"""
    result = run_powershell(script, timeout_seconds=20)
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout or "Renderer restart failed.").strip())
    payload = {}
    stdout = (result.stdout or "").strip()
    if stdout:
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            payload = {"raw": stdout}
    return {
        "mode": "restart_renderer_only",
        "payload": payload,
        "stderr": (result.stderr or "").strip(),
    }


def assess_thread_risk(
    *,
    model: str,
    reasoning_effort: str,
    inspect_status: str,
    status_rank: str,
    compact_event_count: int,
    compact_http_500_count: int,
    compact_send_error_count: int,
) -> tuple[str, str, str]:
    reasons: list[str] = []
    score = 0

    if model == "gpt-5.5" and reasoning_effort.lower() == "xhigh":
        score += 2
        reasons.append(
            bi(
                "`gpt-5.5 xhigh` 更容易把长线程推回 compact。",
                "`gpt-5.5 xhigh` is more likely to push long threads back into compaction.",
            )
        )

    if compact_event_count >= 20:
        score += 2
        reasons.append(
            bi(
                f"这条线程已经出现很多次 compact 相关事件（{compact_event_count} 次）。",
                f"This thread has already produced many compact-related events ({compact_event_count}).",
            )
        )

    if compact_http_500_count > 0:
        score += 3
        reasons.append(
            bi(
                f"这条线程已经出现 compact `HTTP 500`（{compact_http_500_count} 次）。",
                f"This thread has already hit compact `HTTP 500` ({compact_http_500_count} times).",
            )
        )

    if compact_send_error_count > 0:
        score += 3
        reasons.append(
            bi(
                f"这条线程已经出现 compact 发送失败（{compact_send_error_count} 次）。",
                f"This thread has already hit compact send errors ({compact_send_error_count} times).",
            )
        )

    if status_rank != "sync" and (inspect_status == "orphan_task_started" or status_rank == "stuck"):
        score += 2
        reasons.append(bi("它当前已经进入悬空 turn / 卡住状态。", "It is currently in an open-turn / stuck state."))

    if score >= 6:
        return (
            bi("高复发风险", "High recurrence risk"),
            "high",
            " ".join(reasons),
        )
    if score >= 3:
        return (
            bi("中等复发风险", "Medium recurrence risk"),
            "medium",
            " ".join(reasons),
        )
    return (
        bi("较低复发风险", "Lower recurrence risk"),
        "low",
        bi("目前没有看到特别明显的高危信号。", "No strong high-risk signals are visible right now."),
    )


def load_thread_rows(
    *,
    codex_home: Path,
    limit: int,
    workspace_filter: str,
    title_filter: str,
    stuck_seconds: int,
    only_stuck: bool,
) -> list[ThreadSummary]:
    state_db = codex_home / "state_5.sqlite"
    if not state_db.exists():
        raise FileNotFoundError(f"Missing state db: {state_db}")

    conn = connect_sqlite(state_db)
    try:
        rows = conn.execute(
            """
            select *
            from threads
            where archived = 0
            order by coalesce(updated_at_ms, updated_at * 1000) desc
            limit ?
            """,
            (max(limit * 4, limit),),
        ).fetchall()
    finally:
        conn.close()

    normalized_workspace = normalize_path(workspace_filter)
    lowered_title = title_filter.strip().lower()
    summaries: list[ThreadSummary] = []
    current_time = now_seconds()
    current_time_ms = current_time * 1000

    for row in rows:
        thread = dict(row)
        thread_cwd = pretty_path(thread.get("cwd") or "")
        normalized_cwd = normalize_path(thread_cwd)
        title = thread.get("title") or bi("未命名", "untitled")

        if normalized_workspace and normalized_workspace not in normalized_cwd:
            continue
        if lowered_title and lowered_title not in title.lower():
            continue

        rollout_path = Path(thread["rollout_path"])
        inspect_status = "inspect_error"
        status_rank = "error"
        status_label = STATUS_TEXT["error"]
        open_turn = None
        open_turns: list[dict] = []
        open_age_seconds = None
        rollout_idle_seconds = None
        compact_stats = load_thread_compact_stats(codex_home, thread["id"])
        compact_state = load_thread_compact_state(codex_home, thread["id"], rollout_path)

        if rollout_path.exists():
            try:
                info = inspect_thread(thread, rollout_path)
                inspect_status = info["status"]
                open_turn = info.get("open_turn")
                open_turns = info.get("open_turns") or []
                rollout_idle_seconds = max(
                    0,
                    int(time.time() - rollout_path.stat().st_mtime),
                )
                if open_turn and isinstance(open_turn.get("started_at"), int):
                    open_age_seconds = max(0, current_time - int(open_turn["started_at"]))

                if inspect_status == "no_open_turn":
                    status_rank = "healthy"
                    status_label = STATUS_TEXT["healthy"]
                else:
                    is_stuck = (
                        open_age_seconds is not None
                        and open_age_seconds >= stuck_seconds
                        and (rollout_idle_seconds or 0) >= 30
                    )
                    if compact_success_covers_open_turns(
                        compact_state_kind=compact_state["kind"],
                        compact_state_timestamp_ms=compact_state["timestamp_ms"],
                        open_turns=open_turns,
                    ):
                        status_rank = "sync"
                        status_label = STATUS_TEXT["sync"]
                    elif is_stuck:
                        status_rank = "stuck"
                        status_label = STATUS_TEXT["stuck"]
                    else:
                        status_rank = "active"
                        status_label = STATUS_TEXT["active"]
            except Exception:
                inspect_status = "inspect_error"
                status_rank = "error"
                status_label = STATUS_TEXT["error"]

        risk_label, risk_rank, risk_reason = assess_thread_risk(
            model=thread.get("model") or "",
            reasoning_effort=thread.get("reasoning_effort") or "",
            inspect_status=inspect_status,
            status_rank=status_rank,
            compact_event_count=compact_stats["compact_event_count"],
            compact_http_500_count=compact_stats["compact_http_500_count"],
            compact_send_error_count=compact_stats["compact_send_error_count"],
        )
        frontend_sync_label, frontend_sync_detail = determine_frontend_sync_hint(
            inspect_status=inspect_status,
            compact_state_kind=compact_state["kind"],
            compact_state_timestamp_ms=compact_state["timestamp_ms"],
            now_ms=current_time_ms,
        )
        if frontend_sync_label:
            status_rank = "sync"
            status_label = STATUS_TEXT["sync"]

        summary = ThreadSummary(
            thread_id=thread["id"],
            title=title,
            cwd=thread_cwd,
            cwd_display=basename_or_path(thread_cwd),
            updated_at_ms=int(thread.get("updated_at_ms") or (thread.get("updated_at") or 0) * 1000),
            updated_text=format_local_timestamp(
                int(thread.get("updated_at_ms") or (thread.get("updated_at") or 0) * 1000)
            ),
            model=thread.get("model") or "",
            reasoning_effort=thread.get("reasoning_effort") or "",
            rollout_path=str(rollout_path),
            inspect_status=inspect_status,
            status_label=status_label,
            status_rank=status_rank,
            open_age_seconds=open_age_seconds,
            open_age_text=format_age(open_age_seconds),
            rollout_idle_seconds=rollout_idle_seconds,
            open_turn=open_turn,
            open_turns=open_turns,
            compact_event_count=compact_stats["compact_event_count"],
            compact_http_500_count=compact_stats["compact_http_500_count"],
            compact_send_error_count=compact_stats["compact_send_error_count"],
            compact_state_kind=compact_state["kind"],
            compact_state_timestamp_ms=compact_state["timestamp_ms"],
            compact_state_label=compact_state["label"],
            compact_state_time_text=compact_state["time_text"],
            compact_state_detail=compact_state["detail"],
            frontend_sync_label=frontend_sync_label,
            frontend_sync_detail=frontend_sync_detail,
            risk_label=risk_label,
            risk_rank=risk_rank,
            risk_reason=risk_reason,
            raw_thread=thread,
        )
        if only_stuck and summary.status_rank != "stuck":
            continue
        summaries.append(summary)
        if len(summaries) >= limit:
            break

    return summaries


def run_fallback_repair(
    *,
    codex_home: Path,
    thread: ThreadSummary,
    output_dir: Path,
    repair_all_open_turns: bool,
) -> dict:
    state_db = codex_home / "state_5.sqlite"
    rollout_path = Path(thread.rollout_path)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = output_dir / "backups" / thread.thread_id / stamp
    rollout_backup, state_backup = backup_files(backup_dir, rollout_path, state_db)

    target_turns = thread.open_turns if repair_all_open_turns else ([thread.open_turn] if thread.open_turn else [])
    repairs = append_abort_events_many(rollout_path, [turn for turn in target_turns if turn])
    if not repairs:
        raise RuntimeError("No open turn was available for fallback repair.")

    update_thread_timestamp(
        state_db=state_db,
        thread_id=thread.thread_id,
        completed_at=repairs[-1]["completed_at"],
        completed_at_ms=repairs[-1]["completed_at_ms"],
    )

    result = {
        "mode": "fallback",
        "thread_id": thread.thread_id,
        "title": thread.title,
        "repaired_turn_count": len(repairs),
        "repairs": repairs,
        "backup_dir": str(backup_dir),
        "backup_rollout": str(rollout_backup),
        "backup_state_db": str(state_backup),
    }
    append_jsonl(output_dir / "gui_actions.jsonl", {"timestamp": utc_timestamp(), **result})
    return result


def should_try_compact_only_fallback(thread: ThreadSummary) -> bool:
    detail = (thread.compact_state_detail or "").lower()
    label = (thread.compact_state_label or "").lower()
    model = (thread.model or "").lower()
    if model != "gpt-5.5":
        return False
    compact_model_failure_markers = [
        "remote compact failed",
        "remote compact returned 404",
        "not accessible for this account",
        "model gpt-5.5 is unavailable",
        "远端 compact 失败",
        "远端 compact 返回 404",
        "不可用",
        "无权限",
    ]
    haystack = f"{label}\n{detail}"
    return any(marker in haystack for marker in compact_model_failure_markers)


def compact_attempt_models(thread: ThreadSummary) -> list[str]:
    original_model = (thread.model or "").strip() or "gpt-5.4"
    candidates: list[str] = []

    # gpt-5.5 chat can work while remote compact intermittently fails. Prefer
    # compacting through a known-good fallback model without rewriting the
    # thread's stored normal chat model.
    if original_model == "gpt-5.5":
        candidates.append("gpt-5.4")
    elif should_try_compact_only_fallback(thread):
        candidates.append("gpt-5.4")
    else:
        candidates.append(original_model)
        if original_model != "gpt-5.4":
            candidates.append("gpt-5.4")

    deduped: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        if candidate and candidate not in seen:
            deduped.append(candidate)
            seen.add(candidate)
    return deduped or ["gpt-5.4"]


def refreshed_thread_summary(thread: ThreadSummary, info: dict) -> ThreadSummary:
    return ThreadSummary(
        thread_id=thread.thread_id,
        title=thread.title,
        cwd=thread.cwd,
        cwd_display=thread.cwd_display,
        updated_at_ms=thread.updated_at_ms,
        updated_text=thread.updated_text,
        model=thread.model,
        reasoning_effort=thread.reasoning_effort,
        rollout_path=thread.rollout_path,
        inspect_status=info["status"],
        status_label=thread.status_label,
        status_rank=thread.status_rank,
        open_age_seconds=thread.open_age_seconds,
        open_age_text=thread.open_age_text,
        rollout_idle_seconds=thread.rollout_idle_seconds,
        open_turn=info.get("open_turn"),
        open_turns=info.get("open_turns") or [],
        compact_event_count=thread.compact_event_count,
        compact_http_500_count=thread.compact_http_500_count,
        compact_send_error_count=thread.compact_send_error_count,
        compact_state_kind=thread.compact_state_kind,
        compact_state_timestamp_ms=thread.compact_state_timestamp_ms,
        compact_state_label=thread.compact_state_label,
        compact_state_time_text=thread.compact_state_time_text,
        compact_state_detail=thread.compact_state_detail,
        frontend_sync_label=thread.frontend_sync_label,
        frontend_sync_detail=thread.frontend_sync_detail,
        risk_label=thread.risk_label,
        risk_rank=thread.risk_rank,
        risk_reason=thread.risk_reason,
        raw_thread=thread.raw_thread,
    )


def run_compact_assist(
    *,
    codex_home: Path,
    thread: ThreadSummary,
    output_dir: Path,
    node_command: str = "node",
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    settle_seconds: int = DEFAULT_COMPACT_SETTLE_SECONDS,
    poll_interval_seconds: int = 3,
) -> dict:
    rollout_path = Path(thread.rollout_path)
    attempts: list[dict] = []
    after = inspect_thread(thread.raw_thread, rollout_path)
    if is_codex_running():
        request_started_ms = int(time.time() * 1000)
        live_compact = run_live_compact(
            thread_id=thread.thread_id,
            node_command=node_command,
            timeout_ms=timeout_ms,
        )
        compact_state = load_thread_compact_state(codex_home, thread.thread_id, rollout_path)
        settle_probes: list[dict] = []
        deadline = time.time() + max(0, settle_seconds)
        while time.time() < deadline:
            recent_success = bool(
                compact_state.get("kind") == "success"
                and compact_state.get("timestamp_ms")
                and int(compact_state["timestamp_ms"]) >= request_started_ms - 2000
            )
            if after["status"] != "orphan_task_started" or recent_success:
                break

            remaining = deadline - time.time()
            time.sleep(min(max(0.2, poll_interval_seconds), remaining))
            after = inspect_thread(thread.raw_thread, rollout_path)
            compact_state = load_thread_compact_state(codex_home, thread.thread_id, rollout_path)
            settle_probes.append(
                {
                    "status": after["status"],
                    "open_turns": after.get("open_turns") or [],
                    "compact_state_kind": compact_state.get("kind"),
                    "compact_state_label": compact_state.get("label"),
                    "compact_state_time_text": compact_state.get("time_text"),
                }
            )

        recent_success = bool(
            compact_state.get("kind") == "success"
            and compact_state.get("timestamp_ms")
            and int(compact_state["timestamp_ms"]) >= request_started_ms - 2000
        )
        live_attempt = {
            "mode": "live_compact",
            "live_compact": live_compact,
            "compact_state": compact_state,
            "settle_probes": settle_probes,
            "after_status": after["status"],
            "after_open_turns": after.get("open_turns") or [],
            "ok": bool(live_compact.get("ok") and (recent_success or after["status"] != "orphan_task_started")),
        }
        attempts.append(live_attempt)
        if live_attempt["ok"]:
            result = {
                "mode": "compact_assist",
                "thread_id": thread.thread_id,
                "title": thread.title,
                "after_status": after["status"],
                "after_open_turns": after.get("open_turns") or [],
                "attempts": attempts,
                "ok": True,
            }
            append_jsonl(output_dir / "gui_actions.jsonl", {"timestamp": utc_timestamp(), **result})
            return result

    for attempt_model in compact_attempt_models(thread):
        external_result = run_external_compact_fallback(
            codex_home=codex_home,
            thread_id=thread.thread_id,
            fallback_model=attempt_model,
            timeout_seconds=120,
            output_dir=output_dir,
        )
        after = inspect_thread(thread.raw_thread, rollout_path)
        compact_outcome = (external_result.get("compact_outcome") or {})
        compact_succeeded = bool(
            external_result.get("status") == "compact_succeeded" or compact_outcome.get("ok")
        )
        started_compaction = any(
            ((n.get("method") == "item/started") and (((n.get("params") or {}).get("item") or {}).get("type") == "contextCompaction"))
            for n in (compact_outcome.get("notifications") or [])
        )
        settle_probes: list[dict] = []
        if after["status"] == "orphan_task_started" and started_compaction and settle_seconds > 0:
            deadline = time.time() + max(0, settle_seconds)
            while time.time() < deadline:
                remaining = deadline - time.time()
                time.sleep(min(max(0.2, poll_interval_seconds), remaining))
                probe = inspect_thread(thread.raw_thread, rollout_path)
                settle_probes.append(
                    {
                        "status": probe["status"],
                        "open_turns": probe.get("open_turns") or [],
                    }
                )
                after = probe
                if after["status"] != "orphan_task_started":
                    break
        attempt = {
            "compact_model": attempt_model,
            "external_result": external_result,
            "compact_succeeded": compact_succeeded,
            "started_compaction": started_compaction,
            "settle_probes": settle_probes,
            "after_status": after["status"],
            "after_open_turns": after.get("open_turns") or [],
            "ok": after["status"] != "orphan_task_started" or compact_succeeded,
        }
        attempts.append(attempt)
        if attempt["ok"]:
            break

    result = {
        "mode": "compact_assist",
        "thread_id": thread.thread_id,
        "title": thread.title,
        "after_status": after["status"],
        "after_open_turns": after.get("open_turns") or [],
        "attempts": attempts,
        "ok": bool(attempts and attempts[-1].get("ok")),
    }
    append_jsonl(output_dir / "gui_actions.jsonl", {"timestamp": utc_timestamp(), **result})
    return result


def run_one_click_repair(
    *,
    codex_home: Path,
    thread: ThreadSummary,
    output_dir: Path,
    node_command: str,
    timeout_ms: int,
    settle_seconds: int,
    allow_fallback: bool,
    repair_all_open_turns: bool,
) -> dict:
    rollout_path = Path(thread.rollout_path)
    before = inspect_thread(thread.raw_thread, rollout_path)
    patch_gate: dict | None = None
    result = {
        "timestamp": utc_timestamp(),
        "thread_id": thread.thread_id,
        "title": thread.title,
        "before_status": before["status"],
        "before_open_turns": before.get("open_turns") or [],
    }

    if before["status"] != "orphan_task_started":
        result["status"] = "healthy"
        return result

    compact_assist_result = run_compact_assist(
        codex_home=codex_home,
        thread=thread,
        output_dir=output_dir,
        node_command=node_command,
        timeout_ms=timeout_ms,
        settle_seconds=max(DEFAULT_COMPACT_SETTLE_SECONDS, settle_seconds),
    )
    result["compact_assist"] = compact_assist_result
    if compact_assist_result.get("ok"):
        result["status"] = (
            "compaction_succeeded"
            if compact_assist_result.get("after_status") == "orphan_task_started"
            else "repaired_compact_assist"
        )
        append_jsonl(output_dir / "gui_actions.jsonl", result)
        return result

    if is_codex_running():
        live_result = run_live_interrupt_until_stable(
            thread=thread.raw_thread,
            rollout_path=rollout_path,
            node_command=node_command,
            timeout_ms=timeout_ms,
            settle_seconds=settle_seconds,
        )
        result["live_interrupt"] = live_result
        if not live_result.get("ok"):
            after_live = live_result.get("final_info") or inspect_thread(thread.raw_thread, rollout_path)
            failure_reason = classify_live_interrupt_failure(live_result)
            result["after_live_status"] = after_live["status"]
            result["after_live_open_turns"] = after_live.get("open_turns") or []
            result["live_interrupt_failure_reason"] = failure_reason
            result["status"] = (
                "still_open_after_live"
                if after_live["status"] == "orphan_task_started"
                else "live_interrupt_failed"
            )
            allow_fallback_after_failure = live_failure_can_fallback(live_result, after_live)
            if (result["status"] == "live_interrupt_failed" and not allow_fallback_after_failure) or not allow_fallback:
                append_jsonl(output_dir / "gui_actions.jsonl", result)
                return result

            patch_gate = can_patch_repair(
                before_open_turns=before.get("open_turns") or [],
                after_open_turns=after_live.get("open_turns") or [],
                compact_ok=bool(compact_assist_result.get("ok")),
                live_interrupt_ok=False,
            )
            result["patch_repair_gate"] = patch_gate
            if not patch_gate["ok"]:
                result["status"] = f"patch_repair_blocked_{patch_gate['status']}"
                append_jsonl(output_dir / "gui_actions.jsonl", result)
                return result

            refreshed = refreshed_thread_summary(thread, after_live)
            fallback_result = run_fallback_repair(
                codex_home=codex_home,
                thread=refreshed,
                output_dir=output_dir,
                repair_all_open_turns=repair_all_open_turns,
            )
            result["fallback"] = fallback_result
            result["status"] = "repaired_fallback_after_live"
            append_jsonl(output_dir / "gui_actions.jsonl", result)
            return result

        after_live = live_result.get("final_info") or inspect_thread(thread.raw_thread, rollout_path)
        result["after_live_status"] = after_live["status"]
        result["after_live_open_turns"] = after_live.get("open_turns") or []
        if after_live["status"] != "orphan_task_started":
            result["status"] = "repaired_live"
            append_jsonl(output_dir / "gui_actions.jsonl", result)
            return result

        if not allow_fallback:
            result["status"] = "still_open_after_live"
            append_jsonl(output_dir / "gui_actions.jsonl", result)
            return result

        patch_gate = can_patch_repair(
            before_open_turns=before.get("open_turns") or [],
            after_open_turns=after_live.get("open_turns") or [],
            compact_ok=bool(compact_assist_result.get("ok")),
            live_interrupt_ok=after_live["status"] != "orphan_task_started",
        )
        result["patch_repair_gate"] = patch_gate
        if not patch_gate["ok"]:
            result["status"] = f"patch_repair_blocked_{patch_gate['status']}"
            append_jsonl(output_dir / "gui_actions.jsonl", result)
            return result

        refreshed = refreshed_thread_summary(thread, after_live)
        fallback_result = run_fallback_repair(
            codex_home=codex_home,
            thread=refreshed,
            output_dir=output_dir,
            repair_all_open_turns=repair_all_open_turns,
        )
        result["fallback"] = fallback_result
        result["status"] = "repaired_fallback_after_live"
        append_jsonl(output_dir / "gui_actions.jsonl", result)
        return result

    if not allow_fallback:
        result["status"] = "codex_not_running_fallback_disabled"
        append_jsonl(output_dir / "gui_actions.jsonl", result)
        return result

    result["patch_repair_gate"] = {
        "ok": False,
        "status": "live_interrupt_not_attempted",
        "detail": "Codex Desktop is not running, so live interrupt was not attempted. Patch repair is blocked.",
    }
    result["status"] = "patch_repair_blocked_live_interrupt_not_attempted"
    append_jsonl(output_dir / "gui_actions.jsonl", result)
    return result


class RescueApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title(APP_TITLE)
        self.root.geometry("1440x860")
        self.root.minsize(1040, 700)
        self.root.configure(bg=COLORS["app_bg"])

        self.output_dir = ensure_output_dir()
        self.result_queue: queue.Queue = queue.Queue()
        self.current_rows: list[ThreadSummary] = []
        self.row_by_item: dict[str, ThreadSummary] = {}
        self.action_buttons: dict[str, tk.Button] = {}
        self.busy = False

        self.codex_home_var = tk.StringVar(value=str(Path.home() / ".codex"))
        self.workspace_filter_var = tk.StringVar()
        self.title_filter_var = tk.StringVar()
        self.limit_var = tk.IntVar(value=DEFAULT_LIMIT)
        self.stuck_seconds_var = tk.IntVar(value=DEFAULT_STUCK_SECONDS)
        self.only_stuck_var = tk.BooleanVar(value=False)
        self.allow_fallback_var = tk.BooleanVar(value=False)
        self.repair_all_turns_var = tk.BooleanVar(value=True)
        self.status_var = tk.StringVar(value=bi("就绪", "Ready"))
        self.node_command_var = tk.StringVar(value="node")
        self.timeout_ms_var = tk.IntVar(value=DEFAULT_TIMEOUT_MS)
        self.settle_seconds_var = tk.IntVar(value=DEFAULT_SETTLE_SECONDS)
        self.env_summary_var = tk.StringVar(value=bi("环境：尚未检查", "Environment: not checked"))
        self.action_hint_var = tk.StringVar(value=bi("选中线程后显示可用动作。", "Select a thread to show available actions."))
        self.last_action_result: dict | None = None

        self.style = ttk.Style()
        try:
            self.style.theme_use("clam")
        except Exception:
            pass
        self._configure_styles()

        self._build_ui()
        self.update_action_guards(None)
        self.update_environment_status()
        self.root.after(150, self._poll_queue)
        self.refresh_threads()

    def _configure_styles(self) -> None:
        self.style.configure(".", font=("Segoe UI", 10), background=COLORS["app_bg"], foreground=COLORS["ink"])
        self.style.configure("App.TFrame", background=COLORS["app_bg"])
        self.style.configure("Panel.TFrame", background=COLORS["panel"])
        self.style.configure("PanelAlt.TFrame", background=COLORS["panel_alt"])
        self.style.configure("Section.TLabelframe", background=COLORS["panel"], bordercolor=COLORS["border"], relief="solid")
        self.style.configure(
            "Section.TLabelframe.Label",
            background=COLORS["panel"],
            foreground=COLORS["ink"],
            font=("Segoe UI Semibold", 10),
        )
        self.style.configure("TLabel", background=COLORS["app_bg"], foreground=COLORS["ink"])
        self.style.configure("Panel.TLabel", background=COLORS["panel"], foreground=COLORS["ink"])
        self.style.configure("Muted.Panel.TLabel", background=COLORS["panel"], foreground=COLORS["muted"])
        self.style.configure("Tip.TLabel", background=COLORS["tip_bg"], foreground="#6b4e00")
        self.style.configure("TEntry", fieldbackground="#ffffff")
        self.style.configure("TSpinbox", fieldbackground="#ffffff")
        self.style.configure("Treeview", rowheight=32, font=("Segoe UI", 10), background="#ffffff", fieldbackground="#ffffff")
        self.style.configure("Treeview.Heading", font=("Segoe UI Semibold", 10), background="#e8eef6", foreground=COLORS["ink"])
        self.style.map("Treeview", background=[("selected", COLORS["status_bg"])], foreground=[("selected", COLORS["ink"])])
        self.style.configure("TButton", padding=(10, 6), font=("Segoe UI Semibold", 10))
        self.style.configure("Primary.TButton", background=COLORS["accent"], foreground="#ffffff")
        self.style.map("Primary.TButton", background=[("active", COLORS["accent_hover"]), ("pressed", "#0f4f87")])
        self.style.configure("Success.TButton", background=COLORS["safe"], foreground="#ffffff")
        self.style.map("Success.TButton", background=[("active", "#14633f"), ("pressed", "#0f5132")])
        self.style.configure("Warning.TButton", background="#d97706", foreground="#ffffff")
        self.style.map("Warning.TButton", background=[("active", "#b85f00"), ("pressed", "#984d00")])
        self.style.configure("Quiet.TButton", background="#e8eef6", foreground=COLORS["ink"])
        self.style.map("Quiet.TButton", background=[("active", "#dbe5f1"), ("pressed", "#cad8e8")])
        self.style.configure("Status.TLabel", background="#dfe8f4", foreground=COLORS["ink"], padding=(12, 7))

    def _bind_wraplength(self, widget: tk.Widget, parent: tk.Widget, *, padding: int = 60, minimum: int = 420) -> None:
        widget.configure(wraplength=max(minimum, 1000 - padding))

        def update_wraplength(event) -> None:
            widget.configure(wraplength=max(minimum, event.width - padding))

        parent.bind("<Configure>", update_wraplength, add="+")

    def _section(
        self,
        parent: tk.Widget,
        *,
        title: str,
        row: int,
        column: int,
        columnspan: int = 1,
        padx: tuple[int, int] = (0, 0),
        pady: tuple[int, int] = (0, 0),
    ) -> tk.Frame:
        outer = tk.Frame(parent, bg=COLORS["panel"], highlightbackground=COLORS["border"], highlightthickness=1)
        outer.grid(row=row, column=column, columnspan=columnspan, sticky="ew", padx=padx, pady=pady)
        outer.columnconfigure(0, weight=1)
        tk.Label(
            outer,
            text=title,
            bg=COLORS["panel"],
            fg=COLORS["ink"],
            font=("Segoe UI Semibold", 10),
            anchor="w",
            padx=12,
            pady=0,
        ).grid(row=0, column=0, sticky="ew", pady=(8, 0))
        body = tk.Frame(outer, bg=COLORS["panel"], padx=12, pady=10)
        body.grid(row=1, column=0, sticky="ew")
        return body

    def _field_label(self, parent: tk.Widget, text: str, row: int, column: int) -> None:
        tk.Label(
            parent,
            text=text,
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            font=("Segoe UI Semibold", 9),
            anchor="w",
        ).grid(row=row, column=column, sticky="w")

    def _button(
        self,
        parent: tk.Widget,
        *,
        text: str,
        command,
        row: int,
        column: int,
        bg: str,
        fg: str = "#ffffff",
        padx: tuple[int, int] = (0, 0),
        columnspan: int = 1,
    ) -> tk.Button:
        button = tk.Button(
            parent,
            text=text,
            command=command,
            bg=bg,
            fg=fg,
            activebackground=bg,
            activeforeground=fg,
            relief="flat",
            bd=0,
            highlightthickness=0,
            padx=14,
            pady=9,
            font=("Segoe UI Semibold", 10),
            cursor="hand2",
        )
        button.grid(row=row, column=column, columnspan=columnspan, sticky="ew", padx=padx)
        return button

    def _checkbutton(self, parent: tk.Widget, text: str, variable: tk.BooleanVar, row: int, column: int) -> None:
        tk.Checkbutton(
            parent,
            text=text,
            variable=variable,
            bg=COLORS["panel"],
            fg=COLORS["ink"],
            activebackground=COLORS["panel"],
            activeforeground=COLORS["ink"],
            selectcolor="#ffffff",
            relief="flat",
            highlightthickness=0,
            font=("Segoe UI", 10),
        ).grid(row=row, column=column, sticky="w", padx=(0, 12))

    def _build_ui(self) -> None:
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(3, weight=1)

        hero = tk.Frame(self.root, bg=COLORS["hero"], padx=20, pady=16, highlightthickness=0)
        hero.grid(row=0, column=0, sticky="ew", padx=14, pady=(14, 10))
        hero.columnconfigure(0, weight=1)
        tk.Label(
            hero,
            text=APP_TITLE,
            bg=COLORS["hero"],
            fg=COLORS["hero_text"],
            font=("Segoe UI Semibold", 20),
            anchor="w",
        ).grid(row=0, column=0, sticky="w")
        tk.Label(
            hero,
            text=f"v{APP_VERSION}",
            bg=COLORS["hero_2"],
            fg=COLORS["hero_text"],
            font=("Segoe UI Semibold", 10),
            padx=12,
            pady=4,
        ).grid(row=0, column=1, sticky="e", padx=(14, 0))
        hero_tip = tk.Label(
            hero,
            text=bi(
                "先用真实手动压缩，再用 5.4 回退压缩；如果后台已好而页面不动，再做前端同步。",
                "Try real manual compact first, then 5.4 fallback compact; if the backend is healed but the page is stale, sync the frontend.",
            ),
            bg=COLORS["hero"],
            fg=COLORS["hero_muted"],
            font=("Segoe UI", 10),
            anchor="w",
            justify="left",
        )
        hero_tip.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(7, 0))
        self._bind_wraplength(hero_tip, hero, padding=36)

        controls = tk.Frame(self.root, bg=COLORS["app_bg"], padx=14, pady=2)
        controls.grid(row=1, column=0, sticky="ew")
        controls.columnconfigure(0, weight=3)
        controls.columnconfigure(1, weight=2)

        filters = self._section(
            controls,
            title=bi("筛选与定位", "Find Threads"),
            row=0,
            column=0,
            columnspan=2,
        )
        filters.columnconfigure(1, weight=2)
        filters.columnconfigure(3, weight=1)
        filters.columnconfigure(5, weight=1)

        self._field_label(filters, "Codex Home", 0, 0)
        tk.Entry(filters, textvariable=self.codex_home_var, relief="solid", bd=1, font=("Segoe UI", 10)).grid(
            row=0, column=1, sticky="ew", padx=(8, 14), ipady=6
        )
        self._field_label(filters, "Workspace", 0, 2)
        tk.Entry(filters, textvariable=self.workspace_filter_var, relief="solid", bd=1, font=("Segoe UI", 10)).grid(
            row=0, column=3, sticky="ew", padx=(8, 14), ipady=6
        )
        self._field_label(filters, "Title", 0, 4)
        tk.Entry(filters, textvariable=self.title_filter_var, width=18, relief="solid", bd=1, font=("Segoe UI", 10)).grid(
            row=0, column=5, sticky="ew", padx=(8, 14), ipady=6
        )
        self._button(filters, text="刷新", command=self.refresh_threads, row=0, column=6, bg="#dbe5f1", fg=COLORS["ink"], padx=(0, 8))
        self.action_buttons["repair_selected"] = self._button(
            filters,
            text="修复选中",
            command=self.repair_selected,
            row=0,
            column=7,
            bg=COLORS["accent"],
        )

        options = self._section(
            controls,
            title=bi("扫描选项", "Scan Options"),
            row=1,
            column=0,
            padx=(0, 8),
            pady=(10, 0),
        )
        options.columnconfigure(8, weight=1)

        self._field_label(options, "数量", 0, 0)
        tk.Spinbox(options, from_=5, to=100, textvariable=self.limit_var, width=5, relief="solid", bd=1).grid(
            row=0, column=1, sticky="w", padx=(8, 16), ipady=4
        )
        self._field_label(options, "卡死(s)", 0, 2)
        tk.Spinbox(options, from_=30, to=3600, increment=30, textvariable=self.stuck_seconds_var, width=6, relief="solid", bd=1).grid(
            row=0, column=3, sticky="w", padx=(8, 16), ipady=4
        )
        self._checkbutton(options, "只看卡死", self.only_stuck_var, 0, 4)
        self._checkbutton(options, "允许补丁修复", self.allow_fallback_var, 0, 5)
        self._checkbutton(options, "全部 open turns", self.repair_all_turns_var, 0, 6)

        runtime = self._section(
            controls,
            title=bi("运行参数", "Runtime"),
            row=1,
            column=1,
            padx=(8, 0),
            pady=(10, 0),
        )
        runtime.columnconfigure(8, weight=1)

        self._field_label(runtime, "Node", 0, 0)
        tk.Entry(runtime, textvariable=self.node_command_var, width=8, relief="solid", bd=1, font=("Segoe UI", 10)).grid(
            row=0, column=1, sticky="w", padx=(8, 12), ipady=6
        )
        self._field_label(runtime, "IPC ms", 0, 2)
        tk.Spinbox(runtime, from_=3000, to=60000, increment=1000, textvariable=self.timeout_ms_var, width=7, relief="solid", bd=1).grid(
            row=0, column=3, sticky="w", padx=(8, 12), ipady=4
        )
        self._field_label(runtime, "Settle s", 0, 4)
        tk.Spinbox(runtime, from_=0, to=60, textvariable=self.settle_seconds_var, width=4, relief="solid", bd=1).grid(
            row=0, column=5, sticky="w", padx=(8, 12), ipady=4
        )
        self._button(runtime, text="复制 ID", command=self.copy_thread_id, row=0, column=6, bg="#dbe5f1", fg=COLORS["ink"], padx=(0, 8))
        self._button(runtime, text="打开 Rollout", command=self.open_rollout, row=0, column=7, bg="#dbe5f1", fg=COLORS["ink"])

        actions = self._section(
            controls,
            title=bi("恢复动作", "Recovery Actions"),
            row=2,
            column=0,
            padx=(0, 8),
            pady=(10, 0),
        )
        for column in range(4):
            actions.columnconfigure(column, weight=1, uniform="actions")
        self.action_buttons["manual_compact"] = self._button(
            actions,
            text="手动压缩",
            command=self.compact_selected_gpt54,
            row=0,
            column=0,
            bg=COLORS["safe"],
            padx=(0, 8),
        )
        self.action_buttons["fallback_compact_gpt54"] = self._button(
            actions,
            text="5.4 回退",
            command=self.fallback_compact_selected_gpt54,
            row=0,
            column=1,
            bg="#d97706",
            padx=(0, 8),
        )
        self.action_buttons["soft_reload"] = self._button(
            actions,
            text="软刷新",
            command=self.soft_reload_ui,
            row=0,
            column=2,
            bg="#dbe5f1",
            fg=COLORS["ink"],
            padx=(0, 8),
        )
        self.action_buttons["restart_renderer"] = self._button(
            actions,
            text="重载界面",
            command=self.restart_renderer_only,
            row=0,
            column=3,
            bg="#dbe5f1",
            fg=COLORS["ink"],
        )
        tk.Label(
            actions,
            textvariable=self.action_hint_var,
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            font=("Segoe UI", 9),
            anchor="w",
            justify="left",
        ).grid(row=1, column=0, columnspan=4, sticky="ew", pady=(8, 0))

        env_frame = self._section(
            controls,
            title=bi("\u73af\u5883\u68c0\u67e5 / \u8bca\u65ad", "Environment / Diagnostics"),
            row=2,
            column=1,
            padx=(8, 0),
            pady=(10, 0),
        )
        env_frame.columnconfigure(0, weight=1)
        tk.Label(
            env_frame,
            textvariable=self.env_summary_var,
            anchor="w",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            font=("Segoe UI", 10),
        ).grid(row=0, column=0, sticky="ew", padx=(0, 12))
        self._button(env_frame, text="重检", command=self.update_environment_status, row=0, column=1, bg="#dbe5f1", fg=COLORS["ink"], padx=(0, 8))
        self._button(
            env_frame,
            text="复制诊断",
            command=self.copy_diagnostics,
            row=0,
            column=2,
            bg=COLORS["accent"],
        )

        tip_frame = tk.Frame(
            self.root,
            bg=COLORS["tip_bg"],
            padx=14,
            pady=10,
            highlightbackground=COLORS["tip_border"],
            highlightthickness=1,
        )
        tip_frame.grid(row=2, column=0, sticky="ew", padx=14, pady=(0, 12))
        tip_frame.columnconfigure(0, weight=1)
        tk.Label(
            tip_frame,
            text=bi("重要提示", "Important Tip"),
            bg=COLORS["tip_bg"],
            fg="#6b4e00",
            font=("Segoe UI Semibold", 10),
            anchor="w",
        ).grid(row=0, column=0, sticky="w")
        tip_label = tk.Label(
            tip_frame,
            text=FRONTEND_REFRESH_TIP,
            bg=COLORS["tip_bg"],
            fg="#6b4e00",
            font=("Segoe UI", 10),
            justify="left",
            anchor="w",
        )
        tip_label.grid(row=1, column=0, sticky="ew", pady=(4, 0))
        self._bind_wraplength(tip_label, tip_frame, padding=32)

        panes = ttk.Panedwindow(self.root, orient=tk.HORIZONTAL)
        panes.grid(row=3, column=0, sticky="nsew", padx=14, pady=(0, 12))

        left = ttk.Frame(panes, style="Panel.TFrame")
        left.columnconfigure(0, weight=1)
        left.rowconfigure(0, weight=1)
        panes.add(left, weight=4)

        columns = ("status", "title", "workspace", "updated", "open_age", "model", "thread_id")
        display_columns = ("status", "title", "workspace", "updated", "open_age", "model")
        self.tree = ttk.Treeview(left, columns=columns, displaycolumns=display_columns, show="headings", height=18)
        headings = {
            "status": bi("状态", "Status"),
            "title": bi("标题", "Title"),
            "workspace": bi("工作区", "Workspace"),
            "updated": bi("更新时间", "Updated"),
            "open_age": bi("开启时长", "Open Age"),
            "model": bi("模型", "Model"),
            "thread_id": bi("线程 ID", "Thread ID"),
        }
        widths = {
            "status": 140,
            "title": 360,
            "workspace": 180,
            "updated": 150,
            "open_age": 100,
            "model": 110,
            "thread_id": 260,
        }
        stretch = {
            "status": False,
            "title": True,
            "workspace": True,
            "updated": False,
            "open_age": False,
            "model": False,
            "thread_id": False,
        }
        for column in columns:
            self.tree.heading(column, text=headings[column])
            self.tree.column(column, width=widths[column], minwidth=80, anchor="w", stretch=stretch[column])
        self.tree.grid(row=0, column=0, sticky="nsew")
        self.tree.bind("<<TreeviewSelect>>", self.on_select)
        self.tree.tag_configure("healthy", foreground=COLORS["safe"], background="#f0faf5")
        self.tree.tag_configure("sync", foreground=COLORS["accent"], background="#eef6ff")
        self.tree.tag_configure("stuck", foreground=COLORS["danger"], background="#fff1f0")
        self.tree.tag_configure("active", foreground=COLORS["warning"], background="#fff8e6")
        self.tree.tag_configure("error", foreground="#6b7280", background="#f4f4f5")

        tree_scroll = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        tree_scroll.grid(row=0, column=1, sticky="ns")
        tree_xscroll = ttk.Scrollbar(left, orient="horizontal", command=self.tree.xview)
        tree_xscroll.grid(row=1, column=0, sticky="ew")
        self.tree.configure(yscrollcommand=tree_scroll.set, xscrollcommand=tree_xscroll.set)

        right = ttk.Frame(panes, padding=(12, 0, 0, 0), style="App.TFrame")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(1, weight=1)
        panes.add(right, weight=1)

        ttk.Label(right, text=bi("线程详情", "Thread Details"), font=("Segoe UI Semibold", 11)).grid(row=0, column=0, sticky="w", pady=(0, 6))
        self.details = tk.Text(
            right,
            wrap="word",
            font=("Consolas", 10),
            width=36,
            bg=COLORS["panel_alt"],
            fg=COLORS["ink"],
            insertbackground=COLORS["ink"],
            relief="solid",
            borderwidth=1,
            padx=10,
            pady=10,
        )
        self.details.grid(row=1, column=0, sticky="nsew")
        self.details.configure(state="disabled")

        details_scroll = ttk.Scrollbar(right, orient="vertical", command=self.details.yview)
        details_scroll.grid(row=1, column=1, sticky="ns")
        self.details.configure(yscrollcommand=details_scroll.set)

        status_bar = ttk.Label(self.root, textvariable=self.status_var, anchor="w", style="Status.TLabel")
        status_bar.grid(row=4, column=0, sticky="ew")

    def selected_row(self) -> ThreadSummary | None:
        selection = self.tree.selection()
        if not selection:
            return None
        return self.row_by_item.get(selection[0])

    def set_busy(self, busy: bool, text: str | None = None) -> None:
        self.busy = busy
        if text:
            self.status_var.set(text)

    def update_environment_status(self) -> None:
        codex_home = Path(self.codex_home_var.get()).expanduser()
        node_command = self.node_command_var.get().strip() or "node"
        env = collect_environment_status(codex_home, node_command=node_command)
        missing = [
            name
            for name in ("python", "node", "codex_cli", "codex_home", "codex_desktop")
            if not (env.get(name) or {}).get("ok")
        ]
        if missing:
            self.env_summary_var.set(f"Environment needs attention: {', '.join(missing)}")
        else:
            self.env_summary_var.set("Environment: OK")

    def selected_thread_diagnostic(self) -> dict | None:
        row = self.selected_row()
        if not row:
            return None
        recommendation = determine_recommended_action(row)
        return {
            "thread_id": row.thread_id,
            "title": row.title,
            "status": row.status_label,
            "model": (row.model + " " + row.reasoning_effort).strip(),
            "workspace": row.cwd or "-",
            "updated": row.updated_text,
            "inspect_status": row.inspect_status,
            "compact_state": row.compact_state_label,
            "compact_detail": row.compact_state_detail or "-",
            "risk": row.risk_label,
            "recommended_action": recommendation["action"],
            "recommended_reason": recommendation["reason"],
            "open_turn_count": len(row.open_turns),
        }

    def copy_diagnostics(self) -> None:
        codex_home = Path(self.codex_home_var.get()).expanduser()
        node_command = self.node_command_var.get().strip() or "node"
        text = build_diagnostic_text(
            env=collect_environment_status(codex_home, node_command=node_command),
            selected_thread=self.selected_thread_diagnostic(),
            last_action=self.last_action_result,
        )
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.status_var.set("Copied diagnostics")

    def confirm_repair_risk(self, row: ThreadSummary, allow_fallback: bool) -> bool:
        target_turns = row.open_turns if self.repair_all_turns_var.get() else ([row.open_turn] if row.open_turn else [])
        target_turns = [turn for turn in target_turns if turn]
        if allow_fallback:
            fallback_note = (
                "\n\nPatch repair is enabled, but it is gated: compact and live interrupt "
                "must fail, and the same open turn must still be present. If patch repair "
                f"is allowed, it may patch {len(target_turns)} turn(s). Backups will be "
                f"written under {self.output_dir / 'backups' / row.thread_id}."
            )
        else:
            fallback_note = (
                "\n\nPatch repair is currently disabled: the tool will prefer manual "
                "compact and live interrupt, and will write action reports."
            )
        message = (
            f"About to repair the selected thread: {row.title}\n\n"
            "This may call Codex IPC, trigger compact/interrupt, and write "
            "action logs under reports."
        )
        return messagebox.askyesno(APP_TITLE, message + fallback_note + "\n\nContinue?")

    def preflight_or_warn(self, row: ThreadSummary, action: str) -> dict | None:
        codex_home = Path(self.codex_home_var.get()).expanduser()
        preflight = preflight_rescue_action(codex_home=codex_home, thread=row, action=action)
        if preflight.get("ok"):
            return preflight

        self.last_action_result = {"mode": "preflight", "action": action, "result": preflight}
        self.status_var.set(f"Preflight blocked: {preflight.get('status')}")
        messagebox.showinfo(
            APP_TITLE,
            f"Preflight blocked this action.\n\n{preflight.get('detail', preflight.get('status'))}",
        )
        self.refresh_threads()
        return None

    def append_action_summary(self, title: str, payload: dict) -> dict:
        verification = classify_post_action_result(payload)
        payload.setdefault("verification", verification)
        summary = (
            f"\n\n{title}:\n"
            f"Verification: {verification['label']}\n"
            f"Detail: {verification['detail']}"
        )
        self.details.configure(state="normal")
        self.details.insert(tk.END, summary)
        self.details.see(tk.END)
        self.details.configure(state="disabled")
        return verification

    def update_action_guards(self, row: ThreadSummary | None = None) -> None:
        labels = {
            "repair_selected": "修复选中",
            "manual_compact": "手动压缩",
            "fallback_compact_gpt54": "5.4 回退",
            "soft_reload": "软刷新",
            "restart_renderer": "重载界面",
        }
        disabled_reasons = []
        for action, button in self.action_buttons.items():
            guard = determine_action_guard(row, action)
            button.configure(state=("normal" if guard["enabled"] else "disabled"))
            if not guard["enabled"]:
                disabled_reasons.append(f"{labels[action]}: {guard['reason']}")

        if row is None:
            self.action_hint_var.set(bi("选中线程后显示可用动作。", "Select a thread to show available actions."))
            return

        recommendation = determine_recommended_action(row)
        if disabled_reasons:
            first_reason = disabled_reasons[0]
            self.action_hint_var.set(
                f"{bi('当前建议', 'Recommended')}: {recommendation['action']}。{first_reason}"
            )
        else:
            self.action_hint_var.set(
                f"{bi('当前建议', 'Recommended')}: {recommendation['action']}。{recommendation['reason']}"
            )

    def ensure_action_allowed(self, row: ThreadSummary, action: str) -> bool:
        guard = determine_action_guard(row, action)
        if not guard["enabled"]:
            self.status_var.set(f"Action blocked: {guard['status']}")
            messagebox.showinfo(
                APP_TITLE,
                f"{bi('已阻止这个动作', 'This action was blocked')}.\n\n"
                f"{guard['reason']}\n\n"
                f"{bi('当前建议', 'Recommended')}: {guard.get('recommended_action', '-')}",
            )
            self.refresh_threads()
            return False

        if guard.get("confirm_required"):
            if action == "manual_compact":
                proceed = messagebox.askyesno(
                    APP_TITLE,
                    bi(
                        "这个线程仍显示为 active，工具还没判定它卡死。\n\n如果 Codex 页面已经长时间停在压缩/处理中，可以继续手动压缩；否则建议先等待或刷新列表。\n\n继续手动压缩吗？",
                        "This thread still looks active, so the tool has not classified it as stuck.\n\nIf the Codex page has been sitting on compaction/processing for a long time, manual compact can continue; otherwise wait or refresh first.\n\nContinue manual compact?",
                    ),
                )
                if not proceed:
                    return False
                return True

            proceed = messagebox.askyesno(
                APP_TITLE,
                bi(
                    "确认执行 5.4 回退？\n\n它只应该在 compact 明确失败时使用，不要当作刷新按钮。执行后如果后端已好但页面旧，请用软刷新或重载界面。",
                    "Run 5.4 fallback?\n\nUse it only when compact clearly failed. Do not use it as a refresh button. If the backend heals but the page is stale, use Soft Reload or Restart Renderer.",
                ),
            )
            if not proceed:
                return False

        return True

    def run_background(self, action_text: str, func, callback) -> None:
        if self.busy:
            return

        self.set_busy(True, action_text)

        def worker():
            try:
                payload = func()
                self.result_queue.put(("success", callback, payload))
            except Exception:
                self.result_queue.put(("error", callback, traceback.format_exc()))

        threading.Thread(target=worker, daemon=True).start()

    def _poll_queue(self) -> None:
        try:
            while True:
                outcome, callback, payload = self.result_queue.get_nowait()
                self.set_busy(False)
                if outcome == "error":
                    self.status_var.set(bi("操作失败", "Operation failed"))
                    messagebox.showerror(APP_TITLE, payload)
                else:
                    callback(payload)
        except queue.Empty:
            pass
        finally:
            self.root.after(150, self._poll_queue)

    def refresh_threads(self) -> None:
        codex_home = Path(self.codex_home_var.get()).expanduser()
        limit = max(5, int(self.limit_var.get() or DEFAULT_LIMIT))
        workspace_filter = self.workspace_filter_var.get().strip()
        title_filter = self.title_filter_var.get().strip()
        stuck_seconds = max(30, int(self.stuck_seconds_var.get() or DEFAULT_STUCK_SECONDS))
        only_stuck = bool(self.only_stuck_var.get())

        def task():
            return load_thread_rows(
                codex_home=codex_home,
                limit=limit,
                workspace_filter=workspace_filter,
                title_filter=title_filter,
                stuck_seconds=stuck_seconds,
                only_stuck=only_stuck,
            )

        self.run_background(bi("正在刷新线程列表...", "Refreshing threads..."), task, self.on_threads_loaded)

    def on_threads_loaded(self, rows: list[ThreadSummary]) -> None:
        for item in self.tree.get_children():
            self.tree.delete(item)
        self.current_rows = rows
        self.row_by_item = {}

        for row in rows:
            item = self.tree.insert(
                "",
                "end",
                values=(
                    row.status_label,
                    row.title,
                    row.cwd_display,
                    row.updated_text,
                    row.open_age_text,
                    row.model,
                    row.thread_id,
                ),
                tags=(row.status_rank,),
            )
            self.row_by_item[item] = row

        if rows:
            first_item = self.tree.get_children()[0]
            self.tree.selection_set(first_item)
            self.tree.focus(first_item)
            self.on_select()
        else:
            self.update_action_guards(None)

        running_text = bi("正在运行", "running") if is_codex_running() else bi("未运行", "not running")
        self.status_var.set(f"{bi('已加载线程数量', 'Loaded threads')}: {len(rows)}. Codex Desktop {running_text}.")
        self.update_environment_status()

    def on_select(self, _event=None) -> None:
        row = self.selected_row()
        if not row:
            self.update_action_guards(None)
            return

        self.update_action_guards(row)
        recommendation = determine_recommended_action(row)
        detail_lines = [
            f"{bi('当前建议', 'Recommended Action')}: {recommendation['action']}",
            f"{bi('原因', 'Reason')}: {recommendation['reason']}",
            "",
            f"{bi('线程 ID', 'Thread ID')}: {row.thread_id}",
            f"{bi('标题', 'Title')}: {row.title}",
            f"{bi('状态', 'Status')}: {row.status_label}",
            f"{bi('检查状态', 'Inspect Status')}: {row.inspect_status}",
            f"{bi('压缩状态', 'Compact State')}: {row.compact_state_label}",
            f"{bi('压缩时间', 'Compact Time')}: {row.compact_state_time_text}",
            f"{bi('工作区', 'Workspace')}: {row.cwd or '-'}",
            f"{bi('更新时间', 'Updated')}: {row.updated_text}",
            f"{bi('模型', 'Model')}: {(row.model + ' ' + row.reasoning_effort).strip()}",
            f"{bi('Rollout 文件', 'Rollout')}: {row.rollout_path}",
            f"{bi('开启时长', 'Open Age')}: {row.open_age_text}",
            f"{bi('文件静止时长', 'Rollout Idle')}: {format_age(row.rollout_idle_seconds)}",
            f"{bi('悬空回合数量', 'Open Turn Count')}: {len(row.open_turns)}",
        ]
        if row.compact_state_detail:
            detail_lines.append(f"{bi('压缩说明', 'Compact Detail')}: {row.compact_state_detail}")
        if row.frontend_sync_label:
            detail_lines.append(f"{bi('前端同步提示', 'Frontend Sync Hint')}: {row.frontend_sync_label}")
            detail_lines.append(f"{bi('推荐动作', 'Recommended Action')}: {row.frontend_sync_detail}")
        if row.open_turn:
            detail_lines.extend(
                [
                    "",
                    bi("最新悬空回合", "Latest Open Turn") + ":",
                    json.dumps(row.open_turn, ensure_ascii=False, indent=2),
                ]
            )
        detail_lines.extend(
            [
                "",
                bi("修复策略", "Repair Strategy") + ":",
                "1. "
                + bi(
                    "一键修复会先尝试手动推进压缩。默认先走和终端手动压缩一致的同模型压缩；如果最近的 compact 像是 gpt-5.5 的远端拒绝或模型权限问题，再回退到只给 compact 临时使用 gpt-5.4。",
                    "One-click repair first tries to manually push compaction through. It prefers the same-model compact path that terminal/manual compaction uses. If recent compact signals look like a gpt-5.5 remote reject or model-access problem, it falls back to using gpt-5.4 only for the compact step.",
                )
                + ".",
                "2. "
                + bi(
                    "如果手动压缩没有把线程拉回来，再通过本地 Codex IPC 发送真实 interrupt。",
                    "If manual compact still does not clear the thread, send a real interrupt through the local Codex IPC pipe",
                )
                + ".",
                "3. "
                + bi(
                    "如果仍然卡住，并且你允许保守修复，就在本地追加 turn_aborted，并先自动备份。",
                    "If still stuck and fallback is allowed, append turn_aborted locally with backups",
                )
                + ".",
            ]
        )

        detail_lines.extend(
            [
                "",
                bi("前端刷新提示", "Frontend Refresh Tip") + ":",
                FRONTEND_REFRESH_TIP,
            ]
        )

        self.details.configure(state="normal")
        self.details.delete("1.0", tk.END)
        self.details.insert("1.0", "\n".join(detail_lines))
        self.details.configure(state="disabled")

    def repair_selected(self) -> None:
        row = self.selected_row()
        if not row:
            messagebox.showinfo(APP_TITLE, bi("请先选中一个线程。", "Select a thread first."))
            return
        if not self.ensure_action_allowed(row, "repair_selected"):
            return

        preflight = self.preflight_or_warn(row, "repair_selected")
        if preflight is None:
            return

        if row.inspect_status != "orphan_task_started":
            messagebox.showinfo(APP_TITLE, bi("当前选中的线程看起来并没有卡住。", "The selected thread does not currently look stuck."))
            return

        if row.status_rank == "active":
            proceed = messagebox.askyesno(
                APP_TITLE,
                bi(
                    "杩欎釜绾跨▼鐪嬭捣鏉ヤ粛鐒跺儚鏄椿璺冧腑锛岃€屼笉鏄槑纭崱姝汇€俓n\n浣犱粛鐒惰灏濊瘯淇鍚楋紵",
                    "This thread still looks active rather than clearly stuck.\n\nDo you want to try a repair anyway?",
                ),
            )
            if not proceed:
                return

        codex_home = Path(self.codex_home_var.get()).expanduser()
        output_dir = self.output_dir
        node_command = self.node_command_var.get().strip() or "node"
        timeout_ms = max(3000, int(self.timeout_ms_var.get() or DEFAULT_TIMEOUT_MS))
        settle_seconds = max(0, int(self.settle_seconds_var.get() or DEFAULT_SETTLE_SECONDS))
        allow_fallback = bool(self.allow_fallback_var.get())
        repair_all_open_turns = bool(self.repair_all_turns_var.get())
        if not self.confirm_repair_risk(row, allow_fallback):
            return

        def task():
            payload = run_one_click_repair(
                codex_home=codex_home,
                thread=row,
                output_dir=output_dir,
                node_command=node_command,
                timeout_ms=timeout_ms,
                settle_seconds=settle_seconds,
                allow_fallback=allow_fallback,
                repair_all_open_turns=repair_all_open_turns,
            )
            payload["preflight"] = preflight
            return payload

        self.run_background(bi("正在修复选中线程...", "Repairing selected thread..."), task, self.on_repair_complete)

    def fallback_compact_selected_gpt54(self) -> None:
        row = self.selected_row()
        if not row:
            messagebox.showinfo(APP_TITLE, bi("请先选中一个线程。", "Select a thread first."))
            return
        if not self.ensure_action_allowed(row, "fallback_compact_gpt54"):
            return

        preflight = self.preflight_or_warn(row, "fallback_compact_gpt54")
        if preflight is None:
            return

        codex_home = Path(self.codex_home_var.get()).expanduser()
        output_dir = self.output_dir

        def task():
            result = run_external_compact_fallback(
                codex_home=codex_home,
                thread_id=row.thread_id,
                fallback_model="gpt-5.4",
                timeout_seconds=120,
                output_dir=output_dir,
            )
            after = inspect_thread(row.raw_thread, Path(row.rollout_path))
            return {
                "timestamp": utc_timestamp(),
                "mode": "compact_only_gpt54",
                "thread_id": row.thread_id,
                "title": row.title,
                "preflight": preflight,
                "result": result,
                "after_status": after["status"],
                "after_open_turns": after.get("open_turns") or [],
            }

        self.run_background(
            bi("正在执行 5.4 回退压缩...", "Running 5.4 fallback compaction..."),
            task,
            self.on_fallback_compact_complete,
        )

    def on_repair_complete(self, payload: dict) -> None:
        self.last_action_result = payload
        status = payload.get("status", "unknown")
        verification = self.append_action_summary("Last Repair Verification", payload)
        self.status_var.set(f"{bi('淇瀹屾垚', 'Repair finished')}: {status}")

        self.details.configure(state="normal")
        self.details.insert(
            tk.END,
            "\n\n" + bi("最近一次修复结果", "Last Repair Result") + ":\n" + json.dumps(payload, ensure_ascii=False, indent=2),
        )
        self.details.see(tk.END)
        self.details.configure(state="disabled")

        self.status_var.set(f"Repair finished: {status} / {verification['label']}")

        if status.startswith("repaired_") or verification["status"] in {"success", "needs_manual_confirm"}:
            messagebox.showinfo(APP_TITLE, FRONTEND_REFRESH_TIP)

        self.refresh_threads()

    def on_fallback_compact_complete(self, payload: dict) -> None:
        self.last_action_result = payload
        result = payload.get("result") or {}
        compact_outcome = result.get("compact_outcome") or {}
        status = result.get("status", "unknown")
        outcome = compact_outcome.get("status") or compact_outcome.get("kind") or "-"
        verification = self.append_action_summary("Last 5.4 Fallback Verification", payload)
        self.status_var.set(f"{bi('5.4 压缩完成', '5.4 compaction finished')}: {status} / {outcome}")

        self.details.configure(state="normal")
        self.details.insert(
            tk.END,
            "\n\n" + bi("最近一次 5.4 回退压缩结果", "Last 5.4 Fallback Compaction Result") + ":\n" + json.dumps(payload, ensure_ascii=False, indent=2),
        )
        self.details.see(tk.END)
        self.details.configure(state="disabled")
        self.status_var.set(f"5.4 compaction finished: {status} / {outcome} / {verification['label']}")

        self.refresh_threads()

    def compact_selected_gpt54(self) -> None:
        row = self.selected_row()
        if not row:
            messagebox.showinfo(APP_TITLE, bi("请先选中一个线程。", "Select a thread first."))
            return
        if not self.ensure_action_allowed(row, "manual_compact"):
            return

        preflight = self.preflight_or_warn(row, "manual_compact")
        if preflight is None:
            return

        codex_home = Path(self.codex_home_var.get()).expanduser()
        output_dir = self.output_dir
        node_command = self.node_command_var.get().strip() or "node"
        timeout_ms = max(3000, int(self.timeout_ms_var.get() or DEFAULT_TIMEOUT_MS))
        settle_seconds = max(0, int(self.settle_seconds_var.get() or DEFAULT_SETTLE_SECONDS))

        def task():
            result = run_compact_assist(
                codex_home=codex_home,
                thread=row,
                output_dir=output_dir,
                node_command=node_command,
                timeout_ms=timeout_ms,
                settle_seconds=max(DEFAULT_COMPACT_SETTLE_SECONDS, settle_seconds),
            )
            return {
                "timestamp": utc_timestamp(),
                "mode": "manual_compact_then_fallback",
                "thread_id": row.thread_id,
                "title": row.title,
                "preflight": preflight,
                "result": result,
                "after_status": result.get("after_status"),
                "after_open_turns": result.get("after_open_turns") or [],
            }

        self.run_background(
            bi("正在手动压缩线程...", "Running manual thread compaction..."),
            task,
            self.on_manual_compact_complete,
        )

    def on_manual_compact_complete(self, payload: dict) -> None:
        self.last_action_result = payload
        result = payload.get("result") or {}
        attempts = result.get("attempts") or []
        last_attempt = attempts[-1] if attempts else {}
        outcome = (
            ((last_attempt.get("live_compact") or {}).get("payload") or {}).get("status")
            or ((last_attempt.get("external_result") or {}).get("compact_outcome") or {}).get("status")
            or ((last_attempt.get("external_result") or {}).get("compact_outcome") or {}).get("kind")
            or "-"
        )
        status = result.get("status", "unknown")
        after_status = payload.get("after_status") or result.get("after_status") or "-"
        verification = self.append_action_summary("Last Manual Compaction Verification", payload)
        self.status_var.set(
            f"{bi('手动压缩完成', 'Manual compaction finished')}: {status} / {outcome} / {bi('后置状态', 'After')}: {after_status}"
        )

        self.details.configure(state="normal")
        self.details.insert(
            tk.END,
            "\n\n" + bi("最近一次手动压缩结果", "Last Manual Compaction Result") + ":\n" + json.dumps(payload, ensure_ascii=False, indent=2),
        )
        self.details.see(tk.END)
        self.details.configure(state="disabled")
        self.status_var.set(f"Manual compaction finished: {status} / {outcome} / After: {after_status} / {verification['label']}")

        compact_ok = bool(result.get("ok"))
        if compact_ok and after_status == "no_open_turn":
            messagebox.showinfo(
                APP_TITLE,
                bi(
                    "后台压缩已经完成。如果聊天页还是旧画面，先点‘软刷新前端’；如果还不变，再点‘只重载界面层’。",
                    "The backend compaction has finished. If the chat page is still stale, use Soft Reload UI first; if that still does not sync it, use Restart Renderer Only.",
                ),
            )

        self.refresh_threads()
    def soft_reload_ui(self) -> None:
        row = self.selected_row()
        if not row:
            messagebox.showinfo(APP_TITLE, bi("请先选中一个线程。", "Select a thread first."))
            return
        if not self.ensure_action_allowed(row, "soft_reload"):
            return

        self.run_background(
            bi("正在软刷新 Codex 前端...", "Sending a soft Codex UI reload..."),
            soft_reload_codex_ui,
            self.on_soft_reload_complete,
        )

    def restart_renderer_only(self) -> None:
        row = self.selected_row()
        if not row:
            messagebox.showinfo(APP_TITLE, bi("请先选中一个线程。", "Select a thread first."))
            return
        if not self.ensure_action_allowed(row, "restart_renderer"):
            return

        proceed = messagebox.askyesno(
            APP_TITLE,
            bi(
                "这一步只会重载 Codex 的界面层，不会重启整个 App。\n\n如果终端任务已经跑完，但聊天页还是旧画面，这通常是下一步。\n\n继续吗？",
                "This reloads only the Codex UI layer, not the whole app.\n\nUse it when terminal work is done but the chat page is still stale.\n\nContinue?",
            ),
        )
        if not proceed:
            return

        self.run_background(
            bi("正在重载 Codex 界面层...", "Restarting the Codex renderer only..."),
            restart_codex_renderer_only,
            self.on_renderer_restart_complete,
        )

    def on_soft_reload_complete(self, payload: dict) -> None:
        self.last_action_result = payload
        self.status_var.set(bi("已发送软刷新前端", "Soft Reload UI sent"))
        self.details.configure(state="normal")
        self.details.insert(
            tk.END,
            "\n\n" + bi("最近一次前端软刷新", "Last Soft UI Reload") + ":\n" + json.dumps(payload, ensure_ascii=False, indent=2),
        )
        self.details.see(tk.END)
        self.details.configure(state="disabled")

    def on_renderer_restart_complete(self, payload: dict) -> None:
        self.last_action_result = payload
        self.status_var.set(bi("已重载界面层", "Renderer reloaded"))
        self.details.configure(state="normal")
        self.details.insert(
            tk.END,
            "\n\n" + bi("最近一次界面层重载", "Last Renderer Reload") + ":\n" + json.dumps(payload, ensure_ascii=False, indent=2),
        )
        self.details.see(tk.END)
        self.details.configure(state="disabled")

    def copy_thread_id(self) -> None:
        row = self.selected_row()
        if not row:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(row.thread_id)
        self.status_var.set(f"{bi('已复制线程 ID', 'Copied thread ID')}: {row.thread_id}")

    def open_rollout(self) -> None:
        row = self.selected_row()
        if not row:
            return
        rollout_path = Path(row.rollout_path)
        if not rollout_path.exists():
            messagebox.showerror(APP_TITLE, f"{bi('Rollout 文件不存在', 'Rollout file does not exist')}:\n{rollout_path}")
            return
        os.startfile(str(rollout_path))


def main() -> int:
    root = tk.Tk()
    app = RescueApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
