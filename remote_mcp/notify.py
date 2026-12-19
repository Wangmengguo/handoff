"""Telegram terminal-state notifications via independent sidecar files."""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import sqlite3
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from urllib.parse import quote

from cli import core as cli_core
from cli.core import ensure_private_dir
from .config import RemoteConfig, validate_run_id

TERMINAL_STATUSES = {"success", "error", "interrupted", "failed", "canceled", "aborted"}

_STATUS_ICONS = {
    "success": "✅",
    "error": "❌",
    "interrupted": "⚠️",
    "failed": "❌",
    "canceled": "🚫",
    "aborted": "🛑",
}

_STATUS_HEADLINES = {
    "success": "✅ 任务完成",
    "error": "❌ 任务失败",
    "failed": "❌ 任务失败",
    "interrupted": "⚠️ 任务已中止",
    "canceled": "🚫 任务已取消",
    "aborted": "🛑 任务已中断",
}

_BACKEND_ROLES = {
    "pi": "pi 实施",
    "codex": "codex 审阅",
}

_ERROR_CODE_RE = re.compile(r"^(http_\d+|timeout|network_error|missing_config|send_failed|[A-Za-z_][A-Za-z0-9_]*)$")
_MAX_SEND_ATTEMPTS = 3
_MAX_RESULT_WAIT_RETRIES = 2
_SUMMARY_MAX_LINES = 3
_SUMMARY_MAX_LINE_CHARS = 100
_SUMMARY_MAX_CHARS = 300
_LONG_HEX_RE = re.compile(r"[0-9a-fA-F]{17,}")
_FENCE_RE = re.compile(r"^\s*(?:```+|~~~+)\s*[A-Za-z0-9_+.-]*\s*$")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s*")
_LIST_BULLET_RE = re.compile(r"^\s*(?:[-*•])\s+")
_SEPARATOR_RE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,}|={3,})\s*$")
_TABLE_SEPARATOR_RE = re.compile(r"^[\s|:\-]+$")
_TABLE_HEADER_PAIRS = frozenset({
    ("item", "value"),
    ("field", "value"),
    ("key", "value"),
    ("metric", "value"),
    ("check", "result"),
    ("项", "值"),
    ("项目", "内容"),
    ("字段", "值"),
    ("指标", "值"),
})
_TASK_PREFIX_RE = re.compile(r"^\d{4}-[A-Za-z0-9_]+-\d+-")


def _tasks_dir(tasks_dir: str | None = None) -> str:
    return tasks_dir or cli_core.TASKS_DIR


def _db_path(db_path: str | None = None) -> str:
    return db_path or cli_core.DB_PATH


def _fallback_task_slug(run_id: str) -> str:
    """Human-readable task slug when no goal is linked to the run."""
    clean = (run_id or "").strip()
    stripped = _TASK_PREFIX_RE.sub("", clean, count=1)
    return stripped or clean


def _status_headline(status: str) -> str:
    key = (status or "").strip().lower()
    return _STATUS_HEADLINES.get(key, f"ℹ️ 任务结束（{status}）")


def _backend_role(backend: str) -> str:
    clean = (backend or "").strip()
    if not clean:
        return ""
    return _BACKEND_ROLES.get(clean.lower(), clean)


def _lookup_goal_title(cfg: RemoteConfig, run_id: str) -> str:
    """Read-only goal title lookup by any run id column; never creates the DB."""
    raw_path = getattr(cfg, "goals_db_path", "") or ""
    db_path = os.path.expanduser(str(raw_path))
    if not db_path or not os.path.isfile(db_path):
        return ""
    uri = "file:" + quote(os.path.abspath(db_path), safe="/") + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        try:
            row = conn.execute(
                "SELECT title FROM goals "
                "WHERE pi_first_run_id = ? OR codex_first_run_id = ? OR last_run_id = ? "
                "ORDER BY updated_at DESC LIMIT 1",
                (run_id, run_id, run_id),
            ).fetchone()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - goals lookups must never break notifications
        return ""
    if not row or row[0] is None:
        return ""
    return str(row[0]).strip()


def _shorten_hex_match(match: re.Match) -> str:
    value = match.group(0)
    return f"{value[:8]}…{value[-4:]}"


def _clean_inline_markdown(text: str) -> str:
    line = _HEADING_RE.sub("", text)
    line = _LIST_BULLET_RE.sub("", line)
    line = line.replace("**", "").replace("__", "").replace("`", "")
    line = _LONG_HEX_RE.sub(_shorten_hex_match, line)
    return re.sub(r"[ \t]+", " ", line).strip()


def _split_table_cells(line: str) -> list[str]:
    stripped = line.strip()
    if "|" not in stripped:
        return []
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    cells = [_clean_inline_markdown(part) for part in stripped.split("|")]
    return [cell for cell in cells if cell]


def _clean_markdown_summary(raw: str) -> str:
    """Turn Markdown-ish result text into 2-3 clean, concise lines."""
    if not raw:
        return ""
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(
        ch if (ch >= " " or ch in "\n\t") and ord(ch) != 127 else " "
        for ch in text
    )
    lines: list[str] = []
    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        if (
            _FENCE_RE.match(line)
            or _SEPARATOR_RE.match(line)
            or _TABLE_SEPARATOR_RE.match(line)
        ):
            continue
        table_cells = _split_table_cells(line)
        if len(table_cells) >= 2:
            if len(table_cells) == 2:
                if (table_cells[0].lower(), table_cells[1].lower()) in _TABLE_HEADER_PAIRS:
                    continue
                line = f"{table_cells[0]}: {table_cells[1]}"
            else:
                line = " · ".join(table_cells)
        else:
            line = _clean_inline_markdown(line)
        if not line:
            continue
        if len(line) > _SUMMARY_MAX_LINE_CHARS:
            line = line[: _SUMMARY_MAX_LINE_CHARS - 1].rstrip() + "…"
        lines.append(line)
        if len(lines) >= _SUMMARY_MAX_LINES:
            break
    summary = "\n".join(lines)
    if len(summary) > _SUMMARY_MAX_CHARS:
        summary = summary[: _SUMMARY_MAX_CHARS - 1].rstrip() + "…"
    return summary


def _format_dispatch_time(dispatched_at, created_at: str = "") -> str:
    if dispatched_at is not None:
        try:
            ts = float(dispatched_at)
            if ts > 0:
                return datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")
        except (TypeError, ValueError, OSError, OverflowError):
            pass
    raw = str(created_at or "").strip()
    if raw:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S"):
            try:
                return datetime.strptime(raw, fmt).strftime("%m-%d %H:%M")
            except ValueError:
                continue
    return ""


def _format_elapsed(elapsed: float) -> str:
    total = int(max(0, elapsed))
    if total < 60:
        return f"耗时 {total} 秒"
    mins, secs = divmod(total, 60)
    if secs == 0:
        return f"耗时 {mins} 分"
    return f"耗时 {mins} 分 {secs} 秒"


def _notify_path(run_id: str, tasks_dir: str | None = None) -> str:
    clean = validate_run_id(run_id)
    return os.path.join(_tasks_dir(tasks_dir), f"{clean}.notify.json")


def _write_sidecar_atomic(path: str, data: dict) -> None:
    directory = os.path.dirname(path) or "."
    ensure_private_dir(directory)
    tmp_path = os.path.join(
        directory, f".{os.path.basename(path)}.{os.getpid()}.tmp"
    )
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = -1  # owned by file object now
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp_path, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def enqueue_notify(
    cfg: RemoteConfig,
    run_id: str,
    backend: str,
    cwd: str,
    tasks_dir: str | None = None,
) -> str | None:
    """Create a pending notify sidecar. No-op when notify is disabled."""
    if not cfg.notify_enabled:
        return None
    path = _notify_path(run_id, tasks_dir)
    data = {
        "run_id": run_id,
        "backend": backend or "",
        "cwd": cwd or "",
        "dispatched_at": time.time(),
        "attempts": 0,
    }
    _write_sidecar_atomic(path, data)
    return path


def resolve_bot_token(cfg: RemoteConfig) -> str:
    """Env token (cfg.notify_telegram_bot_token_env) wins over YAML fallback."""
    env_name = cfg.notify_telegram_bot_token_env or "TELEGRAM_BOT_TOKEN"
    env_value = os.environ.get(env_name, "")
    if env_value and env_value.strip():
        return env_value.strip()
    return (cfg.notify_telegram_bot_token or "").strip()


def send_telegram(
    token: str, chat_id: str, text: str, timeout: float = 10.0
) -> tuple[bool, str]:
    """Send one plain-text Telegram message. Never leaks token/URL/errors."""
    if not token or not chat_id:
        return False, "missing_config"
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body = json.dumps(
        {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    ).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            # Drain without retaining content (response text is never used).
            try:
                response.read()
            except Exception:
                pass
            if 200 <= int(status) < 300:
                return True, ""
            return False, f"http_{int(status)}"
    except urllib.error.HTTPError as exc:
        return False, f"http_{exc.code}"
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return False, "timeout"
        # Timeout reasons are plain OS errors; never surface their text.
        if isinstance(reason, OSError) and reason.errno in (110, 10060):
            return False, "timeout"
        return False, "network_error"
    except (TimeoutError, socket.timeout):
        return False, "timeout"
    except Exception as exc:  # noqa: BLE001 - class name only, by design
        return False, type(exc).__name__


def _sanitize_error_code(code) -> str:
    text = str(code or "")
    if _ERROR_CODE_RE.match(text):
        return text
    return "send_failed"


def _call_sender(sender, token: str, chat_id: str, text: str) -> tuple[bool, str]:
    try:
        result = sender(token, chat_id, text)
    except urllib.error.HTTPError as exc:
        return False, f"http_{exc.code}"
    except urllib.error.URLError:
        return False, "network_error"
    except (TimeoutError, socket.timeout):
        return False, "timeout"
    except Exception as exc:  # noqa: BLE001 - never str(exc)
        return False, _sanitize_error_code(type(exc).__name__)
    if isinstance(result, bool):
        return result, "" if result else "send_failed"
    if isinstance(result, tuple) and len(result) >= 1:
        ok = bool(result[0])
        code = str(result[1]) if len(result) > 1 else ""
        return ok, "" if ok else _sanitize_error_code(code)
    return bool(result), "" if result else "send_failed"


def _read_summary(run_id: str, tasks_dir: str | None = None) -> str:
    base_dir = _tasks_dir(tasks_dir)
    result_path = os.path.join(base_dir, f"{run_id}.result.md")
    raw = ""
    try:
        if os.path.isfile(result_path):
            with open(result_path, "rb") as f:
                raw = f.read(4096).decode("utf-8", errors="replace")
        else:
            out_path = os.path.join(base_dir, f"{run_id}.out.txt")
            if os.path.isfile(out_path):
                with open(out_path, "rb") as f:
                    f.seek(0, os.SEEK_END)
                    size = f.tell()
                    f.seek(max(0, size - 4096))
                    raw = f.read(4096).decode("utf-8", errors="replace")
    except OSError:
        raw = ""
    return _clean_markdown_summary(raw)


def _format_message(
    status: str,
    run_id: str,
    backend: str,
    cwd: str,
    elapsed: float,
    summary: str,
    goal_title: str = "",
    dispatched_at=None,
    created_at: str = "",
) -> str:
    headline = _status_headline(status)
    goal_label = (goal_title or "").strip() or _fallback_task_slug(run_id)
    time_text = _format_dispatch_time(dispatched_at, created_at)
    elapsed_text = _format_elapsed(elapsed)
    lines = [
        headline,
        f"目标：{goal_label}",
        f"时间：{time_text or '--'} · {elapsed_text}",
    ]
    cleaned_summary = _clean_markdown_summary(summary) if summary else ""
    if cleaned_summary:
        lines.append("结果：")
        lines.append(cleaned_summary)
    else:
        lines.append("结果：（无输出）")
    cwd_name = os.path.basename((cwd or "").rstrip("/")) if cwd else ""
    bottom_parts = [part for part in (cwd_name, _backend_role(backend), run_id) if part]
    if bottom_parts:
        lines.append(" · ".join(bottom_parts))
    return "\n".join(lines)


def process_pending_notifications(
    cfg: RemoteConfig,
    db_path: str | None = None,
    tasks_dir: str | None = None,
    sender=None,
) -> dict:
    """Scan pending sidecars once; notify terminal runs (best-effort at-least-once)."""
    summary = {"notified": 0, "skipped": 0, "failed": 0, "pending": 0, "deferred": 0}
    base_dir = _tasks_dir(tasks_dir)
    if not os.path.isdir(base_dir):
        return summary
    try:
        names = sorted(
            name for name in os.listdir(base_dir) if name.endswith(".notify.json")
        )
    except OSError:
        return summary

    pending: list[tuple[str, dict]] = []
    for name in names:
        path = os.path.join(base_dir, name)
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        if any(key in data for key in ("notified_at", "skipped", "failed_reason")):
            continue
        run_id = str(data.get("run_id") or name[: -len(".notify.json")])
        pending.append((path, data))
        data["_run_id_resolved"] = run_id

    if not pending:
        return summary

    run_ids = [str(data.get("_run_id_resolved")) for _path, data in pending]
    resolved_db = _db_path(db_path)
    if not os.path.isfile(resolved_db):
        summary["pending"] = len(pending)
        return summary
    uri = "file:" + quote(os.path.abspath(resolved_db), safe="/") + "?mode=ro"
    rows: dict[str, dict] = {}
    try:
        placeholders = ",".join("?" for _ in run_ids)
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        conn.row_factory = sqlite3.Row
        try:
            try:
                cursor = conn.execute(
                    f"SELECT run_id, status, backend, cwd, created_at FROM runs WHERE run_id IN ({placeholders})",
                    run_ids,
                )
                for row in cursor.fetchall():
                    rows[str(row["run_id"])] = {
                        "status": row["status"],
                        "backend": row["backend"],
                        "cwd": row["cwd"],
                        "created_at": row["created_at"],
                    }
            except sqlite3.OperationalError:
                # Older/minimal runs tables may omit created_at; notifications still work.
                cursor = conn.execute(
                    f"SELECT run_id, status, backend, cwd FROM runs WHERE run_id IN ({placeholders})",
                    run_ids,
                )
                for row in cursor.fetchall():
                    rows[str(row["run_id"])] = {
                        "status": row["status"],
                        "backend": row["backend"],
                        "cwd": row["cwd"],
                        "created_at": "",
                    }
        finally:
            conn.close()
    except sqlite3.Error:
        summary["pending"] = len(pending)
        return summary

    token = resolve_bot_token(cfg)
    chat_id = cfg.notify_telegram_chat_id or ""

    for path, data in pending:
        clean_data = {k: v for k, v in data.items() if k != "_run_id_resolved"}
        run_id = str(data.get("_run_id_resolved"))
        row = rows.get(run_id)
        if row is None:
            summary["pending"] += 1
            continue
        status = str(row.get("status") or "").strip().lower()
        if status not in TERMINAL_STATUSES:
            summary["pending"] += 1
            continue
        raw_dispatched = data.get("dispatched_at")
        dispatched_at = None
        if raw_dispatched is not None:
            try:
                dispatched_at = float(raw_dispatched)
            except (TypeError, ValueError):
                dispatched_at = None
        elapsed_origin = dispatched_at if dispatched_at is not None else time.time()
        elapsed = time.time() - elapsed_origin
        if elapsed < 0:
            elapsed = 0

        if status == "success" and elapsed < cfg.notify_min_elapsed_seconds:
            clean_data["skipped"] = "short_success"
            try:
                _write_sidecar_atomic(path, clean_data)
            except OSError:
                pass
            summary["skipped"] += 1
            continue

        result_path = os.path.join(base_dir, f"{run_id}.result.md")
        if not os.path.isfile(result_path):
            try:
                retries = int(data.get("result_wait_retries") or 0)
            except (TypeError, ValueError):
                retries = 0
            if retries < _MAX_RESULT_WAIT_RETRIES:
                clean_data["result_wait_retries"] = retries + 1
                try:
                    _write_sidecar_atomic(path, clean_data)
                except OSError:
                    pass
                summary["deferred"] += 1
                continue

        backend = str(row.get("backend") or data.get("backend") or "")
        cwd_value = str(row.get("cwd") or data.get("cwd") or "")
        goal_title = _lookup_goal_title(cfg, run_id)
        summary_text = _read_summary(run_id, base_dir)
        text = _format_message(
            status,
            run_id,
            backend,
            cwd_value,
            elapsed,
            summary_text,
            goal_title=goal_title,
            dispatched_at=dispatched_at,
            created_at=str(row.get("created_at") or ""),
        )

        if sender is None and (not token or not chat_id):
            ok, code = False, "missing_config"
        elif sender is None:
            ok, code = send_telegram(token, chat_id, text)
        else:
            ok, code = _call_sender(sender, token, chat_id, text)

        if ok:
            clean_data["notified_at"] = time.time()
            try:
                _write_sidecar_atomic(path, clean_data)
            except OSError:
                summary["pending"] += 1
                continue
            summary["notified"] += 1
        else:
            try:
                attempts = int(data.get("attempts") or 0) + 1
            except (TypeError, ValueError):
                attempts = 1
            clean_data["attempts"] = attempts
            clean_code = _sanitize_error_code(code)
            if attempts >= _MAX_SEND_ATTEMPTS:
                clean_data["failed_reason"] = clean_code
                summary["failed"] += 1
            else:
                summary["pending"] += 1
            try:
                _write_sidecar_atomic(path, clean_data)
            except OSError:
                pass
    return summary


def send_test_notification(cfg: RemoteConfig, sender=None) -> tuple[bool, str]:
    """Send one local test message; never touches task state."""
    token = resolve_bot_token(cfg)
    chat_id = cfg.notify_telegram_chat_id or ""
    text = (
        "✅ Handoff notify test\n"
        f"host: {socket.gethostname()}\n"
        f"time: {datetime.now(timezone.utc).isoformat()}"
    )
    if sender is None:
        if not token or not chat_id:
            return False, "missing_config"
        return send_telegram(token, chat_id, text)
    return _call_sender(sender, token, chat_id, text)


async def notify_watcher_loop(cfg: RemoteConfig) -> None:
    """Poll pending notifications; interval clamped to 5..120 seconds."""
    try:
        interval = int(cfg.notify_poll_interval_seconds or 15)
    except (TypeError, ValueError):
        interval = 15
    interval = max(5, min(120, interval))
    while True:
        try:
            await asyncio.to_thread(process_pending_notifications, cfg)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - watcher must survive transient errors
            pass
        await asyncio.sleep(interval)
