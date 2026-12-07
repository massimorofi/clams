"""Claudio client against a mocked transport (no network).

Focus: the session-lifecycle error mapping the runner's rollover depends on.
A 409 workspace_unavailable means the stored session's bound workspace was
deleted (worktree cleanup) — the session is resumable-in-name-only, so it must
surface as SessionNotFound (the runner rolls over and retries cold), not as a
generic ClaudioError that fails the task and burns an attempt.
"""
from __future__ import annotations

import httpx
import pytest

from clams.claudio_client import (ChatResponse, ClaudioClient, ClaudioError,
                                  SessionNotFound, is_agent_not_running)


def test_is_agent_not_running():
    """#334: only the stopped-runtime 409 is the operator-startable infra
    class; other 409s and other errors are not."""
    assert is_agent_not_running(ClaudioError(
        'claudio chat failed 409: {"error":{"code":"agent_not_running",'
        '"message":"Agent runtime is stopped."}}', status=409))
    assert not is_agent_not_running(ClaudioError(
        'claudio chat failed 409: {"error":{"code":"agent_already_running"}}',
        status=409))
    assert not is_agent_not_running(ClaudioError("boom", status=500))
    assert not is_agent_not_running(ValueError("agent_not_running"))


def make_client(handler):
    return ClaudioClient("http://claudio.test:8100", "tok",
                         transport=httpx.MockTransport(handler))


WORKSPACE_GONE = {"error": {
    "code": "workspace_unavailable",
    "message": ("Session 'a311e2ca' was created in /work/wt-a2, which no "
                "longer exists. Start a new session, or restore the folder."),
    "retryable": False,
}}


def test_409_workspace_unavailable_raises_session_not_found():
    client = make_client(lambda req: httpx.Response(409, json=WORKSPACE_GONE))
    with pytest.raises(SessionNotFound) as ei:
        client.chat("go", session_id="a311e2ca")
    assert ei.value.status == 409
    assert "a311e2ca" in str(ei.value)
    assert "workspace is gone" in str(ei.value)


def test_409_other_error_code_raises_claudio_error():
    def handler(req):
        return httpx.Response(409, json={"error": {
            "code": "session_busy", "message": "a run is already active",
            "retryable": True}})
    client = make_client(handler)
    with pytest.raises(ClaudioError) as ei:
        client.chat("go", session_id="s1")
    assert not isinstance(ei.value, SessionNotFound)
    assert ei.value.status == 409


def test_409_non_json_body_raises_claudio_error():
    client = make_client(lambda req: httpx.Response(
        409, text="<html>conflict</html>",
        headers={"content-type": "text/html"}))
    with pytest.raises(ClaudioError) as ei:
        client.chat("go", session_id="s1")
    assert not isinstance(ei.value, SessionNotFound)
    assert ei.value.status == 409


def test_404_raises_session_not_found():
    client = make_client(lambda req: httpx.Response(
        404, json={"error": {"code": "not_found", "message": "no session"}}))
    with pytest.raises(SessionNotFound) as ei:
        client.chat("go", session_id="gone")
    assert ei.value.status == 404


def test_200_returns_chat_response():
    def handler(req):
        import json as _json
        sent = _json.loads(req.content)
        assert sent["message"] == "hello"
        return httpx.Response(200, json={
            "run_id": "r1", "session_id": "s9",
            "final_output": "done", "usage": {"input_tokens": 3,
                                              "output_tokens": 7}})
    client = make_client(handler)
    resp = client.chat("hello", session_id="s9")
    assert isinstance(resp, ChatResponse)
    assert (resp.run_id, resp.session_id, resp.final_output) == ("r1", "s9", "done")
    assert resp.total_tokens == 10
