"""Unified artifact manifest index (SQLite, zero extra dependencies) for handoff-remote."""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from typing import Any, Iterable

from cli.core import ensure_private_dir

from .config import RemoteConfig

_SCHEMA = """
CREATE TABLE IF NOT EXISTS artifact_manifest (
  name TEXT PRIMARY KEY,
  size_bytes INTEGER NOT NULL,
  mime TEXT NOT NULL DEFAULT '',
  sha256 TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  purpose TEXT NOT NULL DEFAULT '',
  prompt_summary TEXT NOT NULL DEFAULT '',
  goal_id TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT '',
  tags TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_artifact_manifest_created_at
  ON artifact_manifest(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_artifact_manifest_goal_id
  ON artifact_manifest(goal_id);
"""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _db_path(cfg: RemoteConfig) -> str:
    return os.path.expanduser(cfg.artifact_manifest_db_path)


def _rollback(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        conn.execute("ROLLBACK")


def _connect(cfg: RemoteConfig) -> sqlite3.Connection:
    db_path = _db_path(cfg)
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


def upsert_artifact(
    cfg: RemoteConfig,
    *,
    name: str,
    size_bytes: int,
    mime: str = "",
    sha256: str = "",
    created_at: str = "",
    purpose: str = "",
    prompt_summary: str = "",
    goal_id: str = "",
    source: str = "",
    tags: str = "",
) -> dict[str, Any]:
    """Insert or replace one manifest row keyed by the exact artifact filename."""
    clean_name = _text(name)
    if not clean_name:
        raise ValueError("name is required")
    now = _text(created_at) or _now()
    values = (
        clean_name,
        int(size_bytes),
        _text(mime),
        _text(sha256),
        now,
        _text(purpose),
        _text(prompt_summary),
        _text(goal_id),
        _text(source),
        _text(tags),
    )
    conn = _connect(cfg)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO artifact_manifest "
            "(name, size_bytes, mime, sha256, created_at, purpose, prompt_summary, "
            "goal_id, source, tags) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(name) DO UPDATE SET "
            "size_bytes = excluded.size_bytes, mime = excluded.mime, "
            "sha256 = excluded.sha256, created_at = excluded.created_at, "
            "purpose = excluded.purpose, prompt_summary = excluded.prompt_summary, "
            "goal_id = excluded.goal_id, source = excluded.source, tags = excluded.tags",
            values,
        )
        row = conn.execute(
            "SELECT * FROM artifact_manifest WHERE name = ?", (clean_name,)
        ).fetchone()
        conn.execute("COMMIT")
    except BaseException:
        _rollback(conn)
        raise
    finally:
        conn.close()
    return _row_to_dict(row)


def get_manifest_map(
    cfg: RemoteConfig, names: Iterable[str] | None = None
) -> dict[str, dict[str, Any]]:
    """Return manifest rows keyed by name; optionally restricted to `names`."""
    if names is not None:
        unique = [n for n in dict.fromkeys(_text(n) for n in names) if n]
        if not unique:
            return {}
    else:
        unique = None
    if not os.path.isfile(_db_path(cfg)):
        return {}
    conn = _connect(cfg)
    try:
        if unique is None:
            rows = conn.execute("SELECT * FROM artifact_manifest").fetchall()
        else:
            rows = []
            for offset in range(0, len(unique), 400):
                chunk = unique[offset : offset + 400]
                placeholders = ", ".join("?" for _ in chunk)
                rows.extend(
                    conn.execute(
                        f"SELECT * FROM artifact_manifest WHERE name IN ({placeholders})",
                        chunk,
                    ).fetchall()
                )
    finally:
        conn.close()
    return {row["name"]: _row_to_dict(row) for row in rows}


def delete_artifacts(cfg: RemoteConfig, names: Iterable[str]) -> int:
    """Delete manifest rows for the given artifact names; returns deleted row count."""
    unique = [n for n in dict.fromkeys(_text(n) for n in names) if n]
    if not unique or not os.path.isfile(_db_path(cfg)):
        return 0
    deleted = 0
    conn = _connect(cfg)
    try:
        conn.execute("BEGIN IMMEDIATE")
        for offset in range(0, len(unique), 400):
            chunk = unique[offset : offset + 400]
            placeholders = ", ".join("?" for _ in chunk)
            cur = conn.execute(
                f"DELETE FROM artifact_manifest WHERE name IN ({placeholders})",
                chunk,
            )
            deleted += cur.rowcount
        conn.execute("COMMIT")
    except BaseException:
        _rollback(conn)
        raise
    finally:
        conn.close()
    return deleted
