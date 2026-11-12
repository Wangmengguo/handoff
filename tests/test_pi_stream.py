import json

from cli.stream import make_parser


def test_pi_stream_returns_last_assistant_message_and_session():
    parser = make_parser("pi")
    assert parser.feed(json.dumps({"type": "session", "id": "session-123"})) == [
        ("session", "session-123"),
    ]
    parser.feed(json.dumps({
        "type": "message_end",
        "message": {"role": "user", "content": [{"type": "text", "text": "PONG?"}]},
    }))
    parser.feed(json.dumps({
        "type": "message_end",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": "PONG"}],
            "stopReason": "stop",
            "usage": {"input": 5, "output": 1, "cacheRead": 2, "cost": {"total": 0.01}},
        },
    }))
    parser.finish()

    assert parser.result_text == "PONG"
    assert parser.result_is_error is False
    assert parser.session_id == "session-123"
    assert parser.usage["input_tokens"] == 5
    assert parser.usage["cache_read_input_tokens"] == 2


def test_pi_stream_error_is_not_success():
    parser = make_parser("pi")
    parser.feed(json.dumps({
        "type": "message_end",
        "message": {"role": "assistant", "content": [], "stopReason": "error", "errorMessage": "quota"},
    }))
    assert parser.result_is_error is True
    assert parser.result_text == "quota"


def test_pi_stream_ignores_non_list_content():
    parser = make_parser("pi")

    assert parser.feed(json.dumps({
        "type": "message_end",
        "message": {"role": "assistant", "content": 1, "stopReason": "stop"},
    })) == []
    assert parser.result_text is None


def test_pi_stream_coerces_non_string_error_message():
    parser = make_parser("pi")

    parser.feed(json.dumps({
        "type": "message_end",
        "message": {
            "role": "assistant", "content": [], "stopReason": "error",
            "errorMessage": 429,
        },
    }))

    assert parser.result_is_error is True
    assert parser.result_text == "429"
