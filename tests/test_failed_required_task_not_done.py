"""#428 — a required task that fails its gate must never end the workflow 'done'.

End-to-end over the real run path: the planner loop (``PlannerLoop.cycle``)
plans a workflow from a stubbed Planner (``FakeP``), dispatches its tasks on
``clams:tasks``, and the test acts as the executor — publishing back the same
``TaskStarted`` / ``TaskResult`` messages a real runner publishes after its
evidence gate ran (the failing one carries the gate's structured rejections,
#312). Event application, the attempt ladder, the terminal aggregation and the
details API are all the production code paths. No network, no live model
calls.

Two settlements are covered, both terminal and neither 'done':

* the gate failure exhausts the task's attempts and the replan budget: the
  workflow blocks with the failed task and the gate's rejections recorded
  as its cause (``CODE_REPLANS_EXHAUSTED``);
* the gate-failed task is then cancelled by the operator: the workflow
  fails with the offending task and its gate rejections recorded
  (``CODE_REQUIRED_TASK_CANCELLED``, #316).

In both, the payload is read back through the real details API, exactly as
the UI renders it: ``blocking_task_id`` names the gate-failed task and
``blocking_cause`` is rendered from its recorded rejections.
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from clams import contracts, fixgate
from clams.api import create_app
from clams.bus import InMemoryBus
from clams.claudio_client import ChatResponse
from clams.config import Settings
from clams.db import repo_commands, repo_projects, repo_tasks, repo_workflows
from clams.outbox import OutboxRelay
from clams.planner.loop import PlannerLoop
from clams.planner.review import TERMINAL_WORKFLOW

TOKEN = "test-token"

#: A passing gate result whose run check is concrete enough to satisfy the
#: fix-verification gate (non-vacuous command, exit 0, recorded output).
PASS_EVIDENCE = {"passed": True, "reason": "all checks ok",
                 "checks": [{"check": "run", "cmd": "pytest -q tests/x.py",
                             "ok": True, "exit": 0,
                             "output_tail": "1 passed in 0.01s"}]}

#: The evidence gate's verdict on the required task that fails: a failed run
#: check plus the machine-readable rejection records the block cause is
#: rendered from (#312).
FAIL_EVIDENCE = {"passed": False, "reason": "run failed",
                 "checks": [{"check": "run", "cmd": "pytest -q tests/x.py",
                             "ok": False, "exit": 1, "detail": "boom"}],
                 "rejections": [{"criterion": "run",
                                 "expected": "the run command exits 0",
                                 "observed": "pytest -q tests/x.py exit 1",
                                 "evaluated_commit": "abc123def456aa"}]}

#: The stubbed Planner's plan: two independent required tasks, keyed by
#: objective so the executor stub knows which verdict belongs to which task.
PLAN = json.dumps({"tasks": [
    {"title": "ship it", "objective": "o-ship", "acceptance": "a",
     "run": ["pytest -q tests/x.py"], "writable": ["*.py"], "depends_on": []},
    {"title": "verify it", "objective": "o-verify", "acceptance": "a",
     "run": ["pytest -q tests/x.py"], "writable": ["*.py"], "depends_on": []},
]})

#: The executor stub's verdict per task objective: the required task
#: 'verify it' fails its gate on every attempt.
VERDICTS = {"o-ship": ("success", PASS_EVIDENCE),
            "o-verify": ("failed", FAIL_EVIDENCE)}


class FakeP:
    """Stubbed Planner: always answers with PLAN. No network."""

    def chat(self, message, **kw):
        return ChatResponse(run_id="r", session_id="s", final_output=PLAN,
                            usage={})

    def health(self):
        return True


@pytest.fixture()
def loop_factory(tmp_path):
    """Factory for a real PlannerLoop over a temp DB and an in-memory bus."""
    built: list[PlannerLoop] = []

    def _make(**overrides):
        s = Settings(_env_file=None, db_path=str(tmp_path / "run.db"),
                     data_dir=str(tmp_path), planner_cycle_s=0.01,
                     events_block_ms=0, watchdog_probe_interval_s=0,
                     model_server_url="", **overrides)
        bus = InMemoryBus()
        lp = PlannerLoop(s, bus, FakeP())
        lp.outbox = OutboxRelay(bus)
        built.append(lp)
        return lp, bus, s

    yield _make
    for lp in built:
        lp.close()


def _seed_workflow(lp) -> str:
    """A fresh adhoc workflow in intake — the loop plans it on its first cycle."""
    pid = repo_projects.upsert_project(lp.conn, "o/r")
    return repo_workflows.create_workflow(lp.conn, pid, "adhoc",
                                          "ship and verify")


def _execute(bus, s, msg, verdict) -> None:
    """Act as the executor for one dispatched task: publish its start and
    its gate verdict back on clams:events, exactly as the runner does."""
    outcome, evidence = verdict
    bus.publish(s.stream_events, contracts.dump_message(
        contracts.TaskStarted(task_id=msg.task_id, attempt=msg.attempt,
                              lease_token=msg.lease_token,
                              executor_id="e1", session_ref="sess-e1")))
    bus.publish(s.stream_events, contracts.dump_message(
        contracts.TaskResult(task_id=msg.task_id, attempt=msg.attempt,
                             lease_token=msg.lease_token, outcome=outcome,
                             evidence=evidence,
                             commit_sha="abc123def456aa",
                             branch=f"clams/{msg.task_id}",
                             session_ref="sess-e1")))


def _drive(lp, bus, s, stop, *, max_cycles=20) -> None:
    """Run planner cycles, answering every dispatch with its stubbed verdict,
    until ``stop(conn)`` holds. Dispatch is one-task-in-flight per workflow,
    so the ladder takes several cycles."""
    bus.ensure_group(s.stream_tasks, s.group_executors)
    for _ in range(max_cycles):
        lp.cycle()
        for d in bus.read(s.stream_tasks, s.group_executors, "e1", count=10):
            msg = contracts.parse_message(d.payload)
            if msg.type == "task.dispatch":
                _execute(bus, s, msg, VERDICTS[msg.brief.objective])
        if stop(lp.conn):
            return
    raise AssertionError("workflow did not settle within the cycle budget")


def _task_by_title(conn, wf: str, title: str):
    for t in repo_tasks.list_tasks(conn, wf):
        if t["title"] == title:
            return t
    raise AssertionError(f"no task {title!r} in workflow {wf}")


def _workflow_detail(db_path, workflow_id):
    """GET /api/v1/workflows/{id} — the exact payload the UI renders."""
    s = Settings(_env_file=None, db_path=db_path, api_token=TOKEN)
    with TestClient(create_app(s)) as c:
        c.headers["Authorization"] = f"Bearer {TOKEN}"
        r = c.get(f"/api/v1/workflows/{workflow_id}")
        assert r.status_code == 200
        return r.json()


def _assert_cause_names_the_failed_task(detail, verify_id):
    """The details payload attributes the failure to the gate-failed task:
    the blocking step is that task and the cause is rendered from its
    recorded rejections (criterion / expected / observed / evaluated commit).
    """
    assert detail["blocking_task_id"] == verify_id
    cause = detail["blocking_cause"]
    assert "[run]" in cause
    assert "the run command exits 0" in cause
    assert "pytest -q tests/x.py exit 1" in cause
    assert "abc123def456" in cause  # evaluated commit, first 12 chars
    assert verify_id in cause


# ---------------------------------------------------------------------------

def test_required_task_gate_failure_settles_blocked_not_done(loop_factory):
    """The required task fails its gate with no attempts and no replans
    left: the run settles on the terminal 'blocked' state — never 'done' —
    and the failure record names the failed task and carries the gate's
    rejections as its cause."""
    lp, bus, s = loop_factory(max_attempts=1, max_replans=0)
    wf = _seed_workflow(lp)

    _drive(lp, bus, s,
           lambda conn: repo_workflows.get_workflow(conn, wf)["status"]
           in TERMINAL_WORKFLOW)

    row = repo_workflows.get_workflow(lp.conn, wf)
    assert row["status"] != "done"
    assert row["status"] == "blocked"
    assert row["status"] in TERMINAL_WORKFLOW

    ship = _task_by_title(lp.conn, wf, "ship it")
    verify = _task_by_title(lp.conn, wf, "verify it")
    assert ship["status"] == "success"
    assert verify["status"] == "failed"

    stored = json.loads(row["failure_reason_json"])
    assert stored["code"] == fixgate.CODE_REPLANS_EXHAUSTED
    assert stored["blocking_task_id"] == verify["task_id"]
    assert stored["rejections"] == FAIL_EVIDENCE["rejections"]
    # the block reason points at the same task as the blocking step
    assert json.loads(row["block_reason_json"])["step_id"] == \
        verify["task_id"]

    detail = _workflow_detail(s.db_path, wf)
    assert detail["status"] != "done"
    assert detail["failure_reason"]["code"] == fixgate.CODE_REPLANS_EXHAUSTED
    _assert_cause_names_the_failed_task(detail, verify["task_id"])


def test_gate_failed_required_task_cancelled_settles_failed_not_done(
        loop_factory):
    """The required task fails its gate (attempts left, so it is requeued)
    and the operator then cancels it through the real command path: the run
    settles on the terminal 'failed' state — never 'done' — with the
    gate-failed task and its recorded rejections as the cause (#316)."""
    lp, bus, s = loop_factory(max_attempts=2, max_replans=3)
    wf = _seed_workflow(lp)

    # first pass: the gate failure burns attempt 1 and requeues the task
    # ('ready' with an attempt spent — a promoted-but-never-dispatched task
    # is also 'ready', at attempt 0)
    _drive(lp, bus, s,
           lambda conn: (_task_by_title(conn, wf, "verify it")["status"]
                         == "ready"
                         and _task_by_title(conn, wf, "verify it")["attempt"]
                         >= 1))
    verify = _task_by_title(lp.conn, wf, "verify it")
    assert verify["status"] == "ready"
    assert verify["attempt"] == 1
    assert repo_workflows.get_workflow(lp.conn, wf)["status"] != "done"

    # the operator stops the run: cancel the gate-failing required task
    # (drained by the loop's command step, before any re-dispatch)
    repo_commands.insert_command(lp.conn, "cancel",
                                 {"reason": "gate keeps rejecting this task"},
                                 "tester", target=verify["task_id"])
    _drive(lp, bus, s,
           lambda conn: repo_workflows.get_workflow(conn, wf)["status"]
           in TERMINAL_WORKFLOW)

    row = repo_workflows.get_workflow(lp.conn, wf)
    assert row["status"] != "done"
    assert row["status"] == "failed"
    assert row["status"] in TERMINAL_WORKFLOW
    assert _task_by_title(lp.conn, wf, "verify it")["status"] == "cancelled"

    stored = json.loads(row["failure_reason_json"])
    assert stored["code"] == fixgate.CODE_REQUIRED_TASK_CANCELLED
    assert stored["blocking_task_id"] == verify["task_id"]
    assert stored["rejections"] == FAIL_EVIDENCE["rejections"]

    detail = _workflow_detail(s.db_path, wf)
    assert detail["status"] != "done"
    assert detail["failure_reason"]["code"] == \
        fixgate.CODE_REQUIRED_TASK_CANCELLED
    assert "required_task_cancelled" in detail["failure_message"]
    _assert_cause_names_the_failed_task(detail, verify["task_id"])
