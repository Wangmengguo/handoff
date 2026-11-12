import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]


def test_protocol_version_does_not_schedule_remote_version_check(tmp_path):
    env = os.environ.copy()
    env["HOME"] = str(tmp_path)

    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from cli.main import main; "
            "sys.argv = ['handoff', 'protocol-version']; main()",
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0
    assert completed.stdout == "1\n"
    assert completed.stderr == ""
    assert not (tmp_path / ".handoff" / "version_check_state.json").exists()


def test_run_help_does_not_schedule_remote_version_check(monkeypatch):
    from cli.main import main

    monkeypatch.setattr(sys, "argv", ["handoff", "run", "--help"])
    with mock.patch("cli.version_check.maybe_check") as maybe_check:
        with pytest.raises(SystemExit) as exc:
            main()

    assert exc.value.code == 0
    maybe_check.assert_not_called()
