"""Tests for notify v1: sidecars, terminal filtering, retries, token redaction."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import time
import urllib.error
from datetime import datetime

import pytest
from starlette.testclient import TestClient

from cli import core as cli_core
from remote_mcp import notify as ntf
from remote_mcp import runner
from remote_mcp import config as rcfg
from remote_mcp.server import build_asgi_app


def _make_cfg(tmp_path, **overrides) -> rcfg.RemoteConfig:
    kwargs = dict(
        listen_host="127.0.0.1",
        listen_port=8788,
        public_base_url="https://example.com",
        allowed_cwds=[str(tmp_path)],
        allowed_backends=["pi", "codex"],
        oauth_password_hash=rcfg.hash_password("s3cret-pass", iterations=10_000),
        oauth_db_path=str(tmp_path / "remote_oauth.db"),
        artifacts_dir=str(tmp_path / "artifacts"),
        goals_db_path=str(tmp_path / "goals.db"),
        use_rex=False,
    )
    kwargs.update(overrides)
    return rcfg.RemoteConfig(**kwargs)


def _setup_state(tmp_path):
    tasks_dir = tmp_path / "tasks"
    db_dir = tmp_path / "runs"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    db_dir.mkdir(parents=True, exist_ok=True)
    db_path = db_dir / "handoff.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE runs (run_id TEXT UNIQUE, status TEXT, backend TEXT, cwd TEXT, created_at TEXT)"
    )
    conn.commit()
    conn.close()
    return str(tasks_dir), str(db_path)


def _add_run(
    db_path: str,
    run_id: str,
    status: str,
    backend: str = "pi",
    cwd: str = "/work/proj",
    created_at: str = "",
):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT OR REPLACE INTO runs (run_id, status, backend, cwd, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (run_id, status, backend, cwd, created_at),
    )
    conn.commit()
    conn.close()


def _read_sidecar(tasks_dir: str, run_id: str) -> dict:
    with open(os.path.join(tasks_dir, f"{run_id}.notify.json"), encoding="utf-8") as f:
        return json.load(f)


def _ok_sender(calls: list):
    def sender(token, chat_id, text):
        calls.append({"token": token, "chat_id": chat_id, "text": text})
        return True, ""

    return sender


def test_enqueue_disabled_creates_nothing_enabled_creates_0600(tmp_path):
    tasks_dir, _db = _setup_state(tmp_path)
    disabled = _make_cfg(tmp_path, notify_enabled=False)
    assert ntf.enqueue_notify(disabled, "run-off", "pi", "/work/proj", tasks_dir=tasks_dir) is None
    assert not os.path.exists(os.path.join(tasks_dir, "run-off.notify.json"))
    assert os.listdir(tasks_dir) == []

    enabled = _make_cfg(tmp_path, notify_enabled=True)
    path = ntf.enqueue_notify(enabled, "run-on", "codex", "/work/proj", tasks_dir=tasks_dir)
    assert path is not None and os.path.isfile(path)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    data = _read_sidecar(tasks_dir, "run-on")
    assert data["run_id"] == "run-on"
    assert data["backend"] == "codex"
    assert data["cwd"] == "/work/proj"
    assert data["attempts"] == 0
    assert abs(data["dispatched_at"] - time.time()) < 5
    # Enabling never backfills history: only the just-enqueued file exists.
    assert [n for n in os.listdir(tasks_dir) if n.endswith(".notify.json")] == ["run-on.notify.json"]


def test_runner_launch_enqueue_only_when_enabled(tmp_path, monkeypatch):
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir(parents=True)
    monkeypatch.setattr(
        runner,
        "task_paths",
        lambda rid: (
            str(tasks_dir / f"{rid}.prompt.md"),
            str(tasks_dir / f"{rid}.out.txt"),
            str(tasks_dir / f"{rid}.result.md"),
        ),
    )

    class _FakeProc:
        pid = 424242

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *a, **k: _FakeProc())
    cmd = ["handoff", "run", "--backend", "pi", "--cwd", str(tmp_path), "p"]

    meta = runner._launch_async(
        _make_cfg(tmp_path, notify_enabled=False), "run-off-launch", str(tmp_path), cmd, backend="pi"
    )
    assert meta["runner"] == "detached"
    assert not os.path.exists(tasks_dir / "run-off-launch.notify.json")

    meta = runner._launch_async(
        _make_cfg(tmp_path, notify_enabled=True), "run-on-launch", str(tmp_path), cmd, backend="pi"
    )
    assert meta["runner"] == "detached"
    sidecar = tasks_dir / "run-on-launch.notify.json"
    assert sidecar.is_file()
    assert stat.S_IMODE(os.stat(sidecar).st_mode) == 0o600
    data = json.loads(sidecar.read_text(encoding="utf-8"))
    assert data["backend"] == "pi"
    assert data["attempts"] == 0


def test_short_success_skipped_long_success_notified(tmp_path):
    tasks_dir, db_path = _setup_state(tmp_path)
    cfg = _make_cfg(tmp_path, notify_enabled=True, notify_min_elapsed_seconds=30)
    calls: list = []
    sender = _ok_sender(calls)

    ntf.enqueue_notify(cfg, "short-ok", "pi", "/work/proj", tasks_dir=tasks_dir)
    _add_run(db_path, "short-ok", "success")
    with open(os.path.join(tasks_dir, "short-ok.result.md"), "w", encoding="utf-8") as f:
        f.write("done quickly")
    summary = ntf.process_pending_notifications(cfg, db_path=db_path, tasks_dir=tasks_dir, sender=sender)
    assert summary["skipped"] == 1
    assert calls == []
    assert _read_sidecar(tasks_dir, "short-ok")["skipped"] == "short_success"

    # Long-running success: dispatched long ago -> must notify.
    ntf.enqueue_notify(cfg, "long-ok", "codex", "/work/proj", tasks_dir=tasks_dir)
    data = _read_sidecar(tasks_dir, "long-ok")
    data["dispatched_at"] = time.time() - 3600
    with open(os.path.join(tasks_dir, "long-ok.notify.json"), "w", encoding="utf-8") as f:
        json.dump(data, f)
    _add_run(db_path, "long-ok", "success", backend="codex")
    with open(os.path.join(tasks_dir, "long-ok.result.md"), "w", encoding="utf-8") as f:
        f.write("all done\nsecond line")
    ntf.process_pending_notifications(cfg, db_path=db_path, tasks_dir=tasks_dir, sender=sender)
    assert len(calls) == 1
    text = calls[0]["text"]
    assert text.startswith("✅ 任务完成\n")
    assert "目标：long-ok" in text
    assert "long-ok" in text
    assert "codex 审阅" in text
    assert "proj" in text  # cwd basename
    assert "all done" in text and "second line" in text
    assert "结果：" in text
    assert "notified_at" in _read_sidecar(tasks_dir, "long-ok")
    # Already-notified sidecars are never resent.
    ntf.process_pending_notifications(cfg, db_path=db_path, tasks_dir=tasks_dir, sender=sender)
    assert len(calls) == 1


def test_short_error_and_interrupted_still_notified(tmp_path):
    tasks_dir, db_path = _setup_state(tmp_path)
    cfg = _make_cfg(tmp_path, notify_enabled=True, notify_min_elapsed_seconds=30)
    calls: list = []
    sender = _ok_sender(calls)
    for run_id, status in (("short-err", "error"), ("short-int", "interrupted")):
        ntf.enqueue_notify(cfg, run_id, "pi", "/work/proj", tasks_dir=tasks_dir)
        _add_run(db_path, run_id, status)
        with open(os.path.join(tasks_dir, f"{run_id}.result.md"), "w", encoding="utf-8") as f:
            f.write(f"boom {status}")
        ntf.process_pending_notifications(cfg, db_path=db_path, tasks_dir=tasks_dir, sender=sender)
        data = _read_sidecar(tasks_dir, run_id)
        assert "skipped" not in data
        assert "notified_at" in data
    assert len(calls) == 2
    assert calls[0]["text"].startswith("❌ 任务失败\n")
    assert "boom error" in calls[0]["text"]
    assert calls[1]["text"].startswith("⚠️ 任务已中止\n")
    assert "boom interrupted" in calls[1]["text"]


def test_result_wait_defers_two_rounds_and_summary_limits(tmp_path):
    tasks_dir, db_path = _setup_state(tmp_path)
    cfg = _make_cfg(tmp_path, notify_enabled=True, notify_min_elapsed_seconds=0)
    calls: list = []
    sender = _ok_sender(calls)
    ntf.enqueue_notify(cfg, "defer-run", "pi", "/work/proj", tasks_dir=tasks_dir)
    _add_run(db_path, "defer-run", "error")
    # Header marker sits beyond the last-4096 window of .out.txt.
    out_text = "HEADMARKER " + ("x" * 6000) + " TAILMARKER failure details"
    with open(os.path.join(tasks_dir, "defer-run.out.txt"), "w", encoding="utf-8") as f:
        f.write(out_text)

    ntf.process_pending_notifications(cfg, db_path=db_path, tasks_dir=tasks_dir, sender=sender)
    assert calls == []
    assert _read_sidecar(tasks_dir, "defer-run")["result_wait_retries"] == 1
    ntf.process_pending_notifications(cfg, db_path=db_path, tasks_dir=tasks_dir, sender=sender)
    assert calls == []
    assert _read_sidecar(tasks_dir, "defer-run")["result_wait_retries"] == 2
    # Third round: retries exhausted, send using .out.txt tail (last 4KB, 300 chars).
    ntf.process_pending_notifications(cfg, db_path=db_path, tasks_dir=tasks_dir, sender=sender)
    assert len(calls) == 1
    text = calls[0]["text"]
    assert "HEADMARKER" not in text
    assert "TAILMARKER" not in text  # tail marker is >300 chars past the window start... summary truncated to 300
    assert "notified_at" in _read_sidecar(tasks_dir, "defer-run")


def test_non_terminal_and_missing_row_skipped(tmp_path):
    tasks_dir, db_path = _setup_state(tmp_path)
    cfg = _make_cfg(tmp_path, notify_enabled=True)
    calls: list = []
    sender = _ok_sender(calls)
    ntf.enqueue_notify(cfg, "still-running", "pi", "/work/proj", tasks_dir=tasks_dir)
    _add_run(db_path, "still-running", "running")
    ntf.enqueue_notify(cfg, "no-row", "pi", "/work/proj", tasks_dir=tasks_dir)
    before = _read_sidecar(tasks_dir, "still-running")
    summary = ntf.process_pending_notifications(cfg, db_path=db_path, tasks_dir=tasks_dir, sender=sender)
    assert calls == []
    assert _read_sidecar(tasks_dir, "still-running") == before
    assert "notified_at" not in _read_sidecar(tasks_dir, "no-row")
    assert summary["pending"] == 2


def test_failure_retries_three_times_and_token_never_leaks(tmp_path, monkeypatch):
    tasks_dir, db_path = _setup_state(tmp_path)
    secret_token = "999999:TOPSECRETTOKEN"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", secret_token)
    cfg = _make_cfg(
        tmp_path,
        notify_enabled=True,
        notify_telegram_chat_id="12345",
        notify_min_elapsed_seconds=0,
    )

    def fake_urlopen(request, timeout=None):
        raise urllib.error.URLError(
            f"urlopen error https://api.telegram.org/bot{secret_token}/sendMessage"
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    ok, code = ntf.send_telegram(secret_token, "12345", "hello")
    assert (ok, code) == (False, "network_error")
    assert "TOPSECRETTOKEN" not in code

    def fake_http(request, timeout=None):
        raise urllib.error.HTTPError(
            f"https://api.telegram.org/bot{secret_token}/sendMessage",
            401,
            "Unauthorized",
            hdrs=None,
            fp=None,
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_http)
    ok, code = ntf.send_telegram(secret_token, "12345", "hello")
    assert (ok, code) == (False, "http_401")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    ntf.enqueue_notify(cfg, "fail-run", "pi", "/work/proj", tasks_dir=tasks_dir)
    _add_run(db_path, "fail-run", "success")
    with open(os.path.join(tasks_dir, "fail-run.result.md"), "w", encoding="utf-8") as f:
        f.write("result")
    for expected_attempts in (1, 2, 3):
        summary = ntf.process_pending_notifications(cfg, db_path=db_path, tasks_dir=tasks_dir)
        data = _read_sidecar(tasks_dir, "fail-run")
        assert data["attempts"] == expected_attempts
        with open(os.path.join(tasks_dir, "fail-run.notify.json"), encoding="utf-8") as f:
            raw = f.read()
        assert "TOPSECRETTOKEN" not in raw
        assert "api.telegram.org" not in raw
        if expected_attempts < 3:
            assert "failed_reason" not in data
    data = _read_sidecar(tasks_dir, "fail-run")
    assert data["failed_reason"] == "network_error"
    assert summary["failed"] == 1
    # Terminal failed sidecars are never retried again.
    ntf.process_pending_notifications(cfg, db_path=db_path, tasks_dir=tasks_dir)
    assert _read_sidecar(tasks_dir, "fail-run")["attempts"] == 3


def test_env_token_priority_over_yaml_fallback(tmp_path, monkeypatch):
    cfg = _make_cfg(
        tmp_path,
        notify_telegram_bot_token_env="TELEGRAM_BOT_TOKEN",
        notify_telegram_bot_token="yaml-plain-token",
    )
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "env-token-wins")
    assert ntf.resolve_bot_token(cfg) == "env-token-wins"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
    assert ntf.resolve_bot_token(cfg) == "yaml-plain-token"
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    assert ntf.resolve_bot_token(cfg) == "yaml-plain-token"

    custom = _make_cfg(tmp_path, notify_telegram_bot_token_env="MY_BOT_TOKEN", notify_telegram_bot_token="fb")
    monkeypatch.setenv("MY_BOT_TOKEN", "custom-env")
    assert ntf.resolve_bot_token(custom) == "custom-env"


def test_send_test_notification_uses_sender_without_touching_tasks(tmp_path, monkeypatch):
    tasks_dir, _db = _setup_state(tmp_path)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "env-token")
    cfg = _make_cfg(tmp_path, notify_enabled=True, notify_telegram_chat_id="777")
    calls: list = []
    ok, code = ntf.send_test_notification(cfg, sender=_ok_sender(calls))
    assert ok is True
    assert calls[0]["token"] == "env-token"
    assert calls[0]["chat_id"] == "777"
    assert "test" in calls[0]["text"].lower()
    assert os.listdir(tasks_dir) == []

    def bad_sender(token, chat_id, text):
        raise RuntimeError(f"boom bot{token} SECRETLEAK")

    ok, code = ntf.send_test_notification(cfg, sender=bad_sender)
    assert ok is False
    assert "SECRETLEAK" not in code and "env-token" not in code


def test_terminal_statuses_constant():
    assert ntf.TERMINAL_STATUSES == {
        "success", "error", "interrupted", "failed", "canceled", "aborted"
    }


def test_build_asgi_app_nested_lifespan_mcp_and_watcher_cancel(tmp_path, monkeypatch):
    tasks_dir_str, db_path_str = _setup_state(tmp_path)
    monkeypatch.setattr(cli_core, "TASKS_DIR", tasks_dir_str)
    monkeypatch.setattr(cli_core, "DB_PATH", db_path_str)
    cfg = _make_cfg(
        tmp_path,
        notify_enabled=True,
        notify_poll_interval_seconds=5,
        notify_telegram_chat_id="1",
    )
    app = build_asgi_app(cfg)
    with TestClient(app, base_url="https://example.com") as client:
        assert client.get("/healthz").status_code == 200
        # /mcp still served (unauthenticated -> 401 + PRM header from real lifespan).
        resp = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        assert resp.status_code == 401
    # Context exit above proves the nested lifespan cancelled the watcher cleanly
    # (a leaked watcher task would hang TestClient shutdown).

def _setup_goals_db(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE goals ("
        "id TEXT PRIMARY KEY, title TEXT, pi_first_run_id TEXT, "
        "codex_first_run_id TEXT, last_run_id TEXT, updated_at TEXT)"
    )
    for row in rows:
        conn.execute(
            "INSERT INTO goals (id, title, pi_first_run_id, codex_first_run_id, last_run_id, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            row,
        )
    conn.commit()
    conn.close()


def test_clean_markdown_summary_strips_formatting_and_keeps_lines():
    raw = (
        "## 结论\n"
        "\n"
        "**完成了** __重点__ `notify.py` 的改动\n"
        "- 第一项\n"
        "* 第二项\n"
        "• 第三项\n"
        "---\n"
        "更多内容\n"
    )
    cleaned = ntf._clean_markdown_summary(raw)
    lines = cleaned.splitlines()
    assert 2 <= len(lines) <= 3
    assert "\n" in cleaned
    assert "#" not in cleaned
    assert "**" not in cleaned and "__" not in cleaned and "`" not in cleaned
    assert lines[0] == "结论"
    assert "完成了 重点 notify.py 的改动" in lines
    assert all(not ln.startswith(("-", "*", "•")) for ln in lines)
    assert "---" not in cleaned

    fenced = ntf._clean_markdown_summary("```bash\necho hi\n```\nplain `inline`")
    assert "```" not in fenced and "`" not in fenced
    assert "echo hi" in fenced
    assert "plain inline" in fenced


def test_clean_markdown_summary_shortens_long_hex_only():
    long_hex = "0123456789abcdef0123456789abcdef"
    short_hex = "0123456789abcdef"
    cleaned = ntf._clean_markdown_summary(f"commit {long_hex}\nshort {short_hex}")
    assert long_hex not in cleaned
    assert "01234567…cdef" in cleaned
    assert short_hex in cleaned


def test_goal_title_lookup_matches_all_columns_and_falls_back(tmp_path):
    goals_path = tmp_path / "goals.db"
    _setup_goals_db(
        goals_path,
        [
            ("goal_000000000001", "Pi 目标", "run-pi", "", "", "2026-12-19T10:00:00Z"),
            ("goal_000000000002", "Codex 目标", "", "run-codex", "", "2026-12-19T11:00:00Z"),
            ("goal_000000000003", "旧目标", "", "", "run-last", "2026-12-19T09:00:00Z"),
            ("goal_000000000004", "最新目标", "", "", "run-last", "2026-12-19T12:00:00Z"),
        ],
    )
    cfg = _make_cfg(tmp_path, goals_db_path=str(goals_path))
    assert ntf._lookup_goal_title(cfg, "run-pi") == "Pi 目标"
    assert ntf._lookup_goal_title(cfg, "run-codex") == "Codex 目标"
    assert ntf._lookup_goal_title(cfg, "run-last") == "最新目标"
    assert ntf._lookup_goal_title(cfg, "run-missing") == ""
    assert ntf._fallback_task_slug("1219-pi-09-tg-notify-recon") == "tg-notify-recon"
    assert ntf._fallback_task_slug("already-slug") == "already-slug"


def test_goal_title_lookup_missing_corrupt_and_missing_table_degrade(tmp_path):
    missing_cfg = _make_cfg(tmp_path, goals_db_path=str(tmp_path / "missing.db"))
    assert ntf._lookup_goal_title(missing_cfg, "run-x") == ""
    assert not (tmp_path / "missing.db").exists()

    corrupt_path = tmp_path / "corrupt.db"
    corrupt_path.write_bytes(b"not a sqlite database")
    corrupt_cfg = _make_cfg(tmp_path, goals_db_path=str(corrupt_path))
    assert ntf._lookup_goal_title(corrupt_cfg, "run-x") == ""

    empty_path = tmp_path / "empty.db"
    sqlite3.connect(str(empty_path)).close()
    empty_cfg = _make_cfg(tmp_path, goals_db_path=str(empty_path))
    assert ntf._lookup_goal_title(empty_cfg, "run-x") == ""


def test_time_and_duration_formatting():
    assert ntf._format_elapsed(59) == "耗时 59 秒"
    assert ntf._format_elapsed(166) == "耗时 2 分 46 秒"
    assert ntf._format_elapsed(120) == "耗时 2 分"
    ts = datetime(2026, 12, 19, 20, 19).timestamp()
    assert ntf._format_dispatch_time(ts) == "12-19 20:19"
    assert ntf._format_dispatch_time(None, "2026-12-19 20:19:00") == "12-19 20:19"


def test_message_formatting_chinese_sections_roles_and_slug_fallback():
    ts = datetime(2026, 12, 19, 20, 19).timestamp()
    msg = ntf._format_message(
        "success",
        "1219-pi-09-tg-notify-recon",
        "pi",
        "/home/arnold_wang/Projects",
        166,
        "## 结果\n**完成** `notify.py` 改动\n---\n- 已通过测试",
        goal_title="",
        dispatched_at=ts,
    )
    lines = msg.splitlines()
    assert lines[0] == "✅ 任务完成"
    assert "目标：tg-notify-recon" in lines
    assert "时间：12-19 20:19 · 耗时 2 分 46 秒" in lines
    assert "结果：" in lines
    assert "完成 notify.py 改动" in lines
    assert lines[-1] == "Projects · pi 实施 · 1219-pi-09-tg-notify-recon"

    stored = ntf._format_message(
        "error", "run-x", "codex", "/work/Repo", 59, "", goal_title="真实目标", dispatched_at=ts
    )
    assert stored.startswith("❌ 任务失败\n")
    assert "目标：真实目标" in stored
    assert "结果：（无输出）" in stored
    assert "耗时 59 秒" in stored
    assert stored.splitlines()[-1] == "Repo · codex 审阅 · run-x"

    fallback = ntf._format_message("canceled", "run-y", "unknown-be", "", 60, "", dispatched_at=ts)
    assert fallback.startswith("🚫 任务已取消\n")
    assert fallback.splitlines()[-1] == "unknown-be · run-y"
    assert ntf._backend_role("pi") == "pi 实施"
    assert ntf._backend_role("codex") == "codex 审阅"
    assert ntf._backend_role("other") == "other"
    assert ntf._status_headline("weird") == "ℹ️ 任务结束（weird）"
    assert ntf._status_headline("aborted") == "🛑 任务已中断"
    assert ntf._status_headline("failed") == "❌ 任务失败"
    assert ntf._status_headline("interrupted") == "⚠️ 任务已中止"


def test_process_notifications_uses_goal_title_and_survives_corrupt_goals(tmp_path):
    tasks_dir, db_path = _setup_state(tmp_path)
    goals_path = tmp_path / "goals.db"
    _setup_goals_db(
        goals_path,
        [("goal_000000000009", "目标标题", "1219-pi-09-linked", "", "", "2026-12-19T10:00:00Z")],
    )
    cfg = _make_cfg(
        tmp_path,
        notify_enabled=True,
        goals_db_path=str(goals_path),
        notify_min_elapsed_seconds=0,
    )
    calls: list = []
    sender = _ok_sender(calls)
    run_id = "1219-pi-09-linked"
    ntf.enqueue_notify(cfg, run_id, "pi", "/work/Projects", tasks_dir=tasks_dir)
    _add_run(db_path, run_id, "error", backend="pi", cwd="/work/Projects")
    with open(os.path.join(tasks_dir, f"{run_id}.result.md"), "w", encoding="utf-8") as f:
        f.write("## 失败原因\n**构建错误**\n- 第 1 行")
    ntf.process_pending_notifications(cfg, db_path=db_path, tasks_dir=tasks_dir, sender=sender)
    assert len(calls) == 1
    assert calls[0]["text"].startswith("❌ 任务失败\n")
    assert "目标：目标标题" in calls[0]["text"]

    corrupt = tmp_path / "goals-corrupt.db"
    corrupt.write_bytes(b"broken")
    cfg2 = _make_cfg(
        tmp_path,
        notify_enabled=True,
        goals_db_path=str(corrupt),
        notify_min_elapsed_seconds=0,
    )
    run2 = "1219-codex-10-corrupt"
    ntf.enqueue_notify(cfg2, run2, "codex", "/work/Projects", tasks_dir=tasks_dir)
    _add_run(db_path, run2, "error", backend="codex", cwd="/work/Projects")
    with open(os.path.join(tasks_dir, f"{run2}.result.md"), "w", encoding="utf-8") as f:
        f.write("failed")
    ntf.process_pending_notifications(cfg2, db_path=db_path, tasks_dir=tasks_dir, sender=sender)
    assert len(calls) == 2
    assert "目标：corrupt" in calls[1]["text"]


def test_clean_markdown_summary_flattens_restart_table():
    raw = (
        "Restart summary — handoff-remote-mcp.service\n"
        "| Item | Value |\n"
        "|---|---|\n"
        "| Status | active |\n"
        "| Health | HTTP/1.1 200 OK |\n"
    )
    cleaned = ntf._clean_markdown_summary(raw)
    assert cleaned == (
        "Restart summary — handoff-remote-mcp.service\n"
        "Status: active\n"
        "Health: HTTP/1.1 200 OK"
    )
    assert "| Item | Value |" not in cleaned
    assert "|---|" not in cleaned
    assert "Status: active" in cleaned
    assert "Health: HTTP/1.1 200 OK" in cleaned


def test_clean_markdown_summary_drops_generic_table_headers_and_alignment_rows():
    header_rows = (
        "| Item | Value |",
        "| Field | Value |",
        "| Key | Value |",
        "| Metric | Value |",
        "| Check | Result |",
        "| 项 | 值 |",
        "| 项目 | 内容 |",
        "| 字段 | 值 |",
        "| 指标 | 值 |",
        "| fIeLd | VALUE |",
    )
    for header in header_rows:
        cleaned = ntf._clean_markdown_summary(
            f"Restart summary\n{header}\n| :---: | ---: |\n--- | ---\n| Status | active |"
        )
        assert cleaned == "Restart summary\nStatus: active"
        assert "|" not in cleaned
        assert ":---" not in cleaned


def test_clean_markdown_summary_flattens_three_column_table_rows():
    raw = (
        "Head\n"
        "| api | ok | 12ms |\n"
        "| **sha** | `0123456789abcdef0123456789abcdef` | 3ms |\n"
    )
    cleaned = ntf._clean_markdown_summary(raw)
    assert cleaned == (
        "Head\n"
        "api · ok · 12ms\n"
        "sha · 01234567…cdef · 3ms"
    )
