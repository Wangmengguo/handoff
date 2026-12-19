"""Tests for remote_mcp config, OAuth 2.0 PKCE + StreamableHTTP, and runner boundaries."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
import sqlite3
import subprocess
import threading
import time
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient

from cli import core as cli_core
from remote_mcp import config as rcfg
from remote_mcp import runner
from remote_mcp.server import build_asgi_app, build_mcp_server


def _make_git_repo(path: str) -> str:
    os.makedirs(path, exist_ok=True)
    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    readme = os.path.join(path, "README.md")
    with open(readme, "w", encoding="utf-8") as f:
        f.write("hello\n")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)
    return path


def _make_cfg(tmp_path, repo: str, password: str = "s3cret-pass") -> rcfg.RemoteConfig:
    return rcfg.RemoteConfig(
        listen_host="127.0.0.1",
        listen_port=8788,
        public_base_url="https://handoff-linux.example.com",
        allowed_cwds=[repo],
        allowed_backends=["pi", "codex"],
        oauth_password_hash=rcfg.hash_password(password, iterations=10_000),
        oauth_db_path=str(tmp_path / "remote_oauth.db"),
        artifacts_dir=str(tmp_path / "artifacts"),
        use_rex=False,
    )


def _issue_test_token(cfg: rcfg.RemoteConfig) -> str:
    """Mint a Bearer token straight into the OAuth DB (skips the PKCE browser dance)."""
    from remote_mcp.oauth import SingleAdminOAuthProvider

    provider = SingleAdminOAuthProvider(cfg)
    return provider._issue_token_pair("pytest-client", ["handoff:remote"], None, None).access_token


def _jsonrpc_payload(resp) -> dict:
    """Parse a JSON-RPC reply that may arrive as JSON or as an SSE data line."""
    raw = resp.text
    if raw.startswith("event:") or "data:" in raw:
        data_lines = [ln[5:].strip() for ln in raw.splitlines() if ln.startswith("data:")]
        return json.loads(data_lines[-1])
    return resp.json()


def test_password_hash_and_verify():
    hashed = rcfg.hash_password("my-strong-pw", iterations=10_000)
    assert hashed.startswith("pbkdf2_sha256$10000$")
    assert rcfg.verify_password("my-strong-pw", hashed) is True
    assert rcfg.verify_password("wrong-pw", hashed) is False
    assert rcfg.verify_password("", hashed) is False


def test_boundary_validators(tmp_path):
    allowed = tmp_path / "repo"
    sibling = tmp_path / "repo2"
    allowed.mkdir()
    sibling.mkdir()

    assert rcfg.validate_cwd(str(allowed), [str(allowed)]) == os.path.realpath(allowed)
    with pytest.raises(rcfg.ValidationError):
        rcfg.validate_cwd(str(sibling), [str(allowed)])
    with pytest.raises(rcfg.ValidationError):
        rcfg.validate_cwd(str(tmp_path / "missing"), [str(allowed)])

    assert rcfg.validate_backend("pi", ["pi", "codex"]) == "pi"
    with pytest.raises(rcfg.ValidationError):
        rcfg.validate_backend("claude", ["pi", "codex"])

    assert rcfg.validate_rel_path(str(allowed), "src/app.py") == "src/app.py"
    with pytest.raises(rcfg.ValidationError):
        rcfg.validate_rel_path(str(allowed), "../repo2/secret.txt")
    with pytest.raises(rcfg.ValidationError):
        rcfg.validate_rel_path(str(allowed), "/etc/passwd")

    assert rcfg.validate_run_id("1205-pi-01-fix") == "1205-pi-01-fix"
    with pytest.raises(rcfg.ValidationError):
        rcfg.validate_run_id("../evil")


def test_oauth_pkce_and_mcp_tools_over_public_host(tmp_path):
    repo = _make_git_repo(str(tmp_path / "proj"))
    cfg = _make_cfg(tmp_path, repo)
    app = build_asgi_app(cfg)

    with TestClient(app, base_url="https://handoff-linux.example.com") as client:
        # 1. Unauthenticated /mcp triggers 401 + PRM header
        r = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        assert r.status_code == 401
        assert "resource_metadata=" in r.headers.get("www-authenticate", "")

        # 2. Metadata discovery endpoints work
        prm = client.get("/.well-known/oauth-protected-resource/mcp")
        assert prm.status_code == 200
        assert prm.json()["authorization_servers"][0].startswith("https://handoff-linux.example.com")

        as_meta = client.get("/.well-known/oauth-authorization-server")
        assert as_meta.status_code == 200
        reg_endpoint = as_meta.json()["registration_endpoint"]

        # 3. Dynamic Client Registration
        reg_resp = client.post(
            urlparse(reg_endpoint).path,
            json={
                "client_name": "Gemini DevMode Test",
                "redirect_uris": ["https://vertexaisearch.cloud.google.com/oauth-redirect"],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            },
        )
        assert reg_resp.status_code == 201
        client_id = reg_resp.json()["client_id"]

        # 4. PKCE Authorize -> redirects to /oauth/login
        verifier = secrets.token_urlsafe(32)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii")
        )
        auth_resp = client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": "https://vertexaisearch.cloud.google.com/oauth-redirect",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "st-123",
            },
            follow_redirects=False,
        )
        assert auth_resp.status_code == 302
        login_loc = auth_resp.headers["location"]
        tx_id = parse_qs(urlparse(login_loc).query)["tx"][0]

        # 5. Wrong password rejected
        bad = client.post(
            "/oauth/login",
            data={"tx": tx_id, "password": "wrong"},
            follow_redirects=False,
        )
        assert bad.status_code == 401

        # 6. Correct password issues code redirect
        good = client.post(
            "/oauth/login",
            data={"tx": tx_id, "password": "s3cret-pass"},
            follow_redirects=False,
        )
        assert good.status_code == 302
        cb_qs = parse_qs(urlparse(good.headers["location"]).query)
        assert cb_qs["state"] == ["st-123"]
        code = cb_qs["code"][0]

        # 7. Token exchange
        tok = client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": "https://vertexaisearch.cloud.google.com/oauth-redirect",
                "client_id": client_id,
                "code_verifier": verifier,
            },
        )
        assert tok.status_code == 200
        access_token = tok.json()["access_token"]

        # 8. Authenticated StreamableHTTP MCP initialize + tools/list
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        init_res = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "1.0"},
                },
            },
        )
        assert init_res.status_code == 200
        # Stateless transport: no session is created or echoed back.
        assert init_res.headers.get("mcp-session-id") is None

        tools_res = client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert tools_res.status_code == 200
        raw_body = tools_res.text
        # Handle either JSON or SSE data line
        if raw_body.startswith("event:") or "data:" in raw_body:
            data_lines = [ln[5:].strip() for ln in raw_body.splitlines() if ln.startswith("data:")]
            payload = json.loads(data_lines[-1])
        else:
            payload = tools_res.json()
        tool_names = {t["name"] for t in payload["result"]["tools"]}
        assert {
            "remote_skill_guide",
            "remote_workspace_list",
            "remote_handoff_run",
            "remote_handoff_resume",
            "remote_handoff_status",
            "remote_handoff_result",
            "remote_git_diff",
            "remote_handoff_abort",
            "remote_workflow_state",
            "remote_memory_recall",
            "remote_memory_save",
            "remote_memory_manage",
            "remote_goal_list",
            "remote_goal_manage",
            "remote_artifact_ticket",
            "remote_artifact_list",
        }.issubset(tool_names)
        assert len(tool_names) == 16


def test_runner_git_diff_status_result_and_workflow_state(tmp_path, monkeypatch):
    repo = _make_git_repo(str(tmp_path / "proj"))
    with open(os.path.join(repo, "README.md"), "a", encoding="utf-8") as f:
        f.write("changed line\n")

    cfg = _make_cfg(tmp_path, repo)

    # Isolate handoff DB & tasks dir
    db_dir = tmp_path / "handoff_state" / "runs"
    tasks_dir = tmp_path / "handoff_state" / "tasks"
    db_dir.mkdir(parents=True)
    tasks_dir.mkdir(parents=True)
    db_path = db_dir / "handoff.db"

    monkeypatch.setattr(cli_core, "DB_DIR", str(db_dir))
    monkeypatch.setattr(cli_core, "DB_PATH", str(db_path))
    monkeypatch.setattr(cli_core, "TASKS_DIR", str(tasks_dir))
    monkeypatch.setattr(runner, "task_paths", lambda rid: (
        str(tasks_dir / f"{rid}.prompt.md"),
        str(tasks_dir / f"{rid}.out.txt"),
        str(tasks_dir / f"{rid}.result.md"),
    ))
    monkeypatch.setattr(runner, "get_db", lambda: cli_core.get_db())

    # Create a run row + result file using cli_core.create_run
    conn = cli_core.get_db()
    run_id, _uid, _jsonl = cli_core.create_run(
        conn, repo, "hi", "pi", session_id="s-1", slug="test"
    )
    conn.execute("UPDATE runs SET status = 'completed' WHERE run_id = ?", (run_id,))
    conn.commit()
    conn.close()

    with open(tasks_dir / f"{run_id}.result.md", "w", encoding="utf-8") as f:
        f.write("ABCDEFGHIJ")

    ws = runner.list_workspaces(cfg)
    assert ws["workspaces"][0]["dirty_files"] == 1

    diff = runner.read_git_diff(cfg, repo)
    assert "+changed line" in diff["diff"]

    st = runner.poll_status(run_id, wait_seconds=0)
    assert st["status"] == "completed"
    assert st["session_id"] == "s-1"

    res = runner.read_result(run_id, offset=2, limit=256)
    assert res["content"] == "CDEFGHIJ"

    # Workflow state lifecycle
    s0 = runner.workflow_state(cfg, repo, "read")
    assert s0["exists"] is False
    s1 = runner.workflow_state(cfg, repo, "update", {"round": 1, "phase": "reviewing"})
    assert s1["state"]["round"] == 1
    s2 = runner.workflow_state(cfg, repo, "reset")
    assert s2["exists"] is False


def test_cli_init_and_check(tmp_path, monkeypatch):
    from remote_mcp import cli as rcli

    repo = _make_git_repo(str(tmp_path / "proj"))
    cfg_file = tmp_path / "remote.yaml"
    monkeypatch.setenv("HANDOFF_REMOTE_PASSWORD", "test-pw-123")
    monkeypatch.setattr(rcli.shutil, "which", lambda name: f"/usr/bin/{name}")

    rc_init = rcli.main(
        [
            "init",
            "--config",
            str(cfg_file),
            "--public-url",
            "https://handoff-linux.example.com",
            "--allowed-cwd",
            repo,
        ]
    )
    assert rc_init == 0
    assert cfg_file.is_file()

    rc_check = rcli.main(["check", "--config", str(cfg_file)])
    assert rc_check == 0


def test_read_skill_guide():
    guide_data = runner.read_skill_guide()
    assert guide_data["skill_name"] == "handoff-remote"
    assert not guide_data["guide"].startswith("---")
    assert "remote_handoff_run" in guide_data["guide"]
    assert "remote_handoff_resume" in guide_data["guide"]


def test_stateless_http_repeated_posts_without_session(tmp_path):
    repo = _make_git_repo(str(tmp_path / "proj"))
    cfg = _make_cfg(tmp_path, repo)
    app = build_asgi_app(cfg)
    headers = {
        "Authorization": f"Bearer {_issue_test_token(cfg)}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    with TestClient(app, base_url="https://handoff-linux.example.com") as client:
        calls = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "1.0"},
                },
            },
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "remote_workspace_list", "arguments": {}},
            },
        ]
        for payload in calls:
            res = client.post("/mcp", headers=headers, json=payload)
            assert res.status_code == 200, res.text
            # Stateless: every POST is self-contained, no session header is issued.
            assert res.headers.get("mcp-session-id") is None
            body = _jsonrpc_payload(res)
            assert body["id"] == payload["id"]
            assert "error" not in body


def test_status_tool_defaults_and_wait_clamp(tmp_path):
    repo = _make_git_repo(str(tmp_path / "proj"))
    cfg = _make_cfg(tmp_path, repo)
    mcp, _provider = build_mcp_server(cfg)

    tools = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
    status_tool = tools["remote_handoff_status"]
    assert status_tool.input_schema["properties"]["wait_seconds"]["default"] == 5
    assert "10s" in status_tool.description

    assert runner._MAX_WAIT_SECONDS == 10
    assert runner._clamp_wait(999) == 10
    assert runner._clamp_wait(5) == 5
    assert runner._clamp_wait(None) == 0
    assert runner._clamp_wait(-3) == 0


def _isolate_handoff_state(tmp_path, monkeypatch) -> None:
    """Point handoff.db / tasks dir at tmp_path so poll_status tests stay hermetic."""
    db_dir = tmp_path / "handoff_state" / "runs"
    tasks_dir = tmp_path / "handoff_state" / "tasks"
    db_dir.mkdir(parents=True)
    tasks_dir.mkdir(parents=True)
    monkeypatch.setattr(cli_core, "DB_DIR", str(db_dir))
    monkeypatch.setattr(cli_core, "DB_PATH", str(db_dir / "handoff.db"))
    monkeypatch.setattr(cli_core, "TASKS_DIR", str(tasks_dir))
    monkeypatch.setattr(
        runner,
        "task_paths",
        lambda rid: (
            str(tasks_dir / f"{rid}.prompt.md"),
            str(tasks_dir / f"{rid}.out.txt"),
            str(tasks_dir / f"{rid}.result.md"),
        ),
    )
    monkeypatch.setattr(runner, "get_db", lambda: cli_core.get_db())


def test_poll_status_async(tmp_path, monkeypatch):
    repo = _make_git_repo(str(tmp_path / "proj"))
    _make_cfg(tmp_path, repo)
    _isolate_handoff_state(tmp_path, monkeypatch)

    conn = cli_core.get_db()
    run_id, _uid, _jsonl = cli_core.create_run(conn, repo, "hi", "pi", session_id="s-1", slug="test")
    conn.execute("UPDATE runs SET status = 'running' WHERE run_id = ?", (run_id,))
    conn.commit()
    conn.close()

    # Pending row: waits out wait_seconds via asyncio.sleep, then reports running.
    started = time.monotonic()
    st = asyncio.run(runner.poll_status_async(run_id, wait_seconds=1))
    elapsed = time.monotonic() - started
    assert st["status"] == "running"
    assert st["session_id"] == "s-1"
    assert 0.5 <= elapsed < 2.5

    conn = cli_core.get_db()
    conn.execute("UPDATE runs SET status = 'success' WHERE run_id = ?", (run_id,))
    conn.commit()
    conn.close()

    # Terminal row: returns without sleeping.
    started = time.monotonic()
    st = asyncio.run(runner.poll_status_async(run_id, wait_seconds=9))
    assert st["status"] == "success"
    assert time.monotonic() - started < 1.0


def test_poll_status_async_returns_early_on_terminal(tmp_path, monkeypatch):
    repo = _make_git_repo(str(tmp_path / "proj"))
    _isolate_handoff_state(tmp_path, monkeypatch)

    conn = cli_core.get_db()
    run_id, _uid, _jsonl = cli_core.create_run(conn, repo, "hi", "pi", slug="test")
    conn.execute("UPDATE runs SET status = 'running' WHERE run_id = ?", (run_id,))
    conn.commit()
    conn.close()

    def _finish_later() -> None:
        time.sleep(0.3)
        conn = cli_core.get_db()
        conn.execute("UPDATE runs SET status = 'success' WHERE run_id = ?", (run_id,))
        conn.commit()
        conn.close()

    flipper = threading.Thread(target=_finish_later)
    flipper.start()
    started = time.monotonic()
    st = asyncio.run(runner.poll_status_async(run_id, wait_seconds=5))
    elapsed = time.monotonic() - started
    flipper.join()

    # Status flipped to terminal mid-poll: return early instead of waiting the full 5s.
    assert st["status"] == "success"
    assert elapsed < 2.0
