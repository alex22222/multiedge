import io
import json

import pytest

from multiedge import openai_session as app


def stream(*items):
    return io.StringIO(''.join('data: ' + json.dumps(item) + '\n\n' for item in items))


def test_stream_text_and_completion(capsys):
    result = app.consume(None, stream(
        {"type": "agent.session.created", "session": {"id": "sess_123"}},
        {"type": "agent.session.turn.output_text.delta", "item_id": "a", "delta": "hello"},
        {"type": "agent.session.turn.output_text.done", "item_id": "a", "text": "hello"},
        {"type": "agent.session.turn.completed", "turn": {}}))
    assert result == "sess_123"
    assert capsys.readouterr().out == "hello\n"


def test_failed_or_interrupted_turn_is_not_success():
    with pytest.raises(RuntimeError, match="turn.failed"):
        app.consume(None, stream({"type": "agent.session.turn.failed", "turn": {}}))
    with pytest.raises(RuntimeError, match="before turn completion"):
        app.consume(None, stream({"type": "agent.session.idle"}))


def test_unknown_function_returns_error_to_agent(monkeypatch):
    submitted = []
    monkeypatch.setattr(app, "request", lambda *args: submitted.append(args))
    app.handle_actions("config", "sess_123", [{"type": "function_call", "turn_id": "turn_1",
                                               "call_id": "call_1", "name": "unknown"}])
    result = submitted[0][2]["events"][0]
    assert result["success"] is False and result["call_id"] == "call_1"
