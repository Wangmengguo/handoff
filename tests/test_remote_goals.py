"""Tests for remote_mcp local Goals layer v1."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess

import pytest
import yaml

from cli import core as cli_core
from remote_mcp import config as rcfg
from remote_mcp.goals import list_goals, manage_goal, purge_goal


def _git_repo(path: str) -> str:
    os.makedirs(path, exist_ok=True)
    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=path, check=True)
    with open(os.path.join(path, "README.md"), "w", encoding="utf-8") as f:
        f.write("hi\n")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)
    return path


@pytest.fixture()
def env(tmp_path, monkeypatch):
    repo = _git_repo(str(tmp_path / "proj"))
    sub = os.path.join(repo, "sub", "deep")
    os.makedirs(sub)
    missing_handoff_db = tmp_path / "runs_missing" / "handoff.db"
    monkeypatch.setattr(cli_core, "DB_PATH", str(missing_handoff_db))
    cfg = rcfg.RemoteConfig(
        allowed_cwds=[repo],
        allowed_backends=["pi", "codex"],
        oauth_password_hash=rcfg.hash_password("pw", iterations=1_000),
        oauth_db_path=str(tmp_path / "oauth.db"),
        memory_db_path=str(tmp_path / "mem" / "memory.db"),
        goals_db_path=str(tmp_path / "goals" / "goals.db"),
        use_rex=False,
    )
    return cfg, repo, sub, tmp_path, missing_handoff_db


def _create(cfg, scope="global", title="目标", **kw):
    return manage_goal(cfg, action="create", scope=scope, title=title, **kw)


# 1. permissions / old yaml compat / roundtrip
def test_permissions_old_yaml_and_roundtrip(env):
    cfg, _, _, tmp_path, _ = env
    created = _create(cfg)
    assert created["ok"] is True
    assert created["id"].startswith("goal_") and len(created["id"]) == 17
    assert stat.S_IMODE(os.stat(cfg.goals_db_path).st_mode) == 0o600

    old_yaml = tmp_path / "remote.yaml"
    old_yaml.write_text(yaml.safe_dump({"listen_port": 8788, "allowed_cwds": []}), encoding="utf-8")
    assert rcfg.load_remote_config(str(old_yaml)).goals_db_path == rcfg.DEFAULT_GOALS_DB_PATH

    nondict_yaml = tmp_path / "remote3.yaml"
    nondict_yaml.write_text(yaml.safe_dump({"goals": "bogus"}), encoding="utf-8")
    assert rcfg.load_remote_config(str(nondict_yaml)).goals_db_path == rcfg.DEFAULT_GOALS_DB_PATH

    custom_yaml = tmp_path / "remote2.yaml"
    custom_yaml.write_text(yaml.safe_dump({"goals": {"db_path": str(tmp_path / "custom-goals.db")}}), encoding="utf-8")
    assert rcfg.load_remote_config(str(custom_yaml)).goals_db_path == str(tmp_path / "custom-goals.db")

    out = tmp_path / "roundtrip.yaml"
    rcfg.save_remote_config(cfg, str(out))
    loaded = rcfg.load_remote_config(str(out))
    assert loaded.goals_db_path == cfg.goals_db_path


# 2. create defaults + scope normalization / boundary
def test_create_defaults_and_scope(env):
    cfg, repo, sub, tmp_path, _ = env
    inbox = _create(cfg, title="收件箱目标")
    assert inbox["status"] == "inbox"
    assert inbox["round"] == 0
    active = _create(cfg, title="进行中", pi_first_run_id="1201-pi-01-x")
    assert active["status"] == "active"
    active2 = _create(cfg, title="last", last_run_id="1201-pi-02-x")
    assert active2["status"] == "active"

    scoped = _create(cfg, scope=sub, title="子目录目标")
    assert scoped["scope"] == os.path.realpath(repo)

    outside = tmp_path / "outside"
    outside.mkdir()
    with pytest.raises(rcfg.ValidationError):
        _create(cfg, scope=str(outside), title="越界")
    with pytest.raises(rcfg.ValidationError):
        _create(cfg, scope="", title="缺 scope")
    with pytest.raises(rcfg.ValidationError):
        _create(cfg, title="   ")
    with pytest.raises(rcfg.ValidationError):
        _create(cfg, title="x" * 121)
    with pytest.raises(rcfg.ValidationError):
        _create(cfg, title="坏 run", pi_first_run_id="../evil")
    with pytest.raises(rcfg.ValidationError):
        _create(cfg, title="长 next", next_action="x" * 501)


# 3. full state machine
def test_state_machine(env):
    cfg, _, _, _, _ = env
    g = _create(cfg, title="状态机", next_action="下一步", pi_first_run_id="1201-pi-01-a")
    gid = g["id"]

    blocked = manage_goal(cfg, action="block", goal_id=gid, blocker_reason="等确认")
    assert blocked["status"] == "blocked" and blocked["blocker_reason"] == "等确认"

    updated = manage_goal(cfg, action="update", goal_id=gid, next_action="继续推进")
    assert updated["status"] == "active"
    assert updated["blocker_reason"] == ""  # update clears blocker
    assert updated["next_action"] == "继续推进"

    waiting = manage_goal(cfg, action="wait_user", goal_id=gid, blocker_reason="请用户确认", next_action="等回复")
    assert waiting["status"] == "waiting_user" and waiting["blocker_reason"] == "请用户确认"

    # block replaces blocker
    blocked2 = manage_goal(cfg, action="block", goal_id=gid, blocker_reason="依赖未就绪")
    assert blocked2["status"] == "blocked" and blocked2["blocker_reason"] == "依赖未就绪"

    # update from blocked clears again, then done clears both fields
    manage_goal(cfg, action="update", goal_id=gid, next_action="收尾")
    done = manage_goal(cfg, action="done", goal_id=gid, delivery_note="测试通过")
    assert done["status"] == "done" and done["delivery_note"] == "测试通过"
    assert done["blocker_reason"] == "" and done["next_action"] == ""

    # done idempotent: original evidence untouched
    again = manage_goal(cfg, action="done", goal_id=gid, delivery_note="别覆盖")
    assert again["idempotent"] is True and again["delivery_note"] == "测试通过"

    # cross-terminal rejections
    with pytest.raises(rcfg.ValidationError):
        manage_goal(cfg, action="cancel", goal_id=gid, reason="取消")
    with pytest.raises(rcfg.ValidationError):
        manage_goal(cfg, action="update", goal_id=gid, next_action="x")
    with pytest.raises(rcfg.ValidationError):
        manage_goal(cfg, action="block", goal_id=gid, blocker_reason="x")

    # reopen clears delivery/blocker, keeps run_ids + round
    reopened = manage_goal(cfg, action="reopen", goal_id=gid, next_action="重开一步")
    assert reopened["status"] == "active"
    assert reopened["delivery_note"] == "" and reopened["blocker_reason"] == ""
    assert reopened["pi_first_run_id"] == "1201-pi-01-a"
    assert reopened["next_action"] == "重开一步"

    # reopen on open goal rejected
    with pytest.raises(rcfg.ValidationError):
        manage_goal(cfg, action="reopen", goal_id=gid)

    # cancel semantics
    g2 = _create(cfg, title="待取消", next_action="原下一步", pi_first_run_id="1201-pi-03-c")
    manage_goal(cfg, action="block", goal_id=g2["id"], blocker_reason="卡住")
    with pytest.raises(rcfg.ValidationError):
        manage_goal(cfg, action="cancel", goal_id=g2["id"], delivery_note="x", reason="y")
    with pytest.raises(rcfg.ValidationError):
        manage_goal(cfg, action="cancel", goal_id=g2["id"], delivery_note="只有它")
    canceled = manage_goal(cfg, action="cancel", goal_id=g2["id"], reason="需求变更")
    assert canceled["status"] == "canceled" and canceled["delivery_note"] == "需求变更"
    assert canceled["blocker_reason"] == "" and canceled["next_action"] == ""
    # cancel idempotent
    canceled2 = manage_goal(cfg, action="cancel", goal_id=g2["id"], reason="别的")
    assert canceled2["idempotent"] is True and canceled2["delivery_note"] == "需求变更"
    with pytest.raises(rcfg.ValidationError):
        manage_goal(cfg, action="done", goal_id=g2["id"], delivery_note="x")

    # invalid id / not found / bad action
    with pytest.raises(rcfg.ValidationError):
        manage_goal(cfg, action="update", goal_id="goal_xyz", next_action="x")
    with pytest.raises(rcfg.ValidationError):
        manage_goal(cfg, action="update", goal_id="goal_000000000000", next_action="x")
    with pytest.raises(rcfg.ValidationError):
        manage_goal(cfg, action="bogus", goal_id=gid)


# 4. round monotonic
def test_round_monotonic(env):
    cfg, _, _, _, _ = env
    with pytest.raises(rcfg.ValidationError):
        _create(cfg, title="round 超限", round=101)
    g = _create(cfg, title="轮次", round=1)
    gid = g["id"]
    assert g["round"] == 1
    same = manage_goal(cfg, action="update", goal_id=gid, round=1)
    assert same["round"] == 1
    up = manage_goal(cfg, action="update", goal_id=gid, round=3)
    assert up["round"] == 3
    with pytest.raises(rcfg.ValidationError):
        manage_goal(cfg, action="update", goal_id=gid, round=2)
    with pytest.raises(rcfg.ValidationError):
        manage_goal(cfg, action="update", goal_id=gid, round=101)
    # round=-1 means unspecified: unchanged
    unchanged = manage_goal(cfg, action="update", goal_id=gid, next_action="推进")
    assert unchanged["round"] == 3


# 5. list scope/status/sort/pagination
def test_list_scope_status_sort_pagination(env):
    cfg, repo, sub, _, _ = env
    inbox = _create(cfg, title="inbox 页")
    active = _create(cfg, title="active 页", pi_first_run_id="1201-pi-01-a")
    waiting = _create(cfg, title="waiting 页")
    manage_goal(cfg, action="wait_user", goal_id=waiting["id"], blocker_reason="等")
    blocked = _create(cfg, title="blocked 页")
    manage_goal(cfg, action="block", goal_id=blocked["id"], blocker_reason="堵")
    done_g = _create(cfg, title="done 页")
    manage_goal(cfg, action="done", goal_id=done_g["id"], delivery_note="完")
    canceled_g = _create(cfg, title="canceled 页")
    manage_goal(cfg, action="cancel", goal_id=canceled_g["id"], reason="取消")
    repo_g = _create(cfg, scope=repo, title="repo 页")
    other_repo = _create(cfg, scope=sub, title="子目录页")  # normalized to repo

    # global (cwd="") sees everything; open default excludes terminal
    all_open = list_goals(cfg)
    assert all_open["total"] == 6  # inbox, active, waiting, blocked, repo_g, other_repo
    titles = {g["title"] for g in all_open["goals"]}
    assert "done 页" not in titles and "canceled 页" not in titles

    # scope filtering: global + repo
    scoped = list_goals(cfg, cwd=sub)
    scoped_titles = {g["title"] for g in scoped["goals"]}
    assert scoped_titles == {"inbox 页", "active 页", "waiting 页", "blocked 页", "repo 页", "子目录页"}

    # sort priority with status=all
    everything = list_goals(cfg, cwd=repo, status="all")
    statuses = [g["status"] for g in everything["goals"]]
    assert statuses[0] == "active"
    assert statuses.index("waiting_user") < statuses.index("blocked") < statuses.index("inbox")
    assert statuses.index("inbox") < statuses.index("done") < statuses.index("canceled")

    # specific statuses, dedupe
    specific = list_goals(cfg, status="done,done,canceled")
    assert specific["total"] == 2
    assert {g["status"] for g in specific["goals"]} == {"done", "canceled"}

    with pytest.raises(rcfg.ValidationError):
        list_goals(cfg, status="open,active")
    with pytest.raises(rcfg.ValidationError):
        list_goals(cfg, status="all,done")
    with pytest.raises(rcfg.ValidationError):
        list_goals(cfg, status="bogus")

    # pagination
    page1 = list_goals(cfg, status="all", limit=2, offset=0)
    assert page1["total"] == 8 and len(page1["goals"]) == 2 and page1["has_more"] is True
    assert page1["offset"] == 0 and page1["limit"] == 2
    last = list_goals(cfg, status="all", limit=2, offset=7)
    assert len(last["goals"]) == 1 and last["has_more"] is False
    clamped = list_goals(cfg, limit=999)
    assert clamped["limit"] == 50


def _make_handoff_db(path, rows):
    os.makedirs(os.path.dirname(str(path)), exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE runs (run_id TEXT PRIMARY KEY, status TEXT NOT NULL, seq INTEGER)")
    conn.executemany("INSERT INTO runs (run_id, status, seq) VALUES (?, ?, ?)", rows)
    conn.commit()
    conn.close()


# 6. read-only run lookup
def test_run_lookup_exact_no_seq_fallback(env, monkeypatch):
    cfg, _, _, tmp_path, _ = env
    db_path = tmp_path / "runs" / "handoff.db"
    _make_handoff_db(db_path, [("1201-pi-01-a", "success", 42), ("run-42", "running", 42)])
    monkeypatch.setattr(cli_core, "DB_PATH", str(db_path))
    _create(cfg, title="精确命中", last_run_id="1201-pi-01-a")
    _create(cfg, title="数字串不回退", last_run_id="42")
    result = list_goals(cfg)
    by_title = {g["title"]: g for g in result["goals"]}
    assert by_title["精确命中"]["last_run_status"] == "success"
    # numeric string must not fall back to seq/status lookup
    assert by_title["数字串不回退"]["last_run_status"] is None
    assert "run_lookup_warning" not in result


def test_run_lookup_missing_row_no_warning_and_missing_db_not_created(env, monkeypatch):
    cfg, _, _, tmp_path, missing_db = env
    _create(cfg, title="查无此行", last_run_id="9999-zz-99-none")
    # DB missing entirely: no file created, graceful warning
    result = list_goals(cfg)
    assert result["goals"][0]["last_run_status"] is None
    assert "run_lookup_warning" in result
    assert not missing_db.exists()

    # DB exists but no matching row: no warning
    db_path = tmp_path / "exists.db"
    _make_handoff_db(db_path, [("other-run", "success", 1)])
    monkeypatch.setattr(cli_core, "DB_PATH", str(db_path))
    result2 = list_goals(cfg)
    assert result2["goals"][0]["last_run_status"] is None
    assert "run_lookup_warning" not in result2


def test_run_lookup_corrupt_and_missing_table_degrade(env, monkeypatch):
    cfg, _, _, tmp_path, _ = env
    _create(cfg, title="坏库目标", last_run_id="1201-pi-01-a")

    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"this is not sqlite at all")
    monkeypatch.setattr(cli_core, "DB_PATH", str(corrupt))
    result = list_goals(cfg)
    assert result["total"] == 1
    assert result["goals"][0]["last_run_status"] is None
    assert "run_lookup_warning" in result

    notabled = tmp_path / "notable.db"
    conn = sqlite3.connect(str(notabled))
    conn.execute("CREATE TABLE other (x TEXT)")
    conn.commit()
    conn.close()
    monkeypatch.setattr(cli_core, "DB_PATH", str(notabled))
    result2 = list_goals(cfg)
    assert result2["goals"][0]["last_run_status"] is None
    assert "run_lookup_warning" in result2


# 7. CLI goal list / purge smoke
def test_cli_goal_list_and_purge(env, tmp_path, capsys):
    from remote_mcp import cli as rcli

    cfg, _, _, _, _ = env
    g = _create(cfg, title="CLI 目标")
    cfg_file = tmp_path / "remote.yaml"
    rcfg.save_remote_config(cfg, str(cfg_file))
    assert rcfg.load_remote_config(str(cfg_file)).goals_db_path == cfg.goals_db_path

    assert rcli.main(["goal", "list", "--config", str(cfg_file)]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["total"] == 1 and listed["goals"][0]["id"] == g["id"]

    assert rcli.main(["goal", "list", "--config", str(cfg_file), "--status", "all", "--limit", "5"]) == 0
    capsys.readouterr()

    assert rcli.main(["goal", "purge", g["id"], "--config", str(cfg_file)]) == 0
    assert g["id"] in capsys.readouterr().out
    assert purge_goal(cfg, g["id"]) is False
    assert rcli.main(["goal", "purge", g["id"], "--config", str(cfg_file)]) == 1
    capsys.readouterr()
    with pytest.raises(rcfg.ValidationError):
        purge_goal(cfg, "goal_bad")
