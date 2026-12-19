"""Tests for remote_mcp local memory layer v1."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess

import pytest
import yaml

from remote_mcp import config as rcfg
from remote_mcp.memory import (
    manage_memory,
    normalize_scope,
    purge_memory,
    recall_memories,
    save_memory,
)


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
def env(tmp_path):
    repo = _git_repo(str(tmp_path / "proj"))
    sub = os.path.join(repo, "sub", "deep")
    os.makedirs(sub)
    cfg = rcfg.RemoteConfig(
        allowed_cwds=[repo],
        allowed_backends=["pi", "codex"],
        oauth_password_hash=rcfg.hash_password("pw", iterations=1_000),
        oauth_db_path=str(tmp_path / "oauth.db"),
        memory_db_path=str(tmp_path / "mem" / "memory.db"),
        use_rex=False,
    )
    return cfg, repo, sub


def _save_active(cfg, scope, topic, summary="结论", kind="preference", **kw):
    return save_memory(cfg, scope=scope, kind=kind, topic_key=topic, summary=summary, status="active", **kw)


def test_db_permissions_and_old_yaml_compat(env, tmp_path):
    cfg, _, _ = env
    result = _save_active(cfg, "global", "perm-check")
    assert result["ok"] is True
    assert result["id"].startswith("mem_") and len(result["id"]) == 16
    mode = stat.S_IMODE(os.stat(cfg.memory_db_path).st_mode)
    assert mode == 0o600

    old_yaml = tmp_path / "remote.yaml"
    old_yaml.write_text(yaml.safe_dump({"listen_port": 8788, "allowed_cwds": []}), encoding="utf-8")
    loaded = rcfg.load_remote_config(str(old_yaml))
    assert loaded.memory_db_path == rcfg.DEFAULT_MEMORY_DB_PATH

    custom_yaml = tmp_path / "remote2.yaml"
    custom_yaml.write_text(
        yaml.safe_dump({"memory": {"db_path": str(tmp_path / "custom.db")}}), encoding="utf-8"
    )
    assert rcfg.load_remote_config(str(custom_yaml)).memory_db_path == str(tmp_path / "custom.db")


def test_scope_normalization_subdir_and_boundary(env, tmp_path):
    cfg, repo, sub = env
    assert normalize_scope(cfg, "global") == "global"
    assert normalize_scope(cfg, repo) == os.path.realpath(repo)
    assert normalize_scope(cfg, sub) == os.path.realpath(repo)
    outside = tmp_path / "outside"
    outside.mkdir()
    with pytest.raises(rcfg.ValidationError):
        normalize_scope(cfg, str(outside))
    with pytest.raises(rcfg.ValidationError):
        save_memory(cfg, scope=str(outside), kind="fact", topic_key="x1", summary="越界")
    # subdir-saved active is recalled from repo root
    _save_active(cfg, sub, "sub-topic", "子目录保存")
    recalled = recall_memories(cfg, cwd=repo, query="sub-topic")
    assert recalled["total"] == 1
    assert recalled["matches"][0]["scope"] == os.path.realpath(repo)


def test_recall_chinese_short_and_multiword_and_escape(env):
    cfg, _, _ = env
    _save_active(cfg, "global", "deploy-rule", "部署窗口规则：周五不发布", kind="constraint")
    _save_active(cfg, "global", "percent-rule", "完成率达到100%且_rate字段保留", kind="fact")
    _save_active(cfg, "global", "plain-rule", "普通条目1000与Xrate无下划线", kind="fact")

    assert recall_memories(cfg, query="部署")["total"] == 1
    assert recall_memories(cfg, query="部")["total"] == 1
    assert recall_memories(cfg, query="部署 窗口")["total"] == 1
    assert recall_memories(cfg, query="部署 不存在词")["total"] == 0
    # ESCAPE: % and _ are literal, not wildcards
    pct = recall_memories(cfg, query="100%")
    assert [m["topic_key"] for m in pct["matches"]] == ["percent-rule"]
    under = recall_memories(cfg, query="_rate")
    assert [m["topic_key"] for m in under["matches"]] == ["percent-rule"]
    # no-hit note
    miss = recall_memories(cfg, query="不存在的词条")
    assert miss["matches"] == [] and miss["total"] == 0 and "不代表不存在" in miss["note"]
    assert miss["scopes_queried"] == ["global"]
    with pytest.raises(rcfg.ValidationError):
        recall_memories(cfg, kinds="bogus")


def test_proposed_never_supersedes_and_never_touches_active(env):
    cfg, _, _ = env
    active = _save_active(cfg, "global", "editor", "使用 vim")
    with pytest.raises(rcfg.ValidationError):
        save_memory(cfg, scope="global", kind="preference", topic_key="editor",
                    summary="改 emacs", status="proposed", supersedes_id=active["id"])
    proposed = save_memory(cfg, scope="global", kind="preference", topic_key="editor",
                           summary="改 emacs")
    assert proposed["ok"] is True and proposed["status"] == "proposed"
    recalled = recall_memories(cfg, query="editor")
    assert [m["id"] for m in recalled["matches"]] == [active["id"]]
    both = recall_memories(cfg, query="editor", include_proposed=True)
    assert both["total"] == 2
    listed = manage_memory(cfg, action="list_proposed")
    assert listed["total"] == 1 and listed["items"][0]["id"] == proposed["id"]


def test_active_conflict_and_approve_supersede_atomic(env):
    cfg, repo, _ = env
    first = _save_active(cfg, "global", "shell", "使用 zsh")
    conflict = save_memory(cfg, scope="global", kind="preference", topic_key="shell",
                           summary="改 fish", status="active")
    assert conflict["ok"] is False and conflict["conflict"] is True
    assert conflict["existing_ids"] == [first["id"]]

    # approve without supersedes_id conflicts the same way
    candidate = save_memory(cfg, scope="global", kind="preference", topic_key="shell", summary="改 fish")
    blocked = manage_memory(cfg, action="approve", memory_id=candidate["id"])
    assert blocked["conflict"] is True and blocked["existing_ids"] == [first["id"]]

    # cross-scope / cross-topic / non-active supersede targets are rejected
    other = _save_active(cfg, repo, "shell", "repo shell")
    with pytest.raises(rcfg.ValidationError):
        manage_memory(cfg, action="approve", memory_id=candidate["id"], supersedes_id=other["id"])
    other_topic = _save_active(cfg, "global", "other-topic", "别的")
    with pytest.raises(rcfg.ValidationError):
        manage_memory(cfg, action="approve", memory_id=candidate["id"], supersedes_id=other_topic["id"])
    pending = save_memory(cfg, scope="global", kind="fact", topic_key="shell", summary="待定")
    with pytest.raises(rcfg.ValidationError):
        manage_memory(cfg, action="approve", memory_id=candidate["id"], supersedes_id=pending["id"])

    approved = manage_memory(cfg, action="approve", memory_id=candidate["id"],
                             supersedes_id=first["id"], reason="用户已确认")
    assert approved["ok"] is True and approved["status"] == "active"
    assert approved["status_reason"] == "用户已确认"
    conn = sqlite3.connect(cfg.memory_db_path)
    conn.row_factory = sqlite3.Row
    old = conn.execute("SELECT * FROM memories WHERE id = ?", (first["id"],)).fetchone()
    assert old["status"] == "superseded" and old["superseded_by"] == candidate["id"]
    # approving an active row is idempotent; approving superseded raises
    again = manage_memory(cfg, action="approve", memory_id=candidate["id"])
    assert again["ok"] is True and again["status"] == "active"
    with pytest.raises(rcfg.ValidationError):
        manage_memory(cfg, action="approve", memory_id=first["id"])
    conn.close()


def test_unique_index_forget_and_purge_cleanup(env):
    cfg, _, _ = env
    first = _save_active(cfg, "global", "lang", "使用 Python")
    second = save_memory(cfg, scope="global", kind="preference", topic_key="lang",
                         summary="改用 Go", status="active", supersedes_id=first["id"])
    assert second["ok"] is True

    # unique partial index itself rejects a second active row inserted directly
    conn = sqlite3.connect(cfg.memory_db_path)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO memories VALUES ('mem_000000000000', 'global', 'fact', 'lang', 'x', '', "
            "'active', '', NULL, '', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
    conn.close()

    forgotten = manage_memory(cfg, action="forget", memory_id=second["id"], reason="用户改主意")
    assert forgotten["status"] == "deleted" and forgotten["status_reason"] == "用户改主意"
    assert manage_memory(cfg, action="forget", memory_id=second["id"])["status"] == "deleted"
    assert recall_memories(cfg, query="lang")["total"] == 0

    assert purge_memory(cfg, second["id"]) is True
    assert purge_memory(cfg, second["id"]) is False
    conn = sqlite3.connect(cfg.memory_db_path)
    conn.row_factory = sqlite3.Row
    old = conn.execute("SELECT * FROM memories WHERE id = ?", (first["id"],)).fetchone()
    assert old["status"] == "superseded" and old["superseded_by"] is None
    conn.close()


def test_overrides_constraint_priority_and_pagination(env):
    cfg, repo, _ = env
    g = _save_active(cfg, "global", "deploy-window", "全局：周五不发布", kind="constraint")
    r = _save_active(cfg, repo, "deploy-window", "仓库：周五可发布", kind="preference")
    _save_active(cfg, "global", "hard-rule", "必须先跑测试", kind="constraint")
    _save_active(cfg, "global", "backslash-note", r"路径 C:\temp\work", kind="fact")
    for kwargs in ({}, {"query": "不发布"}, {"query": "可发布"}, {"kinds": "constraint"}):
        result = recall_memories(cfg, cwd=repo, limit=1, **kwargs)
        assert result["overrides"] == [{"topic_key": "deploy-window", "repo_id": r["id"], "global_id": g["id"]}], kwargs

    bs = recall_memories(cfg, query=r"C:\temp")
    assert [m["topic_key"] for m in bs["matches"]] == ["backslash-note"]

    all_recall = recall_memories(cfg, cwd=repo)
    assert all_recall["matches"][0]["kind"] == "constraint"

    for i in range(3):
        _save_active(cfg, "global", f"page-item-{i}", "分页条目", kind="fact")
    page1 = recall_memories(cfg, cwd=repo, kinds="fact", limit=2, offset=0)
    assert page1["total"] == 4 and len(page1["matches"]) == 2 and page1["has_more"] is True
    page2 = recall_memories(cfg, cwd=repo, kinds="fact", limit=2, offset=2)
    assert len(page2["matches"]) == 2 and page2["has_more"] is False


def test_export_truncation_and_validation(env):
    cfg, _, _ = env
    for i in range(25):
        _save_active(cfg, "global", f"bulk-{i:02d}", "x" * 800, kind="fact")
    exported = manage_memory(cfg, action="export")
    assert exported["truncated"] is True and len(exported["markdown"]) == 16000
    assert "# Memories" in exported["markdown"]

    with pytest.raises(rcfg.ValidationError):
        save_memory(cfg, scope="global", kind="bogus", topic_key="ok-topic", summary="s")
    with pytest.raises(rcfg.ValidationError):
        save_memory(cfg, scope="global", kind="fact", topic_key="Bad Key!", summary="s")
    with pytest.raises(rcfg.ValidationError):
        save_memory(cfg, scope="global", kind="fact", topic_key="ok-topic", summary="   ")
    with pytest.raises(rcfg.ValidationError):
        save_memory(cfg, scope="global", kind="fact", topic_key="ok-topic", summary="x" * 801)
    with pytest.raises(rcfg.ValidationError):
        save_memory(cfg, scope="global", kind="fact", topic_key="ok-topic", summary="s", source_run_id="../evil")


def test_cli_memory_purge_list_export(env, tmp_path, capsys):
    from remote_mcp import cli as rcli

    cfg, _, _ = env
    saved = _save_active(cfg, "global", "cli-topic", "CLI 导出条目", kind="fact")
    proposed = save_memory(cfg, scope="global", kind="fact", topic_key="cli-pending", summary="待确认")

    cfg_file = tmp_path / "remote.yaml"
    rcfg.save_remote_config(cfg, str(cfg_file))
    # round-tripped config keeps the custom memory db path
    assert rcfg.load_remote_config(str(cfg_file)).memory_db_path == cfg.memory_db_path

    assert rcli.main(["memory", "export", "--config", str(cfg_file)]) == 0
    out = capsys.readouterr().out
    assert "cli-topic" in out and "# Memories" in out

    assert rcli.main(["memory", "list", "--config", str(cfg_file)]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["total"] == 1 and listed["items"][0]["id"] == proposed["id"]

    assert rcli.main(["memory", "purge", saved["id"], "--config", str(cfg_file)]) == 0
    assert saved["id"] in capsys.readouterr().out
    assert rcli.main(["memory", "purge", saved["id"], "--config", str(cfg_file)]) == 1
    capsys.readouterr()

    for i in range(25):
        _save_active(cfg, "global", f"cli-bulk-{i:02d}", "y" * 800, kind="fact")
    assert rcli.main(["memory", "export", "--config", str(cfg_file)]) == 0
    err = capsys.readouterr().err
    assert "truncated" in err
