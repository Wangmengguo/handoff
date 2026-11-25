"""Stream processing for handoff.

`execute_run` drives the backend subprocess and owns the common pipeline
(JSONL capture, status transitions, RESULT= protocol). What varies per backend
type is how its output stream is interpreted; that lives in the parsers:

  ClaudeStreamParser — claude `--output-format stream-json` JSONL
  CodexStreamParser  — `codex exec --json` experimental event JSONL
                       (schema notes: docs/design-notes-codex.md)

Parser contract:
  feed(line) / finish() return display events:
    ("progress", text) — progress line for stderr + .out.txt
    ("session", id)    — backend reported the real session id (codex
                         thread.started); execute_run persists it so the run
                         stays resumable
  result_text / result_is_error — final outcome, read after the stream ends
"""

from __future__ import annotations

import sys
import json
import os
import subprocess
import signal
import datetime
from .core import open_private_text
from .jsonl_parser import (
    ClaudeTurnReducer,
    extract_result,
    format_event_for_stream,
    parse_jsonl_line,
)
from .runtime_info import (
    merge_usage,
    process_start_token,
    scan_jsonl_usage,
    update_runtime_info,
    usage_from_json_line,
    usage_is_empty,
)


def _now_ts() -> str:
    return datetime.datetime.now().strftime("%H:%M:%S")


class ClaudeStreamParser:
    """Parses claude stream-json output. Faithful port of the original
    execute_run loop: same event handling, same pending/dedupe semantics.

    Turn outcome (result_text / result_is_error) is owned by the shared
    `ClaudeTurnReducer`, the exact reducer `extract_result()` replays with, so a
    live run and a post-hoc JSONL scan can never disagree."""

    def __init__(self):
        self._turn = ClaudeTurnReducer()
        self.session_id = None
        self.usage = {}
        self._last_ts = ""
        self._last_plan = ""
        self._pending = None  # (ts, plan_text)

    @property
    def result_text(self):
        return self._turn.result_text

    @result_text.setter
    def result_text(self, value):
        self._turn.result_text = value

    @property
    def result_is_error(self):
        return self._turn.result_is_error

    @result_is_error.setter
    def result_is_error(self, value):
        self._turn.result_is_error = value

    def feed(self, line: str) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        # Normalize exactly like `extract_result` does, so indented JSONL (e.g.
        # captured through a PTY) reaches the reducer and the usage scanner.
        stripped = line.strip()
        if not stripped.startswith("{"):
            return out

        # The reducer decides the final (result_text, result_is_error) pair:
        # per-message text merging, empty-success fallback, and last-terminal-
        # wins.  Display events are still derived from parse_jsonl_line below.
        self._turn.feed_line(stripped)

        usage, _is_final = usage_from_json_line(stripped, "claude")
        if usage:
            self.usage = merge_usage(self.usage, usage)

        events = parse_jsonl_line(stripped, self._last_ts)
        for event in events:
            if event.ts:
                self._last_ts = event.ts

            if event.kind in ("result", "result_text"):
                # terminal / payload lines carry no progress text of their own
                self._pending = None
                continue

            if event.kind in ("error", "error_text"):
                # surface any pending progress, then drop it
                self._flush(out)
                self._pending = None
                continue

            plan_text = format_event_for_stream(event)
            if not plan_text:
                self._flush(out)
                continue

            self._flush(out)
            ts = event.ts or _now_ts()
            self._pending = (ts, plan_text)
        return out

    def finish(self) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        self._flush(out)
        return out

    def _flush(self, out: list):
        if not self._pending:
            return
        ts, plan_text = self._pending
        self._pending = None
        if not plan_text or plan_text == self._last_plan:
            return
        out.append(("progress", f"{ts} {plan_text}"))
        self._last_plan = plan_text


def _first_line(text: object, limit: int = 200) -> str:
    value = text if isinstance(text, str) else str(text)
    line = value.strip().splitlines()[0] if value.strip() else ""
    return line[:limit]


class CodexStreamParser:
    """Parses `codex exec --json` events (see docs/design-notes-codex.md).

    session ← thread.started.thread_id; progress ← item events; result ← the
    last agent_message at turn.completed, or the error message on turn.failed.
    Unknown event/item types are skipped so minor schema drift is survivable.
    """

    def __init__(self):
        self.result_text = None
        self.result_is_error = False
        self.session_id = None
        self.usage = {}
        self._last_agent_message = None

    def feed(self, line: str) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        line = line.strip()
        if not line.startswith("{"):
            return out
        try:
            obj = json.loads(line)
        except ValueError:
            return out
        if not isinstance(obj, dict):
            return out

        etype = obj.get("type")
        ts = _now_ts()

        if etype == "thread.started":
            tid = obj.get("thread_id")
            if tid:
                self.session_id = tid
                out.append(("session", tid))
                out.append(("progress", f"{ts} session {tid}"))
        elif etype in ("item.started", "item.completed"):
            item = obj.get("item") or {}
            itype = item.get("type")
            if itype == "command_execution" and etype == "item.started":
                command = item.get("command", "")
                if command:
                    out.append(("progress", f"{ts} $ {_first_line(command)}"))
            elif itype == "reasoning" and etype == "item.completed":
                text = item.get("text", "")
                if text:
                    out.append(("progress", f"{ts} {_first_line(text)}"))
            elif itype == "agent_message" and etype == "item.completed":
                text = item.get("text", "")
                if text:
                    self._last_agent_message = text
                    out.append(("progress", f"{ts} {_first_line(text)}"))
        elif etype == "turn.completed":
            usage, _is_final = usage_from_json_line(line, "codex")
            if usage:
                self.usage = merge_usage(self.usage, usage, accumulate_turn=True)
            if self._last_agent_message is not None:
                self.result_text = self._last_agent_message
                self.result_is_error = False
        elif etype == "turn.failed":
            message = (obj.get("error") or {}).get("message") or "turn failed"
            self.result_text = message
            self.result_is_error = True
            out.append(("progress", f"{ts} error: {_first_line(message)}"))
        elif etype == "error":
            # transient (e.g. reconnect retries) — surface but keep streaming
            message = obj.get("message", "")
            if message:
                out.append(("progress", f"{ts} error: {_first_line(message)}"))
        return out

    def finish(self) -> list[tuple[str, str]]:
        return []


class OpenCodeStreamParser:
    """Collect OpenCode JSON events and keep its session available for resume."""

    def __init__(self):
        self.result_text = None
        self.result_is_error = False
        self.session_id = None
        self.usage = {}
        self._current_texts = []
        self._last_completed_text = ""

    def feed(self, line: str) -> list[tuple[str, str]]:
        try:
            obj = json.loads(line)
        except ValueError:
            return []
        if not isinstance(obj, dict):
            return []
        out = []
        sid = obj.get("sessionID")
        if isinstance(sid, str) and sid and sid != self.session_id:
            self.session_id = sid
            out.append(("session", sid))
        etype = obj.get("type")
        part = obj.get("part") or {}
        if etype == "step_start":
            self._current_texts = []
        elif etype == "text" and isinstance(part, dict):
            value = part.get("text")
            if isinstance(value, str) and value:
                self._current_texts.append(value)
                out.append(("progress", f"{_now_ts()} {_first_line(value)}"))
        elif etype == "error":
            error = obj.get("error") or {}
            if isinstance(error, dict):
                data = error.get("data") or {}
                message = error.get("message") or (data.get("message") if isinstance(data, dict) else "")
            else:
                message = str(error)
            self.result_is_error = True
            self.result_text = str(message or "OpenCode reported an error")
            out.append(("progress", f"{_now_ts()} error: {_first_line(self.result_text)}"))
        elif etype == "step_finish":
            if self._current_texts:
                self._last_completed_text = "".join(self._current_texts)
                self._current_texts = []
            usage, _ = usage_from_json_line(line, "opencode")
            if usage:
                self.usage = merge_usage(self.usage, usage, accumulate_turn=True)
        return out

    def finish(self) -> list[tuple[str, str]]:
        if not self.result_is_error:
            if self._current_texts:
                self.result_text = "".join(self._current_texts)
            elif self._last_completed_text:
                self.result_text = self._last_completed_text
        return []


class PiStreamParser:
    """Read Pi JSON mode events, retaining the session and final assistant turn."""

    def __init__(self):
        self.result_text = None
        self.result_is_error = False
        self.session_id = None
        self.usage = {}
        self._last_progress = ""

    def feed(self, line: str) -> list[tuple[str, str]]:
        try:
            obj = json.loads(line)
        except ValueError:
            return []
        if not isinstance(obj, dict):
            return []
        etype = obj.get("type")
        if etype == "session":
            sid = obj.get("id")
            if isinstance(sid, str) and sid:
                self.session_id = sid
                return [("session", sid)]
        if etype == "message_end":
            message = obj.get("message") or {}
            if not isinstance(message, dict) or message.get("role") != "assistant":
                return []
            usage, _ = usage_from_json_line(line, "pi")
            if usage:
                self.usage = merge_usage(self.usage, usage, accumulate_turn=True)
            content = message.get("content") or []
            if not isinstance(content, list):
                content = []
            text = "".join(
                part.get("text", "") for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            )
            stop_reason = message.get("stopReason")
            if stop_reason in ("error", "aborted"):
                self.result_text = str(
                    message.get("errorMessage") or text or "Pi reported an error"
                )
                self.result_is_error = True
                progress = f"error: {_first_line(self.result_text)}"
                self._last_progress = progress
                return [("progress", f"{_now_ts()} {progress}")]
            if text:
                self.result_text = text
                self.result_is_error = False
                progress = _first_line(text)
                if progress and progress != self._last_progress:
                    self._last_progress = progress
                    return [("progress", f"{_now_ts()} {progress}")]
            return []
        if etype == "error":
            error = obj.get("error") or obj.get("message") or "Pi reported an error"
            self.result_text = error.get("message", str(error)) if isinstance(error, dict) else str(error)
            self.result_is_error = True
            return [("progress", f"{_now_ts()} error: {_first_line(self.result_text)}")]
        return []

    def finish(self) -> list[tuple[str, str]]:
        return []


def make_parser(backend_type: str):
    if backend_type == "codex":
        return CodexStreamParser()
    if backend_type == "opencode":
        return OpenCodeStreamParser()
    if backend_type == "pi":
        return PiStreamParser()
    return ClaudeStreamParser()


def execute_run(
    cwd: str,
    prompt_text: str,
    cmd: list[str],
    conn,
    uid: str,
    jsonl_path: str,
    task_paths_tuple,
    backend_type: str = "claude",
):
    """Execute a backend run: pipe output to JSONL, display progress, extract result.

    This is the core execution loop for 'run'.

    The `cmd` list should already be the full backend invocation, including any
    PTY wrapper (wrapping happens in the command function).
    """
    _, out_path, result_path = task_paths_tuple

    def current_status() -> str:
        row = conn.execute("SELECT status FROM runs WHERE uuid = ?", (uid,)).fetchone()
        return row["status"] if row else ""

    def persist_runtime(*, clear_pid: bool = False):
        usage = getattr(parser, "usage", {}) or {}
        if usage_is_empty(usage):
            usage = scan_jsonl_usage(jsonl_path, backend_type)
        update_runtime_info(conn, uid, pid=0 if clear_pid else None, usage=usage)

    def update_status(status: str, *, clear_pid: bool = False, persist_usage: bool = False):
        if persist_usage or clear_pid:
            persist_runtime(clear_pid=clear_pid)
        conn.execute("UPDATE runs SET status = ? WHERE uuid = ?", (status, uid))
        conn.commit()

    def emit_result_marker():
        disp = f"RESULT={result_path}"
        print(disp, file=sys.stderr, flush=True)
        with open_private_text(out_path, "a") as of:
            of.write(disp + "\n")

    def finish_success(result_text: str):
        update_status("success", clear_pid=True, persist_usage=True)
        with open_private_text(result_path, "w") as rf:
            rf.write(result_text)
        emit_result_marker()
        conn.close()
        print(result_text)
        sys.exit(0)

    parser = make_parser(backend_type)

    preexec_fn = os.setsid if hasattr(os, "setsid") else None
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdin=subprocess.DEVNULL,  # prompt travels in argv; never let the PTY
        # wrapper read our stdin (a non-tty stdin makes `script` flaky)
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        preexec_fn=preexec_fn,
    )
    update_runtime_info(
        conn,
        uid,
        pid=proc.pid,
        process_start_token=process_start_token(proc.pid),
    )
    conn.commit()

    try:
        with open_private_text(jsonl_path, "w") as jf, open_private_text(out_path, "w") as of:

            def handle_events(events):
                for kind, payload in events:
                    if kind == "session":
                        # the backend assigned the real session id (codex);
                        # persist it so this run stays resumable
                        conn.execute(
                            "UPDATE runs SET session_id = ? WHERE uuid = ?",
                            (payload, uid),
                        )
                        conn.commit()
                    elif kind == "progress":
                        print(payload, file=sys.stderr, flush=True)
                        of.write(payload + "\n")
                        of.flush()

            for line_bytes in proc.stdout:
                try:
                    line = line_bytes.decode("utf-8", errors="replace").rstrip("\r\n")
                except UnicodeDecodeError:
                    line = line_bytes.decode("latin-1", errors="replace").rstrip("\r\n")

                jf.write(line + "\n")
                jf.flush()

                handle_events(parser.feed(line))

            handle_events(parser.finish())

    except KeyboardInterrupt:
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        update_status("interrupted", clear_pid=True, persist_usage=True)
        with open_private_text(result_path, "w") as rf:
            rf.write("INTERRUPTED\n")
        emit_result_marker()
        print("\nhandoff run: interrupted", file=sys.stderr)
        conn.close()
        sys.exit(130)

    proc.wait()

    if current_status() == "interrupted":
        update_status("interrupted", clear_pid=True, persist_usage=True)
        with open_private_text(result_path, "w") as rf:
            rf.write("INTERRUPTED\n")
        emit_result_marker()
        conn.close()
        sys.exit(130)

    if parser.result_text is not None and not parser.result_is_error and (
        backend_type not in ("opencode", "pi") or proc.returncode == 0
    ):
        finish_success(parser.result_text)

    # Claude file replay is only a safety net for a stream that ended without a
    # usable parser state.  It must never resurrect a failed run: when the last
    # terminal event was an error there is no successful result to report.
    if backend_type == "claude" and not parser.result_is_error:
        result = extract_result(jsonl_path)
        if result:
            finish_success(result)

    update_status("error", clear_pid=True, persist_usage=True)
    diag = f"handoff run: no successful result found; exit status {proc.returncode}\nJSONL={jsonl_path}\n"
    if parser.result_is_error and parser.result_text:
        diag = f"handoff run: backend reported an error: {parser.result_text}\n" + diag
    print(diag.rstrip(), file=sys.stderr)
    print(f"JSONL={jsonl_path}", file=sys.stderr)
    with open_private_text(result_path, "w") as rf:
        rf.write(diag)
    emit_result_marker()
    conn.close()
    sys.exit(1)
