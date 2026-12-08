"""Gate-outcome classification and the retry accounting it drives.

Every failed gate verdict falls into exactly one class:

* ``code`` — complete failing evidence: a check ran to completion and failed.
  The work is wrong; the retry ladder applies and each round consumes one
  attempt.
* ``inconclusive`` — the gate never saw a complete verdict (truncated/partial
  output, no exit code). Never charged as a code failure and never charged
  against the attempt budget: the remedy is a rerun, so the attempt counter
  is handed back unchanged.
* ``environment`` — a prerequisite is missing (exit 127 / "command not
  found") or the gate could not run: retrying cannot help, so the ladder is
  aborted, the task parked on 'blocked' with a non-empty actionable root
  cause, and the remaining budget is never spent.

A code failure that *reproduces on the base ref* is additionally reported
``pre_existing``: the change did not cause it. And every verdict names the
exact commit it evaluated (``evaluated_commit``) plus the changed-file set
measured against the workflow ``base_ref`` (``changed_files_vs_base``).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from clams.db import repo_attempts, repo_projects, repo_tasks, repo_workflows
from clams.db.conn import connect, migrate
from clams.executor import evidence as evidence_mod
from clams.executor.evidence import EvidenceGate, classify_gate_failure
from clams.executor.worktree import WorktreeManager

GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "clams-test",
    "GIT_AUTHOR_EMAIL": "clams-test@invalid",
    "GIT_COMMITTER_NAME": "clams-test",
    "GIT_COMMITTER_EMAIL": "clams-test@invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_COUNT": "1",
    "GIT_CONFIG_KEY_0": "safe.directory",
    "GIT_CONFIG_VALUE_0": "*",
}

#: a name no distro ships, so the shell is guaranteed to fail on it and the
#: auto-install allowlist is guaranteed to skip it.
MISSING = "clams-definitely-not-a-real-binary"

SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def _git(*args, cwd):
    env = {**os.environ, **GIT_IDENTITY}
    return subprocess.run(["git", *args], cwd=str(cwd), check=True,
                          capture_output=True, text=True, env=env).stdout.strip()


@pytest.fixture()
def repo(tmp_path):
    """Base commit (base.txt) + one task commit touching only mod.py, so the
    run command under test is the only thing that can fail the gate and the
    base-ref diff is exactly ``["mod.py"]``."""
    ws = tmp_path / "repo"
    ws.mkdir()
    _git("init", "-b", "main", cwd=ws)
    _git("config", "user.email", "t@t", cwd=ws)
    _git("config", "user.name", "t", cwd=ws)
    (ws / "base.txt").write_text("base\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "base", cwd=ws)
    base_sha = _git("rev-parse", "HEAD", cwd=ws)
    (ws / "mod.py").write_text("x = 1\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "task: add module", cwd=ws)
    head_sha = _git("rev-parse", "HEAD", cwd=ws)
    return ws, base_sha, head_sha


@pytest.fixture()
def base_wt(repo):
    """A second checkout at the base ref — the tree the pre-existing
    comparison re-runs failing checks against."""
    ws, base_sha, _ = repo
    path = ws.parent / "base-checkout"
    _git("worktree", "add", "--detach", str(path), base_sha, cwd=ws)
    return path


def _gate(timeout_s=None):
    kwargs = {} if timeout_s is None else {"command_timeout_s": timeout_s}
    return EvidenceGate(WorktreeManager("/tmp/unused-in-this-test"), **kwargs)


def _brief(cmd):
    return {"run": [cmd], "writable": ["*.py"], "forbidden": []}


def _run_entry(ev):
    return next(c for c in ev["checks"] if c.get("check") == "run")


# ============================================================ provenance
def test_evidence_records_exact_evaluated_commit_and_base_ref_diff(repo):
    """Acceptance: evidence carries the evaluated commit SHA and the
    changed-file list matching the base-ref diff."""
    ws, base_sha, head_sha = repo
    ev = _gate().run(ws, _brief("true"), base_ref=base_sha)
    assert ev["passed"] is True
    assert SHA_RE.match(ev["evaluated_commit"]), ev["evaluated_commit"]
    assert ev["evaluated_commit"] == head_sha
    assert ev["base_ref"] == base_sha
    assert ev["changed_files_vs_base"] == ["mod.py"]


def test_changed_files_vs_base_is_the_base_ref_diff_not_the_scope_diff(repo):
    """`changed_files` is the SCOPE baseline (the seed ref) and goes empty
    when the attempt was seeded from the branch tip; the base-ref set must
    still report the real change ('2 commits, 0 file(s) changed' was the
    live symptom of recording only the scope diff)."""
    ws, base_sha, head_sha = repo
    ev = _gate().run(ws, _brief("true"), base_ref=base_sha, scope_base=head_sha)
    assert ev["changed_files"] == []
    assert ev["changed_files_vs_base"] == ["mod.py"]


def test_failed_evidence_carries_provenance_in_rejections(repo):
    ws, base_sha, head_sha = repo
    ev = _gate().run(ws, _brief("exit 1"), base_ref=base_sha)
    assert ev["passed"] is False
    assert ev["evaluated_commit"] == head_sha
    assert ev["rejections"], "a failed verdict must carry rejection records"
    assert all(r["evaluated_commit"] == head_sha for r in ev["rejections"])


# ====================================================== classification
def test_complete_failing_evidence_is_a_code_failure(repo):
    """A check that ran to completion and failed (exit code + full output)
    is the agent's fault: class code, generic retryable error code."""
    ws, base_sha, _ = repo
    ev = _gate().run(ws, _brief("printf 'FAILED: test_x\\n'; exit 1"),
                     base_ref=base_sha)
    assert ev["passed"] is False
    assert ev["failure_class"] == evidence_mod.FAILURE_CODE
    assert ev["outcome"] == evidence_mod.OUTCOME_FAILED
    code = evidence_mod.gate_error_code(ev)
    assert code not in (evidence_mod.GATE_ENV_ERROR_CODE,
                        evidence_mod.GATE_INCONCLUSIVE_ERROR_CODE,
                        evidence_mod.GATE_PRE_EXISTING_ERROR_CODE)


def test_truncated_output_is_inconclusive_not_code_failure(repo):
    """Acceptance: truncated output yields inconclusive, never a code
    failure. The check is killed mid-write: no exit code, a log ending
    mid-word — the gate never saw a verdict, so the work is not proven
    wrong."""
    ws, base_sha, _ = repo
    ev = _gate(timeout_s=1).run(
        ws, _brief("printf 'Installing depend'; exec sleep 5"),
        base_ref=base_sha)
    assert ev["passed"] is False
    assert ev["failure_class"] == evidence_mod.FAILURE_INCONCLUSIVE
    assert ev["failure_class"] != evidence_mod.FAILURE_CODE
    assert ev["outcome"] == evidence_mod.OUTCOME_INCONCLUSIVE
    entry = _run_entry(ev)
    assert entry["incomplete"] is True
    assert entry["truncated"] is True
    assert "Installing depend" in entry["output_tail"]
    assert "exit" not in entry, "a killed process has no exit code"
    assert ev["root_cause"], "an inconclusive verdict still carries its cause"
    assert evidence_mod.gate_error_code(ev) == \
        evidence_mod.GATE_INCONCLUSIVE_ERROR_CODE


def test_environment_vs_code_boundary(repo):
    """exit 127 / 'command not found' is an environment gap; exit 1 with a
    complete log is a code failure. The two must never be confused."""
    ws, base_sha, _ = repo
    env_ev = _gate().run(ws, _brief(MISSING + " --version"), base_ref=base_sha)
    assert env_ev["failure_class"] == evidence_mod.FAILURE_ENVIRONMENT
    assert evidence_mod.gate_error_code(env_ev) == \
        evidence_mod.GATE_ENV_ERROR_CODE
    assert MISSING in env_ev["root_cause"] and "exit 127" in \
        env_ev["root_cause"]

    code_ev = _gate().run(ws, _brief("exit 1"), base_ref=base_sha)
    assert code_ev["failure_class"] == evidence_mod.FAILURE_CODE


def test_classification_is_exhaustive_and_exclusive():
    """classify_gate_failure returns exactly one class for any verdict, with
    environment outranking a cut-off log (the missing binary may be what cut
    it) and one complete failing check outranking truncation."""
    cases = [
        ({"passed": True, "checks": []}, ""),
        ({"passed": False, "checks": [{"check": "run", "ok": False,
                                       "exit": 1}]},
         evidence_mod.FAILURE_CODE),
        ({"passed": False, "checks": [{"check": "run", "ok": False,
                                       "incomplete": True}]},
         evidence_mod.FAILURE_INCONCLUSIVE),
        ({"passed": False, "checks": [{"check": "run", "ok": False,
                                       "truncated": True}]},
         evidence_mod.FAILURE_INCONCLUSIVE),
        # one complete failing check proves the work wrong even when a
        # sibling check was cut off
        ({"passed": False, "checks": [
            {"check": "run", "ok": False, "exit": 1},
            {"check": "run", "ok": False, "incomplete": True}]},
         evidence_mod.FAILURE_CODE),
        ({"passed": False, "checks": [{"check": "run", "ok": False,
                                       "env_failure": True}]},
         evidence_mod.FAILURE_ENVIRONMENT),
        ({"passed": False, "checks": [{"check": "run", "ok": False,
                                       "missing_tool": "npm"}]},
         evidence_mod.FAILURE_ENVIRONMENT),
        # environment outranks truncation
        ({"passed": False, "checks": [
            {"check": "run", "ok": False, "missing_tool": "npm"},
            {"check": "run", "ok": False, "incomplete": True}]},
         evidence_mod.FAILURE_ENVIRONMENT),
        # fail-closed: a verdict with no readable checks is the agent's
        ({"passed": False, "checks": []}, evidence_mod.FAILURE_CODE),
    ]
    for ev, expected in cases:
        got = classify_gate_failure(ev)
        assert got == expected, ev
        assert got == "" or got in evidence_mod.FAILURE_CLASSES


def test_gate_error_code_tracks_the_class():
    """The error code is derived from the taxonomy, so the two can never
    disagree about which class a verdict is."""
    assert evidence_mod.gate_error_code(
        {"passed": False, "checks": [
            {"check": "run", "ok": False, "missing_tool": "npm"}]}) == \
        evidence_mod.GATE_ENV_ERROR_CODE
    assert evidence_mod.gate_error_code(
        {"passed": False, "checks": [
            {"check": "run", "ok": False, "incomplete": True}]}) == \
        evidence_mod.GATE_INCONCLUSIVE_ERROR_CODE
    assert evidence_mod.gate_error_code(
        {"passed": False, "pre_existing": True, "checks": [
            {"check": "run", "ok": False, "exit": 1}]}) == \
        evidence_mod.GATE_PRE_EXISTING_ERROR_CODE
    assert evidence_mod.gate_error_code(
        {"passed": False, "reason": "run: exit 1", "checks": [
            {"check": "run", "ok": False, "exit": 1}]}).startswith("gate:")


# ================================================== base-ref pre-existing
def test_base_ref_reproducing_failure_is_marked_pre_existing(repo, base_wt):
    """Acceptance: a failure that reproduces on the base ref is reported
    pre-existing, not attributed to the change. `test ! -f base.txt` fails
    identically on base and on the task tip — the change cannot be blamed."""
    ws, base_sha, _ = repo
    ev = _gate().run(ws, _brief("test ! -f base.txt"), base_ref=base_sha)
    assert ev["passed"] is False
    assert ev["failure_class"] == evidence_mod.FAILURE_CODE
    assert not ev.get("pre_existing")

    ev = _gate().annotate_pre_existing(ev, base_wt)
    assert _run_entry(ev).get("pre_existing") is True
    assert ev["pre_existing"] is True
    assert "pre-existing" in ev["root_cause"].lower()
    assert base_sha[:8] in ev["root_cause"] or base_sha in ev["root_cause"]
    assert evidence_mod.gate_error_code(ev) == \
        evidence_mod.GATE_PRE_EXISTING_ERROR_CODE


def test_failure_not_reproducing_on_base_is_attributed_to_the_change(repo,
                                                                    base_wt):
    """`test ! -f mod.py` fails only because of the task commit: it passes on
    the base ref, so the failure stays attributed to the change."""
    ws, base_sha, _ = repo
    ev = _gate().run(ws, _brief("test ! -f mod.py"), base_ref=base_sha)
    assert ev["passed"] is False
    ev = _gate().annotate_pre_existing(ev, base_wt)
    assert not ev.get("pre_existing")
    assert _run_entry(ev).get("pre_existing") is None
    code = evidence_mod.gate_error_code(ev)
    assert code != evidence_mod.GATE_PRE_EXISTING_ERROR_CODE


def test_non_code_verdicts_are_never_compared_against_base(repo, base_wt):
    """An environment gap or a cut-off log says nothing about the base ref's
    health: annotate_pre_existing leaves such verdicts untouched."""
    env_ev = {"passed": False, "failure_class": evidence_mod.FAILURE_ENVIRONMENT,
              "checks": [{"check": "run", "cmd": MISSING, "ok": False,
                          "exit": 127, "env_failure": True,
                          "missing_tool": MISSING}]}
    out = _gate().annotate_pre_existing(env_ev, base_wt)
    assert not out.get("pre_existing")

    inc_ev = {"passed": False,
              "failure_class": evidence_mod.FAILURE_INCONCLUSIVE,
              "checks": [{"check": "run", "cmd": "sleep 999", "ok": False,
                          "incomplete": True}]}
    out = _gate().annotate_pre_existing(inc_ev, base_wt)
    assert not out.get("pre_existing")


# ===================================================== retry accounting
@pytest.fixture()
def conn(tmp_path):
    c = connect(str(tmp_path / "t.db"))
    migrate(c)
    return c


def _task(conn, max_attempts=3):
    repo_projects.upsert_project(conn, "o/r")
    wf = repo_workflows.create_workflow(conn, 1, "adhoc", "goal")
    brief = {"objective": "obj", "acceptance": "acc", "run": ["pytest -q"],
             "writable": ["*.py"], "repo": "o/r", "base_ref": "main"}
    tid = repo_tasks.create_task(conn, wf, 1, "t1", "obj", "acc", brief,
                                 max_attempts=max_attempts)
    conn.execute("UPDATE tasks SET status='ready' WHERE task_id=?", (tid,))
    return wf, tid


def _dispatch(conn, tid):
    row = repo_tasks.claim_for_dispatch(conn, tid, 60)
    assert row is not None
    return repo_tasks.on_started(conn, tid, row["attempt"], row["lease_token"],
                                 "exec-1", session_ref="s-1") or row


def _result(conn, tid, row, error_code, evidence=None, outcome="failed"):
    res = {"outcome": outcome, "evidence": evidence or {},
           "log_tail": "tail", "branch": "clams/t1-a1",
           "commit_sha": "0" * 40, "session_ref": "s-1"}
    return repo_tasks.on_result(conn, tid, row["attempt"], row["lease_token"],
                                 outcome, outcome == "success", res,
                                 error_code=error_code)


def test_infra_failure_leaves_attempt_counter_unchanged(conn):
    """Acceptance: an infrastructure failure gives the attempt back — the
    counter is exactly what it was before the dispatch, and the next
    dispatch reuses the same attempt number."""
    _, tid = _task(conn, max_attempts=3)
    row = _dispatch(conn, tid)
    assert row["attempt"] == 1
    out = _result(conn, tid, row, "claudio:unavailable",
                  evidence={"reason": "claudio: connection refused"})
    assert out["status"] == "ready"
    assert out["attempt"] == 0          # unchanged: handed back
    row = _dispatch(conn, tid)
    assert row["attempt"] == 1          # budget untouched


def test_environment_failure_blocks_with_actionable_cause(conn):
    """Acceptance: an environment failure leaves the attempt counter
    unchanged (the ladder is aborted after the one execution, the remaining
    budget is never spent) and carries a non-empty actionable cause naming
    the missing prerequisite."""
    _, tid = _task(conn, max_attempts=3)
    row = _dispatch(conn, tid)
    ev = {"passed": False, "failure_class": evidence_mod.FAILURE_ENVIRONMENT,
          "checks": [{"check": "run", "cmd": "npm test", "ok": False,
                      "exit": 127, "env_failure": True,
                      "missing_tool": "npm"}],
          "root_cause": "environment prerequisite missing: npm not found "
                        "(exit 127)"}
    out = _result(conn, tid, row, evidence_mod.GATE_ENV_ERROR_CODE,
                  evidence=ev)
    assert out["status"] == "blocked"
    # the verdict itself does not advance the counter: only the one
    # execution was spent, attempts 2..max are never burned
    assert out["attempt"] == row["attempt"] == 1
    assert out["error_log"], "an env-blocked task must carry its cause"
    assert out["error_log"].startswith(evidence_mod.ENV_ROOT_CAUSE_PREFIX)
    assert "npm" in out["error_log"] and "exit 127" in out["error_log"]
    assert json.loads(out["result_json"])["root_cause"] == out["error_log"]
    # a blocked env task is not re-dispatchable: the budget is preserved
    assert repo_tasks.claim_for_dispatch(conn, tid, 60) is None


def test_inconclusive_result_leaves_attempt_counter_unchanged(conn):
    """Acceptance: an inconclusive (truncated) verdict is never charged as a
    code failure — it requeues for free: the attempt counter is handed back
    unchanged and repeated inconclusive rounds never consume the budget."""
    _, tid = _task(conn, max_attempts=3)
    ev = {"passed": False, "outcome": evidence_mod.OUTCOME_INCONCLUSIVE,
          "failure_class": evidence_mod.FAILURE_INCONCLUSIVE,
          "reason": "run: timeout > 1s",
          "checks": [{"check": "run", "cmd": "npm test", "ok": False,
                      "incomplete": True, "truncated": True}],
          "root_cause": evidence_mod.INCONCLUSIVE_ROOT_CAUSE}
    for _ in range(3):
        row = _dispatch(conn, tid)
        assert row["attempt"] == 1
        out = _result(conn, tid, row,
                      evidence_mod.GATE_INCONCLUSIVE_ERROR_CODE, evidence=ev)
        assert out["status"] == "ready"
        assert out["attempt"] == 0      # unchanged, not incremented
        # the rerun is free: the attempt number is reused, so nothing is
        # recorded against it (a row would suppress the real result)
        assert repo_attempts.get_attempts(conn, tid) == []
        # the actionable cause rides on the stored result
        res = json.loads(out["result_json"])
        assert res["evidence"]["root_cause"]
    # the full ladder is still intact after three inconclusive rounds
    row = _dispatch(conn, tid)
    assert row["attempt"] == 1


def test_code_failure_increments_the_attempt_counter(conn):
    """The control: a complete failing verdict is the agent's fault — each
    round increments the counter and the budget is spent until the task
    fails."""
    _, tid = _task(conn, max_attempts=2)
    ev = {"passed": False, "failure_class": evidence_mod.FAILURE_CODE,
          "reason": "run: exit 1",
          "checks": [{"check": "run", "cmd": "pytest -q", "ok": False,
                      "exit": 1}]}
    row = _dispatch(conn, tid)
    out = _result(conn, tid, row, "gate:run: exit 1", evidence=ev)
    assert out["status"] == "ready"
    assert out["attempt"] == 1          # consumed
    row = _dispatch(conn, tid)
    assert row["attempt"] == 2          # incremented
    out = _result(conn, tid, row, "gate:run: exit 1", evidence=ev)
    assert out["status"] == "failed"    # budget spent
    assert [a["attempt_no"] for a in repo_attempts.get_attempts(conn, tid)] \
        == [1, 2]


def test_pre_existing_failure_requeues_like_a_code_failure(conn):
    """A base-ref-reproducing failure is still a gate failure for the ladder
    (fail-closed): the budget applies, but the distinct code keeps it
    distinguishable from a change-caused one."""
    _, tid = _task(conn, max_attempts=3)
    row = _dispatch(conn, tid)
    ev = {"passed": False, "failure_class": evidence_mod.FAILURE_CODE,
          "pre_existing": True, "reason": "run: exit 1",
          "checks": [{"check": "run", "cmd": "pytest -q", "ok": False,
                      "exit": 1, "pre_existing": True}]}
    assert evidence_mod.gate_error_code(ev) == \
        evidence_mod.GATE_PRE_EXISTING_ERROR_CODE
    out = _result(conn, tid, row, evidence_mod.GATE_PRE_EXISTING_ERROR_CODE,
                  evidence=ev)
    assert out["status"] == "ready"
    assert out["attempt"] == 1          # consumed like a code failure


# ========================================== runner wiring: base-ref compare
@pytest.fixture()
def remote(tmp_path):
    """Bare remote + seed commit containing base.txt on main."""
    r = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "--bare", str(r)], check=True,
                   capture_output=True)
    subprocess.run(["git", "init", "-b", "main", str(seed)], check=True,
                   capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=seed, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=seed, check=True)
    (seed / "base.txt").write_text("hi\n")
    subprocess.run(["git", "add", "."], cwd=seed, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=seed, check=True,
                   capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", str(r)], cwd=seed,
                   check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=seed,
                   check=True, capture_output=True)
    return r


def test_runner_reports_base_ref_reproducing_failure_as_pre_existing(tmp_path,
                                                                    remote):
    """End-to-end wiring: the runner re-runs the gate's failing run-check
    against the base ref, and the emitted task.result carries the pre-existing
    verdict (distinct error code, class still code, actionable root cause)
    instead of silently attributing a broken base to the change."""
    from clams import contracts
    from clams.bus import InMemoryBus
    from clams.claudio_client import ChatResponse
    from clams.config import Settings
    from clams.executor.runner import ExecutorRunner

    s = Settings(_env_file=None, heartbeat_interval_s=1,
                 executor_alive_interval_s=0,
                 work_root=str(tmp_path / "work"), db_path=str(tmp_path / "c.db"))
    bus = InMemoryBus()
    bus.ensure_group(s.stream_tasks, s.group_executors)
    wt = WorktreeManager(s.work_root, remote_url_template=str(remote))

    class FakeClaudio:
        def chat(self, message, session_id=None, approval_mode=None,
                 workspace_dir=None, timeout=None):
            ws = Path(workspace_dir)
            (ws / "new.py").write_text("VALUE = 1\n")
            _git("add", ".", cwd=ws)
            _git("commit", "-m", "feat", cwd=ws)
            return ChatResponse(run_id="r1", session_id=session_id or "s1",
                                final_output="done the work", usage={})

    # `test ! -f base.txt` fails on the task tip AND on the base ref: the
    # verification was broken before this change ever ran.
    brief = contracts.Brief(
        objective="obj", acceptance="acc",
        run=["test ! -f base.txt || exit 1"], writable=["*.py"], repo="o/r",
        base_ref="main")
    m = contracts.TaskDispatch(task_id="t1", workflow_id="w1", attempt=1,
                               lease_token="L1", brief=brief)
    bus.publish(s.stream_tasks, contracts.dump_message(m))
    runner = ExecutorRunner(s, bus, FakeClaudio(), wt)
    got = bus.read(s.stream_tasks, s.group_executors, "e1", count=1)
    runner._handle(got[0])

    bus.ensure_group(s.stream_events, "testgrp")
    events = [contracts.parse_message(d.payload)
              for d in bus.read(s.stream_events, "testgrp", "t", count=50)]
    res = next(e for e in events if e.type == "task.result")
    assert res.outcome == "failed"
    assert res.error_code == evidence_mod.GATE_PRE_EXISTING_ERROR_CODE
    assert res.evidence["pre_existing"] is True
    assert res.evidence["failure_class"] == evidence_mod.FAILURE_CODE
    assert "pre-existing" in res.evidence["root_cause"].lower()
    # provenance rides on the emitted evidence too
    assert res.evidence["evaluated_commit"] == res.commit_sha
    assert res.evidence["changed_files_vs_base"] == ["new.py"]
