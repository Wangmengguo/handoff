import asyncio
import signal
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cli.commands import tail
from cli.jsonl_viewer import JsonlViewerScreen, install_exit_signal_handlers


class _Conn:
    def close(self):
        pass


class TailTtyTests(unittest.TestCase):
    def test_non_tty_stdin_exits_before_db_access(self):
        with (
            mock.patch.object(tail.sys.stdin, "isatty", return_value=False),
            mock.patch.object(tail.sys.stdout, "isatty", return_value=True),
            mock.patch.object(tail, "get_db") as get_db,
            self.assertRaisesRegex(SystemExit, "2"),
        ):
            tail.cmd_tail([])
        get_db.assert_not_called()

    def test_non_tty_stdout_exits_before_db_access(self):
        with (
            mock.patch.object(tail.sys.stdin, "isatty", return_value=True),
            mock.patch.object(tail.sys.stdout, "isatty", return_value=False),
            mock.patch.object(tail, "get_db") as get_db,
            self.assertRaisesRegex(SystemExit, "2"),
        ):
            tail.cmd_tail([])
        get_db.assert_not_called()

    def test_tty_invocation_reaches_viewer(self):
        row = {
            "run_id": "run-1",
            "jsonl_path": __file__,
            "status": "success",
            "created_at": "now",
            "cwd": "/tmp",
            "uuid": "uuid-1",
        }
        run_tail = mock.Mock()
        with (
            mock.patch.object(tail.sys.stdin, "isatty", return_value=True),
            mock.patch.object(tail.sys.stdout, "isatty", return_value=True),
            mock.patch.object(tail, "get_db", return_value=_Conn()),
            mock.patch.object(tail, "find_run", return_value=row),
            mock.patch.object(tail, "task_paths", return_value=("p", "o", "r")),
            mock.patch("cli.jsonl_viewer.run_tail", run_tail),
        ):
            tail.cmd_tail(["run-1"])
        self.assertTrue(run_tail.called)
        self.assertTrue(run_tail.call_args.kwargs["terminal"])


class ViewerLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def _screen(self, root: str, status_fn):
        jsonl = Path(root, "run.jsonl")
        output = Path(root, "run.out.txt")
        result = Path(root, "run.result.md")
        jsonl.write_text("", encoding="utf-8")
        output.write_text("", encoding="utf-8")
        screen = JsonlViewerScreen(
            str(jsonl), "prompt", str(output), str(result),
            {"run_id": "run-1"}, status_fn=status_fn,
        )
        screen._poll_interval = 0.005
        return screen, output, result

    async def test_running_to_terminal_stops_after_stable_window(self):
        statuses = iter(["running", "success", "success", "success", "success"])
        calls = 0

        def status():
            nonlocal calls
            calls += 1
            return next(statuses, "success")

        with tempfile.TemporaryDirectory() as root:
            screen, _, _ = self._screen(root, status)
            await asyncio.wait_for(
                screen._poll_jsonl.__wrapped__(screen), timeout=0.2
            )
        self.assertFalse(screen._keep_polling)
        self.assertGreaterEqual(calls, 4)

    async def test_terminal_startup_catches_late_result_then_stops(self):
        with tempfile.TemporaryDirectory() as root:
            screen, output, result = self._screen(root, lambda: "success")
            screen._terminal = True

            async def finish_write():
                await asyncio.sleep(0.003)
                result.write_text("late result", encoding="utf-8")
                output.write_text("RESULT=late", encoding="utf-8")

            await asyncio.gather(
                screen._poll_jsonl.__wrapped__(screen), finish_write()
            )
        self.assertFalse(screen._keep_polling)
        self.assertEqual(screen._result_text, "late result")


class SignalHandlerTests(unittest.TestCase):
    def test_hup_and_term_exit_and_handlers_are_restored(self):
        app = mock.Mock()
        installed = {}
        previous = object()

        def fake_signal(sig, handler):
            installed[sig] = handler
            return previous

        with mock.patch("cli.jsonl_viewer.signal.signal", side_effect=fake_signal):
            teardown = install_exit_signal_handlers(app)
            for sig in (signal.SIGHUP, signal.SIGTERM):
                installed[sig](sig, None)
            teardown()

        self.assertEqual(app.exit.call_count, 2)
        self.assertEqual(installed[signal.SIGHUP], previous)
        self.assertEqual(installed[signal.SIGTERM], previous)


if __name__ == "__main__":
    unittest.main()
