"""SQLite-backed single-admin OAuth 2.0 + PKCE provider for mcp 2.x."""

from __future__ import annotations

import html
import json
import os
import secrets
import sqlite3
import time
from typing import Any

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl

from cli.core import ensure_private_dir
from .config import RemoteConfig, verify_password

_TX_TTL_SECONDS = 300
_CODE_TTL_SECONDS = 300


class SingleAdminOAuthProvider(
    OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]
):
    """Single-admin OAuth 2.0 / PKCE authorization server backed by SQLite."""

    def __init__(self, cfg: RemoteConfig):
        self._cfg = cfg
        self._db_path = cfg.oauth_db_path
        ensure_private_dir(os.path.dirname(self._db_path))
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS clients (
                    client_id TEXT PRIMARY KEY,
                    metadata_json TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pending_auth (
                    tx_id TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    params_json TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS auth_codes (
                    code TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS access_tokens (
                    token TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    expires_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS refresh_tokens (
                    token TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    expires_at INTEGER NOT NULL
                );
                """
            )
        try:
            os.chmod(self._db_path, 0o600)
        except OSError:
            pass

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        for preset in self._cfg.pre_registered_clients:
            if preset.client_id == client_id:
                return OAuthClientInformationFull(
                    client_id=preset.client_id,
                    client_secret=preset.client_secret,
                    redirect_uris=[AnyUrl(u) for u in preset.redirect_uris] if preset.redirect_uris else None,
                    client_name=preset.client_name,
                    token_endpoint_auth_method=(
                        "client_secret_post" if preset.client_secret else "none"
                    ),
                )
        with self._connect() as conn:
            row = conn.execute(
                "SELECT metadata_json FROM clients WHERE client_id = ?", (client_id,)
            ).fetchone()
        if not row:
            return None
        return OAuthClientInformationFull.model_validate_json(row["metadata_json"])

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        now = int(time.time())
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO clients (client_id, metadata_json, created_at) VALUES (?, ?, ?)",
                (client_info.client_id, client_info.model_dump_json(), now),
            )

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        if not self._cfg.oauth_password_hash:
            raise AuthorizeError(
                error="server_error",
                error_description="OAuth admin password hash is not configured",
            )
        tx_id = secrets.token_urlsafe(24)
        expires_at = time.time() + _TX_TTL_SECONDS
        payload = {
            "client_id": client.client_id,
            "client_name": client.client_name or client.client_id,
            "params": params.model_dump(mode="json"),
        }
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM pending_auth WHERE expires_at < ?", (time.time(),)
            )
            conn.execute(
                "INSERT INTO pending_auth (tx_id, client_id, params_json, expires_at) VALUES (?, ?, ?, ?)",
                (tx_id, client.client_id, json.dumps(payload), expires_at),
            )
        return f"{self._cfg.issuer_url}/oauth/login?tx={tx_id}"

    def get_pending_tx(self, tx_id: str) -> dict[str, Any] | None:
        """Fetch an unexpired pending authorization transaction."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT client_id, params_json, expires_at FROM pending_auth WHERE tx_id = ?",
                (tx_id,),
            ).fetchone()
        if not row or row["expires_at"] < time.time():
            return None
        return json.loads(row["params_json"])

    def complete_login(self, tx_id: str, password: str) -> tuple[bool, str]:
        """Verify admin password and return (ok, redirect_url_or_error_msg)."""
        tx = self.get_pending_tx(tx_id)
        if not tx:
            return False, "Authorization request expired or invalid."
        if not verify_password(password, self._cfg.oauth_password_hash):
            return False, "Invalid administrator password."

        params = AuthorizationParams.model_validate(tx["params"])
        code = secrets.token_urlsafe(32)
        scopes = params.scopes or []
        auth_code = AuthorizationCode(
            code=code,
            scopes=scopes,
            expires_at=time.time() + _CODE_TTL_SECONDS,
            client_id=tx["client_id"],
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
            subject="handoff-admin",
        )
        with self._connect() as conn:
            conn.execute("DELETE FROM pending_auth WHERE tx_id = ?", (tx_id,))
            conn.execute(
                "INSERT INTO auth_codes (code, client_id, data_json, expires_at) VALUES (?, ?, ?, ?)",
                (code, tx["client_id"], auth_code.model_dump_json(), auth_code.expires_at),
            )
        redirect_url = construct_redirect_uri(
            str(params.redirect_uri),
            code=code,
            **({"state": params.state} if params.state is not None else {}),
        )
        return True, redirect_url

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT data_json, expires_at FROM auth_codes WHERE code = ? AND client_id = ?",
                (authorization_code, client.client_id),
            ).fetchone()
        if not row or row["expires_at"] < time.time():
            return None
        return AuthorizationCode.model_validate_json(row["data_json"])

    def _issue_token_pair(
        self,
        client_id: str,
        scopes: list[str],
        resource: str | None,
        subject: str | None,
    ) -> OAuthToken:
        now = int(time.time())
        access_str = secrets.token_urlsafe(32)
        refresh_str = secrets.token_urlsafe(32)
        access_exp = now + self._cfg.token_ttl_seconds
        refresh_exp = now + self._cfg.refresh_token_ttl_seconds

        access_model = AccessToken(
            token=access_str,
            client_id=client_id,
            scopes=scopes,
            expires_at=access_exp,
            resource=resource,
            subject=subject or "handoff-admin",
        )
        refresh_model = RefreshToken(
            token=refresh_str,
            client_id=client_id,
            scopes=scopes,
            expires_at=refresh_exp,
            resource=resource,
            subject=subject or "handoff-admin",
        )
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO access_tokens (token, client_id, data_json, expires_at) VALUES (?, ?, ?, ?)",
                (access_str, client_id, access_model.model_dump_json(), access_exp),
            )
            conn.execute(
                "INSERT INTO refresh_tokens (token, client_id, data_json, expires_at) VALUES (?, ?, ?, ?)",
                (refresh_str, client_id, refresh_model.model_dump_json(), refresh_exp),
            )
        return OAuthToken(
            access_token=access_str,
            token_type="Bearer",
            expires_in=self._cfg.token_ttl_seconds,
            scope=" ".join(scopes) if scopes else None,
            refresh_token=refresh_str,
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        with self._connect() as conn:
            conn.execute("DELETE FROM auth_codes WHERE code = ?", (authorization_code.code,))
        return self._issue_token_pair(
            client.client_id,
            authorization_code.scopes,
            authorization_code.resource,
            authorization_code.subject,
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT data_json, expires_at FROM refresh_tokens WHERE token = ? AND client_id = ?",
                (refresh_token, client.client_id),
            ).fetchone()
        if not row or row["expires_at"] < int(time.time()):
            return None
        return RefreshToken.model_validate_json(row["data_json"])

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        with self._connect() as conn:
            conn.execute("DELETE FROM refresh_tokens WHERE token = ?", (refresh_token.token,))
        return self._issue_token_pair(
            client.client_id,
            scopes or refresh_token.scopes,
            refresh_token.resource,
            refresh_token.subject,
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT data_json, expires_at FROM access_tokens WHERE token = ?",
                (token,),
            ).fetchone()
        if not row or row["expires_at"] < int(time.time()):
            return None
        return AccessToken.model_validate_json(row["data_json"])

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        table = "access_tokens" if isinstance(token, AccessToken) else "refresh_tokens"
        with self._connect() as conn:
            conn.execute(f"DELETE FROM {table} WHERE token = ?", (token.token,))


def render_login_html(tx_id: str, client_name: str, scopes: list[str], error: str = "") -> str:
    """Render minimal single-admin OAuth consent HTML page."""
    esc_tx = html.escape(tx_id, quote=True)
    esc_client = html.escape(client_name, quote=True)
    esc_scopes = html.escape(", ".join(scopes) if scopes else "default", quote=True)
    error_block = (
        f'<p style="color:#c62828;font-weight:600;">{html.escape(error, quote=True)}</p>'
        if error
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Authorize Handoff Remote MCP</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, sans-serif; max-width: 420px; margin: 48px auto; padding: 0 16px; color: #1f2328; }}
    .card {{ border: 1px solid #d0d7de; border-radius: 10px; padding: 24px; background: #fff; }}
    input[type=password] {{ width: 100%; box-sizing: border-box; padding: 10px; margin: 12px 0; border: 1px solid #d0d7de; border-radius: 6px; font-size: 15px; }}
    button {{ width: 100%; padding: 10px; border: 0; border-radius: 6px; background: #0969da; color: #fff; font-size: 15px; font-weight: 600; cursor: pointer; }}
    code {{ background: #f6f8fa; padding: 2px 6px; border-radius: 4px; }}
  </style>
</head>
<body>
  <div class="card">
    <h2>Authorize Remote Handoff</h2>
    <p>Application <code>{esc_client}</code> requests access (scopes: <code>{esc_scopes}</code>).</p>
    {error_block}
    <form method="post" action="/oauth/login">
      <input type="hidden" name="tx" value="{esc_tx}" />
      <label for="pw">Admin Password</label>
      <input id="pw" type="password" name="password" autofocus required />
      <button type="submit">Approve &amp; Connect</button>
    </form>
  </div>
</body>
</html>"""
