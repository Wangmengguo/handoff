"""One-time ticket file bridge (`PUT` upload / `GET` download) inside artifacts_dir."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import logging
import mimetypes
import os
import re
import secrets
import shlex
import stat
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

from starlette.responses import JSONResponse, StreamingResponse

from cli.core import ensure_private_dir
from .artifact_manifest import delete_artifacts, get_manifest_map, upsert_artifact
from .config import RemoteConfig, ValidationError

_MAX_TICKETS = 128
_MIN_TTL = 30
_MAX_TTL = 900
_TOKEN_LOG_RE = re.compile(r"/artifacts/t/[^\s\"'/\\]+")


def _clamp_ttl(ttl_seconds: int | None) -> int:
    try:
        ttl = int(ttl_seconds or 300)
    except (TypeError, ValueError):
        ttl = 300
    return max(_MIN_TTL, min(_MAX_TTL, ttl))


def sanitize_filename(name: str) -> str:
    """Return a confined, traversal-free filename (fallback `artifact.bin`)."""
    if not name or "\x00" in name:
        return "artifact.bin"
    unified = str(name).replace("\\", "/")
    base = os.path.basename(unified.rstrip("/"))
    if base in ("", ".", ".."):
        return "artifact.bin"
    cleaned_chars: list[str] = []
    for ch in base:
        if ch.isalnum() or ch in "._-":
            cleaned_chars.append(ch)
        else:
            cleaned_chars.append("_")
    cleaned = "".join(cleaned_chars)[:120]
    if not cleaned.strip("."):
        return "artifact.bin"
    return cleaned


def _meta_text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


@dataclass
class Ticket:
    direction: str
    filename: str
    expires_at: float
    consumed: bool = False
    purpose: str = ""
    prompt_summary: str = ""
    goal_id: str = ""
    source: str = ""
    tags: str = ""


class TicketStore:
    """In-memory one-time ticket table keyed by sha256(token)."""

    def __init__(self) -> None:
        self._tickets: dict[str, Ticket] = {}
        # Public aliases: tests / callers may grab the upload semaphore.
        self._lock = threading.Lock()
        self.semaphore = threading.Semaphore(2)
        self._semaphore = self.semaphore
        self.upload_semaphore = self.semaphore
        self.lock = self._lock

    def __len__(self) -> int:
        with self._lock:
            return len(self._tickets)

    @property
    def tickets(self) -> dict[str, Ticket]:
        return self._tickets

    def _cleanup_expired_locked(self, now: float) -> None:
        expired = [k for k, t in self._tickets.items() if t.expires_at <= now]
        for key in expired:
            del self._tickets[key]

    def cleanup_expired(self) -> None:
        with self._lock:
            self._cleanup_expired_locked(time.time())

    def issue(
        self,
        direction: str,
        filename: str,
        ttl_seconds: int = 300,
        *,
        purpose: str = "",
        prompt_summary: str = "",
        goal_id: str = "",
        source: str = "",
        tags: str = "",
    ) -> tuple[str, int]:
        """Mint a ticket; returns (raw_token, clamped_ttl)."""
        ttl = _clamp_ttl(ttl_seconds)
        token = secrets.token_urlsafe(32)
        key = hashlib.sha256(token.encode("utf-8")).hexdigest()
        now = time.time()
        with self._lock:
            self._cleanup_expired_locked(now)
            while len(self._tickets) >= _MAX_TICKETS:
                oldest = next(iter(self._tickets))
                del self._tickets[oldest]
            self._tickets[key] = Ticket(
                direction=direction,
                filename=filename,
                expires_at=now + ttl,
                purpose=_meta_text(purpose),
                prompt_summary=_meta_text(prompt_summary),
                goal_id=_meta_text(goal_id),
                source=_meta_text(source),
                tags=_meta_text(tags),
            )
        return token, ttl

    # Backwards/either-name alias used by some callers.
    create = issue

    def consume(
        self, token: str, method: str
    ) -> tuple[Ticket | None, int, str]:
        """Atomically validate + consume. Returns (ticket, status, error)."""
        if not token:
            return None, 404, "not_found"
        method_upper = (method or "").upper()
        key = hashlib.sha256(token.encode("utf-8")).hexdigest()
        now = time.time()
        with self._lock:
            self._cleanup_expired_locked(now)
            ticket = self._tickets.get(key)
            if ticket is None:
                return None, 404, "not_found"
            expected = "PUT" if ticket.direction == "upload" else "GET"
            if method_upper != expected:
                return None, 405, "method_not_allowed"
            if ticket.consumed:
                return None, 410, "gone"
            ticket.consumed = True
            return ticket, 200, ""


def _error_response(status: int, error: str):
    return JSONResponse({"ok": False, "error": error}, status_code=status)


def _mime_for(name: str) -> str:
    mime, _ = mimetypes.guess_type(name)
    return mime or "application/octet-stream"


def _open_regular_file_in_dir(dir_path: str, filename: str) -> tuple[int, os.stat_result]:
    """Open `filename` inside dir_path with O_NOFOLLOW; verify regular file.

    Caller owns returned fd. Raises OSError on missing/symlink/non-file.
    """
    dir_fd = os.open(dir_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        fd = os.open(
            filename,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=dir_fd,
        )
    finally:
        os.close(dir_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "not a regular file")
        return fd, st
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _validate_download_name(cfg: RemoteConfig, name: str) -> str:
    """Confine a download name to an existing regular file in artifacts_dir."""
    if not name or "\x00" in name:
        raise ValidationError("name is required for download ticket")
    base = os.path.basename(str(name).replace("\\", "/").rstrip("/"))
    if base in ("", ".", ".."):
        raise ValidationError("invalid filename for download ticket")
    if not os.path.isdir(cfg.artifacts_dir):
        raise ValidationError("artifacts_dir does not exist")
    try:
        fd, _st = _open_regular_file_in_dir(cfg.artifacts_dir, base)
    except OSError as exc:
        raise ValidationError(f"artifact not found in artifacts_dir: {base}") from exc
    os.close(fd)
    return base


def create_ticket(
    cfg: RemoteConfig,
    store: TicketStore,
    direction: str,
    name: str = "",
    ttl_seconds: int = 300,
    purpose: str = "",
    prompt_summary: str = "",
    goal_id: str = "",
    source: str = "",
    tags: str = "",
) -> dict[str, Any]:
    """Issue a one-time upload/download ticket URL."""
    if not cfg.public_base_url:
        raise ValidationError("public_base_url is required for artifact tickets")
    clean_direction = (direction or "").strip().lower()
    if clean_direction not in {"upload", "download"}:
        raise ValidationError("direction must be 'upload' or 'download'")

    if clean_direction == "download":
        filename = _validate_download_name(cfg, name)
    else:
        filename = sanitize_filename(name) if name else "artifact.bin"

    token, ttl = store.issue(
        clean_direction,
        filename,
        ttl_seconds,
        purpose=purpose,
        prompt_summary=prompt_summary,
        goal_id=goal_id,
        source=source,
        tags=tags,
    )
    url = f"{cfg.public_base_url.rstrip('/')}/artifacts/t/{token}"
    if clean_direction == "upload":
        local_file = name if name and "\x00" not in name else filename
        curl_cmd = f"curl -fsS -T {shlex.quote(local_file)} {shlex.quote(url)}"
    else:
        curl_cmd = f"curl -fsS -o {shlex.quote(filename)} {shlex.quote(url)}"
    return {
        "ok": True,
        "direction": clean_direction,
        "url": url,
        "expires_in": ttl,
        "max_bytes": cfg.artifact_max_bytes,
        "filename": filename,
        "curl_cmd": curl_cmd,
    }


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


async def handle_ticket_http(cfg: RemoteConfig, store: TicketStore, token: str, request):
    """Handle one PUT (upload ticket) or GET (download ticket) request."""
    method = (getattr(request, "method", "") or "").upper()
    semaphore = getattr(store, "semaphore", None) or getattr(store, "upload_semaphore", None)
    acquired = False
    # Uploads are gated before consumption so a 429 does not burn the ticket.
    if method == "PUT" and semaphore is not None:
        acquired = semaphore.acquire(blocking=False)
        if not acquired:
            return _error_response(429, "too_many_requests")
    try:
        ticket, status, error = store.consume(token, method)
        if ticket is None:
            return _error_response(status, error)

        if ticket.direction == "upload":
            return await _handle_upload(cfg, ticket, request)
        return await _handle_download(cfg, ticket, request)
    finally:
        if acquired and semaphore is not None:
            try:
                semaphore.release()
            except ValueError:
                pass


async def _handle_upload(cfg: RemoteConfig, ticket: Ticket, request):
    ensure_private_dir(cfg.artifacts_dir)
    art_id = secrets.token_hex(12)
    final_name = f"{art_id}-{ticket.filename}"
    final_path = os.path.join(cfg.artifacts_dir, final_name)
    part_name = f".{art_id}.part"
    part_path = os.path.join(cfg.artifacts_dir, part_name)
    fd: int | None = None
    completed = False
    hasher = hashlib.sha256()
    size = 0
    try:
        fd = os.open(
            part_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        async for chunk in request.stream():
            if not chunk:
                continue
            size += len(chunk)
            if size > cfg.artifact_max_bytes:
                return _error_response(413, "payload_too_large")
            hasher.update(chunk)
            await asyncio.to_thread(_write_all, fd, chunk)
        os.close(fd)
        fd = None
        os.replace(part_path, final_path)
        completed = True
        try:
            upsert_artifact(
                cfg,
                name=final_name,
                size_bytes=size,
                mime=_mime_for(final_name),
                sha256=hasher.hexdigest(),
                purpose=ticket.purpose,
                prompt_summary=ticket.prompt_summary,
                goal_id=ticket.goal_id,
                source=ticket.source,
                tags=ticket.tags,
            )
        except Exception:
            logging.getLogger(__name__).warning(
                "artifact manifest upsert failed for %s", final_name, exc_info=True
            )
    except OSError as exc:
        status = 507 if exc.errno == errno.ENOSPC else 500
        return _error_response(status, "storage_error")
    except Exception:
        return _error_response(500, "storage_error")
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if not completed:
            try:
                os.unlink(part_path)
            except OSError:
                pass
    return JSONResponse(
        {
            "ok": True,
            "artifact_id": art_id,
            "filename": final_name,
            "path": final_path,
            "size_bytes": size,
            "mime": _mime_for(final_name),
            "sha256": hasher.hexdigest(),
        },
        status_code=200,
    )


async def _handle_download(cfg: RemoteConfig, ticket: Ticket, request=None):
    filename = ticket.filename
    try:
        fd, st = _open_regular_file_in_dir(cfg.artifacts_dir, filename)
    except OSError:
        return _error_response(404, "not_found")
    size = st.st_size

    closed = False

    def _close_fd() -> None:
        nonlocal closed
        if closed:
            return
        closed = True
        try:
            os.close(fd)
        except OSError:
            pass

    async def _agen():
        try:
            while True:
                chunk = await asyncio.to_thread(os.read, fd, 65536)
                if not chunk:
                    break
                yield chunk
        finally:
            _close_fd()

    class _ClosingStreamingResponse(StreamingResponse):
        async def __call__(self, scope, receive, send) -> None:
            try:
                await super().__call__(scope, receive, send)
            finally:
                _close_fd()

    ascii_safe = "".join(
        ch if (32 <= ord(ch) < 127 and ch not in '"\\') else "_" for ch in filename
    )
    disposition = (
        f"attachment; filename=\"{ascii_safe}\"; "
        f"filename*=UTF-8''{quote(filename, safe='')}"
    )
    headers = {
        "Content-Disposition": disposition,
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
        "Content-Length": str(size),
    }
    return _ClosingStreamingResponse(
        _agen(), status_code=200, media_type=_mime_for(filename), headers=headers
    )


class TicketTokenLogFilter(logging.Filter):
    """Redact `/artifacts/t/<token>` from uvicorn access log records."""

    def filter(self, record: logging.LogRecord) -> bool:  # type: ignore[override]
        if isinstance(getattr(record, "msg", None), str):
            record.msg = _TOKEN_LOG_RE.sub("/artifacts/t/***", record.msg)
        args = getattr(record, "args", None)
        if isinstance(args, tuple):
            record.args = tuple(
                _TOKEN_LOG_RE.sub("/artifacts/t/***", a) if isinstance(a, str) else a
                for a in args
            )
        elif isinstance(args, dict):
            record.args = {
                k: (_TOKEN_LOG_RE.sub("/artifacts/t/***", v) if isinstance(v, str) else v)
                for k, v in args.items()
            }
        elif isinstance(args, str):
            record.args = _TOKEN_LOG_RE.sub("/artifacts/t/***", args)
        # Also scrub a pre-formatted message if present.
        if isinstance(getattr(record, "message", None), str):
            record.message = _TOKEN_LOG_RE.sub("/artifacts/t/***", record.message)
        return True


def cleanup_stale_parts(cfg: RemoteConfig) -> int:
    """Remove leftover `.*.part` regular files from artifacts_dir. Returns count."""
    dir_path = cfg.artifacts_dir
    if not os.path.isdir(dir_path):
        return 0
    removed = 0
    try:
        dir_fd = os.open(dir_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return 0
    try:
        try:
            names = os.listdir(dir_fd)
        except OSError:
            names = []
        for name in names:
            if not (name.startswith(".") and name.endswith(".part")):
                continue
            try:
                fd = os.open(
                    name,
                    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                    dir_fd=dir_fd,
                )
            except OSError:
                continue
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    continue
            finally:
                os.close(fd)
            try:
                os.unlink(name, dir_fd=dir_fd)
                removed += 1
            except OSError:
                continue
    finally:
        os.close(dir_fd)
    return removed


def _iter_regular_files(dir_path: str):
    """Yield (name, stat) for regular non-symlink files in dir_path."""
    if not os.path.isdir(dir_path):
        return
    try:
        dir_fd = os.open(dir_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        try:
            names = os.listdir(dir_fd)
        except OSError:
            return
        for name in names:
            try:
                fd = os.open(
                    name,
                    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                    dir_fd=dir_fd,
                )
            except OSError:
                continue
            try:
                st = os.fstat(fd)
                if stat.S_ISREG(st.st_mode):
                    yield name, st, dir_fd
            except OSError:
                continue
            finally:
                os.close(fd)
    finally:
        os.close(dir_fd)


def _tag_tokens(tags: str) -> set[str]:
    normalized = (tags or "").replace(";", ",").replace("\n", ",")
    return {token.strip().lower() for token in normalized.split(",") if token.strip()}


def _matches_artifact_filters(
    entry: dict[str, Any], goal_id: str, tag: str, query: str
) -> bool:
    clean_goal = _meta_text(goal_id)
    if clean_goal and entry.get("goal_id", "") != clean_goal:
        return False
    clean_tag = _meta_text(tag).lower()
    if clean_tag and clean_tag not in _tag_tokens(entry.get("tags", "")):
        return False
    terms = _meta_text(query).lower().split()
    if terms:
        haystack = " ".join(
            str(entry.get(key, "") or "").lower()
            for key in (
                "name", "mime", "sha256", "purpose", "prompt_summary",
                "goal_id", "source", "tags",
            )
        )
        if not all(term in haystack for term in terms):
            return False
    return True


def list_artifacts(
    cfg: RemoteConfig,
    limit: int = 20,
    goal_id: str = "",
    tag: str = "",
    query: str = "",
) -> list[dict[str, Any]]:
    """List non-.part regular files in artifacts_dir, newest first, with manifest metadata."""
    try:
        safe_limit = max(1, min(100, int(limit or 20)))
    except (TypeError, ValueError):
        safe_limit = 20
    raw: list[tuple[float, str, os.stat_result]] = []
    for name, st, _dir_fd in _iter_regular_files(cfg.artifacts_dir):
        if name.endswith(".part"):
            continue
        raw.append((st.st_mtime, name, st))
    manifest = get_manifest_map(cfg, [name for _mtime, name, _st in raw])
    entries: list[tuple[float, dict[str, Any]]] = []
    for mtime, name, st in raw:
        meta = manifest.get(name, {})
        entry = {
            "name": name,
            "path": os.path.join(cfg.artifacts_dir, name),
            "size_bytes": st.st_size,
            "mime": _mime_for(name),
            "modified_at": datetime.fromtimestamp(
                mtime, tz=timezone.utc
            ).isoformat(),
            "created_at": meta.get("created_at", ""),
            "sha256": meta.get("sha256", ""),
            "purpose": meta.get("purpose", ""),
            "prompt_summary": meta.get("prompt_summary", ""),
            "goal_id": meta.get("goal_id", ""),
            "source": meta.get("source", ""),
            "tags": meta.get("tags", ""),
        }
        if not _matches_artifact_filters(entry, goal_id, tag, query):
            continue
        entries.append((mtime, entry))
    entries.sort(key=lambda item: item[0], reverse=True)
    return [entry for _mtime, entry in entries[:safe_limit]]


def prune_artifacts(cfg: RemoteConfig, days: int = 7) -> dict[str, Any]:
    """Delete non-.part regular artifacts older than `days` days (local CLI)."""
    try:
        safe_days = max(0, int(days))
    except (TypeError, ValueError):
        safe_days = 7
    cutoff = time.time() - safe_days * 86400
    deleted_names: list[str] = []
    dir_path = cfg.artifacts_dir
    if not os.path.isdir(dir_path):
        return {"deleted": 0, "files": deleted_names}
    try:
        dir_fd = os.open(dir_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return {"deleted": 0, "files": deleted_names}
    try:
        try:
            names = os.listdir(dir_fd)
        except OSError:
            names = []
        for name in names:
            if name.endswith(".part"):
                continue
            try:
                fd = os.open(
                    name,
                    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                    dir_fd=dir_fd,
                )
            except OSError:
                continue
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_mtime >= cutoff:
                    continue
            finally:
                os.close(fd)
            try:
                os.unlink(name, dir_fd=dir_fd)
                deleted_names.append(name)
            except OSError:
                continue
    finally:
        os.close(dir_fd)
    if deleted_names:
        delete_artifacts(cfg, deleted_names)
    return {"deleted": len(deleted_names), "files": deleted_names}
