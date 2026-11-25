"""Regression tests for claude stream-json parsing and run outcome.

The original bug: `claude-opus-5-5` can finish a turn with a trailing `thinking`
block, which makes claude emit

    {"type": "result", "subtype": "success", "is_error": false, "result": ""}

The answer body was already streamed as `assistant` text blocks, but the empty
`result` payload made the run report a failure (exit 1).

The follow-up review found four P1 gaps, all pinned here:

  P1-1  a failed terminal event must win over any earlier success, and
        `execute_run` must not rescue a failed run through the JSONL file scan
  P1-2  several `text` blocks inside ONE assistant message must be merged, while
        other assistant messages (before a tool call) must not leak in
  P1-3  `ClaudeStreamParser` and `extract_result` share one reducer, so the last
        terminal event decides the outcome for both
  P1-4  full matrix below, including `execute_run` exit code / status / output
"""

import json
import sqlite3
import sys
from types import SimpleNamespace

import pytest

from cli import stream
from cli.jsonl_parser import (
    ClaudeTurnReducer,
    extract_result,
    parse_jsonl_line,
)
from cli.stream import make_parser


ANSWER = "# Review\n\nVerdict: REVISE — three findings.\n"
TRAILING_THINKING = "Let me double-check the conclusion once more."
OD = "error_during_execution"


# ── fixtures ────────────────────────────────────────────────────────


def _assistant(*blocks: dict) -> str:
    return json.dumps({
        "type": "assistant",
        "message": {"role": "assistant", "content": list(blocks)},
    })


def _text_block(text: str) -> dict:
    return {"type": "text", "text": text}


def _assistant_text(text: str) -> str:
    return _assistant(_text_block(text))


def _assistant_multi_text(*texts: str) -> str:
    return _assistant(*(_text_block(text) for text in texts))


def _assistant_thinking(text: str) -> str:
    return _assistant({"type": "thinking", "thinking": text})


def _assistant_tool_use(name: str = "Read", tool_id: str = "toolu_01") -> str:
    return _assistant({"type": "tool_use", "id": tool_id, "name": name, "input": {}})


def _tool_result(content: str = "file contents") -> str:
    return json.dumps({
        "type": "user",
        "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_01", "content": content},
        ]},
    })


def _result(subtype: str = "success", is_error: bool = False, result: str = "") -> str:
    return json.dumps({
        "type": "result",
        "subtype": subtype,
        "is_error": is_error,
        "result": result,
        "duration_ms": 217478,
        "num_turns": 19,
        "total_cost_usd": 0.42,
    })


def _write_jsonl(path, lines) -> str:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def _feed_all(parser, lines):
    for line in lines:
        parser.feed(line)
    parser.finish()
    return parser


def _both(lines, tmp_path, name="fixture.jsonl"):
    """Feed the same lines to the live parser and the JSONL replay."""
    parser = _feed_all(make_parser("claude"), lines)
    path = _write_jsonl(tmp_path / name, lines)
    return parser, extract_result(path)


# ── P1-2: per-message text block merging (contract of parse_jsonl_line) ──


def test_parse_jsonl_line_still_emits_one_event_per_text_block():
    """The viewer/progress event contract must stay unchanged."""
    events = parse_jsonl_line(_assistant_multi_text("first ", "second"))

    assert [(event.kind, event.text) for event in events] == [
        ("text", "first "),
        ("text", "second"),
    ]


def test_reducer_merges_blocks_of_a_single_assistant_message():
    reducer = ClaudeTurnReducer()
    reducer.feed_line(_assistant_multi_text("first ", "second"))

    assert reducer.last_assistant_text == "first second"


def test_reducer_keeps_previous_text_for_thinking_or_tool_only_messages():
    reducer = ClaudeTurnReducer()
    reducer.feed_line(_assistant_text(ANSWER))
    reducer.feed_line(_assistant_thinking(TRAILING_THINKING))
    reducer.feed_line(_assistant_tool_use())

    assert reducer.last_assistant_text == ANSWER


def test_p1_2_multi_block_message_is_not_mixed_with_earlier_turn(tmp_path):
    lines = [
        _assistant_text("I will inspect the files first."),
        _assistant_tool_use(),
        _tool_result(),
        _assistant_multi_text("first ", "second"),
        _result(subtype="success", is_error=False, result=""),
    ]

    parser, extracted = _both(lines, tmp_path)

    assert parser.result_text == "first second"
    assert parser.result_is_error is False
    assert extracted == "first second"


@pytest.mark.parametrize(
    "blocks,expected",
    [
        (("hello", " ", "world"), "hello world"),
        (("line1", "\n", "line2"), "line1\nline2"),
        (("a", "", "b"), "ab"),
    ],
)
def test_p2_whitespace_blocks_inside_one_message_are_preserved(tmp_path, blocks, expected):
    """Whitespace-only blocks are separators, not noise to be dropped."""
    lines = [
        _assistant_multi_text(*blocks),
        _result(subtype="success", is_error=False, result=""),
    ]

    parser, extracted = _both(lines, tmp_path)

    assert parser.result_text == expected
    assert extracted == expected


def test_p2_whitespace_only_message_is_not_a_body(tmp_path):
    lines = [
        _assistant_text(ANSWER),
        _assistant_multi_text("   ", "\n"),
        _result(subtype="success", is_error=False, result=""),
    ]

    parser, extracted = _both(lines, tmp_path)

    assert parser.result_text == ANSWER
    assert extracted == ANSWER


# ── P1-3 / original bug: empty success result falls back to the body ──


def test_empty_success_result_falls_back_to_assistant_text(tmp_path):
    lines = [
        _assistant_text(ANSWER),
        _assistant_thinking(TRAILING_THINKING),
        _result(subtype="success", is_error=False, result=""),
    ]

    parser, extracted = _both(lines, tmp_path)

    assert parser.result_text == ANSWER
    assert parser.result_is_error is False
    assert extracted == ANSWER


def test_non_empty_result_payload_wins_over_assistant_text(tmp_path):
    lines = [
        _assistant_text("streamed body"),
        _result(result="canonical body"),
    ]

    parser, extracted = _both(lines, tmp_path)

    assert parser.result_text == "canonical body"
    assert parser.result_is_error is False
    assert extracted == "canonical body"


def test_parser_and_reducer_agree_on_the_same_stream(tmp_path):
    lines = [
        _assistant_text("narration"),
        _assistant_multi_text("part one ", "part two"),
        _result(subtype="success", is_error=False, result=""),
    ]
    path = _write_jsonl(tmp_path / "agree.jsonl", lines)

    reducer = ClaudeTurnReducer()
    for line in lines:
        reducer.feed_line(line)
    parser = _feed_all(make_parser("claude"), lines)

    assert (parser.result_text, parser.result_is_error) == (
        reducer.result_text, reducer.result_is_error
    )
    assert extract_result(path) == reducer.final_result()


# ── P1-1: the last terminal event decides the outcome ──────────────


def test_p1_1_old_success_then_failure_is_a_failure(tmp_path):
    lines = [
        _assistant_text("old success"),
        _result(subtype="success", is_error=False, result="old success"),
        _result(subtype=OD, is_error=True, result="bad"),
    ]

    parser, extracted = _both(lines, tmp_path)

    assert parser.result_is_error is True
    assert parser.result_text == "bad"
    assert extracted is None


def test_p1_1_failure_with_empty_payload_clears_previous_success(tmp_path):
    lines = [
        _assistant_text(ANSWER),
        _result(subtype="success", is_error=False, result=""),
        _result(subtype=OD, is_error=True, result=""),
    ]

    parser, extracted = _both(lines, tmp_path)

    assert parser.result_is_error is True
    assert parser.result_text is None
    assert extracted is None


def test_p1_1_failure_terminal_then_empty_success_cannot_reuse_old_text(tmp_path):
    lines = [
        _assistant_text("old answer"),
        _result(subtype=OD, is_error=True, result="bad"),
        _result(subtype="success", is_error=False, result=""),
    ]

    parser, extracted = _both(lines, tmp_path)

    # the last terminal is a success, but it has no fresh body to report
    assert parser.result_is_error is False
    assert parser.result_text is None
    assert extracted is None


def test_p1_1_repeated_empty_success_cannot_reuse_consumed_text(tmp_path):
    lines = [
        _assistant_text("first"),
        _result(subtype="success", is_error=False, result=""),
        _result(subtype="success", is_error=False, result=""),
    ]

    parser, extracted = _both(lines, tmp_path)

    assert parser.result_is_error is False
    assert parser.result_text is None
    assert extracted is None


def test_error_only_stream_is_a_failure(tmp_path):
    lines = [
        _assistant_text(ANSWER),
        _result(subtype=OD, is_error=True, result=""),
    ]

    parser, extracted = _both(lines, tmp_path)

    assert parser.result_is_error is True
    assert parser.result_text is None
    assert extracted is None


def test_error_payload_is_surfaced_by_the_parser(tmp_path):
    lines = [
        _assistant_text(ANSWER),
        _result(subtype=OD, is_error=True, result="API overloaded"),
    ]

    parser, extracted = _both(lines, tmp_path)

    assert parser.result_is_error is True
    assert parser.result_text == "API overloaded"
    assert extracted is None


# ── P1-3: multiple success terminals ───────────────────────────────


def test_p1_3_second_empty_success_terminal_wins(tmp_path):
    lines = [
        _assistant_text("first"),
        _result(subtype="success", is_error=False, result=""),
        _assistant_text("second"),
        _result(subtype="success", is_error=False, result=""),
    ]

    parser, extracted = _both(lines, tmp_path)

    assert parser.result_text == "second"
    assert parser.result_is_error is False
    assert extracted == "second"


def test_assistant_text_after_success_terminal_is_ignored(tmp_path):
    lines = [
        _assistant_text(ANSWER),
        _result(subtype="success", is_error=False, result=""),
        _assistant_text("after"),
    ]

    parser, extracted = _both(lines, tmp_path)

    assert parser.result_text == ANSWER
    assert parser.result_is_error is False
    assert extracted == ANSWER


def test_non_empty_payload_of_late_success_terminal_wins(tmp_path):
    lines = [
        _assistant_text("first"),
        _result(subtype="success", is_error=False, result=""),
        _assistant_text("second"),
        _result(subtype="success", is_error=False, result="payload wins"),
    ]

    parser, extracted = _both(lines, tmp_path)

    assert parser.result_text == "payload wins"
    assert extracted == "payload wins"


# ── (e) non-success subtype with is_error=False is still a failure ──


@pytest.mark.parametrize("payload", ["", "looks fine"])
def test_non_success_subtype_without_is_error_is_a_failure(tmp_path, payload):
    lines = [
        _assistant_text(ANSWER),
        _result(subtype=OD, is_error=False, result=payload),
    ]

    parser, extracted = _both(lines, tmp_path)

    assert parser.result_is_error is True
    assert extracted is None


# ── interrupted / truncated stream: never a success ────────────────


def test_truncated_stream_without_result_is_not_a_success(tmp_path):
    lines = [
        _assistant_text("half of the answer"),
        _assistant_tool_use(),
    ]

    parser, extracted = _both(lines, tmp_path)

    assert parser.result_text is None
    assert parser.result_is_error is False
    assert extracted is None


def test_missing_jsonl_file_returns_none(tmp_path):
    assert extract_result(str(tmp_path / "does-not-exist.jsonl")) is None


def test_whitespace_only_assistant_text_is_ignored(tmp_path):
    lines = [
        _assistant_text(ANSWER),
        _assistant_text("   \n  "),
        _result(subtype="success", is_error=False, result=""),
    ]

    parser, extracted = _both(lines, tmp_path)

    assert parser.result_text == ANSWER
    assert extracted == ANSWER


# ── P1-2: leading-whitespace JSONL is handled by every entry point ──


def test_indented_success_events_are_parsed_identically(tmp_path):
    lines = [
        "   " + _assistant_text(ANSWER),
        "\t" + _result(subtype="success", is_error=False, result=""),
    ]

    parser, extracted = _both(lines, tmp_path)

    assert parser.result_text == ANSWER
    assert parser.result_is_error is False
    assert extracted == ANSWER


def test_indented_failure_after_success_is_a_failure(tmp_path):
    lines = [
        _assistant_text("old success"),
        _result(subtype="success", is_error=False, result="old success"),
        "    " + _result(subtype=OD, is_error=True, result="bad"),
    ]

    parser, extracted = _both(lines, tmp_path)

    assert parser.result_is_error is True
    assert parser.result_text == "bad"
    assert extracted is None


def test_indented_non_success_subtype_is_a_failure(tmp_path):
    lines = [
        _assistant_text(ANSWER),
        "  " + _result(subtype=OD, is_error=False, result=""),
    ]

    parser, extracted = _both(lines, tmp_path)

    assert parser.result_is_error is True
    assert extracted is None


# ── execute_run: exit code / status / output ───────────────────────


def _make_run_db(tmp_path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(tmp_path / "handoff.db"))
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE runs (uuid TEXT PRIMARY KEY, status TEXT, session_id TEXT,"
        " runtime_info TEXT)"
    )
    conn.execute(
        "INSERT INTO runs (uuid, status, session_id, runtime_info)"
        " VALUES ('uid-1', 'running', NULL, '{}')"
    )
    conn.commit()
    return conn


def _replay_cmd(fixture_path) -> list[str]:
    return [
        sys.executable,
        "-c",
        "import sys\nsys.stdout.write(open(sys.argv[1], encoding='utf-8').read())",
        str(fixture_path),
    ]


def _run_execute_run(tmp_path, lines, capsys, name="run.jsonl"):
    fixture = _write_jsonl(tmp_path / name, lines)
    conn = _make_run_db(tmp_path)
    paths = (
        str(tmp_path / "tasks"),
        str(tmp_path / "run.out.txt"),
        str(tmp_path / "run.result.md"),
    )
    with pytest.raises(SystemExit) as excinfo:
        stream.execute_run(
            cwd=str(tmp_path),
            prompt_text="prompt",
            cmd=_replay_cmd(fixture),
            conn=conn,
            uid="uid-1",
            jsonl_path=str(tmp_path / "captured.jsonl"),
            task_paths_tuple=paths,
            backend_type="claude",
        )
    captured = capsys.readouterr()
    with sqlite3.connect(str(tmp_path / "handoff.db")) as check:
        status = check.execute("SELECT status FROM runs WHERE uuid='uid-1'").fetchone()[0]
    return SimpleNamespace(
        code=excinfo.value.code,
        stdout=captured.out,
        stderr=captured.err,
        status=status,
        result_path=paths[2],
        jsonl_path=str(tmp_path / "captured.jsonl"),
    )


def test_execute_run_succeeds_on_empty_result_with_trailing_thinking(tmp_path, capsys):
    run = _run_execute_run(tmp_path, [
        _assistant_text(ANSWER),
        _assistant_thinking(TRAILING_THINKING),
        _result(subtype="success", is_error=False, result=""),
    ], capsys)

    assert run.code == 0
    assert run.status == "success"
    assert ANSWER.strip() in run.stdout
    assert run.result_path and open(run.result_path, encoding="utf-8").read() == ANSWER


def test_execute_run_parses_indented_success_events(tmp_path, capsys):
    run = _run_execute_run(tmp_path, [
        "  " + _assistant_text(ANSWER),
        "\t" + _result(subtype="success", is_error=False, result=""),
    ], capsys)

    assert run.code == 0
    assert run.status == "success"
    assert ANSWER.strip() in run.stdout


def test_p1_2_execute_run_sees_indented_failure_event(tmp_path, capsys, monkeypatch):
    fallback_calls = []
    monkeypatch.setattr(
        stream, "extract_result",
        lambda path: fallback_calls.append(path) or "stale old success",
    )

    run = _run_execute_run(tmp_path, [
        _assistant_text("old success"),
        _result(subtype="success", is_error=False, result="old success"),
        "    " + _result(subtype=OD, is_error=True, result="bad"),
    ], capsys)

    assert run.code == 1
    assert run.status == "error"
    assert fallback_calls == []
    assert "stale old success" not in run.stdout


def test_p1_1_execute_run_does_not_revive_failed_run(tmp_path, capsys, monkeypatch):
    fallback_calls = []

    def _stale_fallback(path):
        fallback_calls.append(path)
        return "stale old success"

    monkeypatch.setattr(stream, "extract_result", _stale_fallback)

    run = _run_execute_run(tmp_path, [
        _assistant_text("old success"),
        _result(subtype="success", is_error=False, result="old success"),
        _result(subtype=OD, is_error=True, result="bad"),
    ], capsys)

    assert run.code == 1
    assert run.status == "error"
    assert fallback_calls == []  # guard: parser.result_is_error blocks the scan
    assert "stale old success" not in run.stdout
    result_file = open(run.result_path, encoding="utf-8").read()
    assert "stale old success" not in result_file
    assert "no successful result found" in result_file


def test_execute_run_reports_truncated_stream_as_error(tmp_path, capsys):
    run = _run_execute_run(tmp_path, [
        _assistant_text("half of the answer"),
        _assistant_tool_use(),
    ], capsys)

    assert run.code == 1
    assert run.status == "error"
    assert "half of the answer" not in run.stdout
    assert "no successful result found" in open(run.result_path, encoding="utf-8").read()


def test_execute_run_never_successes_on_error_result_with_empty_payload(tmp_path, capsys):
    run = _run_execute_run(tmp_path, [
        _assistant_text(ANSWER),
        _result(subtype=OD, is_error=True, result=""),
    ], capsys)

    assert run.code == 1
    assert run.status == "error"


def test_execute_run_treats_non_success_subtype_as_failure(tmp_path, capsys, monkeypatch):
    fallback_calls = []
    monkeypatch.setattr(
        stream, "extract_result",
        lambda path: fallback_calls.append(path) or "stale old success",
    )

    run = _run_execute_run(tmp_path, [
        _assistant_text(ANSWER),
        # is_error is false, but the subtype is not "success" → failure
        _result(subtype=OD, is_error=False, result="looks fine"),
    ], capsys)

    assert run.code == 1
    assert run.status == "error"
    assert fallback_calls == []
    assert "stale old success" not in run.stdout


# ── other backends must not inherit the claude fallback ────────────


@pytest.mark.parametrize("backend", ["codex", "opencode", "pi"])
def test_other_backends_do_not_gain_claude_fallback(backend):
    parser = make_parser(backend)
    parser.feed(_assistant_text(ANSWER))
    parser.finish()

    assert parser.result_text is None
