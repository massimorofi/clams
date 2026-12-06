"""WP7: API routes, auth, commands inbox, SSE resume."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from clams.api import create_app
from clams.config import Settings
from clams.db import (connect, migrate, outbox_view, repo_events,
                      repo_executors, repo_outbox, repo_projects,
                      repo_questions, repo_tasks, repo_workflows)

TOKEN = "test-token"


@pytest.fixture()
def app_db(tmp_path):
    path = str(tmp_path / "api.db")
    conn = connect(path)
    migrate(conn)
    yield conn, path
    conn.close()


@pytest.fixture()
def client(app_db):
    conn, path = app_db
    s = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    app = create_app(s)
    with TestClient(app) as c:
        c.headers["Authorization"] = f"Bearer {TOKEN}"
        yield c, conn


def _seed(conn):
    pid = repo_projects.upsert_project(conn, "o/r")
    wf = repo_workflows.create_workflow(conn, pid, "github", "goal", 3)
    repo_workflows.set_status(conn, wf, "running")
    brief = {"objective": "o", "acceptance": "a", "run": ["x"],
             "writable": ["*"], "repo": "o/r"}
    t1 = repo_tasks.create_task(conn, wf, 1, "one", "o", "a", brief)
    t2 = repo_tasks.create_task(conn, wf, 2, "two", "o", "a", brief,
                                depends_on=[1])
    repo_tasks.transition(conn, t1, "ready")
    repo_tasks.transition(conn, t1, "dispatched")
    repo_tasks.transition(conn, t1, "running")
    repo_tasks.transition(conn, t1, "success")
    return wf, t1, t2


def test_health(client):
    c, _ = client
    assert c.get("/healthz").json()["status"] == "ok"
    assert c.get("/readyz").json()["status"] == "ready"


def test_auth_required(app_db):
    conn, path = app_db
    s = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    with TestClient(create_app(s)) as c:
        assert c.get("/api/v1/overview").status_code == 401
        c.headers["Authorization"] = "Bearer wrong"
        assert c.get("/api/v1/overview").status_code == 401


def test_overview(client):
    c, conn = client
    _seed(conn)
    r = c.get("/api/v1/overview").json()
    assert r["tasks"]["success"] == 1
    assert r["workflows"]["running"] == 1
    assert r["success_rate"] == 1.0
    assert r["paused"] is False


def test_workflow_detail_ordered_tasks(client):
    c, conn = client
    wf, t1, t2 = _seed(conn)
    d = c.get(f"/api/v1/workflows/{wf}").json()
    assert [t["task_id"] for t in d["tasks"]] == [t1, t2]
    assert d["tasks"][0]["status"] == "success"


def test_workflow_detail_failure_reason(client):
    """A gate-rejected workflow carries the structured reason + a rendered
    message; a healthy one omits both (raw column never leaks)."""
    c, conn = client
    wf, _, _ = _seed(conn)
    reason = {"code": "fix_verification_rejected", "issue_ref": "#3",
              "missing": ["regression_test"],
              "rejected": [{"kind": "verification",
                            "reference": "grep -rq foo src/",
                            "reason": "vacuous"}]}
    repo_workflows.set_status(conn, wf, "failed")
    repo_workflows.set_failure(conn, wf, reason)
    d = c.get(f"/api/v1/workflows/{wf}").json()
    assert d["failure_reason"] == reason
    assert d["failure_message"].startswith("fix_verification_rejected")
    assert "grep -rq foo src/" in d["failure_message"]
    assert "failure_reason_json" not in d
    # done -> field omitted entirely
    repo_workflows.set_status(conn, wf, "done")
    repo_workflows.set_failure(conn, wf, None)
    d = c.get(f"/api/v1/workflows/{wf}").json()
    assert "failure_reason" not in d
    assert "failure_message" not in d


def test_workflow_detail_failed_without_reason_falls_back(client):
    """A 'failed' workflow predating the gate (or failed outside it) still
    explains itself: fallback code, issue tied when known."""
    c, conn = client
    wf, _, _ = _seed(conn)
    repo_workflows.set_status(conn, wf, "failed")
    d = c.get(f"/api/v1/workflows/{wf}").json()
    assert d["failure_reason"]["code"] == "failure_unspecified"
    assert d["failure_reason"]["issue_ref"] == "#3"
    assert d["failure_message"]


def test_workflow_detail_blocked_carries_plan_reason(client):
    """A workflow blocked by plan validation explains itself: the recorded
    plan_validation_failed reason (validation error in detail) is served.
    A blocked workflow without a recorded reason carries nothing — blocked
    predates any verdict, so there is no invented fallback."""
    c, conn = client
    wf, _, _ = _seed(conn)
    reason = {"code": "plan_validation_failed", "issue_ref": "#3",
              "detail": "task 1 ('x') has a verification command that can "
                        "pass without proving the feature works"}
    repo_workflows.set_status(conn, wf, "blocked")
    repo_workflows.set_failure(conn, wf, reason)
    d = c.get(f"/api/v1/workflows/{wf}").json()
    assert d["failure_reason"] == reason
    assert d["failure_message"].startswith("plan_validation_failed:")
    assert "verification command" in d["failure_message"]
    assert "(issue #3)" in d["failure_message"]
    assert "failure_reason_json" not in d
    # blocked without a reason -> fields omitted, no fallback invented
    repo_workflows.set_failure(conn, wf, None)
    d = c.get(f"/api/v1/workflows/{wf}").json()
    assert "failure_reason" not in d
    assert "failure_message" not in d


def test_task_detail(client):
    c, conn = client
    _, t1, _ = _seed(conn)
    d = c.get(f"/api/v1/tasks/{t1}").json()
    assert d["brief"]["repo"] == "o/r"
    assert d["depends_on"] == []


def test_transcript_no_session(client):
    c, conn = client
    _, t1, _ = _seed(conn)
    assert c.get(f"/api/v1/tasks/{t1}/transcript").json() == {"messages": []}


def test_transcript_session_gone(app_db):
    """claudio 404 (pruned/lost session) -> 410 with a readable detail,
    not a generic 502 Bad Gateway."""
    from clams.claudio_client import SessionNotFound

    class DeadAgent:
        def session_messages(self, session_id, limit=200):
            raise SessionNotFound(f"no session {session_id}", status=404)

    conn, path = app_db
    s = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    app = create_app(s, claudio_e=DeadAgent())
    with TestClient(app) as c:
        c.headers["Authorization"] = f"Bearer {TOKEN}"
        _, t1, _ = _seed(conn)
        conn.execute("UPDATE tasks SET session_ref='gone-123' "
                     "WHERE task_id=?", (t1,))
        conn.commit()
        r = c.get(f"/api/v1/tasks/{t1}/transcript")
        assert r.status_code == 410
        assert "no longer available" in r.json()["detail"]


def test_questions_inbox(client):
    c, conn = client
    _, t1, _ = _seed(conn)
    repo_questions.open_question(conn, t1, 1, "which?", ["a"], "k")
    rows = c.get("/api/v1/questions?status=open").json()
    assert len(rows) == 1 and rows[0]["question"] == "which?"


def test_command_roundtrip(client):
    c, conn = client
    r = c.post("/api/v1/commands",
               json={"kind": "pause", "payload": {}, "issued_by": "massimorofi"})
    assert r.status_code == 202
    cid = r.json()["command_id"]
    got = c.get(f"/api/v1/commands/{cid}").json()
    assert got["status"] == "new"
    # planner applies it
    from clams.planner.commands import drain_commands
    drain_commands(conn)
    got = c.get(f"/api/v1/commands/{cid}").json()
    assert got["status"] == "applied"


def test_command_config_patch_remove_roundtrip(client):
    c, conn = client
    r = c.post("/api/v1/commands", json={
        "kind": "config_patch", "issued_by": "web-ui",
        "payload": {"projects": [{"repo": "o/ui-added"}]}})
    assert r.status_code == 202
    from clams.planner.commands import drain_commands
    drain_commands(conn)
    assert any(p["repo"] == "o/ui-added"
               for p in c.get("/api/v1/projects").json())
    r = c.post("/api/v1/commands", json={
        "kind": "config_patch", "issued_by": "web-ui",
        "payload": {"projects": [{"repo": "o/ui-added", "remove": True}]}})
    cid = r.json()["command_id"]
    drain_commands(conn)
    assert c.get(f"/api/v1/commands/{cid}").json()["status"] == "applied"
    assert not any(p["repo"] == "o/ui-added"
                   for p in c.get("/api/v1/projects").json())


def test_command_bad_kind(client):
    c, _ = client
    r = c.post("/api/v1/commands", json={"kind": "teleport", "payload": {}})
    assert r.status_code == 422


def test_sse_token_query_param(client):
    """EventSource can't send headers -> ?token= works on the events route."""
    c, conn = client
    repo_events.append_event(conn, "task", "t", "info", "via-query")
    # strip the Authorization header to prove the query param alone suffices
    saved = c.headers.pop("Authorization")
    try:
        with c.stream("GET", f"/api/v1/events?max_events=1&token={TOKEN}",
                      headers={"Last-Event-ID": "0"}) as r:
            assert r.status_code == 200
            lines = list(r.iter_lines())
    finally:
        c.headers["Authorization"] = saved
    data = [json.loads(l[6:]) for l in lines if l.startswith("data:")]
    assert [d["message"] for d in data] == ["via-query"]


def test_sse_resume(client):
    c, conn = client
    e1 = repo_events.append_event(conn, "task", "t", "info", "first")
    e2 = repo_events.append_event(conn, "task", "t", "info", "second")
    with c.stream("GET", "/api/v1/events?max_events=2",
                  headers={"Last-Event-ID": "0"}) as r:
        assert r.status_code == 200
        lines = list(r.iter_lines())
    data = [json.loads(l[6:]) for l in lines if l.startswith("data:")]
    assert [d["message"] for d in data] == ["first", "second"]
    assert [d["event_id"] for d in data] == [e1, e2]


def test_sse_no_history_replay(client):
    import threading
    c, conn = client
    repo_events.append_event(conn, "task", "t", "info", "old")

    db_file = conn.execute("PRAGMA database_list").fetchone()[2]

    def delayed_append():
        import time
        from clams.db import connect as _connect
        time.sleep(0.5)
        own = _connect(db_file)
        try:
            repo_events.append_event(own, "task", "t", "info", "new-one")
        finally:
            own.close()

    th = threading.Thread(target=delayed_append, daemon=True)
    th.start()
    # connected at current max: "old" must NOT be replayed; only new-one
    with c.stream("GET", "/api/v1/events?max_events=1") as r:
        lines = list(r.iter_lines())
    th.join()
    data = [json.loads(l[6:]) for l in lines if l.startswith("data:")]
    assert [d["message"] for d in data] == ["new-one"]


def test_prompts_catalog(client):
    c, conn = client
    r = c.get("/api/v1/prompts")
    assert r.status_code == 200
    names = {p["name"] for p in r.json()["prompts"]}
    assert {"plan", "plan_repair", "plan_replan", "executor_task"} <= names
    plan = next(p for p in r.json()["prompts"] if p["name"] == "plan")
    assert plan["override"] is None and plan["effective"] == plan["default"]
    # an override shows up
    from clams import prompts
    prompts.set_override(conn, "plan", "x {goal} {max_tasks} {repo} {base_ref}")
    plan = next(p for p in c.get("/api/v1/prompts").json()["prompts"]
                if p["name"] == "plan")
    assert plan["override"].startswith("x ")


# ============================================================ outbox + UI v2
# GET /api/v1/outbox, GET /api/v1/outbox/{id}, and the extra payload fields the
# UI v2 panel needs (agent_label, repository, finished_at, started_at,
# claudio_ui_url). These cannot run in the packaging gate (no fastapi/httpx in
# that image) but they are the contract for the routes.

SECRET = "sup3r-s3cret-token-value"


def _seed_outbox(conn, n=25):
    """n pending gh_comment rows; the newest leads with a secret-looking key.

    The payload is deliberately longer than PREVIEW_CHARS but shorter than
    MAX_PAYLOAD_CHARS, so list rows report truncation and detail rows do not.
    """
    ids = []
    for i in range(1, n + 1):
        ids.append(repo_outbox.enqueue(
            conn, "gh_comment",
            {"token": SECRET if i == n else "other-%d" % i,
             "repo": "o/r", "issue_number": i,
             "body": "payload " + ("x" * 200)},
            "k-%d" % i))
    conn.commit()
    return ids


def _seed_finished(conn):
    """One done workflow with one successful task carrying both clock ends."""
    wf, t1, _ = _seed(conn)
    repo_workflows.set_status(conn, wf, "done")
    conn.execute("UPDATE tasks SET started_at='2026-01-01 00:00:00' "
                 "WHERE task_id=?", (t1,))
    conn.commit()
    return wf, t1


def test_outbox_requires_auth(app_db):
    """Both outbox routes sit behind the same bearer dependency as the rest."""
    conn, path = app_db
    s = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    with TestClient(create_app(s)) as c:
        assert c.get("/api/v1/outbox").status_code == 401
        assert c.get("/api/v1/outbox/1").status_code == 401
        c.headers["Authorization"] = "Bearer wrong"
        assert c.get("/api/v1/outbox").status_code == 401
        assert c.get("/api/v1/outbox/1").status_code == 401


def test_outbox_reads_never_consume_the_queue(client):
    """Read-only: listing and detailing must not claim or deliver anything."""
    c, conn = client
    _seed_outbox(conn, 3)
    before = dict(repo_outbox.counts(conn))
    c.get("/api/v1/outbox")
    c.get("/api/v1/outbox/1")
    assert dict(repo_outbox.counts(conn)) == before == {"pending": 3}
    assert [r["status"] for r in conn.execute(
        "SELECT status FROM outbox ORDER BY outbox_id")] == ["pending"] * 3


def test_outbox_list_default_limit_newest_first(client):
    c, conn = client
    ids = _seed_outbox(conn, 25)
    body = c.get("/api/v1/outbox").json()
    assert body["count"] == outbox_view.MAX_LIST_ROWS == 20
    assert body["limit"] == 20 and body["max_limit"] == 20
    assert body["order"] == "newest_first"
    assert body["totals"]["pending"] == 25
    got = [r["outbox_id"] for r in body["items"]]
    assert got == sorted(got, reverse=True)
    assert got[0] == max(ids) and min(ids) not in got


def test_outbox_list_limit_is_hard_capped(client):
    c, conn = client
    _seed_outbox(conn, 25)
    for qs, want in (("?limit=1000", 20), (("?limit=5", 5)),
                     (("?limit=0", 1)), (("?limit=-3", 1))):
        body = c.get("/api/v1/outbox" + qs).json()
        assert body["limit"] == want
        assert body["count"] == want


def test_outbox_list_previews_only_never_payload(client):
    c, conn = client
    _seed_outbox(conn, 2)
    body = c.get("/api/v1/outbox").json()
    row = body["items"][0]
    assert "payload" not in row
    assert len(row["preview"]) <= outbox_view.PREVIEW_CHARS + 1
    assert row["payload_chars"] > outbox_view.PREVIEW_CHARS
    assert row["payload_truncated"] is True
    assert row["sender"] == "clams:planner"
    assert row["recipient"] == "github:issue"
    assert row["is_pending"] is True and row["is_sent"] is False
    # the credential sits inside the visible preview window and is still masked
    assert SECRET not in json.dumps(body)
    assert outbox_view.REDACTED in row["preview"]


def test_outbox_detail_redacts_secrets(client):
    c, conn = client
    ids = _seed_outbox(conn, 2)
    det = c.get("/api/v1/outbox/%s" % max(ids)).json()
    assert det["outbox_id"] == max(ids)
    assert det["payload_valid"] is True
    assert det["payload"]["token"] == outbox_view.REDACTED
    assert det["redacted_values"] >= 1
    assert det["payload_truncated"] is False
    assert det["is_pending"] is True and det["sent_at"] is None
    assert SECRET not in json.dumps(det)


def test_outbox_detail_caps_huge_payload(client):
    c, conn = client
    oid = repo_outbox.enqueue(conn, "gh_comment",
                              {"repo": "o/r", "issue_number": 1,
                               "body": "y" * 9000}, "k-huge")
    conn.commit()
    det = c.get("/api/v1/outbox/%s" % oid).json()
    assert det["payload_chars"] > outbox_view.MAX_PAYLOAD_CHARS
    assert det["payload_truncated"] is True and det["payload"] is None
    assert len(det["payload_text"]) <= outbox_view.MAX_PAYLOAD_CHARS


def test_outbox_detail_scrubs_bearer_text(client):
    """A credential that is not a secret-named *key* must still be masked."""
    c, conn = client
    oid = repo_outbox.enqueue(conn, "gh_comment",
                              {"repo": "o/r", "issue_number": 1,
                               "raw": "Authorization: Bearer " + SECRET},
                              "k-raw")
    conn.commit()
    det = c.get("/api/v1/outbox/%s" % oid).json()
    assert SECRET not in json.dumps(det)
    assert outbox_view.REDACTED in det["payload_text"]


def test_outbox_detail_missing_or_bad_id(client):
    c, _ = client
    assert c.get("/api/v1/outbox/424242").status_code == 404
    assert c.get("/api/v1/outbox/not-an-int").status_code == 422


def test_overview_executors_carry_non_secret_agent_label(client):
    c, conn = client
    repo_executors.upsert_alive(conn, "executor-1", "0.9.9", 1)
    conn.commit()
    blob = json.dumps(c.get("/api/v1/overview").json())
    entry = c.get("/api/v1/overview").json()["executors"][0]
    assert entry["executor_id"] == "executor-1"
    assert isinstance(entry["agent_label"], str) and entry["agent_label"]
    # the label is a display name only: no agent URLs, no tokens
    assert "127.0.0.1:1073" not in blob and TOKEN not in blob


def test_workflow_list_includes_repository_and_finished_at(client):
    c, conn = client
    wf, _ = _seed_finished(conn)
    rows = {r["workflow_id"]: r for r in c.get("/api/v1/workflows").json()}
    row = rows[wf]
    assert row["repository"] == "o/r"
    assert row["finished_at"]
    assert row["status"] == "done"


def test_workflow_list_running_has_no_invented_finished_at(client):
    c, conn = client
    wf, _, _ = _seed(conn)          # status = running
    row = c.get("/api/v1/workflows").json()[0]
    assert row["workflow_id"] == wf
    assert row["repository"] == "o/r"
    assert row["finished_at"] is None


def test_workflow_detail_includes_repository_and_finished_at(client):
    c, conn = client
    wf, t1 = _seed_finished(conn)
    d = c.get("/api/v1/workflows/%s" % wf).json()
    assert d["repository"] == "o/r"
    assert d["finished_at"]
    assert d["tasks"][0]["task_id"] == t1


def test_task_detail_includes_clock_fields(client):
    c, conn = client
    _, t1 = _seed_finished(conn)
    d = c.get("/api/v1/tasks/%s" % t1).json()
    assert d["started_at"] == "2026-01-01 00:00:00"
    assert d["finished_at"]
    assert d["duration_s"] > 0
    assert "lease_token" not in d       # a lease fence is not a UI field


def test_workflow_task_summaries_include_clock_fields(client):
    c, conn = client
    wf, t1 = _seed_finished(conn)
    d = c.get("/api/v1/workflows/%s" % wf).json()
    summary = next(t for t in d["tasks"] if t["task_id"] == t1)
    assert summary["started_at"] == "2026-01-01 00:00:00"
    assert summary["finished_at"]
    other = next(t for t in d["tasks"] if t["task_id"] != t1)
    assert other["started_at"] is None and other["finished_at"] is None


def test_config_exposes_claudio_ui_url(app_db):
    conn, path = app_db
    s = Settings(_env_file=None, db_path=path, api_token=TOKEN,
                 claudio_ui_url="https://claudio.example/web")
    with TestClient(create_app(s)) as c:
        c.headers["Authorization"] = "Bearer %s" % TOKEN
        cfg = c.get("/api/v1/config").json()
    assert cfg["claudio_ui_url"] == "https://claudio.example/web"
    assert cfg["ui"]["claudio_ui_url"] == "https://claudio.example/web"
    assert cfg["ui"]["outbox_max_rows"] == outbox_view.MAX_LIST_ROWS
    # a UI link-out is not operator-editable at runtime
    assert "claudio_ui_url" not in cfg["editable"]


def test_api_never_echoes_tokens(app_db):
    conn, path = app_db
    s = Settings(_env_file=None, db_path=path, api_token=TOKEN,
                 claudio_planner_token="planner-secret",
                 claudio_executor_token="executor-secret",
                 github_token="github-secret")
    with TestClient(create_app(s)) as c:
        c.headers["Authorization"] = "Bearer %s" % TOKEN
        _seed_outbox(conn, 2)
        _seed_finished(conn)
        for route in ("/api/v1/config", "/api/v1/overview", "/api/v1/outbox",
                      "/api/v1/workflows", "/api/v1/projects",
                      "/api/v1/questions"):
            blob = json.dumps(c.get(route).json())
            for secret in (TOKEN, "planner-secret", "executor-secret",
                           "github-secret"):
                assert secret not in blob, route
