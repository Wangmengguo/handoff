"""Async task execution, status polling, git diff inspection, and workflow state."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
import time
from typing import Any

import cli
from cli.core import find_run, get_db, open_private_text, task_paths
from .config import (
    RemoteConfig,
    ValidationError,
    validate_backend,
    validate_cwd,
    validate_rel_path,
    validate_run_id,
    validate_slug,
)
from .notify import enqueue_notify

_MAX_WAIT_SECONDS = 10
_MAX_DIFF_CHARS = 16_000
_MAX_RESULT_CHARS = 12_000
_PENDING_STATUSES = ("", "running", "pending")


def _handoff_bin() -> str:
    found = shutil.which("handoff")
    if not found:
        raise RuntimeError("`handoff` executable not found on PATH")
    return found


def _remote_meta_path(run_id: str) -> str:
    prompt_path, _, _ = task_paths(run_id)
    return prompt_path[: -len(".prompt.md")] + ".remote.json"


def _write_remote_meta(run_id: str, meta: dict[str, Any]) -> None:
    with open_private_text(_remote_meta_path(run_id), "w") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)


def _read_remote_meta(run_id: str) -> dict[str, Any]:
    path = _remote_meta_path(run_id)
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f) or {}
    except (OSError, json.JSONDecodeError):
        return {}


def _run_git(cwd: str, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", cwd, *args],
        capture_output=True,
        text=True,
        timeout=15,
    )


def list_workspaces(cfg: RemoteConfig) -> dict[str, Any]:
    """List whitelisted workspaces with git branch/status and allowed backends."""
    workspaces: list[dict[str, Any]] = []
    for raw_cwd in cfg.allowed_cwds:
        exists = os.path.isdir(raw_cwd)
        entry: dict[str, Any] = {"cwd": raw_cwd, "exists": exists}
        if exists:
            branch_res = _run_git(raw_cwd, ["branch", "--show-current"])
            status_res = _run_git(raw_cwd, ["status", "-s"])
            if branch_res.returncode == 0:
                entry["git_branch"] = branch_res.stdout.strip() or "(detached)"
                lines = [ln for ln in status_res.stdout.splitlines() if ln.strip()]
                entry["dirty_files"] = len(lines)
                entry["status_short"] = "\n".join(lines[:30])
            else:
                entry["git_repo"] = False
        workspaces.append(entry)
    return {
        "workspaces": workspaces,
        "allowed_backends": list(cfg.allowed_backends),
        "rex_enabled": bool(cfg.use_rex and shutil.which("rex")),
        "rex_session": cfg.rex_session,
    }


def _allocate_prompt(backend: str, slug: str, prompt: str) -> tuple[str, str]:
    """Allocate a canonical run_id + .prompt.md via `handoff new --write`."""
    if not prompt or not prompt.strip():
        raise ValidationError("prompt must be non-empty")
    res = subprocess.run(
        [_handoff_bin(), "new", "--backend", backend, "--slug", slug, "--write"],
        input=prompt,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or res.stdout.strip() or "handoff new failed")
    prompt_path = res.stdout.strip().splitlines()[-1].strip()
    basename = os.path.basename(prompt_path)
    if not basename.endswith(".prompt.md"):
        raise RuntimeError(f"unexpected handoff new output: {prompt_path}")
    return basename[: -len(".prompt.md")], prompt_path


def _ensure_rex_session(rex_bin: str, session_label: str, cwd: str) -> None:
    ls_res = subprocess.run(
        [rex_bin, "session", "ls", "--json"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if ls_res.returncode == 0 and ls_res.stdout.strip():
        try:
            data = json.loads(ls_res.stdout)
            sessions = data if isinstance(data, list) else data.get("sessions", [])
            for item in sessions:
                if isinstance(item, dict) and item.get("label") == session_label:
                    return
        except json.JSONDecodeError:
            pass
    create_res = subprocess.run(
        [rex_bin, "new", session_label, "--cwd", cwd, "--json"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if create_res.returncode != 0 and "already exists" not in create_res.stderr.lower():
        raise RuntimeError(
            create_res.stderr.strip() or create_res.stdout.strip() or "failed to create rex session"
        )


def _maybe_enqueue_notify(
    cfg: RemoteConfig, run_id: str, backend: str, cwd: str, cmd: list[str] | None = None
) -> None:
    if not cfg.notify_enabled:
        return
    resolved_backend = backend or ""
    if not resolved_backend and cmd and "--backend" in cmd:
        try:
            resolved_backend = str(cmd[cmd.index("--backend") + 1])
        except (IndexError, ValueError):
            resolved_backend = ""
    tasks_dir = os.path.dirname(_remote_meta_path(run_id))
    try:
        enqueue_notify(cfg, run_id, resolved_backend, cwd, tasks_dir=tasks_dir)
    except Exception:
        pass


def _launch_async(
    cfg: RemoteConfig, run_id: str, cwd: str, cmd: list[str], backend: str = ""
) -> dict[str, Any]:
    """Launch a handoff command asynchronously via Rex (preferred) or detached Popen."""
    rex_bin = shutil.which("rex") if cfg.use_rex else None
    if rex_bin:
        _ensure_rex_session(rex_bin, cfg.rex_session, cwd)
        rex_cmd = [
            rex_bin,
            "run",
            "-s",
            cfg.rex_session,
            "-c",
            cwd,
            "--keep-open",
            "--focus=false",
            "--label",
            run_id,
            "--json",
            "--",
            *cmd,
        ]
        res = subprocess.run(rex_cmd, capture_output=True, text=True, timeout=15)
        if res.returncode != 0:
            raise RuntimeError(res.stderr.strip() or res.stdout.strip() or "rex run failed")
        block_id = ""
        try:
            payload = json.loads(res.stdout)
            block_id = str(payload.get("block_id") or payload.get("id") or "")
        except json.JSONDecodeError:
            pass
        meta = {
            "runner": "rex",
            "rex_session": cfg.rex_session,
            "rex_label": run_id,
            "rex_block_id": block_id,
        }
        _write_remote_meta(run_id, meta)
        _maybe_enqueue_notify(cfg, run_id, backend, cwd, cmd)
        return meta

    _, out_path, _ = task_paths(run_id)
    launch_log = out_path[: -len(".out.txt")] + ".launch.log"
    with open_private_text(launch_log, "w") as lf:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=lf,
            stderr=lf,
            start_new_session=True,
        )
    meta = {"runner": "detached", "pid": proc.pid, "launch_log": launch_log}
    _write_remote_meta(run_id, meta)
    _maybe_enqueue_notify(cfg, run_id, backend, cwd, cmd)
    return meta


def dispatch_run(
    cfg: RemoteConfig,
    backend: str,
    cwd: str,
    prompt: str,
    slug: str = "remote",
    pro: bool = False,
) -> dict[str, Any]:
    """Pre-allocate a handoff run and launch it asynchronously."""
    clean_backend = validate_backend(backend, cfg.allowed_backends)
    clean_cwd = validate_cwd(cwd, cfg.allowed_cwds)
    clean_slug = validate_slug(slug)

    run_id, prompt_path = _allocate_prompt(clean_backend, clean_slug, prompt)
    cmd = [_handoff_bin(), "run", "--backend", clean_backend, "--cwd", clean_cwd]
    if pro:
        cmd.append("--pro")
    cmd.append(prompt_path)

    meta = _launch_async(cfg, run_id, clean_cwd, cmd, backend=clean_backend)
    return {
        "run_id": run_id,
        "status": "dispatched",
        "backend": clean_backend,
        "cwd": clean_cwd,
        **meta,
    }


def dispatch_resume(
    cfg: RemoteConfig,
    first_run_id: str,
    prompt: str,
    slug: str = "resume",
    pro: bool = False,
) -> dict[str, Any]:
    """Resume an existing handoff session asynchronously."""
    clean_parent = validate_run_id(first_run_id)
    clean_slug = validate_slug(slug)

    conn = get_db()
    try:
        row = find_run(conn, clean_parent)
    finally:
        conn.close()
    if not row:
        raise ValidationError(f"parent run_id not found: {clean_parent}")

    parent_backend = str(row["backend"] or "")
    parent_cwd = str(row["cwd"] or "")
    clean_backend = validate_backend(parent_backend, cfg.allowed_backends)
    clean_cwd = validate_cwd(parent_cwd, cfg.allowed_cwds)

    run_id, prompt_path = _allocate_prompt(clean_backend, clean_slug, prompt)
    cmd = [_handoff_bin(), "resume", clean_parent]
    if pro:
        cmd.append("--pro")
    cmd.append(prompt_path)

    meta = _launch_async(cfg, run_id, clean_cwd, cmd, backend=clean_backend)
    return {
        "run_id": run_id,
        "parent_run_id": clean_parent,
        "session_id": row["session_id"] or "",
        "status": "dispatched",
        "backend": clean_backend,
        "cwd": clean_cwd,
        **meta,
    }


def _tail_progress(out_path: str) -> str:
    if not os.path.isfile(out_path):
        return ""
    try:
        with open(out_path, encoding="utf-8", errors="replace") as f:
            lines = [ln.strip() for ln in f.readlines() if ln.strip()]
        return lines[-1][:300] if lines else ""
    except OSError:
        return ""


def _read_db_row(run_id: str) -> dict[str, Any] | None:
    conn = get_db()
    try:
        row = find_run(conn, run_id)
        if not row:
            return None
        return dict(row)
    finally:
        conn.close()


def _clamp_wait(wait_seconds: int) -> int:
    """Clamp a requested wait to [0, _MAX_WAIT_SECONDS]."""
    return max(0, min(int(wait_seconds or 0), _MAX_WAIT_SECONDS))


def _is_terminal(row: dict[str, Any] | None) -> bool:
    return bool(row) and str(row.get("status") or "").lower() not in _PENDING_STATUSES


def _status_result(clean_id: str, row: dict[str, Any] | None) -> dict[str, Any]:
    """Shape a status payload from a (possibly missing) handoff.db row."""
    _, out_path, result_path = task_paths(clean_id)
    if not row:
        return {
            "run_id": clean_id,
            "status": "starting",
            "result_ready": os.path.isfile(result_path),
            "tail_progress": _tail_progress(out_path),
        }
    return {
        "run_id": clean_id,
        "status": str(row.get("status") or "unknown"),
        "backend": row.get("backend") or "",
        "cwd": row.get("cwd") or "",
        "session_id": row.get("session_id") or "",
        "created_at": row.get("created_at") or "",
        "result_ready": os.path.isfile(result_path),
        "tail_progress": _tail_progress(out_path),
    }


def poll_status(run_id: str, wait_seconds: int = 0) -> dict[str, Any]:
    """Query run status from handoff.db, optionally waiting up to _MAX_WAIT_SECONDS."""
    clean_id = validate_run_id(run_id)
    deadline = time.monotonic() + _clamp_wait(wait_seconds)

    row = _read_db_row(clean_id)
    while time.monotonic() < deadline and not _is_terminal(row):
        time.sleep(min(1.0, max(0.1, deadline - time.monotonic())))
        row = _read_db_row(clean_id)

    return _status_result(clean_id, row)


async def poll_status_async(run_id: str, wait_seconds: int = 0) -> dict[str, Any]:
    """Async twin of poll_status: sleeps via asyncio and queries the DB off-loop."""
    clean_id = validate_run_id(run_id)
    deadline = time.monotonic() + _clamp_wait(wait_seconds)

    row = await asyncio.to_thread(_read_db_row, clean_id)
    while time.monotonic() < deadline and not _is_terminal(row):
        await asyncio.sleep(min(1.0, max(0.1, deadline - time.monotonic())))
        row = await asyncio.to_thread(_read_db_row, clean_id)

    return _status_result(clean_id, row)


def read_result(
    run_id: str, offset: int = 0, limit: int = _MAX_RESULT_CHARS
) -> dict[str, Any]:
    """Read .result.md (paginated) or error tail from .out.txt on failure."""
    clean_id = validate_run_id(run_id)
    safe_offset = max(0, int(offset or 0))
    safe_limit = max(256, min(int(limit or _MAX_RESULT_CHARS), 50_000))

    row = _read_db_row(clean_id)
    status = str((row or {}).get("status") or "unknown")
    _, out_path, result_path = task_paths(clean_id)

    if os.path.isfile(result_path):
        with open(result_path, encoding="utf-8", errors="replace") as f:
            full_text = f.read()
        slice_text = full_text[safe_offset : safe_offset + safe_limit]
        return {
            "run_id": clean_id,
            "status": status,
            "source": "result.md",
            "total_chars": len(full_text),
            "offset": safe_offset,
            "truncated": (safe_offset + len(slice_text)) < len(full_text),
            "content": slice_text,
        }

    error_tail = ""
    if os.path.isfile(out_path):
        with open(out_path, encoding="utf-8", errors="replace") as f:
            tail_lines = f.readlines()[-40:]
        error_tail = "".join(tail_lines)
    else:
        meta = _read_remote_meta(clean_id)
        launch_log = str(meta.get("launch_log") or "")
        if launch_log and os.path.isfile(launch_log):
            with open(launch_log, encoding="utf-8", errors="replace") as f:
                error_tail = "".join(f.readlines()[-40:])

    return {
        "run_id": clean_id,
        "status": status,
        "source": "out_tail" if error_tail else "missing",
        "total_chars": len(error_tail),
        "offset": 0,
        "truncated": False,
        "content": error_tail,
    }


def read_git_diff(
    cfg: RemoteConfig,
    cwd: str,
    rel_path: str | None = None,
    stat_only: bool = False,
    offset: int = 0,
    limit: int = _MAX_DIFF_CHARS,
) -> dict[str, Any]:
    """Read-only git status and diff inside an allowed workspace."""
    clean_cwd = validate_cwd(cwd, cfg.allowed_cwds)
    clean_rel = validate_rel_path(clean_cwd, rel_path)
    safe_offset = max(0, int(offset or 0))
    safe_limit = max(256, min(int(limit or _MAX_DIFF_CHARS), 50_000))

    branch = _run_git(clean_cwd, ["branch", "--show-current"]).stdout.strip()
    status_short = _run_git(clean_cwd, ["status", "-s"]).stdout

    diff_args = ["diff"]
    if stat_only:
        diff_args.append("--stat")
    if clean_rel:
        diff_args.extend(["--", clean_rel])

    diff_res = _run_git(clean_cwd, diff_args)
    full_diff = diff_res.stdout
    slice_diff = full_diff[safe_offset : safe_offset + safe_limit]
    return {
        "cwd": clean_cwd,
        "branch": branch or "(detached)",
        "status_short": status_short,
        "total_chars": len(full_diff),
        "offset": safe_offset,
        "truncated": (safe_offset + len(slice_diff)) < len(full_diff),
        "diff": slice_diff,
    }


def abort_run(cfg: RemoteConfig, run_id: str) -> dict[str, Any]:
    """Abort an in-flight remote handoff run via Rex block close or SIGTERM."""
    clean_id = validate_run_id(run_id)
    meta = _read_remote_meta(clean_id)
    action = "none"

    if meta.get("runner") == "rex":
        rex_bin = shutil.which("rex")
        if rex_bin:
            target = str(meta.get("rex_block_id") or meta.get("rex_label") or clean_id)
            res = subprocess.run(
                [rex_bin, "block", "close", "-s", str(meta.get("rex_session") or cfg.rex_session), target],
                capture_output=True,
                text=True,
                timeout=10,
            )
            action = "rex_block_closed" if res.returncode == 0 else f"rex_close_err:{res.stderr.strip()}"
    elif meta.get("pid"):
        pid = int(meta["pid"])
        try:
            os.killpg(pid, signal.SIGTERM)
            action = "sigterm_sent"
        except ProcessLookupError:
            action = "already_exited"

    return {"run_id": clean_id, "action": action}


def workflow_state(
    cfg: RemoteConfig,
    cwd: str,
    action: str,
    patch: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read or update <cwd>/.handoff-remote/state.json for multi-task loops."""
    clean_cwd = validate_cwd(cwd, cfg.allowed_cwds)
    state_path = os.path.join(clean_cwd, ".handoff-remote", "state.json")

    if action == "read":
        if not os.path.isfile(state_path):
            return {"cwd": clean_cwd, "exists": False, "state": {}}
        with open(state_path, encoding="utf-8") as f:
            return {"cwd": clean_cwd, "exists": True, "state": json.load(f) or {}}

    if action == "reset":
        if os.path.isfile(state_path):
            os.remove(state_path)
        return {"cwd": clean_cwd, "exists": False, "state": {}}

    if action == "update":
        current: dict[str, Any] = {}
        if os.path.isfile(state_path):
            with open(state_path, encoding="utf-8") as f:
                current = json.load(f) or {}
        if patch:
            current.update(patch)
        current["updated_at"] = int(time.time())
        with open_private_text(state_path, "w") as f:
            json.dump(current, f, ensure_ascii=False, indent=2)
        return {"cwd": clean_cwd, "exists": True, "state": current}

    raise ValidationError(f"unknown workflow_state action: {action}")


def read_skill_guide() -> dict[str, Any]:
    """Read cli/skills/handoff-remote/SKILL.md and return its body text."""
    skill_path = os.path.join(
        os.path.dirname(os.path.abspath(cli.__file__)),
        "skills",
        "handoff-remote",
        "SKILL.md",
    )
    if not os.path.isfile(skill_path):
        raise FileNotFoundError(f"handoff-remote skill file not found: {skill_path}")
    with open(skill_path, encoding="utf-8") as f:
        raw = f.read()

    body = raw
    if raw.startswith("---"):
        parts = raw.split("---", 2)
        if len(parts) == 3:
            body = parts[2].lstrip("\r\n")

    return {
        "skill_name": "handoff-remote",
        "source": skill_path,
        "guide": body,
    }
