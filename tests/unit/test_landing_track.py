"""Landing track: ancestry, remote-tracking fetch, hotspot merges, the
conflict-resolution brief, the landed-on-main criterion, and contention.

Every git behaviour here is exercised against a throwaway repository built
in a temp directory — no remote host, no credentials, no network (a bare
repo on disk stands in for "origin" where a remote is needed at all).

Covers: #496 branch ancestry before landing, #500 fetch into the
remote-tracking ref instead of fast-forwarding the checkout, #504
deterministic hotspot merge strategy, #505 touched tests stay runnable,
#507 landed-on-main completion criterion, #508 scalar tie-break policy,
#509 runnable lockfile/script check, #510 inherited source gates, #511
conflict context in the postmortem, #512 per-file contention warning.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from clams import contracts, landing, prompts
from clams.bus import InMemoryBus
from clams.config import Settings
from clams.db import repo_projects, repo_tasks, repo_workflows
from clams.executor.runner import ExecutorRunner
from clams.executor.worktree import WorktreeManager
from clams.planner import review
from clams.postmortem.snapshot import build_snapshot, ref_workflow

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


def _git(*args, cwd=None, check=True):
    env = {**os.environ, **GIT_IDENTITY}
    return subprocess.run(["git", *args],
                          cwd=str(cwd) if cwd is not None else None,
                          check=check, capture_output=True, text=True,
                          env=env).stdout.strip()


@pytest.fixture()
def repo(tmp_path):
    """A plain git repo on `main` with one commit."""
    d = tmp_path / "repo"
    d.mkdir()
    _git("init", "-b", "main", str(d))
    _git("config", "user.email", "t@t", cwd=d)
    _git("config", "user.name", "t", cwd=d)
    (d / "hello.txt").write_text("hi\n")
    _git("add", ".", cwd=d)
    _git("commit", "-m", "init", cwd=d)
    return d


def _commit_file(d, name, text, msg=None):
    (d / name).write_text(text)
    _git("add", ".", cwd=d)
    _git("commit", "-m", msg or f"touch {name}", cwd=d)


@pytest.fixture()
def origin(tmp_path):
    """A bare remote with a `main`, plus a seed clone that can push to it."""
    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True,
                   capture_output=True)
    subprocess.run(["git", "init", "-b", "main", str(seed)], check=True,
                   capture_output=True)
    _git("config", "user.email", "t@t", cwd=seed)
    _git("config", "user.name", "t", cwd=seed)
    (seed / "hello.txt").write_text("hi\n")
    _git("add", ".", cwd=seed)
    _git("commit", "-m", "init", cwd=seed)
    _git("remote", "add", "origin", str(remote), cwd=seed)
    _git("push", "-u", "origin", "main", cwd=seed)
    return remote, seed


def _settings(tmp_path):
    return Settings(_env_file=None, heartbeat_interval_s=1,
                    executor_alive_interval_s=0,
                    work_root=str(tmp_path / "work"),
                    db_path=str(tmp_path / "c.db"))


def _source_workflow(db, *, runs=None):
    """A finished workflow whose merge conflicted, as review.py sees it."""
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "github", "g",
                                        gh_issue_number=42)
    repo_workflows.set_status(db, wf, "running")
    brief = {"objective": "o", "acceptance": "a", "run": runs or ["echo x"],
             "writable": ["*.py"], "repo": "o/r", "base_ref": "main"}
    repo_tasks.create_task(db, wf, 1, "t1", "o", "a", brief)
    repo_workflows.set_status(db, wf, "done")
    return wf


def _resolution_brief(db, wf, *, conflicted=None, detail="boom"):
    s = Settings(_env_file=None)
    row = repo_workflows.get_workflow(db, wf)
    built = review._resolution_plan(db, wf, row, s,
                                    conflicted=conflicted or ["a.py"],
                                    detail=detail)
    assert built is not None
    return built[1]["tasks"][0]["brief"]


# ---------------------------------------------------------------------------
# #496 — branch ancestry before dispatching a 'land on main' task
# ---------------------------------------------------------------------------

def test_branch_ancestry_detects_stale_and_already_landed(repo):
    # ahead of main: ready to land
    _git("checkout", "-b", "feature", cwd=repo)
    _commit_file(repo, "work.py", "work\n")
    assert landing.branch_ancestry_status(repo, "feature", "main") == \
        landing.BRANCH_READY

    # merged into main: already landed — dispatching a landing task is a no-op
    _git("checkout", "main", cwd=repo)
    _git("merge", "--no-edit", "feature", cwd=repo)
    assert landing.branch_ancestry_status(repo, "feature", "main") == \
        landing.BRANCH_ALREADY_LANDED

    # branch with its own commit that misses main's newest commit: stale —
    # landing it needs a real merge, and a resolution seeded from it is blind
    _git("checkout", "-b", "old", "HEAD~1", cwd=repo)
    _commit_file(repo, "oldwork.py", "old work\n")
    _git("checkout", "main", cwd=repo)
    _commit_file(repo, "later.txt", "later\n")
    assert landing.branch_ancestry_status(repo, "old", "main") == \
        landing.BRANCH_STALE

    # unresolvable refs are inconclusive, never a hard block
    assert landing.branch_ancestry_status(repo, "nope", "main") == \
        landing.BRANCH_UNKNOWN


def test_branch_ancestry_already_landed_short_circuits_integration(origin,
                                                                  tmp_path):
    """The executor checks ancestry before landing: an integration ref that
    is already an ancestor of the base tip reports success without merging
    or pushing again."""
    remote, seed = origin
    wt = WorktreeManager(tmp_path / "work", remote_url_template=str(remote))
    wt.add("o/r", "warm", 1, "main")
    clone = wt.repo_dir("o/r")
    _commit_file(seed, "fix.txt", "fix on main\n", msg="fix")
    _git("push", "origin", "main", cwd=seed)
    wt.fetch("o/r")
    tip = _git("rev-parse", "origin/main", cwd=clone)
    # the integration ref sits exactly on the landed tip (operator merged)
    _git("branch", contracts.integration_branch("w1"), tip, cwd=clone)

    s = _settings(tmp_path)
    bus = InMemoryBus()
    bus.ensure_group(s.stream_events, "testgrp")
    runner = ExecutorRunner(s, bus, None, wt)
    runner._integrate_workflow(contracts.WorkflowIntegrate(
        workflow_id="w1", repo="o/r",
        integration_branch=contracts.integration_branch("w1"),
        base_ref="main"))
    events = [contracts.parse_message(d.payload)
              for d in bus.read(s.stream_events, "testgrp", "t", count=10)]
    integ = [e for e in events if e.type == "workflow.integrated"][-1]
    assert integ.ok is True
    assert "already landed" in integ.detail
    # nothing was pushed: origin/main is untouched by the no-op
    assert _git("rev-parse", "main", cwd=seed) == tip


# ---------------------------------------------------------------------------
# #500 — fetch the base into its remote-tracking ref, not the checkout
# ---------------------------------------------------------------------------

def test_remote_tracking_ref_fetch_leaves_checked_out_branch_alone(origin,
                                                                  tmp_path):
    """fetch() refreshes refs/remotes/origin/<branch> and never moves the
    clone's checked-out branch: the remote-tracking ref is the fresh source,
    the checkout is scratch state no landing path reads."""
    remote, seed = origin
    wt = WorktreeManager(tmp_path / "work", remote_url_template=str(remote))
    wt.add("o/r", "t1", 1, "main")
    clone = wt.repo_dir("o/r")
    local_before = _git("rev-parse", "refs/heads/main", cwd=clone)

    _commit_file(seed, "fix.txt", "fix on main\n", msg="fix")
    _git("push", "origin", "main", cwd=seed)
    tip = _git("rev-parse", "main", cwd=seed)
    wt.fetch("o/r")

    assert _git("rev-parse", "refs/remotes/origin/main", cwd=clone) == tip
    assert _git("rev-parse", "refs/heads/main", cwd=clone) == local_before
    # and the freshness guarantee survives: seeds resolve to the remote tip
    assert wt.resolve_seed("o/r", "main") == tip


def test_remote_tracking_ref_seed_survives_dirty_checkout(origin, tmp_path):
    """The old fast-forward was blocked by a dirty checkout and re-froze the
    base tip; the remote-tracking ref cannot be blocked, so a dirty clone
    still seeds new worktrees from the current tip."""
    remote, seed = origin
    wt = WorktreeManager(tmp_path / "work", remote_url_template=str(remote))
    wt.add("o/r", "t1", 1, "main")
    clone = wt.repo_dir("o/r")
    (clone / "hello.txt").write_text("dirty scratch from a rogue agent\n")
    (seed / "hello.txt").write_text("fixed upstream\n")
    _git("add", ".", cwd=seed)
    _git("commit", "-m", "fix", cwd=seed)
    _git("push", "origin", "main", cwd=seed)
    tip = _git("rev-parse", "main", cwd=seed)

    path, _ = wt.add("o/r", "t2", 1, "main")
    assert wt.head_commit(path) == tip
    assert (path / "hello.txt").read_text() == "fixed upstream\n"


# ---------------------------------------------------------------------------
# #504 — deterministic merge strategy for hotspot files
# ---------------------------------------------------------------------------

PKG_BASE = json.dumps({"name": "app", "version": "1.0.0",
                       "dependencies": {"base": "1.0.0"}}, indent=2)
PKG_OURS = json.dumps({"name": "app", "version": "1.0.1",
                       "dependencies": {"base": "1.0.0",
                                        "left": "2.0.0"}}, indent=2)
PKG_THEIRS = json.dumps({"name": "app", "version": "1.0.2",
                         "dependencies": {"base": "1.0.0",
                                          "right": "3.0.0"}}, indent=2)


def test_hotspot_merge_strategy_package_json_deterministic(repo):
    """A real conflicted package.json merge resolves deterministically:
    scalar conflict -> base side wins, dependency maps union both sides."""
    (repo / "package.json").write_text(PKG_BASE)
    _git("add", ".", cwd=repo)
    _git("commit", "-m", "pkg base", cwd=repo)
    _commit_file(repo, "other.txt", "x\n")  # keep merge-tree simple
    _git("checkout", "-b", "feature", cwd=repo)
    (repo / "package.json").write_text(PKG_THEIRS)
    _git("add", ".", cwd=repo)
    _git("commit", "-m", "theirs", cwd=repo)
    _git("checkout", "main", cwd=repo)
    (repo / "package.json").write_text(PKG_OURS)
    _git("add", ".", cwd=repo)
    _git("commit", "-m", "ours", cwd=repo)

    merge = subprocess.run(["git", "merge", "--no-edit", "feature"],
                           cwd=str(repo), capture_output=True, text=True,
                           env={**os.environ, **GIT_IDENTITY})
    assert merge.returncode != 0  # the hotspot really conflicted

    base = _git("show", ":1:package.json", cwd=repo)
    ours = _git("show", ":2:package.json", cwd=repo)
    theirs = _git("show", ":3:package.json", cwd=repo)
    merged = landing.merge_hotspot_text("package.json", base, ours, theirs)
    assert merged is not None
    assert merged == landing.merge_hotspot_text("package.json", base, ours,
                                                theirs)  # deterministic
    data = json.loads(merged)
    assert data["version"] == "1.0.1"          # scalar conflict: base wins
    assert set(data["dependencies"]) == {"base", "left", "right"}  # union
    # non-hotspot files get no strategy
    assert landing.merge_hotspot_text("app.py", "{}", "{}", "{}") is None

    # the strategy concludes the real merge
    (repo / "package.json").write_text(merged)
    _git("add", "package.json", cwd=repo)
    _git("commit", "--no-edit", "-m", "merge with hotspot strategy", cwd=repo)
    assert _git("rev-parse", "refs/heads/feature", cwd=repo) != \
        _git("rev-parse", "HEAD", cwd=repo)
    assert _git("log", "--merges", "-1", "--format=%s", cwd=repo)


# ---------------------------------------------------------------------------
# #505 / #508 — the conflict-resolution brief carries both requirements
# ---------------------------------------------------------------------------

def test_conflict_tests_runnable_requirement_in_brief(db):
    wf = _source_workflow(db)
    brief = _resolution_brief(db, wf)
    assert prompts.CONFLICT_TESTS_RUNNABLE_REQUIREMENT in brief["objective"]
    assert "runnable and collected" in brief["acceptance"]
    # single source: the planning prompt hardens the same requirement in
    # its task-spec paragraph rather than a parallel block
    assert "runnable and collected" in prompts.PLAN_DEFAULT


def test_scalar_tiebreak_policy_in_conflict_brief(db):
    wf = _source_workflow(db)
    brief = _resolution_brief(db, wf)
    assert prompts.SCALAR_TIEBREAK_POLICY in brief["objective"]
    assert "base branch's value" in prompts.SCALAR_TIEBREAK_POLICY
    # the code-side strategy (#504) implements exactly this policy
    merged = json.loads(landing.merge_hotspot_text(
        "package.json", PKG_BASE, PKG_OURS, PKG_THEIRS))
    assert merged["version"] == "1.0.1"  # base side wins the scalar tie


# ---------------------------------------------------------------------------
# #507 — 'landed on main' as the completion criterion
# ---------------------------------------------------------------------------

def test_landed_on_main_criterion_gates_completion(repo):
    _git("checkout", "-b", "clams/wf/w1", cwd=repo)
    _commit_file(repo, "work.py", "work\n")
    criterion = landing.landed_on_main_criterion("clams/wf/w1", "main")
    assert criterion["run"] == \
        ["git merge-base --is-ancestor clams/wf/w1 main"]
    assert "landed" in criterion["acceptance"]
    # gate-passed on the side branch is NOT complete: not landed yet
    assert landing.is_landed(repo, "clams/wf/w1", "main") is False
    _git("checkout", "main", cwd=repo)
    _git("merge", "--no-edit", "clams/wf/w1", cwd=repo)
    assert landing.is_landed(repo, "clams/wf/w1", "main") is True


def test_landed_on_main_criterion_applies_only_to_change_producers():
    assert landing.produces_changes([{"commit_sha": "abc123"}]) is True
    assert landing.produces_changes([{"changed_files": ["a.py"]}]) is True
    assert landing.produces_changes([{"commit_sha": None,
                                      "changed_files": []}]) is False
    assert landing.produces_changes([]) is False


# ---------------------------------------------------------------------------
# #509 — runnable lockfile/script check when a conflict touches package.json
# ---------------------------------------------------------------------------

def _write_lock(root, deps):
    (root / "package.json").write_text(json.dumps(
        {"name": "app", "version": "1.0.0", "scripts": {"test": "pytest"},
         "dependencies": deps}, indent=2))
    (root / "package-lock.json").write_text(json.dumps(
        {"name": "app", "lockfileVersion": 3,
         "packages": {**{"": {"name": "app"}},
                      **{f"node_modules/{d}": {"version": "1.0.0"}
                         for d in deps}}}, indent=2))


def test_lockfile_check_passes_after_hotspot_resolution(repo):
    """The package.json conflict test: deterministic strategy result PLUS a
    passing lockfile/script check on the resolved manifest."""
    merged = landing.merge_hotspot_text("package.json", PKG_BASE, PKG_OURS,
                                        PKG_THEIRS)
    data = json.loads(merged)
    assert data["version"] == "1.0.1"
    assert set(data["dependencies"]) == {"base", "left", "right"}
    _write_lock(repo, data["dependencies"])
    assert landing.lockfile_script_check(repo) == []
    # the brief's runnable form agrees with the function
    proc = subprocess.run(landing.LOCKFILE_SCRIPT_CHECK_COMMAND, shell=True,
                          cwd=str(repo), capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    # a lockfile that does not cover a merged-in dependency fails both:
    # package.json still declares all three, the lockfile only knows base
    (repo / "package-lock.json").write_text(json.dumps(
        {"name": "app", "lockfileVersion": 3,
         "packages": {"": {"name": "app"},
                      "node_modules/base": {"version": "1.0.0"}}}, indent=2))
    problems = landing.lockfile_script_check(repo)
    assert any("left" in p for p in problems) and any("right" in p
                                                      for p in problems)
    proc = subprocess.run(landing.LOCKFILE_SCRIPT_CHECK_COMMAND, shell=True,
                          cwd=str(repo), capture_output=True, text=True)
    assert proc.returncode != 0


def test_lockfile_check_gate_added_when_conflict_touches_package_json(db):
    wf = _source_workflow(db)
    brief = _resolution_brief(db, wf, conflicted=["package.json", "a.py"])
    assert landing.LOCKFILE_SCRIPT_CHECK_COMMAND in brief["run"]
    # and only then
    plain = _resolution_brief(db, wf, conflicted=["a.py"])
    assert landing.LOCKFILE_SCRIPT_CHECK_COMMAND not in plain["run"]


# ---------------------------------------------------------------------------
# #510 — inherit the source workflow's gate commands into the resolution run
# ---------------------------------------------------------------------------

def test_inherit_source_gates_into_resolution_run(db):
    wf = _source_workflow(db, runs=["pytest tests/unit/test_gate.py",
                                     "ruff check ."])
    brief = _resolution_brief(db, wf)
    assert "pytest tests/unit/test_gate.py" in brief["run"]
    assert "ruff check ." in brief["run"]
    # the resolution's own structural gates stay first
    assert brief["run"][0].startswith("git merge-base --is-ancestor")
    # no duplicates even if a source command repeats
    assert len(brief["run"]) == len(set(brief["run"]))


# ---------------------------------------------------------------------------
# #511 — conflicted files + resolution summary in the postmortem
# ---------------------------------------------------------------------------

def test_conflict_postmortem_records_files_and_summary(db):
    src = _source_workflow(db)
    db.execute(
        "INSERT INTO events(scope, ref, level, message, data) VALUES "
        "('workflow', ?, 'error', 'merge failed', ?)",
        (src, json.dumps({"conflicted": ["docker-compose.yml", "App.tsx"],
                          "detail": "CONFLICT (content)"})))
    s = Settings(_env_file=None)
    res = review.enqueue_conflict_resolution(
        db, src, repo_workflows.get_workflow(db, src), s,
        conflicted=["docker-compose.yml", "App.tsx"], detail="boom")
    assert res
    task = repo_tasks.list_tasks(db, res)[0]
    db.execute("UPDATE tasks SET result_json=? WHERE task_id=?",
               (json.dumps({"summary": "resolved both hunks, kept both "
                                       "sides", "outcome": "success"}),
                task["task_id"]))
    db.commit()

    snap = build_snapshot(db, [res])
    rec = snap.evidence[ref_workflow(res)]
    ml = rec["merge_landing"]
    assert ml["source_workflow"] == src
    assert ml["conflicted_files"] == ["docker-compose.yml", "App.tsx"]
    assert "resolved both hunks" in ml["resolution_summary"]
    # a plain workflow carries no merge_landing key
    plain = build_snapshot(db, [src])
    assert "merge_landing" not in plain.evidence[ref_workflow(src)]


# ---------------------------------------------------------------------------
# #512 — per-file contention across in-flight workflows
# ---------------------------------------------------------------------------

def _running_workflow(db, name, writable):
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "github", name)
    repo_workflows.set_status(db, wf, "running")
    brief = {"objective": "o", "acceptance": "a", "run": ["true"],
             "writable": writable, "repo": "o/r", "base_ref": "main"}
    repo_tasks.create_task(db, wf, 1, f"t-{name}", "o", "a", brief)
    return wf


def test_file_contention_warning_for_overlapping_workflows(db):
    wf_a = _running_workflow(db, "a", ["src/clams/**"])
    wf_b = _running_workflow(db, "b", ["tests/**"])
    wf_c = _running_workflow(db, "c", ["src/clams/gate*.py"])

    overlap = landing.in_flight_glob_contention(
        db, ["src/clams/gate_retry.py"], exclude_workflow=wf_c)
    assert wf_a in overlap.get("src/clams/gate_retry.py", [])
    assert wf_b not in overlap.get("src/clams/gate_retry.py", [])

    hits = landing.warn_planner_contention(db, wf_c,
                                           ["src/clams/gate_retry.py"])
    assert wf_a in hits["src/clams/gate_retry.py"]
    msgs = [r["message"] for r in db.execute(
        "SELECT message FROM events WHERE scope='workflow' AND ref=?",
        (wf_c,))]
    assert any("contention" in m and wf_a in m for m in msgs)
    db.commit()

    # disjoint edits: no overlap, no warning event
    before = [r["message"] for r in db.execute(
        "SELECT message FROM events WHERE scope='workflow' AND ref=?",
        (wf_b,))]
    assert landing.warn_planner_contention(db, wf_b,
                                           ["tests/unit/test_x.py"]) == {}
    after = [r["message"] for r in db.execute(
        "SELECT message FROM events WHERE scope='workflow' AND ref=?",
        (wf_b,))]
    assert len(after) == len(before)


# ---------------------------------------------------------------------------
# #638 — planner-side ancestry pre-check before emitting a land task
# ---------------------------------------------------------------------------

def _needs_landing_wf(db):
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "github", "g",
                                        gh_issue_number=43)
    repo_workflows.set_status(db, wf, "needs_landing")
    return wf


def test_clone_ancestry_status_reads_shared_clone(tmp_path):
    """The planner-side pre-check runs against the executor's clone layout
    (work_root/<slug>/repo); a missing clone is unknown, never a block."""
    s = _settings(tmp_path)
    # no clone yet -> inconclusive, the caller must emit the normal contract
    assert landing.clone_ancestry_status(
        s, "o/r", "clams/integrate/wf1") == landing.BRANCH_UNKNOWN

    d = Path(s.work_root) / "o-r" / "repo"
    d.mkdir(parents=True)
    _git("init", "-b", "main", str(d))
    _git("config", "user.email", "t@t", cwd=d)
    _git("config", "user.name", "t", cwd=d)
    (d / "a.txt").write_text("a\n")
    _git("add", ".", cwd=d)
    _git("commit", "-m", "base", cwd=d)
    _git("checkout", "-b", "clams/integrate/wf1", cwd=d)
    (d / "b.txt").write_text("b\n")
    _git("add", ".", cwd=d)
    _git("commit", "-m", "work", cwd=d)
    _git("checkout", "main", cwd=d)
    assert landing.clone_ancestry_status(
        s, "o/r", "clams/integrate/wf1") == landing.BRANCH_READY
    _git("merge", "clams/integrate/wf1", cwd=d)
    assert landing.clone_ancestry_status(
        s, "o/r", "clams/integrate/wf1") == landing.BRANCH_ALREADY_LANDED


def test_landing_followup_is_verification_only_when_already_landed(db,
                                                                  monkeypatch):
    """An integration ref already an ancestor of base gets an explicit
    verification-only contract, not a merge that can only no-op."""
    from clams.planner import dispatch
    wf = _needs_landing_wf(db)
    monkeypatch.setattr(dispatch.landing, "clone_ancestry_status",
                        lambda *a, **k: landing.BRANCH_ALREADY_LANDED)
    plan = dispatch.landing_followup_plan(db, wf)
    objective = plan["tasks"][0]["objective"]
    assert "verification-only" in objective
    assert "merge-base --is-ancestor" in objective
    assert "git merge --no-edit" not in objective
    assert plan["landing"]["ancestry"] == "already_landed"
    # the task stays a landing follow-up so the machinery still converges
    assert plan["tasks"][0]["brief"]["task_kind"] == "landing_followup"


def test_landing_followup_is_merge_contract_when_unlanded(db, monkeypatch):
    from clams.planner import dispatch
    wf = _needs_landing_wf(db)
    monkeypatch.setattr(dispatch.landing, "clone_ancestry_status",
                        lambda *a, **k: landing.BRANCH_READY)
    plan = dispatch.landing_followup_plan(db, wf)
    objective = plan["tasks"][0]["objective"]
    assert "git merge --no-edit" in objective
    assert "verification-only" not in objective
    assert plan["landing"]["ancestry"] == "ready"


def test_plan_prompt_states_ancestry_precheck_rule():
    """#638 asked explicitly: the planner prompt text must carry the
    merge-base --is-ancestor pre-check rule."""
    assert "merge-base --is-ancestor" in prompts.PROMPTS["plan"].default
