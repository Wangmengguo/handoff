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

_ERROR_CODE_RE = re.compile(r"^(http_\d+|timeout|network_error|missing_config|send_failed|[A-Za-z_][A-Za-z0-9_]*)$")
_MAX_SEND_ATTEMPTS = 3
_MAX_RESULT_WAIT_RETRIES = 2


def _tasks_dir(tasks_dir: str | None = None) -> str:
    return tasks_dir or cli_core.TASKS_DIR


def _db_path(db_path: str | None = None) -> str:
    return db_path or cli_core.DB_PATH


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
    cleaned = "".join(
        ch if (ch >= " " or ch in "\n\t") and ord(ch) != 127 else " " for ch in raw
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:300]


def _format_message(status: str, run_id: str, backend: str, cwd: str, elapsed: float, summary: str) -> str:
    icon = _STATUS_ICONS.get(status, "ℹ️")
    cwd_name = os.path.basename((cwd or "").rstrip("/")) or (cwd or "")
    lines = [
        f"{icon} Handoff {status}",
        f"run_id: {run_id}",
        f"backend: {backend}",
        f"cwd: {cwd_name}",
        f"elapsed_seconds: {int(max(0, elapsed))}",
    ]
    if summary:
        lines.append("")
        lines.append(summary)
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
            cursor = conn.execute(
                f"SELECT run_id, status, backend, cwd FROM runs WHERE run_id IN ({placeholders})",
                run_ids,
            )
            for row in cursor.fetchall():
                rows[str(row["run_id"])] = {
                    "status": row["status"],
                    "backend": row["backend"],
                    "cwd": row["cwd"],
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
        try:
            dispatched_at = float(data.get("dispatched_at") or time.time())
        except (TypeError, ValueError):
            dispatched_at = time.time()
        elapsed = time.time() - dispatched_at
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
        summary_text = _read_summary(run_id, base_dir)
        text = _format_message(status, run_id, backend, cwd_value, elapsed, summary_text)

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
