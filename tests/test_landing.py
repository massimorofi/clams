"""Landing: a green workflow is only successful once its work is on main.

Covers the three pieces of the landing rule:

* :func:`clams.landing.land` — the merge step itself, driven against
  temporary git repos (clean merge -> ``landed`` with the merge commit
  recorded; conflict -> merge aborted, ``needs_landing`` with the
  conflicting paths recorded and the branch intact);
* the completion path (``clams.planner.review``) — a gate-green workflow
  whose tasks produced changes is persisted as ``landed``/``needs_landing``,
  never the unqualified ``done``;
* the ``workflow.integrated`` report — the executor's merge confirmation
  flips ``needs_landing`` to ``landed`` with the pushed sha recorded.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from clams import contracts, landing
from clams.config import Settings
from clams.db import repo_projects, repo_tasks, repo_workflows
from clams.planner.review import apply_event


def _git(cwd, *args, check=True):
    return subprocess.run(["git", "-C", str(cwd), *args], check=check,
                          capture_output=True, text=True)


@pytest.fixture()
def repo():
    """A temporary git repo on `main` with one initial commit (local
    user.name/user.email set so commits work on a bare container config)."""
    path = Path(tempfile.mkdtemp(prefix="clams-landing-"))
    _git(path, "init", "--quiet", "-b", "main")
    _git(path, "config", "user.name", "Clams Test")
    _git(path, "config", "user.email", "clams-test@example.invalid")
    (path / "shared.txt").write_text("base\n")
    _git(path, "add", "shared.txt")
    _git(path, "commit", "--quiet", "-m", "init")
    yield path
    shutil.rmtree(path, ignore_errors=True)


def _commit_on(repo, branch, filename, content, base="main"):
    """Commit `content` into `filename` on `branch` (created at `base`)."""
    _git(repo, "checkout", "--quiet", "-B", branch, base)
    (repo / filename).write_text(content)
    _git(repo, "add", filename)
    _git(repo, "commit", "--quiet", "-m", f"{branch}: touch {filename}")
    _git(repo, "checkout", "--quiet", base)


class _LandingSettings:
    """Settings delegate carrying the ``landing_worktree`` the completion
    path looks for. The shipped ``Settings`` has no such field (the
    env-parity check pins the field set to .env.example), so a deployment
    that can hand the planner a checkout exposes it this way."""

    def __init__(self, base, landing_worktree=""):
        self._base = base
        self.landing_worktree = landing_worktree

    def __getattr__(self, name):
        return getattr(self._base, name)


def _dispatch_one_task(db, s):
    """One dispatched task on a running workflow; returns
    (workflow_id, task_id, attempt, lease_token)."""
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "g")
    repo_workflows.set_status(db, wf, "running")
    brief = {"objective": "o", "acceptance": "a", "run": ["echo x"],
             "writable": ["*.py"], "repo": "o/r"}
    t = repo_tasks.create_task(db, wf, 1, "t1", "o", "a", brief,
                               max_attempts=s.max_attempts)
    repo_tasks.promote_ready(db)
    row = repo_tasks.claim_for_dispatch(db, t, 120)
    started = contracts.TaskStarted(task_id=t, attempt=row["attempt"],
                                    lease_token=row["lease_token"],
                                    executor_id="e1", session_ref="s1")
    assert apply_event(db, started, "m-start", s) == "applied"
    return wf, t, row["attempt"], row["lease_token"]


def _report_success(db, s, t, a, tok, wf, changed_files):
    """The gate-green task result that drives the completion path."""
    res = contracts.TaskResult(
        task_id=t, attempt=a, lease_token=tok, outcome="success",
        evidence={"passed": True, "checks": [
            {"check": "run", "cmd": "pytest tests/x.py", "exit": 0,
             "output_tail": "1 passed"}]},
        commit_sha="abc", branch=contracts.integration_branch(wf),
        changed_files=list(changed_files), session_ref="s1")
    assert apply_event(db, res, "m-result", s) == "applied"


def _event_data(db, wf, message):
    row = db.execute(
        "SELECT data FROM events WHERE scope='workflow' AND ref=? "
        "AND message=? ORDER BY event_id DESC", (wf, message)).fetchone()
    return json.loads(row["data"]) if row and row["data"] else {}


# ---------------------------------------------------------------- the step


def test_clean_merge_yields_landed_and_main_contains_the_changes(repo):
    branch = "clams/wf/wf-clean"
    _commit_on(repo, branch, "feature.py", "def feature(): return 42\n")

    result = landing.land(repo, branch, "main")

    assert result.status == "landed"
    assert result.merge_commit
    # main now carries the branch's change, at the recorded merge commit
    assert (repo / "feature.py").read_text() == "def feature(): return 42\n"
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == \
        result.merge_commit
    # the merge commit records both sides
    parents = _git(repo, "rev-list", "--parents", "-n", "1",
                   result.merge_commit).stdout.split()
    assert len(parents) == 3
    # the branch ref is intact
    assert _git(repo, "rev-parse", branch).stdout.strip()


def test_conflicting_branch_yields_needs_landing_with_paths_recorded(repo):
    branch = "clams/wf/wf-conflict"
    _commit_on(repo, branch, "shared.txt", "branch side\n")
    _commit_on(repo, "main", "shared.txt", "main side\n")
    before_main = _git(repo, "rev-parse", "main").stdout.strip()
    before_branch = _git(repo, "rev-parse", branch).stdout.strip()

    result = landing.land(repo, branch, "main")

    assert result.status == "needs_landing"
    assert result.conflicts == ["shared.txt"]
    # the merge was aborted cleanly: back on the base tip, nothing half-merged
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() \
        == "main"
    assert _git(repo, "status", "--porcelain").stdout.strip() == ""
    assert _git(repo, "rev-parse", "main").stdout.strip() == before_main
    assert _git(repo, "show", "main:shared.txt").stdout == "main side\n"
    # the branch is left intact for a later landing
    assert _git(repo, "rev-parse", branch).stdout.strip() == before_branch
    assert _git(repo, "rev-parse", "--verify", "--quiet", "MERGE_HEAD",
                check=False).returncode != 0


# ------------------------------------------------------- the completion path


def test_completion_path_green_but_unmerged_reports_needs_landing(db, repo):
    """A green workflow whose branch conflicts with main must never be
    persisted as the unqualified 'done' success."""
    s = _LandingSettings(Settings(_env_file=None), str(repo))
    wf, t, a, tok = _dispatch_one_task(db, s)
    branch = contracts.integration_branch(wf)
    _commit_on(repo, branch, "shared.txt", "branch side\n")
    _commit_on(repo, "main", "shared.txt", "main side\n")

    _report_success(db, s, t, a, tok, wf, ["shared.txt"])

    row = repo_workflows.get_workflow(db, wf)
    assert row["status"] == "needs_landing"
    assert row["status"] != "done"
    # the conflicting paths are recorded on the workflow's event record
    data = _event_data(db, wf, "needs_landing")
    assert data["conflicts"] == ["shared.txt"]
    # the branch is intact and main is untouched — the work awaits its merge
    assert _git(repo, "rev-parse", branch).stdout.strip()
    assert _git(repo, "show", "main:shared.txt").stdout == "main side\n"


def test_completion_path_without_git_access_is_never_plain_success(db):
    """The shipped planner has no git access: green work it cannot prove on
    main is persisted as needs_landing (a first-class status the status
    contract accepts), never 'done'."""
    s = Settings(_env_file=None)
    wf, t, a, tok = _dispatch_one_task(db, s)

    _report_success(db, s, t, a, tok, wf, ["feature.py"])

    assert repo_workflows.get_workflow(db, wf)["status"] == "needs_landing"


def test_completion_path_clean_merge_reports_landed(db, repo):
    s = _LandingSettings(Settings(_env_file=None), str(repo))
    wf, t, a, tok = _dispatch_one_task(db, s)
    _commit_on(repo, contracts.integration_branch(wf), "feature.py",
               "x = 1\n")

    _report_success(db, s, t, a, tok, wf, ["feature.py"])

    assert repo_workflows.get_workflow(db, wf)["status"] == "landed"
    assert (repo / "feature.py").read_text() == "x = 1\n"
    data = _event_data(db, wf, "landed")
    assert data["merge_commit"] == _git(repo, "rev-parse",
                                        "main").stdout.strip()


def test_green_workflow_without_changes_stays_done(db):
    """Nothing produced => nothing to land: the plain 'done' stays honest."""
    s = Settings(_env_file=None)
    wf, t, a, tok = _dispatch_one_task(db, s)

    _report_success(db, s, t, a, tok, wf, [])

    assert repo_workflows.get_workflow(db, wf)["status"] == "done"


def test_integrated_ok_flips_needs_landing_to_landed(db):
    """The executor owns git: its merge confirmation completes the landing
    and records the pushed sha."""
    s = Settings(_env_file=None)
    wf, t, a, tok = _dispatch_one_task(db, s)
    _report_success(db, s, t, a, tok, wf, ["feature.py"])
    assert repo_workflows.get_workflow(db, wf)["status"] == "needs_landing"

    ok = contracts.WorkflowIntegrated(workflow_id=wf, base_ref="main",
                                      ok=True, detail="deadbeef01")
    assert apply_event(db, ok, "m-int", s) == "applied"

    assert repo_workflows.get_workflow(db, wf)["status"] == "landed"
    assert _event_data(db, wf, "landed")["merge_commit"] == "deadbeef01"
