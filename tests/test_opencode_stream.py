import json

from cli.stream import make_parser


def test_opencode_stream_preserves_session_and_result():
    parser = make_parser("opencode")
    assert parser.feed(json.dumps({
        "type": "step_start", "sessionID": "ses_123", "part": {"type": "step-start"},
    })) == [("session", "ses_123")]
    parser.feed(json.dumps({
        "type": "text", "sessionID": "ses_123", "part": {"type": "text", "text": "PONG"},
    }))
    parser.feed(json.dumps({
        "type": "step_finish", "sessionID": "ses_123",
        "part": {"type": "step-finish", "tokens": {"input": 2, "output": 1}},
    }))
    parser.finish()

    assert parser.result_text == "PONG"
    assert parser.result_is_error is False
    assert parser.session_id == "ses_123"
    assert parser.usage["input_tokens"] == 2


def test_opencode_error_rejects_earlier_text():
    parser = make_parser("opencode")
    parser.feed(json.dumps({"type": "text", "part": {"text": "partial"}}))
    parser.feed(json.dumps({"type": "error", "error": {"message": "unauthorized"}}))
    parser.finish()

    assert parser.result_is_error is True
    assert parser.result_text == "unauthorized"


def test_opencode_nested_error_message_is_reported():
    parser = make_parser("opencode")
    parser.feed(json.dumps({
        "type": "error",
        "error": {"name": "UnknownError", "data": {"message": "Upstream unavailable"}},
    }))
    assert parser.result_text == "Upstream unavailable"


def test_opencode_returns_only_the_last_completed_step_text():
    parser = make_parser("opencode")
    parser.feed(json.dumps({"type": "step_start", "sessionID": "ses_123"}))
    parser.feed(json.dumps({"type": "text", "part": {"text": "I will inspect the files."}}))
    parser.feed(json.dumps({"type": "step_finish", "part": {"tokens": {"input": 2}}}))
    parser.feed(json.dumps({"type": "step_start", "sessionID": "ses_123"}))
    parser.feed(json.dumps({"type": "text", "part": {"text": "Final answer"}}))
    parser.feed(json.dumps({"type": "step_finish", "part": {"tokens": {"output": 2}}}))
    parser.finish()

    assert parser.result_text == "Final answer"


def test_opencode_coerces_non_string_error_message():
    parser = make_parser("opencode")

    parser.feed(json.dumps({"type": "error", "error": {"message": 503}}))

    assert parser.result_is_error is True
    assert parser.result_text == "503"
