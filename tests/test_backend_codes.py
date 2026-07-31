from pathlib import Path

import pytest

from cli.config import Config


def _write_config(home: Path, body: str) -> None:
    state = home / ".handoff"
    state.mkdir()
    (state / "config.yaml").write_text(body, encoding="utf-8")


def test_configured_backend_codes_are_stable_and_unique(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    _write_config(
        tmp_path,
        """
backends:
  go-glm:
    type: claude
    model: glm
    run_id_code: gl
  go-kimi:
    type: claude
    model: kimi
    run_id_code: km
""",
    )

    config = Config()

    assert config.backend_run_id_code("go-glm") == "gl"
    assert config.backend_run_id_code("go-kimi") == "km"


def test_ambiguous_backend_codes_are_rejected(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    _write_config(
        tmp_path,
        """
backends:
  go-glm:
    type: claude
    model: glm
  go-kimi:
    type: claude
    model: kimi
""",
    )

    with pytest.raises(SystemExit):
        Config()

    assert "share run_id_code 'go'" in capsys.readouterr().err


def test_backend_code_must_be_two_lowercase_letters(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    _write_config(
        tmp_path,
        """
backends:
  go-glm:
    type: claude
    model: glm
    run_id_code: GLM
""",
    )

    with pytest.raises(SystemExit):
        Config()

    assert "exactly two lowercase letters" in capsys.readouterr().err
