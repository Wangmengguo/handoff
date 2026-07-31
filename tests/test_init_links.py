import json
import hashlib
import os
from pathlib import Path

import pytest

from cli.commands import init


def _destinations(tmp_home: Path) -> set[str]:
    return {
        os.path.relpath(spec.destination, str(tmp_home))
        for spec in init.artifact_specs()
    }


def test_generic_integrations_are_the_only_distributed_entrypoints(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))

    assert _destinations(tmp_path) == {
        ".claude/skills/handoff/SKILL.md",
        ".codex/skills/handoff/SKILL.md",
        ".codex/agents/handoff-runner.toml",
    }


def test_install_is_idempotent_and_records_owned_artifacts(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))

    first = init.install_integrations()
    second = init.install_integrations()

    assert first.changed == 3
    assert second.changed == 0
    manifest = json.loads(
        (tmp_path / ".handoff" / "integrations.json").read_text(encoding="utf-8")
    )
    assert manifest["protocol_version"] == 1
    assert {entry["path"] for entry in manifest["artifacts"]} == {
        str(tmp_path / ".claude" / "skills" / "handoff" / "SKILL.md"),
        str(tmp_path / ".codex" / "skills" / "handoff" / "SKILL.md"),
        str(tmp_path / ".codex" / "agents" / "handoff-runner.toml"),
    }


def test_install_refuses_to_overwrite_unmanaged_file_without_force(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    runner = tmp_path / ".codex" / "agents" / "handoff-runner.toml"
    runner.parent.mkdir(parents=True)
    runner.write_text("user-owned runner", encoding="utf-8")

    with pytest.raises(init.IntegrationConflict):
        init.install_integrations()

    assert runner.read_text(encoding="utf-8") == "user-owned runner"


def test_force_install_backs_up_unmanaged_file(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    runner = tmp_path / ".codex" / "agents" / "handoff-runner.toml"
    runner.parent.mkdir(parents=True)
    runner.write_text("user-owned runner", encoding="utf-8")

    init.install_integrations(force=True)

    assert runner.read_text(encoding="utf-8") != "user-owned runner"
    assert (runner.parent / "handoff-runner.toml.handoff.bak").read_text(
        encoding="utf-8"
    ) == "user-owned runner"


def test_only_known_legacy_agent_is_retired(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    agents = tmp_path / ".codex" / "agents"
    agents.mkdir(parents=True)
    legacy = agents / "handoff-ds.toml"
    custom = agents / "handoff-personal.toml"
    legacy.write_text("legacy", encoding="utf-8")
    custom.write_text("custom", encoding="utf-8")
    monkeypatch.setattr(
        init,
        "_KNOWN_LEGACY_AGENT_HASHES",
        {hashlib.sha256(b"legacy").hexdigest()},
    )

    init.install_integrations()

    assert not legacy.exists()
    assert (agents / "handoff-ds.toml.removed.bak").read_text(encoding="utf-8") == "legacy"
    assert custom.read_text(encoding="utf-8") == "custom"


def test_unknown_legacy_agent_requires_force(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    legacy = tmp_path / ".codex" / "agents" / "handoff-ds.toml"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("user-customized", encoding="utf-8")

    with pytest.raises(init.IntegrationConflict):
        init.install_integrations()

    assert legacy.read_text(encoding="utf-8") == "user-customized"


def test_force_retires_unknown_legacy_agent_with_backup(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    legacy = tmp_path / ".codex" / "agents" / "handoff-ds.toml"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("user-customized", encoding="utf-8")

    init.install_integrations(force=True)

    assert not legacy.exists()
    assert (legacy.parent / "handoff-ds.toml.removed.bak").read_text(
        encoding="utf-8"
    ) == "user-customized"


def test_uninstall_removes_only_unmodified_managed_artifacts(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    init.install_integrations()
    claude_skill = tmp_path / ".claude" / "skills" / "handoff" / "SKILL.md"
    codex_skill = tmp_path / ".codex" / "skills" / "handoff" / "SKILL.md"
    claude_skill.write_text("locally modified", encoding="utf-8")

    result = init.uninstall_integrations()

    assert result.conflicts == 1
    assert claude_skill.exists()
    assert not codex_skill.exists()


def test_host_protocols_preserve_explicit_model_choice():
    specs = {spec.host: Path(spec.source).read_text(encoding="utf-8") for spec in init.artifact_specs() if spec.kind == "skill"}

    for body in specs.values():
        assert "handoff_protocol: 1" in body
        assert "用户明确指定" in body
        assert "不得替换" in body
    assert "handoff-runner" in specs["codex"]
    assert "handoff new --backend <backend> --slug <slug> --write" in specs["codex"]
    assert "后台" in specs["claude"]


def test_incompatible_manifest_is_reported_and_blocks_mutation(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    state = tmp_path / ".handoff"
    state.mkdir()
    (state / "integrations.json").write_text(
        json.dumps({"protocol_version": 99, "artifacts": []}),
        encoding="utf-8",
    )

    assert {row["state"] for row in init.integration_status()} == {"protocol-mismatch"}
    with pytest.raises(init.IntegrationConflict):
        init.install_integrations(force=True)


def test_repair_does_not_force_overwrite_without_flag(monkeypatch):
    calls = []
    monkeypatch.setattr(init, "install_integrations", lambda *, force=False: calls.append(force))

    init.cmd_integrations(["repair"])
    init.cmd_integrations(["repair", "--force"])

    assert calls == [False, True]
