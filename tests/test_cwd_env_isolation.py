"""Regression -- `--cwd` target dir must drive project-local .env loading.

Pre-fix, ``Config()`` loaded ``<os.getcwd()>/.env`` during construction,
which happened in ``main`` before any command had parsed ``--cwd``.  A run
like ``handoff run --cwd /target`` therefore expanded ``${DEEPSEEK_API_KEY}``
from the launched-from directory's ``.env`` instead of /target's — silently
using the wrong credentials.

These tests exercise the pure helpers (``_load_dotenv_values``,
``_expand_env_vars``, ``_extract_cwd``) so they never touch the real
``~/.handoff/config.yaml`` and never print any secret value.  Values used
here are obviously fake markers (``FROM_TARGET`` etc.), never real tokens.
"""

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from cli import config as cfg
from cli import main as cli_main
from cli.commands import open as open_cmd
from cli.commands import resume as resume_cmd
from cli.commands import run as run_cmd


class CwdEnvIsolationTests(unittest.TestCase):
    """_load_dotenv_values / _expand_env_vars must key off the resolved cwd."""

    def setUp(self):
        cfg._DOTENV_CACHE.clear()
        self._restore_token = os.environ.pop("FAKE_TOKEN", None)

    def tearDown(self):
        cfg._DOTENV_CACHE.clear()
        os.environ.pop("FAKE_TOKEN", None)
        if self._restore_token is not None:
            os.environ["FAKE_TOKEN"] = self._restore_token

    def test_expansion_uses_target_cwd_not_launch_dir(self):
        with tempfile.TemporaryDirectory() as launch, tempfile.TemporaryDirectory() as target:
            with open(os.path.join(launch, ".env"), "w", encoding="utf-8") as f:
                f.write("FAKE_TOKEN=FROM_LAUNCH\n")
            with open(os.path.join(target, ".env"), "w", encoding="utf-8") as f:
                f.write("FAKE_TOKEN=FROM_TARGET\n")
            # Even when os.getcwd() reports the launch dir, expansion keyed on
            # the resolved target cwd must read target's .env.
            with mock.patch.object(os, "getcwd", return_value=launch):
                self.assertEqual(cfg._expand_env_vars("${FAKE_TOKEN}", target), "FROM_TARGET")

    def test_cache_isolated_per_cwd(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            with open(os.path.join(a, ".env"), "w", encoding="utf-8") as f:
                f.write("FAKE_TOKEN=AAA\n")
            with open(os.path.join(b, ".env"), "w", encoding="utf-8") as f:
                f.write("FAKE_TOKEN=BBB\n")
            self.assertEqual(cfg._expand_env_vars("${FAKE_TOKEN}", a), "AAA")
            self.assertEqual(cfg._expand_env_vars("${FAKE_TOKEN}", b), "BBB")
            # Re-reading a (cached) still returns a's value — no cross-project leak.
            self.assertEqual(cfg._expand_env_vars("${FAKE_TOKEN}", a), "AAA")

    def test_missing_dotenv_caches_negatively_and_is_safe(self):
        with tempfile.TemporaryDirectory() as empty:
            self.assertEqual(cfg._expand_env_vars("${FAKE_TOKEN}", empty), "")
            # Second call hits the negative cache; still empty, no exception.
            self.assertEqual(cfg._expand_env_vars("${FAKE_TOKEN}", empty), "")

    def test_real_environment_beats_dotenv(self):
        with tempfile.TemporaryDirectory() as target:
            with open(os.path.join(target, ".env"), "w", encoding="utf-8") as f:
                f.write("FAKE_TOKEN=FROM_DOTENV\n")
            os.environ["FAKE_TOKEN"] = "FROM_OS_ENV"
            try:
                self.assertEqual(cfg._expand_env_vars("${FAKE_TOKEN}", target), "FROM_OS_ENV")
            finally:
                os.environ.pop("FAKE_TOKEN", None)


class ExtractCwdTests(unittest.TestCase):
    """main._extract_cwd resolves the --cwd target before Config is built."""

    def test_space_form_resolves_absolute(self):
        self.assertEqual(cli_main._extract_cwd(["--cwd", "/target"]), "/target")

    def test_equals_form_is_left_for_full_parser_to_reject(self):
        self.assertEqual(cli_main._extract_cwd(["--cwd=/target/x"]), "")

    def test_relative_cwd_becomes_absolute(self):
        rel = cli_main._extract_cwd(["--cwd", "sub/dir"])
        self.assertTrue(os.path.isabs(rel))
        self.assertTrue(rel.endswith(os.path.join(os.sep, "sub", "dir")))

    def test_home_relative_cwd_is_expanded(self):
        with mock.patch.object(os.path, "expanduser", return_value="/home/user/target"):
            self.assertEqual(
                cli_main._extract_cwd(["--cwd", "~/target"]),
                "/home/user/target",
            )

    def test_no_cwd_returns_empty(self):
        self.assertEqual(cli_main._extract_cwd(["--backend", "ds", "--pro"]), "")

    def test_double_dash_terminates_scan(self):
        # Values after a bare `--` belong to the prompt, not --cwd.
        self.assertEqual(cli_main._extract_cwd(["--", "--cwd", "/trap"]), "")

    def test_text_payload_terminates_scan(self):
        self.assertEqual(
            cli_main._extract_cwd(["--text", "explain", "--cwd", "/trap"]),
            "",
        )

    def test_text_equals_payload_terminates_scan(self):
        self.assertEqual(
            cli_main._extract_cwd(["--text=explain", "--cwd", "/trap"]),
            "",
        )


class RunCwdPersistenceTests(unittest.TestCase):
    def test_relative_cwd_is_made_absolute_before_execute(self):
        with tempfile.TemporaryDirectory() as launch:
            target = os.path.join(launch, "target")
            os.mkdir(target)
            with (
                mock.patch.object(run_cmd.os, "getcwd", return_value=launch),
                mock.patch.object(run_cmd, "_execute") as execute,
            ):
                run_cmd.cmd_run(
                    ["--cwd", "target", "--text", "hello"],
                    mock.Mock(default_backend="go-glm"),
                )
            self.assertEqual(execute.call_args.args[0], target)


class SavedCwdConfigTests(unittest.TestCase):
    """open/resume must bind dotenv expansion to a saved run's cwd."""

    @staticmethod
    def _row(cwd):
        return {
            "uuid": "uuid-1",
            "session_id": "session-1",
            "backend": "go-glm",
            "cwd": cwd,
            "runtime_info": "{}",
        }

    def test_open_rebinds_config_to_saved_cwd(self):
        with tempfile.TemporaryDirectory() as target:
            conn = mock.Mock()
            rebound = mock.Mock()
            with (
                mock.patch.object(open_cmd, "get_db", return_value=conn),
                mock.patch.object(open_cmd, "find_run", return_value=self._row(target)),
                mock.patch.object(open_cmd, "Config", return_value=rebound) as config_cls,
                mock.patch.object(open_cmd, "_open_interactive") as launch,
            ):
                open_cmd.cmd_open(["1"], mock.Mock())
            config_cls.assert_called_once_with(cwd=os.path.abspath(target))
            self.assertIs(launch.call_args.args[0], rebound)

    def test_resume_rebinds_config_to_saved_cwd(self):
        with tempfile.TemporaryDirectory() as target:
            conn = mock.Mock()
            rebound = mock.Mock()
            fake_stdin = mock.Mock(isatty=lambda: True)
            with (
                mock.patch.object(resume_cmd, "get_db", return_value=conn),
                mock.patch.object(resume_cmd, "find_run", return_value=self._row(target)),
                mock.patch.object(resume_cmd, "Config", return_value=rebound) as config_cls,
                mock.patch.object(resume_cmd.sys, "stdin", new=fake_stdin),
                mock.patch.object(open_cmd, "_open_interactive") as launch,
            ):
                resume_cmd.cmd_resume(["1"], mock.Mock())
            config_cls.assert_called_once_with(cwd=os.path.abspath(target))
            self.assertIs(launch.call_args.args[0], rebound)


if __name__ == "__main__":
    unittest.main()
