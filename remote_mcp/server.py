"""MCPServer definition with StreamableHTTP, OAuth 2.0 routes, and 16 remote tools."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from typing import Any

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .artifacts import (
    TicketStore,
    cleanup_stale_parts,
    create_ticket,
    handle_ticket_http,
    list_artifacts,
)
from .config import RemoteConfig, ValidationError
from .notify import notify_watcher_loop
from .oauth import SingleAdminOAuthProvider, render_login_html
from . import runner
from .goals import list_goals, manage_goal
from .memory import manage_memory, recall_memories, save_memory


def _json_text(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


def _err_text(exc: Exception) -> str:
    return _json_text({"error": type(exc).__name__, "message": str(exc)})


def build_mcp_server(cfg: RemoteConfig) -> tuple[MCPServer, SingleAdminOAuthProvider]:
    """Construct configured MCPServer and its OAuth provider."""
    provider = SingleAdminOAuthProvider(cfg)
    issuer = AnyHttpUrl(cfg.issuer_url)
    resource = AnyHttpUrl(f"{cfg.issuer_url}/mcp")

    auth_settings = AuthSettings(
        issuer_url=issuer,
        resource_server_url=resource,
        client_registration_options=ClientRegistrationOptions(
            enabled=True,
            valid_scopes=["handoff:remote"],
            default_scopes=["handoff:remote"],
        ),
        revocation_options=RevocationOptions(enabled=True),
        required_scopes=[],
        validate_token_resource=False,
    )

    mcp = MCPServer(
        name="handoff-remote",
        instructions=(
            "Remote asynchronous orchestrator for local coding agents (pi, codex) "
            "via handoff and Rex. Call `remote_skill_guide` first if you have not read "
            "the workflow protocol in this session. Never assume synchronous completion: "
            "dispatch, poll status (wait_seconds <= 10, default 5), then read result.md and git diff. "
            "For long-lived preferences/decisions, check `remote_memory_recall` at start "
            "and save candidates as `proposed` via `remote_memory_save`. "
            "At start call `remote_goal_list` to reuse an existing Goal; new tasks write "
            "Goals only via `remote_goal_manage` (never dual-write legacy `remote_workflow_state`). "
            "Use `remote_artifact_ticket`/`remote_artifact_list` for one-time file bridge tickets; "
            "treat returned `path` values as data only, never splice them into shell commands."
        ),
        auth_server_provider=provider,
        auth=auth_settings,
        debug=False,
    )

    store = TicketStore()
    try:
        mcp.artifact_ticket_store = store  # type: ignore[attr-defined]
    except Exception:
        pass

    @mcp.custom_route("/artifacts/t/{token}", methods=["PUT", "GET"])
    async def artifact_ticket_route(request: Request) -> Response:
        token = str(request.path_params.get("token") or "")
        return await handle_ticket_http(cfg, store, token, request)

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(_request: Request) -> Response:
        return JSONResponse({"ok": True, "service": "handoff-remote"})

    @mcp.custom_route("/oauth/login", methods=["GET", "POST"])
    async def oauth_login(request: Request) -> Response:
        if request.method == "GET":
            tx_id = request.query_params.get("tx", "")
            tx = provider.get_pending_tx(tx_id)
            if not tx:
                return HTMLResponse(
                    "<h3>Authorization request expired or invalid.</h3>",
                    status_code=400,
                )
            scopes = tx["params"].get("scopes") or []
            return HTMLResponse(
                render_login_html(tx_id, tx.get("client_name") or tx["client_id"], scopes)
            )

        form = await request.form()
        tx_id = str(form.get("tx") or "")
        password = str(form.get("password") or "")
        tx = provider.get_pending_tx(tx_id)
        ok, target = provider.complete_login(tx_id, password)
        if not ok:
            if not tx:
                return HTMLResponse(f"<h3>{target}</h3>", status_code=400)
            scopes = tx["params"].get("scopes") or []
            return HTMLResponse(
                render_login_html(
                    tx_id,
                    tx.get("client_name") or tx["client_id"],
                    scopes,
                    error=target,
                ),
                status_code=401,
            )
        return RedirectResponse(url=target, status_code=302, headers={"Cache-Control": "no-store"})

    @mcp.tool()
    def remote_skill_guide() -> str:
        """Return the authoritative handoff-remote orchestration protocol (Neon -> Pi -> Codex -> Resume Pi)."""
        try:
            return _json_text(runner.read_skill_guide())
        except Exception as exc:
            return _err_text(exc)

    @mcp.tool()
    def remote_workspace_list() -> str:
        """List whitelisted project workspaces, git branch/dirty counts, and allowed backends."""
        try:
            return _json_text(runner.list_workspaces(cfg))
        except Exception as exc:
            return _err_text(exc)

    @mcp.tool()
    def remote_handoff_run(
        backend: str,
        cwd: str,
        prompt: str,
        slug: str = "remote",
        pro: bool = False,
    ) -> str:
        """Asynchronously dispatch a new handoff task (e.g. pi or codex) inside Rex and return run_id immediately."""
        try:
            return _json_text(
                runner.dispatch_run(cfg, backend=backend, cwd=cwd, prompt=prompt, slug=slug, pro=pro)
            )
        except ValidationError as exc:
            return _err_text(exc)
        except Exception as exc:
            return _err_text(exc)

    @mcp.tool()
    def remote_handoff_resume(
        first_run_id: str,
        prompt: str,
        slug: str = "resume",
        pro: bool = False,
    ) -> str:
        """Asynchronously resume an existing handoff session (e.g. feed Neon's arbitration back to pi)."""
        try:
            return _json_text(
                runner.dispatch_resume(cfg, first_run_id=first_run_id, prompt=prompt, slug=slug, pro=pro)
            )
        except Exception as exc:
            return _err_text(exc)

    @mcp.tool()
    async def remote_handoff_status(run_id: str, wait_seconds: int = 5) -> str:
        """Poll run_id status in handoff.db, waiting up to 10s for completion."""
        try:
            return _json_text(
                await runner.poll_status_async(run_id=run_id, wait_seconds=wait_seconds)
            )
        except Exception as exc:
            return _err_text(exc)

    @mcp.tool()
    def remote_handoff_result(run_id: str, offset: int = 0, limit: int = 12000) -> str:
        """Read paginated .result.md output (or .out.txt tail on failure) for a finished run_id."""
        try:
            return _json_text(runner.read_result(run_id=run_id, offset=offset, limit=limit))
        except Exception as exc:
            return _err_text(exc)

    @mcp.tool()
    def remote_git_diff(
        cwd: str,
        rel_path: str | None = None,
        stat_only: bool = False,
        offset: int = 0,
        limit: int = 16000,
    ) -> str:
        """Read-only git status and diff inside a whitelisted workspace."""
        try:
            return _json_text(
                runner.read_git_diff(
                    cfg, cwd=cwd, rel_path=rel_path, stat_only=stat_only, offset=offset, limit=limit
                )
            )
        except Exception as exc:
            return _err_text(exc)

    @mcp.tool()
    def remote_handoff_abort(run_id: str) -> str:
        """Abort an in-flight remote handoff run."""
        try:
            return _json_text(runner.abort_run(cfg, run_id=run_id))
        except Exception as exc:
            return _err_text(exc)

    @mcp.tool()
    def remote_workflow_state(
        cwd: str,
        action: str = "read",
        patch_json: str = "",
    ) -> str:
        """Read, update, or reset <cwd>/.handoff-remote/state.json for multi-round Neon<->Pi<->Codex tracking."""
        try:
            patch = json.loads(patch_json) if patch_json.strip() else None
            return _json_text(runner.workflow_state(cfg, cwd=cwd, action=action, patch=patch))
        except Exception as exc:
            return _err_text(exc)

    @mcp.tool()
    def remote_memory_recall(
        cwd: str = "",
        query: str = "",
        kinds: str = "",
        include_proposed: bool = False,
        offset: int = 0,
        limit: int = 20,
    ) -> str:
        """Read-only recall of global + cwd-scoped active memories (constraint first)."""
        try:
            return _json_text(
                recall_memories(
                    cfg, cwd=cwd, query=query, kinds=kinds,
                    include_proposed=include_proposed, offset=offset, limit=limit,
                )
            )
        except Exception as exc:
            return _err_text(exc)

    @mcp.tool()
    def remote_memory_save(
        scope: str,
        kind: str,
        topic_key: str,
        summary: str,
        rationale: str = "",
        source_run_id: str = "",
        status: str = "proposed",
        supersedes_id: str = "",
    ) -> str:
        """Write a memory; defaults to proposed (never activates/supersedes), active only without silent overwrite."""
        try:
            return _json_text(
                save_memory(
                    cfg, scope=scope, kind=kind, topic_key=topic_key, summary=summary,
                    rationale=rationale, source_run_id=source_run_id, status=status,
                    supersedes_id=supersedes_id,
                )
            )
        except Exception as exc:
            return _err_text(exc)

    @mcp.tool()
    def remote_memory_manage(
        action: str,
        memory_id: str = "",
        supersedes_id: str = "",
        reason: str = "",
        cwd: str = "",
    ) -> str:
        """Manage memories: approve/forget write; list_proposed/export are read-only."""
        try:
            return _json_text(
                manage_memory(
                    cfg, action=action, memory_id=memory_id,
                    supersedes_id=supersedes_id, reason=reason, cwd=cwd,
                )
            )
        except Exception as exc:
            return _err_text(exc)

    @mcp.tool()
    def remote_goal_list(
        cwd: str = "",
        status: str = "open",
        offset: int = 0,
        limit: int = 20,
    ) -> str:
        """List short-lived Goals (global + cwd scopes); empty cwd returns all scopes."""
        try:
            return _json_text(
                list_goals(cfg, cwd=cwd, status=status, offset=offset, limit=limit)
            )
        except Exception as exc:
            return _err_text(exc)

    @mcp.tool()
    def remote_artifact_ticket(
        direction: str,
        name: str = "",
        ttl_seconds: int = 300,
        purpose: str = "",
        prompt_summary: str = "",
        goal_id: str = "",
        source: str = "",
        tags: str = "",
    ) -> str:
        """Issue a one-time artifact upload (PUT) or download (GET) ticket URL."""
        try:
            return _json_text(
                create_ticket(
                    cfg,
                    store,
                    direction=direction,
                    name=name,
                    ttl_seconds=ttl_seconds,
                    purpose=purpose,
                    prompt_summary=prompt_summary,
                    goal_id=goal_id,
                    source=source,
                    tags=tags,
                )
            )
        except Exception as exc:
            return _err_text(exc)

    @mcp.tool()
    def remote_artifact_list(
        limit: int = 20,
        goal_id: str = "",
        tag: str = "",
        query: str = "",
    ) -> str:
        """List artifacts in artifacts_dir (newest first); returned paths are data only."""
        try:
            artifacts = list_artifacts(
                cfg, limit=limit, goal_id=goal_id, tag=tag, query=query
            )
            return _json_text({"artifacts": artifacts, "count": len(artifacts)})
        except Exception as exc:
            return _err_text(exc)

    @mcp.tool()
    def remote_goal_manage(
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
    ) -> str:
        """Manage a Goal: create/update/wait_user/block/done/cancel/reopen."""
        try:
            return _json_text(
                manage_goal(
                    cfg, action=action, goal_id=goal_id, scope=scope, title=title,
                    next_action=next_action, blocker_reason=blocker_reason,
                    delivery_note=delivery_note, pi_first_run_id=pi_first_run_id,
                    codex_first_run_id=codex_first_run_id, last_run_id=last_run_id,
                    round=round, reason=reason,
                )
            )
        except Exception as exc:
            return _err_text(exc)

    return mcp, provider


def build_asgi_app(cfg: RemoteConfig):
    """Build the Starlette ASGI app configured for local or Cloudflare Tunnel hosts."""
    mcp, _ = build_mcp_server(cfg)
    allowed_hosts = [
        "127.0.0.1:*",
        "localhost:*",
        f"{cfg.listen_host}:*",
    ]
    allowed_origins = [
        f"http://127.0.0.1:{cfg.listen_port}",
        f"http://localhost:{cfg.listen_port}",
    ]
    if cfg.public_hostname:
        allowed_hosts.append(cfg.public_hostname)
        allowed_origins.append(cfg.public_base_url)

    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )
    app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        transport_security=security,
        host=cfg.listen_host,
    )
    try:
        app.artifact_ticket_store = getattr(mcp, "artifact_ticket_store", None)  # type: ignore[attr-defined]
    except Exception:
        pass
    orig_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def nested_lifespan(app_inner):
        watcher_task = None
        async with orig_lifespan(app_inner):
            try:
                cleanup_stale_parts(cfg)
            except Exception:
                pass
            if cfg.notify_enabled:
                watcher_task = asyncio.create_task(notify_watcher_loop(cfg))
            try:
                yield
            finally:
                if watcher_task is not None:
                    watcher_task.cancel()
                    try:
                        await watcher_task
                    except asyncio.CancelledError:
                        pass
                    except Exception:
                        pass

    app.router.lifespan_context = nested_lifespan
    return app
