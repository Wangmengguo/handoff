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
  worker-alpha:
    type: claude
    model: alpha
    run_id_code: wa
  worker-beta:
    type: claude
    model: beta
    run_id_code: wb
""",
    )

    config = Config()

    assert config.backend_run_id_code("worker-alpha") == "wa"
    assert config.backend_run_id_code("worker-beta") == "wb"


def test_ambiguous_backend_codes_are_rejected(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    _write_config(
        tmp_path,
        """
backends:
  worker-alpha:
    type: claude
    model: alpha
  worker-beta:
    type: claude
    model: beta
""",
    )

    with pytest.raises(SystemExit):
        Config()

    assert "share run_id_code 'wo'" in capsys.readouterr().err


def test_backend_code_must_be_two_lowercase_letters(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    _write_config(
        tmp_path,
        """
backends:
  worker-alpha:
    type: claude
    model: alpha
    run_id_code: WAA
""",
    )

    with pytest.raises(SystemExit):
        Config()

    assert "exactly two lowercase letters" in capsys.readouterr().err
