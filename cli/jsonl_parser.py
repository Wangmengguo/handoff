"""Shared JSONL parsing and formatting helpers."""

from __future__ import annotations

import datetime
import json
from dataclasses import dataclass
from typing import TextIO

from rich.text import Text


@dataclass
class ParsedEvent:
    """One parsed event extracted from a JSONL line."""

    ts: str
    text: str
    kind: str


def _extract_time(obj: dict) -> str:
    ts_str = obj.get("timestamp", "")
    if ts_str and isinstance(ts_str, str):
        try:
            dt = datetime.datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
            # Convert to local timezone (ISO timestamps from Claude are UTC)
            if dt.tzinfo is not None:
                dt = dt.astimezone()
            return dt.strftime("%H:%M:%S")
        except (ValueError, TypeError):
            pass
    return ""


def _collapse_whitespace(text: str) -> str:
    return " ".join(text.split())


def _truncate(text: str, n: int = 80) -> str:
    collapsed = _collapse_whitespace(text)
    if len(collapsed) <= n:
        return collapsed
    return collapsed[: n - 1] + "…"


def _short_tool_id(tool_id: str) -> str:
    if "_" in tool_id:
        return tool_id.split("_")[-1][:8]
    return tool_id[:8]


def parse_jsonl_line(line: str, prev_ts: str = "") -> list[ParsedEvent]:
    """Parse one JSONL line into zero or more logical events."""
    line = line.strip()
    if not line.startswith("{"):
        return []

    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return []

    ts = _extract_time(obj) or prev_ts
    t = obj.get("type", "")
    events: list[ParsedEvent] = []

    if t == "stream_event":
        se = obj.get("event", {})
        et = se.get("type", "")
        if et == "content_block_start":
            cb = se.get("content_block", {})
            if cb.get("type") == "tool_use":
                name = cb.get("name", "?")
                tool_id = cb.get("id", "")
                events.append(ParsedEvent(ts, f"{name} {_short_tool_id(tool_id)}", "tool"))
        elif et == "message_start":
            model = se.get("message", {}).get("model", "")
            if model:
                events.append(ParsedEvent(ts, f"model: {model}", "info"))

    elif t == "assistant":
        for content in obj.get("message", {}).get("content", []):
            ct = content.get("type", "")
            if ct == "text":
                text = content.get("text", "")
                if isinstance(text, str) and text.strip():
                    events.append(ParsedEvent(ts, text, "text"))
            elif ct == "tool_use":
                name = content.get("name", "?")
                tool_id = content.get("id", "")
                events.append(ParsedEvent(ts, f"{name} {_short_tool_id(tool_id)}", "tool"))

    elif t == "user":
        content = obj.get("message", {}).get("content", [])
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "tool_result":
                    result = item.get("content", "")
                    if isinstance(result, str) and result.strip():
                        events.append(ParsedEvent(ts, result, "info"))

    elif t == "system":
        subtype = obj.get("subtype", "")
        if subtype == "status":
            status = obj.get("status", "")
            if status:
                events.append(ParsedEvent(ts, f"status: {status}", "info"))
        elif subtype == "task_started":
            desc = obj.get("description", "")
            if desc:
                events.append(ParsedEvent(ts, desc, "task"))

    elif t == "result":
        subtype = obj.get("subtype", "")
        is_success = subtype == "success" and not obj.get("is_error", False)
        duration = obj.get("duration_ms", 0)
        cost = obj.get("total_cost_usd", 0)
        turns = obj.get("num_turns", 0)
        dur_str = f"{duration / 1000:.0f}s" if duration else "?"
        summary = f"Done  {dur_str}  {turns} turns  ${cost:.4f}"
        if is_success:
            events.append(ParsedEvent(ts, summary, "result"))
        else:
            events.append(ParsedEvent(ts, f"ERROR: {summary}", "error"))

        result_text = obj.get("result", "")
        if isinstance(result_text, str) and result_text:
            result_kind = "result_text" if is_success else "error_text"
            events.append(ParsedEvent(ts, result_text, result_kind))

    return events


def read_events(handle: TextIO, prev_ts: str = "") -> tuple[list[ParsedEvent], str]:
    """Read all remaining lines from a file handle into parsed events."""
    last_ts = prev_ts
    events: list[ParsedEvent] = []
    for line in handle:
        parsed = parse_jsonl_line(line, last_ts)
        for event in parsed:
            if event.ts:
                last_ts = event.ts
            events.append(event)
    return events, last_ts


def format_event_for_viewer(event: ParsedEvent) -> str | None:
    """Format one parsed event into a compact list-view line."""
    if event.kind == "result_text":
        return None

    ts = event.ts or " " * 8
    kind_mark = {
        "tool": "▷",
        "text": "✎",
        "result": "✓",
        "error": "✗",
        "task": "▶",
        "info": "·",
    }.get(event.kind, " ")
    return f"`{ts}` {kind_mark} {_truncate(event.text)}"


def format_event_as_rich(event: ParsedEvent) -> Text | None:
    """Format one parsed event as a rich Text with styled spans.

    Returns None for result_text/error_text events (handled separately by
    the viewer as Markdown content).  The returned Text uses colour/emphasis
    per kind: tool=cyan, text=default, result=green, error=red, task=yellow,
    info=dim.
    """
    if event.kind in ("result_text", "error_text"):
        return None

    ts = event.ts or " " * 8
    mark_map = {
        "tool": "▷",
        "text": "✎",
        "result": "✓",
        "error": "✗",
        "task": "▶",
        "info": "·",
    }
    colour_map = {
        "tool": "cyan",
        "text": "",
        "result": "green",
        "error": "red",
        "task": "yellow",
        "info": "dim",
    }
    mark = mark_map.get(event.kind, " ")
    colour = colour_map.get(event.kind, "")

    text = Text()
    text.append(f"{ts:8}", style="dim")
    text.append(" │ ", style="dim")
    text.append(mark, style=colour)
    text.append(" ")
    text.append(_truncate(event.text))
    return text


def format_event_for_stream(event: ParsedEvent) -> str | None:
    """Return the single-line text stream shown during `handoff run`."""
    if event.kind != "text":
        return None
    text = _collapse_whitespace(event.text)
    return text or None


def _assistant_message_text(obj: dict) -> str:
    """Merge every `text` block of ONE `assistant` message, verbatim.

    Claude may split a single answer into several `text` blocks inside the same
    message (`[{"type":"text","text":"first "}, ...]`).  They belong to the
    same turn, so they are concatenated in order.  Whitespace-only blocks are
    kept as separators (`["hello", " ", "world"]` → `"hello world"`); only a
    message whose merged text is entirely blank yields "" and therefore leaves
    the previous candidate untouched (that is what keeps the opus-5-5 trailing
    `thinking` block from wiping the answer).
    """
    message = obj.get("message")
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "text":
            continue
        text = block.get("text")
        if isinstance(text, str):
            # Keep the raw block: whitespace-only blocks are legitimate
            # separators inside a single message (`["hello", " ", "world"]`).
            parts.append(text)
    joined = "".join(parts)
    return joined if joined.strip() else ""


class ClaudeTurnReducer:
    """Single source of truth for a claude stream-json turn outcome.

    Both `ClaudeStreamParser` (live run) and `extract_result` (post-hoc JSONL
    replay) feed lines through this reducer, so the two code paths can never
    disagree.

    Rules:
      * `assistant` line with text blocks: merge this message's blocks and make
        it the current run of assistant text (`last_assistant_text`).
      * `result` line (success: `subtype == "success"` and not `is_error`):
        success; `result_text = result` when the payload is non-empty, otherwise
        the last assistant text *before this terminal event*, overriding any
        older `result_text`.
      * `result` line (failure: `is_error` true or `subtype != "success"`):
        failure; `result_text = result or None`, so a stale success never
        survives.
      * Assistant text arriving *after* a terminal event updates only the
        candidate for a possible later terminal event; it never rewrites the
        already-locked `result_text`.
      * Every terminal event consumes the candidate, so a later empty success
        can never reuse text that belonged to an earlier turn.

    The last terminal event always wins.
    """

    __slots__ = ("result_text", "result_is_error", "last_assistant_text")

    def __init__(self) -> None:
        self.result_text: str | None = None
        self.result_is_error = False
        self.last_assistant_text: str | None = None

    def feed_line(self, line: str) -> None:
        line = line.strip()
        if not line.startswith("{"):
            return
        try:
            obj = json.loads(line)
        except (ValueError, TypeError):
            return
        self.feed_object(obj)

    def feed_object(self, obj: object) -> None:
        if not isinstance(obj, dict):
            return
        etype = obj.get("type")
        if etype == "assistant":
            text = _assistant_message_text(obj)
            if text:
                self.last_assistant_text = text
        elif etype == "result":
            self._apply_result(obj)

    def _apply_result(self, obj: dict) -> None:
        subtype = obj.get("subtype", "")
        is_error = bool(obj.get("is_error", False))
        payload = obj.get("result", "")
        if not isinstance(payload, str):
            payload = ""
        if subtype == "success" and not is_error:
            self.result_is_error = False
            self.result_text = payload or self.last_assistant_text
        else:
            self.result_is_error = True
            self.result_text = payload or None
        # A terminal event consumes the candidate run of assistant text: a
        # later empty-success terminal may only use assistant text produced
        # after this point, never the text that belonged to an earlier turn.
        self.last_assistant_text = None

    def final_result(self) -> str | None:
        """Return the final text for a successful turn, else None."""
        if self.result_is_error:
            return None
        return self.result_text


def extract_result(jsonl_path: str) -> str | None:
    """Return the final successful text of a claude stream-json JSONL file.

    Uses the same `ClaudeTurnReducer` as the live `ClaudeStreamParser`, so the
    CLI and any post-hoc replay always agree: the last terminal `result` event
    decides the outcome.  A failed or truncated run returns None even if an
    earlier turn produced text.
    """
    reducer = ClaudeTurnReducer()
    try:
        with open(jsonl_path, "r", encoding="utf-8") as handle:
            for line in handle:
                reducer.feed_line(line)
    except FileNotFoundError:
        return None
    return reducer.final_result()
