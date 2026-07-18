"""Lifecycle tests for `handoff tail` / `handoff list --follow` (v0.3.9).

Upstream v0.3.9 collapsed the standalone tail implementation: ``handoff tail``
is now an alias that dispatches to ``handoff list --follow``, and ``cmd_list``
refuses ``--follow`` unless both stdin and stdout are a TTY.  The old
independent tail / signal-handler / terminal-stop API no longer exists, so
these tests cover the two public seams that remain:

  1. ``cmd_tail`` forwards ``--follow`` to ``cmd_list`` and the non-TTY path
     exits before launching the TUI.
  2. ``JsonlViewerScreen`` constructs from the documented 5-argument signature
     (the call the TUI's detail view makes via ``make_viewer_screen``).
"""

import os
import sys
import tempfile
import unittest
from unittest import mock

from cli.commands import tail
from cli.commands import list as list_cmd
from cli.jsonl_viewer import JsonlViewerScreen, make_viewer_screen


class TailDispatchTests(unittest.TestCase):
    def test_tail_appends_follow_and_delegates_to_list(self):
        # `handoff tail` does `from .list import cmd_list` inside the function,
        # so patching the symbol on cli.commands.list is picked up at call time.
        with mock.patch("cli.commands.list.cmd_list") as cmd_list:
            config = object()
            tail.cmd_tail(["run-1"], config)
        self.assertTrue(cmd_list.called)
        self.assertEqual(cmd_list.call_args.args[0], ["run-1", "--follow"])

    def test_tail_passes_config_through(self):
        config = object()
        with mock.patch("cli.commands.list.cmd_list") as cmd_list:
            tail.cmd_tail([], config)
        self.assertIs(cmd_list.call_args.args[1], config)


class ListFollowNonTtyTests(unittest.TestCase):
    def _fake_conn_with_one_row(self):
        # A single non-empty row is enough to pass the `if not rows` guard and
        # reach the non-TTY --follow check; the row's columns are never indexed
        # along that path (no selector → _ensure_row returns early).
        conn = mock.Mock()
        conn.execute.return_value.fetchall.return_value = [object()]
        return conn

    def test_follow_without_tty_exits_2(self):
        config = mock.Mock()
        with (
            mock.patch.object(list_cmd.sys, "stdin", new=mock.Mock(isatty=lambda: False)),
            mock.patch.object(list_cmd.sys, "stdout", new=mock.Mock(isatty=lambda: False)),
            mock.patch.object(list_cmd, "get_db", return_value=self._fake_conn_with_one_row()),
            self.assertRaisesRegex(SystemExit, r"^2$") as ctx,
        ):
            list_cmd.cmd_list(["--follow"], config)
        self.assertEqual(ctx.exception.code, 2)


class ViewerConstructionTests(unittest.TestCase):
    def test_make_viewer_screen_uses_documented_signature(self):
        with tempfile.TemporaryDirectory() as root:
            jl = os.path.join(root, "run.jsonl")
            out = os.path.join(root, "run.out.txt")
            res = os.path.join(root, "run.result.md")
            for p in (jl, out, res):
                open(p, "w", encoding="utf-8").close()
            screen = make_viewer_screen(jl, "prompt", out, res, {"run_id": "run-1"})
            self.assertIsInstance(screen, JsonlViewerScreen)

    def test_jsonl_viewer_does_not_accept_terminal_status_kwargs(self):
        # Regression guard: the old terminal-stop seam (status_fn= / terminal=)
        # is gone.  The TUI must call the 5-argument signature; passing the old
        # kwargs now raises TypeError, proving the seam was removed rather than
        # silently ignored.
        with tempfile.TemporaryDirectory() as root:
            jl = os.path.join(root, "run.jsonl")
            open(jl, "w", encoding="utf-8").close()
            with self.assertRaises(TypeError):
                JsonlViewerScreen(
                    jl, "prompt", jl, jl, {"run_id": "run-1"},
                    status_fn=lambda: "running", terminal=False,
                )


if __name__ == "__main__":
    unittest.main()
