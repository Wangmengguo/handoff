"""Configuration loading, password hashing, and boundary validation for remote_mcp."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import hmac
import os
import re
import secrets
from typing import Any
from urllib.parse import urlparse

import yaml

from cli.core import open_private_text

DEFAULT_REMOTE_CONFIG_PATH = os.path.expanduser("~/.handoff/remote.yaml")
DEFAULT_OAUTH_DB_PATH = os.path.expanduser("~/.handoff/remote_oauth.db")
DEFAULT_MEMORY_DB_PATH = os.path.expanduser("~/.handoff/memory.db")
DEFAULT_GOALS_DB_PATH = os.path.expanduser("~/.handoff/goals.db")
DEFAULT_ARTIFACT_MANIFEST_DB_PATH = os.path.expanduser("~/.handoff/artifacts-manifest.db")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8788
DEFAULT_REX_SESSION = "remote-handoff"
DEFAULT_BACKENDS = ["pi", "codex"]
DEFAULT_ARTIFACTS_DIR = os.path.expanduser("~/.handoff/artifacts")
DEFAULT_ARTIFACT_MAX_BYTES = 94_371_840
DEFAULT_NOTIFY_POLL_SECONDS = 15
DEFAULT_NOTIFY_MIN_ELAPSED_SECONDS = 30

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,48}$")
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,127}$")


class ValidationError(ValueError):
    """Raised when a remote tool input fails boundary validation."""


def hash_password(password: str, iterations: int = 200_000) -> str:
    """Hash a single-admin password using PBKDF2-HMAC-SHA256."""
    if not password:
        raise ValueError("password must not be empty")
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), iterations)
    return f"pbkdf2_sha256${iterations}${salt}${digest.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a password against a stored PBKDF2-HMAC-SHA256 hash."""
    if not password or not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iterations = int(parts[1])
    except ValueError:
        return False
    salt, expected_hex = parts[2], parts[3]
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), iterations)
    return hmac.compare_digest(digest.hex(), expected_hex)


@dataclass(frozen=True)
class PreRegisteredClient:
    """Static OAuth client entry for manual Client ID / Secret onboarding."""

    client_id: str
    client_secret: str | None = None
    redirect_uris: list[str] = field(default_factory=list)
    client_name: str = "Gemini Connected App"


@dataclass
class RemoteConfig:
    """Validated runtime configuration for handoff-remote-mcp."""

    listen_host: str = DEFAULT_HOST
    listen_port: int = DEFAULT_PORT
    public_base_url: str = ""
    allowed_cwds: list[str] = field(default_factory=list)
    allowed_backends: list[str] = field(default_factory=lambda: list(DEFAULT_BACKENDS))
    oauth_password_hash: str = ""
    oauth_db_path: str = DEFAULT_OAUTH_DB_PATH
    memory_db_path: str = DEFAULT_MEMORY_DB_PATH
    goals_db_path: str = DEFAULT_GOALS_DB_PATH
    token_ttl_seconds: int = 86_400
    refresh_token_ttl_seconds: int = 2_592_000
    use_rex: bool = True
    rex_session: str = DEFAULT_REX_SESSION
    pre_registered_clients: list[PreRegisteredClient] = field(default_factory=list)
    artifacts_dir: str = DEFAULT_ARTIFACTS_DIR
    artifact_max_bytes: int = DEFAULT_ARTIFACT_MAX_BYTES
    notify_enabled: bool = False
    notify_telegram_bot_token_env: str = "TELEGRAM_BOT_TOKEN"
    notify_telegram_bot_token: str = ""
    notify_telegram_chat_id: str = ""
    notify_poll_interval_seconds: int = DEFAULT_NOTIFY_POLL_SECONDS
    notify_min_elapsed_seconds: int = DEFAULT_NOTIFY_MIN_ELAPSED_SECONDS
    artifact_manifest_db_path: str = DEFAULT_ARTIFACT_MANIFEST_DB_PATH

    @property
    def public_hostname(self) -> str:
        """Return hostname[:port] from public_base_url if configured."""
        if not self.public_base_url:
            return ""
        return urlparse(self.public_base_url).netloc

    @property
    def issuer_url(self) -> str:
        """Return OAuth issuer URL (public_base_url or local http URL)."""
        if self.public_base_url:
            return self.public_base_url.rstrip("/")
        return f"http://{self.listen_host}:{self.listen_port}"


def _resolve_dir(path: str) -> str:
    return os.path.realpath(os.path.abspath(os.path.expanduser(path)))


def load_remote_config(path: str | None = None) -> RemoteConfig:
    """Load and normalize RemoteConfig from YAML file."""
    cfg_path = path or os.environ.get("HANDOFF_REMOTE_CONFIG") or DEFAULT_REMOTE_CONFIG_PATH
    cfg_path = os.path.expanduser(cfg_path)
    if not os.path.isfile(cfg_path):
        raise FileNotFoundError(
            f"remote config not found at {cfg_path}; run `handoff-remote-mcp init` first"
        )

    with open(cfg_path, encoding="utf-8") as f:
        raw: dict[str, Any] = yaml.safe_load(f) or {}

    oauth_raw = raw.get("oauth") or {}
    memory_raw = raw.get("memory") or {}
    if not isinstance(memory_raw, dict):
        memory_raw = {}
    goals_raw = raw.get("goals") or {}
    if not isinstance(goals_raw, dict):
        goals_raw = {}
    artifacts_raw = raw.get("artifacts") or {}
    if not isinstance(artifacts_raw, dict):
        artifacts_raw = {}
    notify_raw = raw.get("notify") or {}
    if not isinstance(notify_raw, dict):
        notify_raw = {}
    clients: list[PreRegisteredClient] = []
    for entry in oauth_raw.get("clients") or []:
        if not isinstance(entry, dict) or not entry.get("client_id"):
            continue
        clients.append(
            PreRegisteredClient(
                client_id=str(entry["client_id"]),
                client_secret=str(entry["client_secret"]) if entry.get("client_secret") else None,
                redirect_uris=[str(u) for u in (entry.get("redirect_uris") or [])],
                client_name=str(entry.get("client_name") or "Gemini Connected App"),
            )
        )

    allowed_cwds = [_resolve_dir(p) for p in (raw.get("allowed_cwds") or []) if str(p).strip()]
    allowed_backends = [str(b).strip() for b in (raw.get("allowed_backends") or DEFAULT_BACKENDS) if str(b).strip()]

    return RemoteConfig(
        listen_host=str(raw.get("listen_host") or DEFAULT_HOST),
        listen_port=int(raw.get("listen_port") or DEFAULT_PORT),
        public_base_url=str(raw.get("public_base_url") or "").rstrip("/"),
        allowed_cwds=allowed_cwds,
        allowed_backends=allowed_backends,
        oauth_password_hash=str(oauth_raw.get("password_hash") or ""),
        oauth_db_path=os.path.expanduser(str(oauth_raw.get("db_path") or DEFAULT_OAUTH_DB_PATH)),
        memory_db_path=os.path.expanduser(str(memory_raw.get("db_path") or DEFAULT_MEMORY_DB_PATH)),
        goals_db_path=os.path.expanduser(str(goals_raw.get("db_path") or DEFAULT_GOALS_DB_PATH)),
        token_ttl_seconds=int(oauth_raw.get("token_ttl_seconds") or 86_400),
        refresh_token_ttl_seconds=int(oauth_raw.get("refresh_token_ttl_seconds") or 2_592_000),
        use_rex=bool(raw.get("use_rex", True)),
        rex_session=str(raw.get("rex_session") or DEFAULT_REX_SESSION),
        pre_registered_clients=clients,
        artifacts_dir=os.path.expanduser(
            str(
                artifacts_raw.get("dir")
                or artifacts_raw.get("artifacts_dir")
                or DEFAULT_ARTIFACTS_DIR
            )
        ),
        artifact_max_bytes=int(
            artifacts_raw.get("max_bytes")
            or artifacts_raw.get("artifact_max_bytes")
            or DEFAULT_ARTIFACT_MAX_BYTES
        ),
        artifact_manifest_db_path=os.path.expanduser(
            str(
                artifacts_raw.get("manifest_db_path")
                or DEFAULT_ARTIFACT_MANIFEST_DB_PATH
            )
        ),
        notify_enabled=bool(notify_raw.get("enabled", False)),
        notify_telegram_bot_token_env=str(
            notify_raw.get("telegram_bot_token_env") or "TELEGRAM_BOT_TOKEN"
        ),
        notify_telegram_bot_token=str(notify_raw.get("telegram_bot_token") or ""),
        notify_telegram_chat_id=str(notify_raw.get("telegram_chat_id") or ""),
        notify_poll_interval_seconds=int(
            notify_raw.get("poll_interval_seconds") or DEFAULT_NOTIFY_POLL_SECONDS
        ),
        notify_min_elapsed_seconds=int(
            DEFAULT_NOTIFY_MIN_ELAPSED_SECONDS
            if notify_raw.get("min_elapsed_seconds") is None
            else notify_raw["min_elapsed_seconds"]
        ),
    )


def save_remote_config(cfg: RemoteConfig, path: str | None = None) -> str:
    """Persist RemoteConfig to YAML with 0600 permissions."""
    cfg_path = os.path.expanduser(path or os.environ.get("HANDOFF_REMOTE_CONFIG") or DEFAULT_REMOTE_CONFIG_PATH)
    data: dict[str, Any] = {
        "listen_host": cfg.listen_host,
        "listen_port": cfg.listen_port,
        "public_base_url": cfg.public_base_url,
        "allowed_cwds": cfg.allowed_cwds,
        "allowed_backends": cfg.allowed_backends,
        "use_rex": cfg.use_rex,
        "rex_session": cfg.rex_session,
        "memory": {
            "db_path": cfg.memory_db_path,
        },
        "goals": {
            "db_path": cfg.goals_db_path,
        },
        "artifacts": {
            "dir": cfg.artifacts_dir,
            "max_bytes": cfg.artifact_max_bytes,
            "manifest_db_path": cfg.artifact_manifest_db_path,
        },
        "notify": {
            "enabled": cfg.notify_enabled,
            "telegram_bot_token_env": cfg.notify_telegram_bot_token_env,
            "telegram_bot_token": cfg.notify_telegram_bot_token,
            "telegram_chat_id": cfg.notify_telegram_chat_id,
            "poll_interval_seconds": cfg.notify_poll_interval_seconds,
            "min_elapsed_seconds": cfg.notify_min_elapsed_seconds,
        },
        "oauth": {
            "password_hash": cfg.oauth_password_hash,
            "db_path": cfg.oauth_db_path,
            "token_ttl_seconds": cfg.token_ttl_seconds,
            "refresh_token_ttl_seconds": cfg.refresh_token_ttl_seconds,
            "clients": [
                {
                    "client_id": c.client_id,
                    **({"client_secret": c.client_secret} if c.client_secret else {}),
                    "redirect_uris": c.redirect_uris,
                    "client_name": c.client_name,
                }
                for c in cfg.pre_registered_clients
            ],
        },
    }
    with open_private_text(cfg_path, "w") as f:
        yaml.safe_dump(data, f, sort_keys=False, allow_unicode=True)
    return cfg_path


def validate_cwd(cwd: str, allowed_cwds: list[str]) -> str:
    """Ensure cwd is an existing directory inside allowed_cwds."""
    if not cwd or "\x00" in cwd:
        raise ValidationError("cwd is required")
    if not allowed_cwds:
        raise ValidationError("no allowed_cwds configured on remote server")

    resolved = _resolve_dir(cwd)
    for root in allowed_cwds:
        norm_root = _resolve_dir(root)
        if resolved == norm_root or resolved.startswith(norm_root.rstrip(os.sep) + os.sep):
            if not os.path.isdir(resolved):
                raise ValidationError(f"cwd does not exist: {resolved}")
            return resolved
    raise ValidationError(f"cwd '{cwd}' is outside allowed_cwds")


def validate_backend(backend: str, allowed_backends: list[str]) -> str:
    """Ensure backend name is explicitly allowed."""
    clean = (backend or "").strip()
    if not clean or clean not in allowed_backends:
        raise ValidationError(
            f"backend '{backend}' is not allowed; permitted: {', '.join(allowed_backends)}"
        )
    return clean


def validate_slug(slug: str) -> str:
    """Validate task slug for run_id construction."""
    clean = (slug or "remote").strip().lower()
    if not _SLUG_RE.match(clean):
        raise ValidationError("slug must match ^[a-z0-9][a-z0-9-]{0,48}$")
    return clean


def validate_run_id(run_id: str) -> str:
    """Validate run_id to avoid path traversal."""
    clean = (run_id or "").strip()
    if not _RUN_ID_RE.match(clean) or ".." in clean:
        raise ValidationError(f"invalid run_id: '{run_id}'")
    return clean


def validate_rel_path(cwd: str, rel_path: str | None) -> str | None:
    """Validate optional relative path inside cwd (no traversal or absolute path)."""
    if rel_path is None:
        return None
    clean = rel_path.strip()
    if not clean:
        return None
    if "\x00" in clean or os.path.isabs(clean):
        raise ValidationError(f"path must be relative: '{rel_path}'")
    joined = _resolve_dir(os.path.join(cwd, clean))
    base = _resolve_dir(cwd)
    if joined != base and not joined.startswith(base.rstrip(os.sep) + os.sep):
        raise ValidationError(f"path escapes cwd: '{rel_path}'")
    return clean
