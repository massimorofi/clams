"""ClaudioClient.learning() against a stubbed transport (no network).

Covers the GET /api/v1/learning?limit=N contract: envelope parsing, the
Bearer auth header shared with chat(), ClaudioError on non-2xx or transport
failure, and limit propagation to the query string.
"""
from __future__ import annotations

import httpx
import pytest

from clams.claudio_client import ClaudioClient, ClaudioError, ClaudioUnavailable


def make_client(handler):
    return ClaudioClient("http://claudio.test:8100", "tok",
                         transport=httpx.MockTransport(handler))


LEARNING_ITEM = {
    "id": "l-1",
    "created_at": "2026-11-30T10:15:00Z",
    "category": "bug",
    "title": "Chat timeout on long agentic runs",
    "error_description": "POST /api/v1/chat timed out after 30s",
    "root_cause": "default httpx timeout applied to long runs",
    "fix_applied": "pass timeout=None for task runs",
    "validated": True,
    "critical": False,
    "recurrence_count": 3,
    "status": "open",
    "promoted_skill": None,
    "raw_excerpt": "httpx.TimeoutException: timed out",
}


def test_learning_success_returns_learnings_list():
    def handler(req):
        assert req.method == "GET"
        assert req.url.path == "/api/v1/learning"
        assert req.headers["authorization"] == "Bearer tok"
        return httpx.Response(200, json={"learnings": [LEARNING_ITEM]})

    client = make_client(handler)
    items = client.learning()
    assert isinstance(items, list)
    assert items == [LEARNING_ITEM]
    item = items[0]
    for field in ("id", "created_at", "category", "title", "error_description",
                  "root_cause", "fix_applied", "validated", "critical",
                  "recurrence_count", "status", "promoted_skill", "raw_excerpt"):
        assert field in item


def test_learning_empty_envelope_returns_empty_list():
    client = make_client(lambda req: httpx.Response(200, json={"learnings": []}))
    assert client.learning() == []


def test_learning_non_2xx_raises_claudio_error():
    def handler(req):
        return httpx.Response(500, json={
            "error": {"code": "internal_error", "message": "boom",
                      "retryable": True}})

    client = make_client(handler)
    with pytest.raises(ClaudioError) as ei:
        client.learning()
    assert ei.value.status == 500


def test_learning_401_raises_claudio_error():
    client = make_client(lambda req: httpx.Response(
        401, json={"error": {"code": "unauthorized", "message": "bad token"}}))
    with pytest.raises(ClaudioError) as ei:
        client.learning()
    assert ei.value.status == 401


def test_learning_transport_failure_raises_claudio_error():
    def handler(req):
        raise httpx.ConnectError("connection refused")

    client = make_client(handler)
    # transport failures surface as the Unavailable flavour of ClaudioError
    with pytest.raises(ClaudioUnavailable):
        client.learning()


def test_learning_sends_limit_query_param():
    seen = {}

    def handler(req):
        seen["limit"] = req.url.params.get("limit")
        return httpx.Response(200, json={"learnings": []})

    client = make_client(handler)
    client.learning(limit=42)
    assert seen["limit"] == "42"


def test_learning_default_limit_is_200():
    seen = {}

    def handler(req):
        seen["limit"] = req.url.params.get("limit")
        return httpx.Response(200, json={"learnings": []})

    client = make_client(handler)
    client.learning()
    assert seen["limit"] == "200"
