"""Short-lived Goals layer (SQLite, zero extra dependencies) for handoff-remote."""

from __future__ import annotations

import os
import re
import secrets
import sqlite3
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

from cli import core as cli_core
from cli.core import ensure_private_dir

from .config import RemoteConfig, ValidationError, validate_run_id
from .memory import normalize_scope

STATUSES = ("inbox", "active", "waiting_user", "blocked", "done", "canceled")
OPEN_STATUSES = ("inbox", "active", "waiting_user", "blocked")
_GOAL_ID_RE = re.compile(r"^goal_[0-9a-f]{12}$")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS goals (
  id TEXT PRIMARY KEY,
  scope TEXT NOT NULL,
  title TEXT NOT NULL,
  status TEXT NOT NULL,
  next_action TEXT NOT NULL DEFAULT '',
  blocker_reason TEXT NOT NULL DEFAULT '',
  delivery_note TEXT NOT NULL DEFAULT '',
  pi_first_run_id TEXT NOT NULL DEFAULT '',
  codex_first_run_id TEXT NOT NULL DEFAULT '',
  last_run_id TEXT NOT NULL DEFAULT '',
  round INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_goals_status_updated ON goals(status, updated_at DESC, id);
"""

_ORDER = (
    "CASE status WHEN 'active' THEN 0 WHEN 'waiting_user' THEN 1 "
    "WHEN 'blocked' THEN 2 WHEN 'inbox' THEN 3 WHEN 'done' THEN 4 ELSE 5 END, "
    "updated_at DESC, id ASC"
)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _new_id() -> str:
    return f"goal_{secrets.token_hex(6)}"


def _validate_goal_id(goal_id: str) -> str:
    clean = (goal_id or "").strip()
    if not _GOAL_ID_RE.match(clean):
        raise ValidationError(f"invalid goal_id: '{goal_id}'")
    return clean


def _validate_text(value: str, *, field: str, max_len: int, required: bool = False) -> str:
    clean = (value or "").strip()
    if required and not clean:
        raise ValidationError(f"{field} must not be empty")
    if len(clean) > max_len:
        raise ValidationError(f"{field} must be at most {max_len} characters")
    return clean


def _validate_title(value: str, *, required: bool = False) -> str:
    return _validate_text(value, field="title", max_len=120, required=required)


def _clean_run_id(value: str) -> str:
    clean = (value or "").strip()
    if clean:
        return validate_run_id(clean)
    return ""


def _rollback(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        conn.execute("ROLLBACK")


def _connect_goals(cfg: RemoteConfig) -> sqlite3.Connection:
    db_path = os.path.expanduser(cfg.goals_db_path)
    parent = os.path.dirname(db_path) or "."
    ensure_private_dir(parent)
    if not os.path.exists(db_path):
        fd = os.open(db_path, os.O_WRONLY | os.O_CREAT, 0o600)
        os.close(fd)
    try:
        os.chmod(db_path, 0o600)
    except OSError:
        pass
    conn = sqlite3.connect(db_path, timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(_SCHEMA)
    try:
        os.chmod(db_path, 0o600)
    except OSError:
        pass
    return conn


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


def _parse_round_int(round_value: int) -> int:
    if isinstance(round_value, bool) or not isinstance(round_value, int):
        raise ValidationError("round must be an integer")
    return round_value


def _validate_round_create(round_value: int) -> int:
    rv = _parse_round_int(round_value)
    if rv < 0:
        return 0
    if rv > 100:
        raise ValidationError("round must be at most 100")
    return rv


def _validate_round_update(round_value: int, current: int) -> int | None:
    """Return new round if supplied (>=0), else None; rejects regression / >100."""
    rv = _parse_round_int(round_value)
    if rv < 0:
        return None
    if rv > 100:
        raise ValidationError("round must be at most 100")
    if rv < current:
        raise ValidationError("round must not regress")
    return rv


def manage_goal(
    cfg: RemoteConfig,
    action: str,
    goal_id: str = "",
    scope: str = "",
    title: str = "",
    next_action: str = "",
    blocker_reason: str = "",
    delivery_note: str = "",
    pi_first_run_id: str = "",
    codex_first_run_id: str = "",
    last_run_id: str = "",
    round: int = -1,
    reason: str = "",
) -> dict[str, Any]:
    """Action-driven goal state machine: create/update/wait_user/block/done/cancel/reopen."""
    clean_action = (action or "").strip().lower()
    if clean_action not in ("create", "update", "wait_user", "block", "done", "cancel", "reopen"):
        raise ValidationError(
            "action must be one of: create, update, wait_user, block, done, cancel, reopen"
        )

    clean_title = _validate_title(title) if (title or "").strip() else ""
    clean_next = _validate_text(next_action, field="next_action", max_len=500)
    clean_blocker = _validate_text(blocker_reason, field="blocker_reason", max_len=500)
    clean_delivery = _validate_text(delivery_note, field="delivery_note", max_len=800)
    clean_reason = _validate_text(reason, field="reason", max_len=800)
    clean_pi = _clean_run_id(pi_first_run_id)
    clean_codex = _clean_run_id(codex_first_run_id)
    clean_last = _clean_run_id(last_run_id)

    now = _now()

    if clean_action == "create":
        if not (scope or "").strip():
            raise ValidationError("scope is required")
        normalized_scope = normalize_scope(cfg, scope)
        clean_title_required = _validate_title(title, required=True)
        init_round = _validate_round_create(round)
        status = "active" if (clean_pi or clean_codex or clean_last) else "inbox"
        new_id = _new_id()
        conn = _connect_goals(cfg)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO goals (id, scope, title, status, next_action, blocker_reason, "
                "delivery_note, pi_first_run_id, codex_first_run_id, last_run_id, round, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, '', '', ?, ?, ?, ?, ?, ?)",
                (
                    new_id, normalized_scope, clean_title_required, status, clean_next,
                    clean_pi, clean_codex, clean_last, init_round, now, now,
                ),
            )
            row = conn.execute("SELECT * FROM goals WHERE id = ?", (new_id,)).fetchone()
            conn.execute("COMMIT")
        except BaseException:
            _rollback(conn)
            raise
        finally:
            conn.close()
        result = _row_to_dict(row)
        result["ok"] = True
        result["action"] = clean_action
        return result

    # All other actions operate on an existing goal; do not re-validate its original cwd/scope.
    clean_id = _validate_goal_id(goal_id)

    if clean_action == "cancel" and clean_delivery:
        raise ValidationError(
            "cancel must use reason for delivery_note; do not pass delivery_note"
        )

    conn = _connect_goals(cfg)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM goals WHERE id = ?", (clean_id,)).fetchone()
        if row is None:
            raise ValidationError(f"goal_id not found: '{goal_id}'")
        current_status = row["status"]
        is_open = current_status in OPEN_STATUSES
        is_terminal = current_status in ("done", "canceled")

        # Idempotent terminal replays: return original record untouched.
        if clean_action == "done" and current_status == "done":
            result = _row_to_dict(row)
            conn.execute("COMMIT")
            result["ok"] = True
            result["action"] = clean_action
            result["idempotent"] = True
            return result
        if clean_action == "cancel" and current_status == "canceled":
            result = _row_to_dict(row)
            conn.execute("COMMIT")
            result["ok"] = True
            result["action"] = clean_action
            result["idempotent"] = True
            return result

        if clean_action in ("update", "wait_user", "block", "done", "cancel"):
            if not is_open:
                raise ValidationError(
                    f"cannot {clean_action} a goal in status '{current_status}'"
                )
        if clean_action == "reopen" and not is_terminal:
            raise ValidationError(
                f"cannot reopen a goal in status '{current_status}'"
            )

        if clean_action == "update":
            new_round = _validate_round_update(round, int(row["round"]))
            assignments = ["status = 'active'", "blocker_reason = ''", "updated_at = ?"]
            params: list[Any] = [now]
            if clean_title:
                assignments.append("title = ?")
                params.append(clean_title)
            if clean_next:
                assignments.append("next_action = ?")
                params.append(clean_next)
            if clean_pi:
                assignments.append("pi_first_run_id = ?")
                params.append(clean_pi)
            if clean_codex:
                assignments.append("codex_first_run_id = ?")
                params.append(clean_codex)
            if clean_last:
                assignments.append("last_run_id = ?")
                params.append(clean_last)
            if new_round is not None:
                assignments.append("round = ?")
                params.append(new_round)
            params.append(clean_id)
            conn.execute(f"UPDATE goals SET {', '.join(assignments)} WHERE id = ?", params)

        elif clean_action in ("wait_user", "block"):
            target = "waiting_user" if clean_action == "wait_user" else "blocked"
            assignments = ["status = ?", "blocker_reason = ?", "updated_at = ?"]
            params = [target, clean_blocker, now]
            if clean_next:
                assignments.append("next_action = ?")
                params.append(clean_next)
            if clean_pi:
                assignments.append("pi_first_run_id = ?")
                params.append(clean_pi)
            if clean_codex:
                assignments.append("codex_first_run_id = ?")
                params.append(clean_codex)
            if clean_last:
                assignments.append("last_run_id = ?")
                params.append(clean_last)
            params.append(clean_id)
            conn.execute(f"UPDATE goals SET {', '.join(assignments)} WHERE id = ?", params)

        elif clean_action == "done":
            conn.execute(
                "UPDATE goals SET status = 'done', delivery_note = ?, blocker_reason = '', "
                "next_action = '', updated_at = ? WHERE id = ?",
                (clean_delivery, now, clean_id),
            )

        elif clean_action == "cancel":
            conn.execute(
                "UPDATE goals SET status = 'canceled', delivery_note = ?, blocker_reason = '', "
                "next_action = '', updated_at = ? WHERE id = ?",
                (clean_reason, now, clean_id),
            )

        elif clean_action == "reopen":
            assignments = [
                "status = 'active'", "delivery_note = ''", "blocker_reason = ''", "updated_at = ?",
            ]
            params = [now]
            if clean_next:
                assignments.append("next_action = ?")
                params.append(clean_next)
            params.append(clean_id)
            conn.execute(f"UPDATE goals SET {', '.join(assignments)} WHERE id = ?", params)

        updated = conn.execute("SELECT * FROM goals WHERE id = ?", (clean_id,)).fetchone()
        conn.execute("COMMIT")
    except BaseException:
        _rollback(conn)
        raise
    finally:
        conn.close()
    result = _row_to_dict(updated)
    result["ok"] = True
    result["action"] = clean_action
    return result


def _parse_status_filter(status: str) -> list[str] | None:
    """Return statuses list, or None meaning all. Raises on mixing / unknown values."""
    clean = (status or "").strip().lower()
    if not clean or clean == "open":
        return list(OPEN_STATUSES)
    if clean == "all":
        return None
    parts: list[str] = []
    for part in clean.split(","):
        p = part.strip()
        if not p:
            continue
        if p in ("open", "all"):
            raise ValidationError("status 'open'/'all' must not be mixed with specific statuses")
        if p not in STATUSES:
            raise ValidationError(f"unknown status: '{p}'")
        if p not in parts:
            parts.append(p)
    if not parts:
        raise ValidationError("status is required")
    return parts


def _lookup_run_statuses(
    run_ids: list[str], db_path: str | None = None
) -> tuple[dict[str, str], str | None]:
    """Read-only exact lookup in handoff.db. Returns (statuses, warning)."""
    unique = list(dict.fromkeys(r for r in run_ids if r))
    if not unique:
        return {}, None
    path = os.path.expanduser(db_path) if db_path else cli_core.DB_PATH
    if not os.path.isfile(path):
        return {}, f"run lookup unavailable: handoff db not found at {path}"
    uri = f"file:{quote(path)}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        try:
            placeholders = ", ".join("?" for _ in unique)
            rows = conn.execute(
                f"SELECT run_id, status FROM runs WHERE run_id IN ({placeholders})",
                unique,
            ).fetchall()
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        return {}, f"run lookup failed: {exc}"
    return {str(r[0]): str(r[1]) for r in rows}, None


def list_goals(
    cfg: RemoteConfig,
    cwd: str = "",
    status: str = "open",
    offset: int = 0,
    limit: int = 20,
) -> dict[str, Any]:
    """List goals (global if cwd empty, else global + normalized cwd) with read-only run lookup."""
    try:
        safe_offset = max(0, int(offset))
    except (TypeError, ValueError) as exc:
        raise ValidationError("offset must be an integer") from exc
    try:
        safe_limit = max(1, min(int(limit), 50))
    except (TypeError, ValueError) as exc:
        raise ValidationError("limit must be an integer") from exc

    statuses = _parse_status_filter(status)

    clauses: list[str] = []
    params: list[Any] = []
    if (cwd or "").strip():
        normalized = normalize_scope(cfg, cwd)
        scopes = ["global"] if normalized == "global" else ["global", normalized]
        clauses.append(f"scope IN ({', '.join('?' for _ in scopes)})")
        params.extend(scopes)
    if statuses is not None:
        clauses.append(f"status IN ({', '.join('?' for _ in statuses)})")
        params.extend(statuses)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""

    conn = _connect_goals(cfg)
    try:
        conn.execute("BEGIN")
        total = int(conn.execute(f"SELECT COUNT(*) AS n FROM goals{where}", params).fetchone()["n"])
        rows = conn.execute(
            f"SELECT * FROM goals{where} ORDER BY {_ORDER} LIMIT ? OFFSET ?",
            params + [safe_limit, safe_offset],
        ).fetchall()
        goals = [_row_to_dict(r) for r in rows]
        conn.execute("COMMIT")
    except BaseException:
        _rollback(conn)
        raise
    finally:
        conn.close()

    run_ids = [g.get("last_run_id", "") for g in goals if g.get("last_run_id")]
    warning: str | None = None
    statuses_by_run: dict[str, str] = {}
    if run_ids:
        statuses_by_run, warning = _lookup_run_statuses(run_ids)
    for g in goals:
        rid = g.get("last_run_id") or ""
        g["last_run_status"] = statuses_by_run.get(rid) if rid else None

    result: dict[str, Any] = {
        "ok": True,
        "goals": goals,
        "total": total,
        "offset": safe_offset,
        "limit": safe_limit,
        "has_more": (safe_offset + len(goals)) < total,
    }
    if warning:
        result["run_lookup_warning"] = warning
    return result


def purge_goal(cfg: RemoteConfig, goal_id: str) -> bool:
    """Physically delete one goal (local CLI only); not exposed as an MCP tool."""
    clean_id = _validate_goal_id(goal_id)
    conn = _connect_goals(cfg)
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute("DELETE FROM goals WHERE id = ?", (clean_id,))
        deleted = cur.rowcount > 0
        conn.execute("COMMIT")
        return deleted
    except BaseException:
        _rollback(conn)
        raise
    finally:
        conn.close()
