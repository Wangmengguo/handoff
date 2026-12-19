"""Tests for artifacts v1: tickets, PUT/GET, sanitization, cleanup, config compat."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import stat
import time

import pytest
import yaml
from starlette.testclient import TestClient

from remote_mcp import artifacts as art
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
        artifact_manifest_db_path=str(tmp_path / "artifacts-manifest.db"),
        use_rex=False,
    )
    kwargs.update(overrides)
    return rcfg.RemoteConfig(**kwargs)


def _token_from_url(url: str) -> str:
    return url.rsplit("/artifacts/t/", 1)[-1]


def _client_and_store(cfg):
    app = build_asgi_app(cfg)
    store = app.artifact_ticket_store
    assert store is not None
    return app, store


def test_sanitize_filename_and_curl_quoting(tmp_path):
    assert art.sanitize_filename("../../etc/passwd") == "passwd"
    assert art.sanitize_filename("..\\..\\evil.txt") == "evil.txt"
    assert art.sanitize_filename("") == "artifact.bin"
    assert art.sanitize_filename(".") == "artifact.bin"
    assert art.sanitize_filename("..") == "artifact.bin"
    assert art.sanitize_filename("...") == "artifact.bin"
    assert art.sanitize_filename("a/b/c.txt") == "c.txt"
    assert art.sanitize_filename("报告 final!.pdf") == "报告_final_.pdf"
    assert art.sanitize_filename("x\x00y.txt") == "artifact.bin"
    assert len(art.sanitize_filename("a" * 200 + ".txt")) == 120

    cfg = _make_cfg(tmp_path)
    store = art.TicketStore()
    ticket = art.create_ticket(cfg, store, "upload", name="a'b $(evil).txt")
    # shlex.quote keeps the URL (and the local name) as single safe tokens,
    # so the dangerous local name cannot break out into the shell.
    assert "'" in ticket["curl_cmd"]
    assert "$(evil)" in ticket["curl_cmd"]  # inert inside single quotes
    assert ticket["filename"] == "a_b___evil_.txt"
    assert ticket["url"].rsplit("/artifacts/t/", 1)[-1] in ticket["curl_cmd"]


def test_ticket_ttl_clamp_and_public_url_required(tmp_path):
    cfg = _make_cfg(tmp_path)
    store = art.TicketStore()
    assert art.create_ticket(cfg, store, "upload", "a.txt", ttl_seconds=1)["expires_in"] == 30
    assert art.create_ticket(cfg, store, "upload", "a.txt", ttl_seconds=99999)["expires_in"] == 900
    assert art.create_ticket(cfg, store, "upload", "a.txt")["expires_in"] == 300
    with pytest.raises(rcfg.ValidationError):
        art.create_ticket(cfg, store, "sideways", "a.txt")
    bare = _make_cfg(tmp_path, public_base_url="")
    with pytest.raises(rcfg.ValidationError):
        art.create_ticket(bare, store, "upload", "a.txt")


def test_put_upload_success_receipt_mode_replay_and_expiry(tmp_path):
    cfg = _make_cfg(tmp_path)
    app, store = _client_and_store(cfg)
    ticket = art.create_ticket(cfg, store, "upload", name="hello.txt")
    token = _token_from_url(ticket["url"])
    payload = b"hello artifacts\n"
    with TestClient(app, base_url="https://example.com") as client:
        resp = client.put(f"/artifacts/t/{token}", content=payload)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["ok"] is True
        assert body["size_bytes"] == len(payload)
        assert body["sha256"] == hashlib.sha256(payload).hexdigest()
        assert body["filename"].endswith("-hello.txt")
        assert os.path.basename(body["path"]) == body["filename"]
        assert body["mime"] == "text/plain"
        assert stat.S_IMODE(os.stat(body["path"]).st_mode) == 0o600
        with open(body["path"], "rb") as f:
            assert f.read() == payload
        # No leftover .part files.
        assert [n for n in os.listdir(cfg.artifacts_dir) if n.endswith(".part")] == []
        # Replay of a consumed ticket -> 410.
        replay = client.put(f"/artifacts/t/{token}", content=b"again")
        assert replay.status_code == 410
        assert token not in replay.text
        # Unknown token -> 404.
        assert client.put("/artifacts/t/nope-token", content=b"x").status_code == 404
        # Expired ticket -> 404, and expiry cleanup runs on consume.
        ticket2 = art.create_ticket(cfg, store, "upload", name="late.txt")
        token2 = _token_from_url(ticket2["url"])
        for stored in list(store.tickets.values()):
            stored.expires_at = time.time() - 1
        resp = client.put(f"/artifacts/t/{token2}", content=b"late")
        assert resp.status_code == 404
        assert token2 not in resp.text


def test_method_mismatch_405_does_not_consume(tmp_path):
    cfg = _make_cfg(tmp_path)
    app, store = _client_and_store(cfg)
    ticket = art.create_ticket(cfg, store, "upload", name="m.txt")
    token = _token_from_url(ticket["url"])
    with TestClient(app, base_url="https://example.com") as client:
        # GET on an upload ticket, POST, and HEAD all fail to consume.
        assert client.get(f"/artifacts/t/{token}").status_code == 405
        assert client.post(f"/artifacts/t/{token}", content=b"x").status_code == 405
        head = client.head(f"/artifacts/t/{token}")
        assert head.status_code == 405
        # Ticket still usable with the correct method.
        ok = client.put(f"/artifacts/t/{token}", content=b"data")
        assert ok.status_code == 200


def test_put_oversize_413_and_part_removed(tmp_path):
    cfg = _make_cfg(tmp_path, artifact_max_bytes=10)
    app, store = _client_and_store(cfg)
    ticket = art.create_ticket(cfg, store, "upload", name="big.bin")
    token = _token_from_url(ticket["url"])
    with TestClient(app, base_url="https://example.com") as client:
        resp = client.put(f"/artifacts/t/{token}", content=b"x" * 64)
        assert resp.status_code == 413
    if os.path.isdir(cfg.artifacts_dir):
        assert os.listdir(cfg.artifacts_dir) == []


class _FakeRequest:
    def __init__(self, method: str, chunks: list[bytes]):
        self.method = method
        self._chunks = chunks

    async def stream(self):
        for chunk in self._chunks:
            yield chunk


def test_concurrent_upload_limit_429_and_ticket_preserved(tmp_path):
    cfg = _make_cfg(tmp_path)
    store = art.TicketStore()
    ticket = art.create_ticket(cfg, store, "upload", name="c.txt")
    token = _token_from_url(ticket["url"])
    assert store.semaphore.acquire(blocking=False)
    assert store.semaphore.acquire(blocking=False)
    try:
        req = _FakeRequest("PUT", [b"hello"])
        resp = asyncio.run(art.handle_ticket_http(cfg, store, token, req))
        assert resp.status_code == 429
    finally:
        store.semaphore.release()
        store.semaphore.release()
    # 429 must not burn the ticket: retry succeeds.
    req = _FakeRequest("PUT", [b"hello"])
    resp = asyncio.run(art.handle_ticket_http(cfg, store, token, req))
    assert resp.status_code == 200


def test_get_download_chinese_headers_and_replay(tmp_path):
    cfg = _make_cfg(tmp_path)
    os.makedirs(cfg.artifacts_dir, exist_ok=True)
    stored_name = "abc123-报告.txt"
    stored_path = os.path.join(cfg.artifacts_dir, stored_name)
    with open(stored_path, "wb") as f:
        f.write("中文内容".encode("utf-8"))
    app, store = _client_and_store(cfg)
    ticket = art.create_ticket(cfg, store, "download", name=stored_name)
    token = _token_from_url(ticket["url"])
    with TestClient(app, base_url="https://example.com") as client:
        resp = client.get(f"/artifacts/t/{token}")
        assert resp.status_code == 200, resp.text
        assert resp.content.decode("utf-8") == "中文内容"
        disposition = resp.headers["content-disposition"]
        assert "filename*=UTF-8''" in disposition
        assert "%E6%8A%A5" in disposition  # 报 percent-encoded
        assert 'filename="abc123-__.txt"' in disposition
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["cache-control"] == "no-store"
        # One-time: second GET is gone.
        assert client.get(f"/artifacts/t/{token}").status_code == 410
        # PUT on a download ticket is a method mismatch.
        ticket2 = art.create_ticket(cfg, store, "download", name=stored_name)
        token2 = _token_from_url(ticket2["url"])
        assert client.put(f"/artifacts/t/{token2}", content=b"x").status_code == 405


def test_download_symlink_rejected_at_issue_and_race(tmp_path):
    cfg = _make_cfg(tmp_path)
    os.makedirs(cfg.artifacts_dir, exist_ok=True)
    outside = tmp_path / "secret.txt"
    outside.write_text("SECRET", encoding="utf-8")
    link_path = os.path.join(cfg.artifacts_dir, "link.txt")
    os.symlink(str(outside), link_path)
    store = art.TicketStore()
    with pytest.raises(rcfg.ValidationError):
        art.create_ticket(cfg, store, "download", name="link.txt")
    # Missing file also rejected at issue time.
    with pytest.raises(rcfg.ValidationError):
        art.create_ticket(cfg, store, "download", name="missing.txt")

    # TOCTOU race: legitimate file swapped for a symlink after issuance.
    legit = os.path.join(cfg.artifacts_dir, "legit.txt")
    with open(legit, "w", encoding="utf-8") as f:
        f.write("ok")
    app, app_store = _client_and_store(cfg)
    ticket = art.create_ticket(cfg, app_store, "download", name="legit.txt")
    token = _token_from_url(ticket["url"])
    os.unlink(legit)
    os.symlink(str(outside), legit)
    with TestClient(app, base_url="https://example.com") as client:
        resp = client.get(f"/artifacts/t/{token}")
        assert resp.status_code == 404
        assert "SECRET" not in resp.text


def test_cleanup_list_prune_and_log_filter(tmp_path):
    cfg = _make_cfg(tmp_path)
    os.makedirs(cfg.artifacts_dir, exist_ok=True)
    part_path = os.path.join(cfg.artifacts_dir, ".deadbeef.part")
    with open(part_path, "wb") as f:
        f.write(b"partial")
    old_path = os.path.join(cfg.artifacts_dir, "old.txt")
    new_path = os.path.join(cfg.artifacts_dir, "new.txt")
    for path, text in ((old_path, "old"), (new_path, "new")):
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    old_time = time.time() - 30 * 86400
    os.utime(old_path, (old_time, old_time))

    listed = art.list_artifacts(cfg, limit=20)
    names = [entry["name"] for entry in listed]
    assert names[0] == "new.txt" and "old.txt" in names
    assert ".deadbeef.part" not in names
    assert listed[0]["size_bytes"] == 3
    assert listed[0]["path"] == new_path

    pruned = art.prune_artifacts(cfg, days=7)
    assert pruned["deleted"] == 1
    assert pruned["files"] == ["old.txt"]
    assert not os.path.exists(old_path)
    assert os.path.exists(new_path)
    # .part files are not prune's job; cleanup_stale_parts owns them.
    assert os.path.exists(part_path)
    removed = art.cleanup_stale_parts(cfg)
    assert removed == 1
    assert not os.path.exists(part_path)

    # Log filter redacts tokens from msg and args alike.
    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='127.0.0.1 - "PUT /artifacts/t/SUPERSECRETtoken HTTP/1.1" 200',
        args=(),
        exc_info=None,
    )
    assert art.TicketTokenLogFilter().filter(record) is True
    assert "SUPERSECRETtoken" not in record.getMessage()
    assert "/artifacts/t/***" in record.getMessage()

    record2 = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s" %s',
        args=("127.0.0.1", "PUT /artifacts/t/ANOTHERSECRET HTTP/1.1", 200),
        exc_info=None,
    )
    art.TicketTokenLogFilter().filter(record2)
    assert "ANOTHERSECRET" not in record2.getMessage()
    assert "/artifacts/t/***" in record2.getMessage()


def test_config_old_yaml_compat_and_roundtrip(tmp_path):
    old_yaml = tmp_path / "remote.yaml"
    old_yaml.write_text(
        "listen_host: 127.0.0.1\n"
        "listen_port: 8788\n"
        "public_base_url: https://example.com\n"
        "artifacts: not-a-dict\n"
        "notify: 42\n",
        encoding="utf-8",
    )
    cfg = rcfg.load_remote_config(str(old_yaml))
    assert cfg.artifacts_dir == rcfg.DEFAULT_ARTIFACTS_DIR
    assert cfg.artifact_max_bytes == 94_371_840
    assert cfg.artifact_manifest_db_path == rcfg.DEFAULT_ARTIFACT_MANIFEST_DB_PATH
    assert cfg.notify_enabled is False
    assert cfg.notify_telegram_bot_token_env == "TELEGRAM_BOT_TOKEN"
    assert cfg.notify_poll_interval_seconds == 15
    assert cfg.notify_min_elapsed_seconds == 30

    custom = rcfg.RemoteConfig(
        public_base_url="https://example.com",
        artifacts_dir=str(tmp_path / "arts"),
        artifact_max_bytes=12345,
        artifact_manifest_db_path=str(tmp_path / "arts-manifest.db"),
        notify_enabled=True,
        notify_telegram_bot_token_env="MY_BOT_TOKEN",
        notify_telegram_bot_token="plain-fallback",
        notify_telegram_chat_id="999",
        notify_poll_interval_seconds=45,
        notify_min_elapsed_seconds=60,
    )
    saved = tmp_path / "saved.yaml"
    rcfg.save_remote_config(custom, str(saved))
    raw = yaml.safe_load(saved.read_text(encoding="utf-8"))
    assert raw["artifacts"]["max_bytes"] == 12345
    assert raw["artifacts"]["manifest_db_path"] == str(tmp_path / "arts-manifest.db")
    assert raw["notify"]["enabled"] is True
    assert "proxy" not in raw["notify"]
    reloaded = rcfg.load_remote_config(str(saved))
    assert reloaded.artifacts_dir == custom.artifacts_dir
    assert reloaded.artifact_max_bytes == 12345
    assert reloaded.artifact_manifest_db_path == str(tmp_path / "arts-manifest.db")
    assert reloaded.notify_enabled is True
    assert reloaded.notify_telegram_bot_token_env == "MY_BOT_TOKEN"
    assert reloaded.notify_telegram_bot_token == "plain-fallback"
    assert reloaded.notify_telegram_chat_id == "999"
    assert reloaded.notify_poll_interval_seconds == 45
    assert reloaded.notify_min_elapsed_seconds == 60


def test_cli_artifacts_list_and_prune(tmp_path, capsys):
    from remote_mcp import cli as rcli

    cfg = _make_cfg(tmp_path)
    cfg_path = tmp_path / "remote.yaml"
    rcfg.save_remote_config(cfg, str(cfg_path))
    os.makedirs(cfg.artifacts_dir, exist_ok=True)
    kept = os.path.join(cfg.artifacts_dir, "kept.txt")
    with open(kept, "w", encoding="utf-8") as f:
        f.write("kept")
    stale = os.path.join(cfg.artifacts_dir, "stale.txt")
    with open(stale, "w", encoding="utf-8") as f:
        f.write("stale")
    old_time = time.time() - 30 * 86400
    os.utime(stale, (old_time, old_time))

    assert rcli.main(["artifacts", "list", "--config", str(cfg_path)]) == 0
    assert "kept.txt" in capsys.readouterr().out
    assert rcli.main(["artifacts", "prune", "--config", str(cfg_path), "--days", "7"]) == 0
    assert not os.path.exists(stale)
    assert os.path.exists(kept)


def test_upload_writes_manifest_row_with_exact_metadata(tmp_path):
    from remote_mcp.artifact_manifest import get_manifest_map

    cfg = _make_cfg(tmp_path)
    app, store = _client_and_store(cfg)
    ticket = art.create_ticket(
        cfg,
        store,
        "upload",
        name="report.txt",
        purpose="release report",
        prompt_summary="smoke test summary",
        goal_id="goal_34ca19357e38",
        source="unit-test",
        tags="release,docs",
    )
    token = _token_from_url(ticket["url"])
    payload = b"manifest payload\n"
    with TestClient(app, base_url="https://example.com") as client:
        resp = client.put(f"/artifacts/t/{token}", content=payload)
        assert resp.status_code == 200, resp.text
        body = resp.json()

    rows = get_manifest_map(cfg)
    assert list(rows) == [body["filename"]]
    row = rows[body["filename"]]
    assert row["name"] == body["filename"]
    assert row["size_bytes"] == len(payload)
    assert row["mime"] == "text/plain"
    assert row["sha256"] == hashlib.sha256(payload).hexdigest()
    assert row["created_at"].endswith("Z")
    assert row["purpose"] == "release report"
    assert row["prompt_summary"] == "smoke test summary"
    assert row["goal_id"] == "goal_34ca19357e38"
    assert row["source"] == "unit-test"
    assert row["tags"] == "release,docs"
    assert stat.S_IMODE(os.stat(cfg.artifact_manifest_db_path).st_mode) == 0o600
    assert all(
        not name.endswith((".db", ".db-wal", ".db-shm"))
        for name in os.listdir(cfg.artifacts_dir)
    )


def test_list_merges_manifest_metadata_and_filters(tmp_path):
    from remote_mcp.artifact_manifest import upsert_artifact

    cfg = _make_cfg(tmp_path)
    os.makedirs(cfg.artifacts_dir, exist_ok=True)
    records = [
        ("hero-shot.png", "final hero artwork", "goal_alpha", "hero,design", "sunset over hills"),
        ("notes.txt", "release notes", "goal_beta", "docs", "changelog entries"),
        ("scratch.bin", "temporary scratch", "goal_alpha", "debug", "raw binary dump"),
    ]
    for name, purpose, goal_id, tags, prompt in records:
        with open(os.path.join(cfg.artifacts_dir, name), "wb") as f:
            f.write(b"x" * 4)
        upsert_artifact(
            cfg,
            name=name,
            size_bytes=4,
            mime="application/octet-stream",
            sha256=hashlib.sha256(b"x" * 4).hexdigest(),
            purpose=purpose,
            prompt_summary=prompt,
            goal_id=goal_id,
            source="test-source",
            tags=tags,
        )

    listed = art.list_artifacts(cfg, limit=20)
    by_name = {entry["name"]: entry for entry in listed}
    assert by_name["hero-shot.png"]["purpose"] == "final hero artwork"
    assert by_name["hero-shot.png"]["prompt_summary"] == "sunset over hills"
    assert by_name["hero-shot.png"]["goal_id"] == "goal_alpha"
    assert by_name["hero-shot.png"]["source"] == "test-source"
    assert by_name["hero-shot.png"]["tags"] == "hero,design"
    assert by_name["hero-shot.png"]["sha256"] == hashlib.sha256(b"x" * 4).hexdigest()
    assert by_name["hero-shot.png"]["created_at"].endswith("Z")

    assert {e["name"] for e in art.list_artifacts(cfg, goal_id="goal_alpha")} == {
        "hero-shot.png", "scratch.bin"
    }
    assert [e["name"] for e in art.list_artifacts(cfg, tag="HERO")] == ["hero-shot.png"]
    assert [e["name"] for e in art.list_artifacts(cfg, query="changelog")] == ["notes.txt"]
    assert {e["name"] for e in art.list_artifacts(cfg, query="goal_alpha")} == {
        "hero-shot.png", "scratch.bin"
    }
    assert [
        e["name"] for e in art.list_artifacts(cfg, goal_id="goal_alpha", tag="design")
    ] == ["hero-shot.png"]


def test_legacy_file_without_manifest_row_lists_cleanly(tmp_path):
    cfg = _make_cfg(tmp_path)
    os.makedirs(cfg.artifacts_dir, exist_ok=True)
    legacy_path = os.path.join(cfg.artifacts_dir, "legacy.txt")
    with open(legacy_path, "w", encoding="utf-8") as f:
        f.write("legacy")

    listed = art.list_artifacts(cfg, limit=20)
    assert len(listed) == 1
    entry = listed[0]
    assert entry["name"] == "legacy.txt"
    assert entry["path"] == legacy_path
    assert entry["size_bytes"] == 6
    assert entry["mime"] == "text/plain"
    for key in ("created_at", "sha256", "purpose", "prompt_summary", "goal_id", "source", "tags"):
        assert entry[key] == ""
    assert art.list_artifacts(cfg, goal_id="goal_missing") == []
    assert not os.path.exists(cfg.artifact_manifest_db_path)


def test_prune_removes_manifest_rows_for_deleted_files(tmp_path):
    from remote_mcp.artifact_manifest import get_manifest_map, upsert_artifact

    cfg = _make_cfg(tmp_path)
    os.makedirs(cfg.artifacts_dir, exist_ok=True)
    old_path = os.path.join(cfg.artifacts_dir, "old.txt")
    new_path = os.path.join(cfg.artifacts_dir, "new.txt")
    for path in (old_path, new_path):
        with open(path, "w", encoding="utf-8") as f:
            f.write("data")
        upsert_artifact(cfg, name=os.path.basename(path), size_bytes=4)
    old_time = time.time() - 30 * 86400
    os.utime(old_path, (old_time, old_time))

    pruned = art.prune_artifacts(cfg, days=7)
    assert pruned["deleted"] == 1
    assert pruned["files"] == ["old.txt"]
    assert set(get_manifest_map(cfg)) == {"new.txt"}
    assert os.path.exists(new_path)

def test_upload_survives_manifest_write_failure(tmp_path, caplog):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    cfg = _make_cfg(
        tmp_path,
        artifact_manifest_db_path=str(blocker / "manifest.db"),
    )
    app, store = _client_and_store(cfg)
    ticket = art.create_ticket(
        cfg, store, "upload", name="durable.txt", goal_id="goal_durable"
    )
    token = _token_from_url(ticket["url"])
    payload = b"published despite manifest failure"
    with caplog.at_level(logging.WARNING):
        with TestClient(app, base_url="https://example.com") as client:
            resp = client.put(f"/artifacts/t/{token}", content=payload)
            assert resp.status_code == 200, resp.text
            body = resp.json()
    assert body["ok"] is True
    published = body["path"]
    assert os.path.exists(published)
    with open(published, "rb") as f:
        assert f.read() == payload
    assert any("manifest" in rec.getMessage().lower() for rec in caplog.records)

