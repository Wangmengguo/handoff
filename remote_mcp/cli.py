"""CLI entrypoint (`handoff-remote-mcp`) for initializing, checking, and serving."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import shutil
import sys

from .config import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    DEFAULT_REMOTE_CONFIG_PATH,
    DEFAULT_REX_SESSION,
    RemoteConfig,
    hash_password,
    load_remote_config,
    save_remote_config,
)


def _cmd_init(args: argparse.Namespace) -> int:
    password = os.environ.get("HANDOFF_REMOTE_PASSWORD") or ""
    if not password:
        if args.password_stdin:
            password = sys.stdin.read().strip()
        else:
            p1 = getpass.getpass("Admin password for OAuth login: ")
            p2 = getpass.getpass("Confirm admin password: ")
            if p1 != p2:
                print("error: passwords do not match", file=sys.stderr)
                return 2
            password = p1
    if not password:
        print("error: password must not be empty", file=sys.stderr)
        return 2

    allowed_cwds = [os.path.abspath(os.path.expanduser(p)) for p in (args.allowed_cwd or [])]
    if not allowed_cwds:
        allowed_cwds = [os.path.expanduser("~/projects")]

    cfg = RemoteConfig(
        listen_host=args.host,
        listen_port=args.port,
        public_base_url=(args.public_url or "").rstrip("/"),
        allowed_cwds=allowed_cwds,
        allowed_backends=args.backend or ["pi", "codex"],
        oauth_password_hash=hash_password(password),
        use_rex=not args.no_rex,
        rex_session=args.rex_session,
    )
    written = save_remote_config(cfg, args.config)
    print(f"Wrote remote config: {written}")
    print(f"Listen: http://{cfg.listen_host}:{cfg.listen_port}/mcp")
    if cfg.public_base_url:
        print(f"Public MCP URL: {cfg.public_base_url}/mcp")
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    cfg = load_remote_config(args.config)
    issues: list[str] = []
    if not cfg.oauth_password_hash:
        issues.append("oauth.password_hash is empty")
    if not cfg.allowed_cwds:
        issues.append("allowed_cwds is empty")
    for d in cfg.allowed_cwds:
        if not os.path.isdir(d):
            issues.append(f"allowed_cwd missing: {d}")
    if not shutil.which("handoff"):
        issues.append("`handoff` binary not found on PATH")
    if cfg.use_rex and not shutil.which("rex"):
        issues.append("`rex` binary not found on PATH (will fallback to detached Popen)")

    print(f"issuer_url: {cfg.issuer_url}")
    print(f"listen: {cfg.listen_host}:{cfg.listen_port}")
    print(f"allowed_cwds: {cfg.allowed_cwds}")
    print(f"allowed_backends: {cfg.allowed_backends}")
    print(f"use_rex: {cfg.use_rex} (session={cfg.rex_session})")
    if issues:
        for item in issues:
            print(f"warning/issue: {item}", file=sys.stderr)
        return 1
    print("OK")
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    import logging

    import uvicorn
    from .artifacts import TicketTokenLogFilter
    from .server import build_asgi_app

    access_logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, TicketTokenLogFilter) for f in access_logger.filters):
        access_logger.addFilter(TicketTokenLogFilter())
    cfg = load_remote_config(args.config)
    app = build_asgi_app(cfg)
    uvicorn.run(
        app,
        host=cfg.listen_host,
        port=cfg.listen_port,
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
    )
    return 0


def _cmd_memory(args: argparse.Namespace) -> int:
    from .config import ValidationError
    from .memory import manage_memory, purge_memory

    try:
        cfg = load_remote_config(args.config)
        if args.memory_command == "purge":
            if purge_memory(cfg, args.memory_id):
                print(f"purged: {args.memory_id}")
                return 0
            print(f"not found: {args.memory_id}", file=sys.stderr)
            return 1
        if args.memory_command == "list":
            result = manage_memory(cfg, action="list_proposed", cwd=args.cwd)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.memory_command == "export":
            result = manage_memory(cfg, action="export", cwd=args.cwd)
            print(result["markdown"], end="" if result["markdown"].endswith("\n") else "\n")
            if result.get("truncated"):
                print("warning: memory export truncated at 16000 characters", file=sys.stderr)
            return 0
    except (ValidationError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 2


def _cmd_artifacts(args: argparse.Namespace) -> int:
    from .artifacts import list_artifacts, prune_artifacts
    from .config import ValidationError

    try:
        cfg = load_remote_config(args.config)
        if args.artifacts_command == "list":
            result = {"artifacts": list_artifacts(cfg, limit=args.limit)}
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.artifacts_command == "prune":
            result = prune_artifacts(cfg, days=args.days)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
    except (ValidationError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 2


def _cmd_notify(args: argparse.Namespace) -> int:
    from .config import ValidationError
    from .notify import send_test_notification

    try:
        cfg = load_remote_config(args.config)
        if args.notify_command == "test":
            ok, code = send_test_notification(cfg)
            if ok:
                print("ok")
                return 0
            print(f"error: {code}", file=sys.stderr)
            return 1
    except (ValidationError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 2


def _cmd_goal(args: argparse.Namespace) -> int:
    from .config import ValidationError
    from .goals import list_goals, purge_goal

    try:
        cfg = load_remote_config(args.config)
        if args.goal_command == "purge":
            if purge_goal(cfg, args.goal_id):
                print(f"purged: {args.goal_id}")
                return 0
            print(f"not found: {args.goal_id}", file=sys.stderr)
            return 1
        if args.goal_command == "list":
            result = list_goals(
                cfg, cwd=args.cwd, status=args.status, offset=args.offset, limit=args.limit
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
    except (ValidationError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="handoff-remote-mcp")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Create ~/.handoff/remote.yaml with OAuth password hash")
    p_init.add_argument("--config", default=None, help=f"Config path (default {DEFAULT_REMOTE_CONFIG_PATH})")
    p_init.add_argument("--host", default=DEFAULT_HOST)
    p_init.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_init.add_argument("--public-url", default="", help="Public HTTPS base URL via Cloudflare Tunnel")
    p_init.add_argument("--allowed-cwd", action="append", help="Allowed workspace directory (repeatable)")
    p_init.add_argument("--backend", action="append", help="Allowed backend name (repeatable)")
    p_init.add_argument("--rex-session", default=DEFAULT_REX_SESSION)
    p_init.add_argument("--no-rex", action="store_true")
    p_init.add_argument("--password-stdin", action="store_true")

    p_check = sub.add_parser("check", help="Validate remote config and runtime binaries")
    p_check.add_argument("--config", default=None)

    p_serve = sub.add_parser("serve", help="Run the StreamableHTTP + OAuth 2.0 MCP server")
    p_serve.add_argument("--config", default=None)

    p_memory = sub.add_parser("memory", help="Manage local memory DB (purge/list/export)")
    mem_sub = p_memory.add_subparsers(dest="memory_command", required=True)
    p_mem_purge = mem_sub.add_parser("purge", help="Physically purge one memory by id")
    p_mem_purge.add_argument("memory_id", metavar="ID")
    p_mem_purge.add_argument("--config", default=None)
    p_mem_list = mem_sub.add_parser("list", help="List proposed memories as JSON")
    p_mem_list.add_argument("--config", default=None)
    p_mem_list.add_argument("--cwd", default="")
    p_mem_export = mem_sub.add_parser("export", help="Export active memories as Markdown")
    p_mem_export.add_argument("--config", default=None)
    p_mem_export.add_argument("--cwd", default="")

    p_goal = sub.add_parser("goal", help="Manage local goals DB (list/purge)")
    goal_sub = p_goal.add_subparsers(dest="goal_command", required=True)
    p_artifacts = sub.add_parser("artifacts", help="Manage local artifacts dir (list/prune)")
    art_sub = p_artifacts.add_subparsers(dest="artifacts_command", required=True)
    p_art_list = art_sub.add_parser("list", help="List artifacts as JSON")
    p_art_list.add_argument("--config", default=None)
    p_art_list.add_argument("--limit", type=int, default=20)
    p_art_prune = art_sub.add_parser("prune", help="Delete artifacts older than --days")
    p_art_prune.add_argument("--config", default=None)
    p_art_prune.add_argument("--days", type=int, default=7)

    p_notify = sub.add_parser("notify", help="Manage Telegram notifications")
    notify_sub = p_notify.add_subparsers(dest="notify_command", required=True)
    p_notify_test = notify_sub.add_parser("test", help="Send one Telegram test notification")
    p_notify_test.add_argument("--config", default=None)

    p_goal_purge = goal_sub.add_parser("purge", help="Physically purge one goal by id")
    p_goal_purge.add_argument("goal_id", metavar="ID")
    p_goal_purge.add_argument("--config", default=None)
    p_goal_list = goal_sub.add_parser("list", help="List goals as JSON")
    p_goal_list.add_argument("--config", default=None)
    p_goal_list.add_argument("--cwd", default="")
    p_goal_list.add_argument("--status", default="open")
    p_goal_list.add_argument("--offset", type=int, default=0)
    p_goal_list.add_argument("--limit", type=int, default=20)

    args = parser.parse_args(argv)
    if args.command == "init":
        return _cmd_init(args)
    if args.command == "check":
        return _cmd_check(args)
    if args.command == "serve":
        return _cmd_serve(args)
    if args.command == "memory":
        return _cmd_memory(args)
    if args.command == "goal":
        return _cmd_goal(args)
    if args.command == "artifacts":
        return _cmd_artifacts(args)
    if args.command == "notify":
        return _cmd_notify(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
