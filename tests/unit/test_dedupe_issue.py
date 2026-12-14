"""dedupe-issue: pre-dispatch issue dedupe (clams.planner.dedupe_issue).

Before the dispatcher sends a second task or a retry for an issue, the
pre-dispatch path in ``dispatch_ready`` checks whether the target branch
already contains a commit referencing that issue and whether that commit's
required checks pass. If both hold the task is closed with the gate's
'already-done' terminal verdict — reason naming the existing commit — and no
dispatch is queued; otherwise the task dispatches normally.

The three required cases are driven end-to-end through ``dispatch_ready``
with a real git workspace and a real DB — the outbox ``bus_publish`` rows
are the "dispatch call" the assertions count:

  (a) issue with a referencing commit and passing checks -> closed as
      already-done, no dispatch call made;
  (b) issue with a referencing commit but failing/missing checks ->
      dispatched normally;
  (c) issue with no referencing commit -> dispatched normally.

The gate command ``npm test -- dedupe-issue`` runs ``pytest -k dedupe-issue``.
``-k`` matches parametrize ids as keywords, so the end-to-end cases carry the
selector in their ids — a hyphenated test *filename* is not an importable
Python module name (#506) and pytest 9 skips such files in directory scans.

The gate itself (branch search, checks predicate, fail-open rules) is also
exercised directly. The checks source is injected: the production default
confirms nothing, so the tests monkeypatch
``dedupe_issue.default_required_checks_pass`` to stand in for a real
per-commit required-checks verdict.
"""
from __future__ import annotations

import os
import subprocess

import pytest

from clams.bus import InMemoryBus
from clams.config import Settings
from clams.db import repo_projects, repo_tasks, repo_workflows
from clams.planner import dedupe_issue
from clams.planner.dispatch import dispatch_ready

# Hermetic git: never depend on an ambient global/system gitconfig, nor on
# git's auto-detected committer identity (there is none in a bare container).
GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "clams-test",
    "GIT_AUTHOR_EMAIL": "clams-test@invalid",
    "GIT_COMMITTER_NAME": "clams-test",
    "GIT_COMMITTER_EMAIL": "clams-test@invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def _git(*args, cwd):
    env = {**os.environ, **GIT_IDENTITY}
    return subprocess.run(["git", *args], cwd=str(cwd), check=True,
                          capture_output=True, text=True, env=env).stdout.strip()


def _git_repo(tmp_path, messages=("base",)):
    """A real git repo on branch ``main`` with one commit per message.

    Returns (worktree, [full SHAs in commit order]).
    """
    ws = tmp_path / "ws"
    ws.mkdir()
    _git("init", "-b", "main", cwd=ws)
    _git("config", "user.email", "t@t", cwd=ws)
    _git("config", "user.name", "t", cwd=ws)
    shas = []
    for i, msg in enumerate(messages):
        (ws / f"f{i}.py").write_text(f"X = {i}\n")
        _git("add", ".", cwd=ws)
        _git("commit", "-m", msg, cwd=ws)
        shas.append(_git("rev-parse", "HEAD", cwd=ws))
    return ws, shas


def _task(db, ws, *, issue=None, objective="Add widget support"):
    """One ready-able task in a workflow whose workspace is ``ws``."""
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "g")
    db.execute("UPDATE workflows SET workspace_path=? WHERE workflow_id=?",
               (str(ws), wf))
    brief = {"objective": objective, "acceptance": "a",
             "run": ["pytest -q"], "writable": ["f0.py"],
             "repo": "o/r", "base_ref": "main"}
    tid = repo_tasks.create_task(db, wf, 1, "t1", objective, "a", brief,
                                 gh_issue_number=issue)
    db.commit()
    return wf, tid


def _bus_publishes(db):
    return db.execute("SELECT COUNT(*) AS n FROM outbox "
                      "WHERE kind='bus_publish'").fetchone()["n"]


def _events(db, tid):
    return [r["message"] for r in db.execute(
        "SELECT message FROM events WHERE scope='task' AND ref=?",
        (tid,)).fetchall()]


# ------------------------------------------------------- gate: verdict logic

def test_referencing_commit_with_passing_checks_is_already_done(tmp_path):
    ws, shas = _git_repo(tmp_path, ["base", "Fixes #42: add widget"])
    v = dedupe_issue.check_task(
        {"gh_issue_number": 42}, worktree=ws, branch="main",
        required_checks_pass=lambda sha: True)
    assert v.status == dedupe_issue.ALREADY_DONE
    assert v.commit == shas[1]
    # the reason references the existing commit and the issue
    assert shas[1][:10] in v.reason
    assert "#42" in v.reason


def test_referencing_commit_with_failing_checks_is_valid(tmp_path):
    ws, shas = _git_repo(tmp_path, ["base", "Fixes #42: add widget"])
    v = dedupe_issue.check_task(
        {"gh_issue_number": 42}, worktree=ws, branch="main",
        required_checks_pass=lambda sha: False)
    assert v.status == dedupe_issue.VALID
    assert v.commit == shas[1]  # the commit was found; only checks failed


def test_referencing_commit_with_missing_checks_is_valid(tmp_path):
    """A checks source that cannot answer (raises) counts as not passing."""
    ws, _ = _git_repo(tmp_path, ["base", "Fixes #42: add widget"])

    def missing(sha):
        raise RuntimeError("no checks evidence")

    v = dedupe_issue.check_task({"gh_issue_number": 42}, worktree=ws,
                                branch="main", required_checks_pass=missing)
    assert v.status == dedupe_issue.VALID


def test_no_referencing_commit_is_valid(tmp_path):
    ws, _ = _git_repo(tmp_path, ["base", "unrelated work"])
    v = dedupe_issue.check_task({"gh_issue_number": 42}, worktree=ws,
                                branch="main",
                                required_checks_pass=lambda sha: True)
    assert v.status == dedupe_issue.VALID
    assert v.commit == ""


def test_task_without_issue_is_valid(tmp_path):
    ws, _ = _git_repo(tmp_path, ["base", "Fixes #42: add widget"])
    v = dedupe_issue.check_task({}, worktree=ws, branch="main",
                                required_checks_pass=lambda sha: True)
    assert v.status == dedupe_issue.VALID


def test_issue_number_prefix_does_not_bleed(tmp_path):
    """#420 is not a reference to issue 42."""
    ws, _ = _git_repo(tmp_path, ["base", "Fixes #420: other widget"])
    v = dedupe_issue.check_task({"gh_issue_number": 42}, worktree=ws,
                                branch="main",
                                required_checks_pass=lambda sha: True)
    assert v.status == dedupe_issue.VALID


def test_commit_on_another_branch_is_not_found(tmp_path):
    ws, _ = _git_repo(tmp_path, ["base"])
    _git("checkout", "-b", "feature", cwd=ws)
    (ws / "g.py").write_text("Y = 1\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "Fixes #42: add widget", cwd=ws)
    _git("checkout", "main", cwd=ws)
    v = dedupe_issue.check_task({"gh_issue_number": 42}, worktree=ws,
                                branch="main",
                                required_checks_pass=lambda sha: True)
    assert v.status == dedupe_issue.VALID


def test_unreadable_branch_is_valid(tmp_path):
    ws, _ = _git_repo(tmp_path, ["base", "Fixes #42: add widget"])
    v = dedupe_issue.check_task({"gh_issue_number": 42}, worktree=ws,
                                branch="no-such-branch",
                                required_checks_pass=lambda sha: True)
    assert v.status == dedupe_issue.VALID


def test_default_checks_source_never_suppresses(tmp_path):
    """Without an injected checks source the gate confirms nothing: a
    referencing commit alone must not close the task."""
    ws, _ = _git_repo(tmp_path, ["base", "Fixes #42: add widget"])
    v = dedupe_issue.check_task({"gh_issue_number": 42}, worktree=ws,
                                branch="main")
    assert v.status == dedupe_issue.VALID
    assert dedupe_issue.default_required_checks_pass("deadbeef") is False


# ------------------------------------- end-to-end through dispatch_ready

@pytest.mark.parametrize(
    "case",
    ["already-done", "failing-checks", "missing-checks", "no-commit"],
    ids=["dedupe-issue-a-already-done-no-dispatch",
         "dedupe-issue-b-failing-checks-dispatches",
         "dedupe-issue-b-missing-checks-dispatches",
         "dedupe-issue-c-no-commit-dispatches"])
def test_dispatch_ready_issue_dedupe(case, db, tmp_path, monkeypatch):
    """(a) referencing commit + passing checks -> closed as already-done and
    no dispatch message is ever queued; (b) failing or missing checks ->
    dispatched normally; (c) no referencing commit -> dispatched normally."""
    if case == "already-done":
        monkeypatch.setattr(dedupe_issue, "default_required_checks_pass",
                            lambda sha: True)
        ws, shas = _git_repo(tmp_path, ["base", "Fixes #42: add widget"])
    elif case == "failing-checks":
        monkeypatch.setattr(dedupe_issue, "default_required_checks_pass",
                            lambda sha: False)
        ws, shas = _git_repo(tmp_path, ["base", "Fixes #42: add widget"])
    elif case == "missing-checks":
        def missing(sha):
            raise RuntimeError("no checks evidence")

        monkeypatch.setattr(dedupe_issue, "default_required_checks_pass",
                            missing)
        ws, shas = _git_repo(tmp_path, ["base", "Fixes #42: add widget"])
    else:  # no-commit: a checks source would say passing, but no commit
        monkeypatch.setattr(dedupe_issue, "default_required_checks_pass",
                            lambda sha: True)
        ws, shas = _git_repo(tmp_path, ["base", "unrelated work"])
    _, tid = _task(db, ws, issue=42)

    dispatched = dispatch_ready(db, InMemoryBus(), Settings(_env_file=None))
    row = repo_tasks.get_task(db, tid)

    if case == "already-done":
        assert dispatched == []
        assert row["status"] == "cancelled"  # terminal closure of the duplicate
        assert "already-done" in row["error_log"]
        assert shas[1][:10] in row["error_log"]  # reason references the commit
        assert "#42" in row["error_log"]
        # no dispatch call: nothing was ever queued for the executor
        assert _bus_publishes(db) == 0
        assert any("closed as already-done" in e for e in _events(db, tid))
    else:
        assert dispatched == [tid]
        assert row["status"] == "dispatched"
        assert _bus_publishes(db) == 1


def test_dispatch_ready_dispatches_task_without_issue(db, tmp_path,
                                                     monkeypatch):
    """A task that references no issue is not deduped at all."""
    monkeypatch.setattr(dedupe_issue, "default_required_checks_pass",
                        lambda sha: True)
    ws, _ = _git_repo(tmp_path, ["base", "Fixes #42: add widget"])
    _, tid = _task(db, ws, issue=None)

    assert dispatch_ready(db, InMemoryBus(),
                          Settings(_env_file=None)) == [tid]
    assert _bus_publishes(db) == 1
