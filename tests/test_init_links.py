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
        ".pi/agent/skills/handoff/SKILL.md",
        ".codex/skills/handoff/SKILL.md",
        ".codex/agents/handoff-runner.toml",
    }


def test_pi_integration_uses_configured_agent_directory(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    pi_root = tmp_path / "custom-pi"
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_root))

    pi_skill = next(spec for spec in init.artifact_specs() if spec.host == "pi")

    assert pi_skill.destination == str(pi_root / "skills" / "handoff" / "SKILL.md")


def test_pi_agent_directory_change_is_reported_without_orphaning_install(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("HOME", str(tmp_path))
    first_root = tmp_path / "pi-one"
    second_root = tmp_path / "pi-two"
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(first_root))
    init.install_integrations()
    first_skill = first_root / "skills" / "handoff" / "SKILL.md"

    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(second_root))

    pi_status = next(row for row in init.integration_status() if row["host"] == "pi")
    assert pi_status["state"] == "path-mismatch"
    with pytest.raises(init.IntegrationConflict):
        init.install_integrations(force=True)
    uninstall = init.uninstall_integrations()
    assert uninstall.conflicts == 1
    assert first_skill.exists()
    assert not (second_root / "skills" / "handoff" / "SKILL.md").exists()


def test_install_is_idempotent_and_records_owned_artifacts(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))

    first = init.install_integrations()
    second = init.install_integrations()

    assert first.changed == 4
    assert second.changed == 0
    manifest = json.loads(
        (tmp_path / ".handoff" / "integrations.json").read_text(encoding="utf-8")
    )
    assert manifest["protocol_version"] == 1
    assert {entry["path"] for entry in manifest["artifacts"]} == {
        str(tmp_path / ".claude" / "skills" / "handoff" / "SKILL.md"),
        str(tmp_path / ".pi" / "agent" / "skills" / "handoff" / "SKILL.md"),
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


def test_install_retires_only_known_v4_backend_skills(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    legacy_body = b"known v4 skill\n"
    monkeypatch.setattr(
        init,
        "_KNOWN_LEGACY_SKILL_HASHES",
        {"handoff-ds": hashlib.sha256(legacy_body).hexdigest()},
    )
    codex_legacy = tmp_path / ".codex" / "skills" / "handoff-ds" / "SKILL.md"
    codex_legacy.parent.mkdir(parents=True)
    codex_legacy.write_bytes(legacy_body)
    claude_legacy = tmp_path / ".claude" / "skills" / "handoff-ds" / "SKILL.md"
    claude_legacy.parent.mkdir(parents=True)
    old_source = Path(init._pkg_root()) / "skills" / "handoff-ds" / "SKILL.md"
    claude_legacy.symlink_to(old_source)

    result = init.install_integrations()

    assert result.retired == 2
    assert not codex_legacy.exists()
    assert (codex_legacy.parent / "SKILL.md.removed.bak").read_bytes() == legacy_body
    assert not claude_legacy.exists()
    assert (claude_legacy.parent / "SKILL.md.removed.bak").is_symlink()


def test_install_preserves_modified_v4_backend_skill_as_conflict(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    legacy = tmp_path / ".codex" / "skills" / "handoff-ds" / "SKILL.md"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("user-customized", encoding="utf-8")

    with pytest.raises(init.IntegrationConflict):
        init.install_integrations(force=True)

    assert legacy.read_text(encoding="utf-8") == "user-customized"


def test_install_does_not_retire_path_v4_never_installed(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    claude_opus = tmp_path / ".claude" / "skills" / "handoff-opus" / "SKILL.md"
    claude_opus.parent.mkdir(parents=True)
    claude_opus.write_text("user-owned", encoding="utf-8")

    init.install_integrations()

    assert claude_opus.read_text(encoding="utf-8") == "user-owned"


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


def test_uninstall_preserves_manifest_entry_outside_current_artifact_specs(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("HOME", str(tmp_path))
    unrelated = tmp_path / "unrelated.txt"
    unrelated.write_text("user data", encoding="utf-8")
    state = tmp_path / ".handoff"
    state.mkdir()
    entry = {
        "host": "pi",
        "kind": "skill",
        "path": str(unrelated),
        "sha256": hashlib.sha256(b"user data").hexdigest(),
        "protocol_version": 1,
    }
    (state / "integrations.json").write_text(
        json.dumps({"protocol_version": 1, "artifacts": [entry]}),
        encoding="utf-8",
    )

    result = init.uninstall_integrations()

    assert result.changed == 0
    assert result.conflicts == 1
    assert unrelated.read_text(encoding="utf-8") == "user data"
    manifest = json.loads((state / "integrations.json").read_text(encoding="utf-8"))
    assert manifest["artifacts"] == [entry]


@pytest.mark.parametrize(
    "invalid_entry",
    [
        "not-an-object",
        {"host": "wrong"},
        {"kind": "wrong"},
        {"protocol_version": 99},
        {"sha256": "not-a-sha256"},
    ],
    ids=["non-object", "host", "kind", "protocol", "sha256"],
)
def test_uninstall_preserves_malformed_managed_record(
    monkeypatch, tmp_path, invalid_entry
):
    monkeypatch.setenv("HOME", str(tmp_path))
    spec = init.artifact_specs()[0]
    destination = Path(spec.destination)
    destination.parent.mkdir(parents=True)
    destination.write_text("installed body", encoding="utf-8")
    valid = {
        "host": spec.host,
        "kind": spec.kind,
        "path": spec.destination,
        "sha256": hashlib.sha256(b"installed body").hexdigest(),
        "protocol_version": 1,
    }
    entry = invalid_entry
    if isinstance(invalid_entry, dict):
        entry = {**valid, **invalid_entry}
    state = tmp_path / ".handoff"
    state.mkdir()
    (state / "integrations.json").write_text(
        json.dumps({"protocol_version": 1, "artifacts": [entry]}),
        encoding="utf-8",
    )

    result = init.uninstall_integrations()

    assert result.changed == 0
    assert result.conflicts == 1
    assert destination.read_text(encoding="utf-8") == "installed body"
    manifest = json.loads((state / "integrations.json").read_text(encoding="utf-8"))
    assert manifest["artifacts"] == [entry]


def test_uninstall_accepts_older_unmodified_managed_content(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    spec = init.artifact_specs()[0]
    destination = Path(spec.destination)
    destination.parent.mkdir(parents=True)
    destination.write_text("older distributed body", encoding="utf-8")
    entry = {
        "host": spec.host,
        "kind": spec.kind,
        "path": spec.destination,
        "sha256": hashlib.sha256(b"older distributed body").hexdigest(),
        "protocol_version": 1,
    }
    state = tmp_path / ".handoff"
    state.mkdir()
    (state / "integrations.json").write_text(
        json.dumps({"protocol_version": 1, "artifacts": [entry]}),
        encoding="utf-8",
    )

    result = init.uninstall_integrations()

    assert result.changed == 1
    assert result.conflicts == 0
    assert not destination.exists()


def test_host_protocols_preserve_explicit_model_choice():
    specs = {spec.host: Path(spec.source).read_text(encoding="utf-8") for spec in init.artifact_specs() if spec.kind == "skill"}

    for body in specs.values():
        assert "handoff_protocol: 1" in body
        assert "用户明确指定" in body
        assert "不得替换" in body
    assert "handoff-runner" in specs["codex"]
    assert "handoff new --backend <backend> --slug <slug> --write" in specs["codex"]
    assert "后台" in specs["claude"]
    assert "前台 bash" in specs["pi"]
    assert "受管理的后台完成通知" in specs["pi"]


def test_codex_handoff_runner_uses_supported_luna_model():
    runner = next(
        spec for spec in init.artifact_specs()
        if spec.destination.endswith(".codex/agents/handoff-runner.toml")
    )
    body = Path(runner.source).read_text(encoding="utf-8")

    assert 'model = "gpt-5.6-luna"' in body
    assert 'model = "gpt-5.4-mini"' not in body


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
