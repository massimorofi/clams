"""Sync HTTP client for an unmodified Claudio agent backend.

Contract (WP0-verified live against ``claudio/agent:latest``, port 8100):
  GET  /healthz -> {"status": "ok"}                       (no prefix)
  POST /api/v1/chat   {message, session_id?, approval_mode?, workspace_dir?, files?}
                    -> {run_id, session_id, final_output, usage}
  POST /api/v1/chat/runs/{run_id}/cancel -> {cancelled: true}
  GET  /api/v1/sessions/{session_id}/messages?limit=N -> {messages: [...]}
  GET  /api/v1/learning?limit=N -> {learnings: [...]}
Errors: {"error": {"code", "message", "retryable", "details"}}.
Auth: ``Authorization: Bearer <token>`` (server.auth_token).
approval_mode values: off | on_request | always.
session_ref == Claudio session_id (uuid); a client-supplied session_id is
honoured for new sessions, and the session keeps its bound workspace on resume.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

import httpx


class ClaudioError(Exception):
    def __init__(self, message: str, status: int = 0, payload: Any = None):
        super().__init__(message)
        self.status = status
        self.payload = payload


class ClaudioUnavailable(ClaudioError):
    pass


class SessionNotFound(ClaudioError):
    """The stored session_ref cannot be resumed. Two triggers: the session id
    is gone (pruned, or lost when its container was recreated before session
    storage was persisted — 404), or the session exists but the workspace it
    was bound to was deleted (409 workspace_unavailable: resumable in name
    only, so only a new session can proceed)."""


def is_agent_not_running(exc: BaseException) -> bool:
    """True when a claudio chat failed because the agent runtime is stopped
    (409 agent_not_running). That is an operator-startable infra state, not
    a bad goal or bad work — callers that defer transient faults treat it as
    one (#334)."""
    return (isinstance(exc, ClaudioError)
            and getattr(exc, "status", 0) == 409
            and "agent_not_running" in str(exc))


@dataclass
class ChatResponse:
    run_id: str
    session_id: str
    final_output: str
    usage: dict[str, Any] = field(default_factory=dict)

    # --- token accounting -------------------------------------------------
    # The agent reports usage as {"input_tokens", "output_tokens", ...} (some
    # backends nest under "prompt_tokens"/"completion_tokens"). The runner used
    # to drop this dict on the floor, so nothing in Clams knew what a session
    # cost. These accessors give one place that tolerates both spellings.
    def _u(self, *names: str) -> int:
        for n in names:
            v = self.usage.get(n)
            if isinstance(v, (int, float)):
                return int(v)
        return 0

    @property
    def input_tokens(self) -> int:
        return self._u("input_tokens", "prompt_tokens")

    @property
    def output_tokens(self) -> int:
        return self._u("output_tokens", "completion_tokens")

    @property
    def total_tokens(self) -> int:
        total = self._u("total_tokens")
        return total or (self.input_tokens + self.output_tokens)

    @property
    def wire_bytes(self) -> int:
        v = self.usage.get("wire_bytes")
        return int(v) if isinstance(v, (int, float)) else 0


_UNSET = object()   # distinguishes "caller passed nothing" from explicit None


class ClaudioClient:
    def __init__(self, base_url: str, auth_token: str = "",
                 timeout: Optional[float] = None,
                 transport: Optional[httpx.BaseTransport] = None):
        self.base_url = base_url.rstrip("/")
        self.auth_token = auth_token
        self.timeout = timeout
        self._transport = transport

    def _client(self, timeout=_UNSET) -> httpx.Client:
        headers = {"Content-Type": "application/json"}
        if self.auth_token:
            headers["Authorization"] = f"Bearer {self.auth_token}"
        # explicit timeout=None means NO timeout (long agentic task runs);
        # omitting the arg falls back to the client default
        t = self.timeout if timeout is _UNSET else timeout
        return httpx.Client(base_url=self.base_url, headers=headers,
                            timeout=t, transport=self._transport)

    def health(self) -> bool:
        try:
            with self._client(timeout=5.0) as c:
                return c.get("/healthz").status_code == 200
        except Exception:
            return False

    def chat(self, message: str, session_id: Optional[str] = None,
             approval_mode: Optional[str] = None,
             workspace_dir: Optional[str] = None,
             timeout=_UNSET) -> ChatResponse:
        payload: dict[str, Any] = {"message": message}
        if session_id:
            payload["session_id"] = session_id
        if approval_mode:
            payload["approval_mode"] = approval_mode
        if workspace_dir:
            payload["workspace_dir"] = workspace_dir
        try:
            with self._client(timeout=timeout) as c:
                r = c.post("/api/v1/chat", json=payload)
        except httpx.TimeoutException as exc:
            raise ClaudioUnavailable(f"claudio chat timed out: {exc}") from exc
        except httpx.HTTPError as exc:
            raise ClaudioUnavailable(f"claudio chat unreachable: {exc}") from exc
        if r.status_code == 404:
            # a stale session_ref must be distinguishable from a generic failure:
            # the executor rolls the workflow session on this and retries, where
            # any other 4xx is a real task failure.
            raise SessionNotFound(f"claudio chat: no session "
                                  f"{payload.get('session_id')}", status=404,
                                  payload=r.text[:2000])
        if r.status_code == 409:
            # The session is resumable-in-name-only: claudio still knows the id,
            # but the workspace it was bound to was deleted (worktree cleanup),
            # so resume can never succeed — claudio marks this retryable:false
            # and says "Start a new session". That is exactly the dead-ref case
            # the runner's SessionNotFound rollover handles, so surface it as
            # SessionNotFound instead of a generic task failure.
            try:
                body = r.json()
            except ValueError:
                body = None
            if isinstance(body, dict):
                err = body.get("error")
                if (isinstance(err, dict)
                        and err.get("code") == "workspace_unavailable"):
                    raise SessionNotFound(
                        f"claudio chat: session {payload.get('session_id')} "
                        f"workspace is gone: {err.get('message', '')}",
                        status=409, payload=r.text[:2000])
        if r.status_code >= 400:
            raise ClaudioError(
                f"claudio chat failed {r.status_code}: {r.text[:300]}",
                status=r.status_code, payload=r.text[:2000])
        d = r.json()
        return ChatResponse(run_id=d.get("run_id", ""),
                            session_id=d.get("session_id", ""),
                            final_output=d.get("final_output", "") or "",
                            usage=d.get("usage", {}) or {})

    def cancel(self, run_id: str) -> bool:
        try:
            with self._client(timeout=15.0) as c:
                r = c.post(f"/api/v1/chat/runs/{run_id}/cancel")
            return r.status_code < 400
        except httpx.HTTPError:
            return False

    def active_run(self, session_id: str) -> Optional[str]:
        """The session's currently-active run_id, or None. Never raises —
        used for best-effort cooperative cancellation of a running agent."""
        try:
            with self._client(timeout=10.0) as c:
                r = c.get(f"/api/v1/sessions/{session_id}/active_run")
                if r.status_code >= 400:
                    return None
                return (r.json() or {}).get("run_id") or None
        except (httpx.HTTPError, ValueError):
            return None

    def session_exists(self, session_id: str) -> bool:
        """Liveness probe for a session_ref: is this session still resumable?

        A stored ref can go stale (session pruning, or the agent container being
        recreated before session storage was persisted). Resuming a dead ref is
        what used to fail the whole task; this probe lets the runner roll the
        session instead.

        Prefers the dedicated ``GET /api/v1/sessions/{id}`` endpoint and falls
        back to ``session_messages`` (which raises SessionNotFound on 404) when
        the endpoint is absent on older backends. Any other transport failure is
        reported as *live* — an unreachable agent is not a dead session, and the
        chat call itself will surface the real error.
        """
        if not session_id:
            return False
        try:
            with self._client(timeout=10.0) as c:
                r = c.get(f"/api/v1/sessions/{session_id}")
            if r.status_code == 404:
                return False
            if r.status_code < 400:
                return True
            if r.status_code not in (404, 405, 501):
                # a real answer (401/403/500) says nothing about liveness
                return True
        except SessionNotFound:
            return False
        except (httpx.HTTPError, ValueError):
            pass
        # fallback: the messages endpoint is the portable liveness probe
        try:
            self.session_messages(session_id, limit=1)
            return True
        except SessionNotFound:
            return False
        except ClaudioError:
            return True

    def session_messages(self, session_id: str, limit: int = 200) -> list[dict]:
        try:
            with self._client(timeout=15.0) as c:
                r = c.get(f"/api/v1/sessions/{session_id}/messages",
                          params={"limit": limit})
                if r.status_code == 404:
                    raise SessionNotFound(f"no session {session_id}",
                                          status=404)
                r.raise_for_status()
                data = r.json()
                return data.get("messages", data if isinstance(data, list) else [])
        except httpx.HTTPError as exc:
            raise ClaudioUnavailable(f"claudio session fetch failed: {exc}") from exc

    def learning(self, limit: int = 200) -> list[dict]:
        """Improvement learnings recorded by the agent, newest first.

        GET /api/v1/learning?limit=N with the standard Bearer auth. Each item
        carries id, created_at, category, title, error_description, root_cause,
        fix_applied, validated, critical, recurrence_count, status,
        promoted_skill and raw_excerpt. Non-2xx or transport failure raises
        ClaudioError (ClaudioUnavailable for transport), like the other methods.
        """
        try:
            with self._client(timeout=15.0) as c:
                r = c.get("/api/v1/learning", params={"limit": limit})
        except httpx.TimeoutException as exc:
            raise ClaudioUnavailable(f"claudio learning timed out: {exc}") from exc
        except httpx.HTTPError as exc:
            raise ClaudioUnavailable(f"claudio learning unreachable: {exc}") from exc
        if r.status_code >= 400:
            raise ClaudioError(
                f"claudio learning failed {r.status_code}: {r.text[:300]}",
                status=r.status_code, payload=r.text[:2000])
        data = r.json()
        return data.get("learnings", []) if isinstance(data, dict) else []
