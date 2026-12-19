"""Local structured memory layer (SQLite, zero extra dependencies) for handoff-remote."""

from __future__ import annotations

import os
import re
import secrets
import sqlite3
import subprocess
from datetime import datetime, timezone
from typing import Any

from cli.core import ensure_private_dir

from .config import RemoteConfig, ValidationError, validate_cwd, validate_run_id

KINDS = ("preference", "decision", "constraint", "fact", "rejected")
_TOPIC_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_MEMORY_ID_RE = re.compile(r"^mem_[0-9a-f]{12}$")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
  id TEXT PRIMARY KEY,
  scope TEXT NOT NULL,
  kind TEXT NOT NULL,
  topic_key TEXT NOT NULL,
  summary TEXT NOT NULL,
  rationale TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL,
  status_reason TEXT NOT NULL DEFAULT '',
  superseded_by TEXT,
  source_run_id TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_memories_active_topic
  ON memories(scope, topic_key) WHERE status = 'active';
"""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _new_id() -> str:
    return f"mem_{secrets.token_hex(6)}"


def _validate_memory_id(memory_id: str) -> str:
    clean = (memory_id or "").strip()
    if not _MEMORY_ID_RE.match(clean):
        raise ValidationError(f"invalid memory_id: '{memory_id}'")
    return clean


def _normalize_topic_key(topic_key: str) -> str:
    clean = (topic_key or "").strip().lower()
    if not _TOPIC_KEY_RE.match(clean):
        raise ValidationError("topic_key must match ^[a-z0-9][a-z0-9._-]{0,63}$ after trim/lowercase")
    return clean


def _validate_kind(kind: str) -> str:
    clean = (kind or "").strip().lower()
    if clean not in KINDS:
        raise ValidationError(f"kind must be one of: {', '.join(KINDS)}")
    return clean


def _validate_text(value: str, *, field: str, max_len: int, required: bool = False) -> str:
    clean = (value or "").strip()
    if required and not clean:
        raise ValidationError(f"{field} must not be empty")
    if len(clean) > max_len:
        raise ValidationError(f"{field} must be at most {max_len} characters")
    return clean


def _connect(cfg: RemoteConfig) -> sqlite3.Connection:
    db_path = os.path.expanduser(cfg.memory_db_path)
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


def _rollback(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        conn.execute("ROLLBACK")


def normalize_scope(cfg: RemoteConfig, scope: str) -> str:
    """Normalize a scope to 'global' or a validated repo-root / cwd realpath."""
    clean = (scope or "").strip()
    if clean == "global":
        return "global"
    if not clean:
        raise ValidationError("scope is required")
    resolved = validate_cwd(clean, cfg.allowed_cwds)
    try:
        proc = subprocess.run(
            ["git", "-C", resolved, "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return resolved
    if proc.returncode == 0 and proc.stdout.strip():
        repo_root = os.path.realpath(proc.stdout.strip())
        try:
            return validate_cwd(repo_root, cfg.allowed_cwds)
        except ValidationError:
            return resolved
    return resolved


def _scopes_for_cwd(cfg: RemoteConfig, cwd: str) -> list[str]:
    if not (cwd or "").strip():
        return ["global"]
    normalized = normalize_scope(cfg, cwd)
    if normalized == "global":
        return ["global"]
    return ["global", normalized]


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _conflict(conn: sqlite3.Connection, scope: str, topic_key: str, message: str) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT id FROM memories WHERE scope = ? AND topic_key = ? AND status = 'active' ORDER BY id",
        (scope, topic_key),
    ).fetchall()
    return {
        "ok": False,
        "conflict": True,
        "existing_ids": [r["id"] for r in rows],
        "message": message,
    }


def _activate_with_optional_supersede(
    conn: sqlite3.Connection,
    *,
    new_id: str,
    scope: str,
    topic_key: str,
    supersedes_id: str,
    now: str,
    reason: str = "",
) -> dict[str, Any] | None:
    """Inside a transaction: supersede target or report conflict. Returns conflict dict or None."""
    if supersedes_id:
        target_id = _validate_memory_id(supersedes_id)
        if target_id == new_id:
            raise ValidationError("supersedes_id must differ from the new memory id")
        row = conn.execute("SELECT * FROM memories WHERE id = ?", (target_id,)).fetchone()
        if row is None:
            raise ValidationError(f"supersedes_id not found: '{supersedes_id}'")
        if row["scope"] != scope or row["topic_key"] != topic_key:
            raise ValidationError("supersedes_id must share the same scope and topic_key")
        if row["status"] != "active":
            raise ValidationError("supersedes_id must reference an active memory")
        conn.execute(
            "UPDATE memories SET status = 'superseded', superseded_by = ?, status_reason = ?, "
            "updated_at = ? WHERE id = ?",
            (new_id, reason, now, target_id),
        )
        return None
    rows = conn.execute(
        "SELECT id FROM memories WHERE scope = ? AND topic_key = ? AND status = 'active'",
        (scope, topic_key),
    ).fetchall()
    if rows:
        return {
            "ok": False,
            "conflict": True,
            "existing_ids": [r["id"] for r in rows],
            "message": (
                "an active memory already exists for this (scope, topic_key); "
                "pass supersedes_id to atomically replace it"
            ),
        }
    return None


def save_memory(
    cfg: RemoteConfig,
    scope: str,
    kind: str,
    topic_key: str,
    summary: str,
    rationale: str = "",
    source_run_id: str = "",
    status: str = "proposed",
    supersedes_id: str = "",
) -> dict[str, Any]:
    """Insert a memory as proposed (default) or active; never silently overwrites active."""
    clean_kind = _validate_kind(kind)
    clean_topic = _normalize_topic_key(topic_key)
    clean_summary = _validate_text(summary, field="summary", max_len=800, required=True)
    clean_rationale = _validate_text(rationale, field="rationale", max_len=1200)
    clean_status = (status or "").strip().lower()
    if clean_status not in ("proposed", "active"):
        raise ValidationError("status must be 'proposed' or 'active'")
    clean_supersedes = (supersedes_id or "").strip()
    if clean_status == "proposed" and clean_supersedes:
        raise ValidationError("supersedes_id is not allowed when status is 'proposed'")
    if clean_supersedes:
        _validate_memory_id(clean_supersedes)
    clean_source = (source_run_id or "").strip()
    if clean_source:
        clean_source = validate_run_id(clean_source)
    normalized_scope = normalize_scope(cfg, scope)

    memory_id = _new_id()
    now = _now()
    conn = _connect(cfg)
    try:
        conn.execute("BEGIN IMMEDIATE")
        if clean_status == "active":
            conflict = _activate_with_optional_supersede(
                conn,
                new_id=memory_id,
                scope=normalized_scope,
                topic_key=clean_topic,
                supersedes_id=clean_supersedes,
                now=now,
            )
            if conflict is not None:
                _rollback(conn)
                return conflict
        conn.execute(
            "INSERT INTO memories (id, scope, kind, topic_key, summary, rationale, status, "
            "status_reason, superseded_by, source_run_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, '', NULL, ?, ?, ?)",
            (
                memory_id,
                normalized_scope,
                clean_kind,
                clean_topic,
                clean_summary,
                clean_rationale,
                clean_status,
                clean_source,
                now,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
        conn.execute("COMMIT")
    except sqlite3.IntegrityError:
        _rollback(conn)
        return _conflict(conn, normalized_scope, clean_topic, "active memory conflict for this (scope, topic_key)")
    except BaseException:
        _rollback(conn)
        raise
    finally:
        conn.close()
    result = _row_to_dict(row)
    result["ok"] = True
    return result


def recall_memories(
    cfg: RemoteConfig,
    cwd: str = "",
    query: str = "",
    kinds: str = "",
    include_proposed: bool = False,
    offset: int = 0,
    limit: int = 20,
) -> dict[str, Any]:
    """Recall active (and optionally proposed) memories for global + normalized cwd scopes."""
    try:
        safe_offset = max(0, int(offset))
    except (TypeError, ValueError) as exc:
        raise ValidationError("offset must be an integer") from exc
    try:
        safe_limit = max(1, min(int(limit), 50))
    except (TypeError, ValueError) as exc:
        raise ValidationError("limit must be an integer") from exc

    kind_filter: list[str] = []
    if (kinds or "").strip():
        for part in kinds.split(","):
            clean = part.strip().lower()
            if not clean:
                continue
            if clean not in KINDS:
                raise ValidationError(f"kind must be one of: {', '.join(KINDS)}")
            if clean not in kind_filter:
                kind_filter.append(clean)

    scopes = _scopes_for_cwd(cfg, cwd)
    clauses: list[str] = [f"scope IN ({', '.join('?' for _ in scopes)})"]
    params: list[Any] = list(scopes)
    if kind_filter:
        clauses.append(f"kind IN ({', '.join('?' for _ in kind_filter)})")
        params.extend(kind_filter)
    for term in (query or "").strip().split():
        pattern = f"%{_escape_like(term)}%"
        clauses.append(
            "(topic_key LIKE ? ESCAPE '\\' OR summary LIKE ? ESCAPE '\\' OR rationale LIKE ? ESCAPE '\\')"
        )
        params.extend([pattern, pattern, pattern])
    where = " AND ".join(clauses)
    status_clause = "status IN ('active', 'proposed')" if include_proposed else "status = 'active'"

    conn = _connect(cfg)
    try:
        total_row = conn.execute(
            f"SELECT COUNT(*) AS n FROM memories WHERE {where} AND {status_clause}", params
        ).fetchone()
        total = int(total_row["n"])
        rows = conn.execute(
            f"SELECT * FROM memories WHERE {where} AND {status_clause} "
            "ORDER BY CASE kind WHEN 'constraint' THEN 0 WHEN 'decision' THEN 1 "
            "WHEN 'preference' THEN 2 WHEN 'rejected' THEN 3 ELSE 4 END, "
            "updated_at DESC, rowid DESC LIMIT ? OFFSET ?",
            params + [safe_limit, safe_offset],
        ).fetchall()
        matches = [_row_to_dict(r) for r in rows]

        overrides: list[dict[str, str]] = []
        if len(scopes) > 1:
            ph = ", ".join("?" for _ in scopes)
            active_rows = conn.execute(
                f"SELECT id, scope, topic_key FROM memories "
                f"WHERE scope IN ({ph}) AND status = 'active' "
                f"AND topic_key IN (SELECT DISTINCT topic_key FROM memories WHERE {where} AND {status_clause})",
                scopes + params,
            ).fetchall()
            by_topic: dict[str, dict[str, str]] = {}
            for r in active_rows:
                by_topic.setdefault(r["topic_key"], {})[r["scope"]] = r["id"]
            for topic in sorted(by_topic):
                entry = by_topic[topic]
                repo_ids = {s: i for s, i in entry.items() if s != "global"}
                if "global" in entry and repo_ids:
                    for repo_scope in sorted(repo_ids):
                        overrides.append(
                            {"topic_key": topic, "repo_id": repo_ids[repo_scope], "global_id": entry["global"]}
                        )
    finally:
        conn.close()

    return {
        "ok": True,
        "matches": matches,
        "total": total,
        "offset": safe_offset,
        "limit": safe_limit,
        "has_more": (safe_offset + len(matches)) < total,
        "scopes_queried": scopes,
        "overrides": overrides,
        "note": "本次检索无命中，不代表不存在相关历史规则" if total == 0 else "",
    }


def manage_memory(
    cfg: RemoteConfig,
    action: str,
    memory_id: str = "",
    supersedes_id: str = "",
    reason: str = "",
    cwd: str = "",
) -> dict[str, Any]:
    """Approve / forget / list_proposed / export memories."""
    clean_action = (action or "").strip().lower()
    if clean_action not in ("approve", "forget", "list_proposed", "export"):
        raise ValidationError("action must be one of: approve, forget, list_proposed, export")
    clean_reason = _validate_text(reason, field="reason", max_len=400)
    clean_supersedes = (supersedes_id or "").strip()
    if clean_supersedes:
        _validate_memory_id(clean_supersedes)

    if clean_action in ("list_proposed", "export"):
        scopes = _scopes_for_cwd(cfg, cwd) if (cwd or "").strip() else None
        conn = _connect(cfg)
        try:
            if clean_action == "list_proposed":
                if scopes is None:
                    total = int(conn.execute("SELECT COUNT(*) AS n FROM memories WHERE status = 'proposed'").fetchone()["n"])
                    rows = conn.execute(
                        "SELECT * FROM memories WHERE status = 'proposed' "
                        "ORDER BY updated_at DESC, rowid DESC LIMIT 100"
                    ).fetchall()
                else:
                    ph = ", ".join("?" for _ in scopes)
                    total = int(
                        conn.execute(
                            f"SELECT COUNT(*) AS n FROM memories WHERE status = 'proposed' AND scope IN ({ph})",
                            scopes,
                        ).fetchone()["n"]
                    )
                    rows = conn.execute(
                        f"SELECT * FROM memories WHERE status = 'proposed' AND scope IN ({ph}) "
                        "ORDER BY updated_at DESC, rowid DESC LIMIT 100",
                        scopes,
                    ).fetchall()
                items = [_row_to_dict(r) for r in rows]
                return {
                    "ok": True,
                    "action": "list_proposed",
                    "items": items,
                    "matches": items,
                    "total": total,
                    "limit": 100,
                    "offset": 0,
                    "has_more": total > len(items),
                }
            # export
            if scopes is None:
                rows = conn.execute(
                    "SELECT * FROM memories WHERE status = 'active' ORDER BY scope, topic_key"
                ).fetchall()
            else:
                ph = ", ".join("?" for _ in scopes)
                rows = conn.execute(
                    f"SELECT * FROM memories WHERE status = 'active' AND scope IN ({ph}) ORDER BY scope, topic_key",
                    scopes,
                ).fetchall()
            items = [_row_to_dict(r) for r in rows]
        finally:
            conn.close()
        lines = ["# Memories", ""]
        if not items:
            lines.append("(no active memories)")
        current_scope: str | None = None
        for item in items:
            if item["scope"] != current_scope:
                current_scope = item["scope"]
                lines.extend([f"## {current_scope}", ""])
            lines.append(
                f"- [{item['kind']}] {item['topic_key']} ({item['id']}): {item['summary']}"
            )
            if item["rationale"]:
                lines.append(f"  - rationale: {item['rationale']}")
        markdown = "\n".join(lines) + "\n"
        truncated = len(markdown) > 16000
        if truncated:
            markdown = markdown[:16000]
        return {
            "ok": True,
            "action": "export",
            "markdown": markdown,
            "content": markdown,
            "truncated": truncated,
            "total": len(items),
        }

    clean_id = _validate_memory_id(memory_id)
    now = _now()
    conn = _connect(cfg)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM memories WHERE id = ?", (clean_id,)).fetchone()
        if row is None:
            raise ValidationError(f"memory_id not found: '{memory_id}'")
        if clean_action == "forget":
            if row["status"] == "deleted":
                result = _row_to_dict(row)
                conn.execute("COMMIT")
                result["ok"] = True
                result["idempotent"] = True
                return result
            conn.execute(
                "UPDATE memories SET status = 'deleted', status_reason = ?, updated_at = ? WHERE id = ?",
                (clean_reason, now, clean_id),
            )
            updated = conn.execute("SELECT * FROM memories WHERE id = ?", (clean_id,)).fetchone()
            conn.execute("COMMIT")
            result = _row_to_dict(updated)
            result["ok"] = True
            return result

        # approve
        if row["status"] == "active":
            result = _row_to_dict(row)
            conn.execute("COMMIT")
            result["ok"] = True
            result["idempotent"] = True
            return result
        if row["status"] != "proposed":
            raise ValidationError(f"cannot approve memory in status '{row['status']}'")
        conflict = _activate_with_optional_supersede(
            conn,
            new_id=clean_id,
            scope=row["scope"],
            topic_key=row["topic_key"],
            supersedes_id=clean_supersedes,
            now=now,
            reason=clean_reason,
        )
        if conflict is not None:
            _rollback(conn)
            return conflict
        new_status_reason = clean_reason if clean_reason else row["status_reason"]
        conn.execute(
            "UPDATE memories SET status = 'active', status_reason = ?, updated_at = ? WHERE id = ?",
            (new_status_reason, now, clean_id),
        )
        updated = conn.execute("SELECT * FROM memories WHERE id = ?", (clean_id,)).fetchone()
        conn.execute("COMMIT")
    except sqlite3.IntegrityError:
        _rollback(conn)
        # Re-read scope/topic for the conflict payload.
        target = conn.execute("SELECT scope, topic_key FROM memories WHERE id = ?", (clean_id,)).fetchone()
        if target is None:
            raise
        return _conflict(conn, target["scope"], target["topic_key"], "active memory conflict for this (scope, topic_key)")
    except BaseException:
        _rollback(conn)
        raise
    finally:
        conn.close()
    result = _row_to_dict(updated)
    result["ok"] = True
    return result


def purge_memory(cfg: RemoteConfig, memory_id: str) -> bool:
    """Physically delete one memory (local CLI only); clears dangling superseded_by refs."""
    clean_id = _validate_memory_id(memory_id)
    conn = _connect(cfg)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE memories SET superseded_by = NULL WHERE superseded_by = ?", (clean_id,))
        cur = conn.execute("DELETE FROM memories WHERE id = ?", (clean_id,))
        deleted = cur.rowcount > 0
        conn.execute("COMMIT")
        return deleted
    except BaseException:
        _rollback(conn)
        raise
    finally:
        conn.close()
