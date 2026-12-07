"""#314: pre-dispatch duplicate/subsumed detection + supersede carry-forward.

Two halves, one goal — a planner that repeats or reorganises work must not
burn executors on it:

* ``clams.planner.dedup`` runs in ``dispatch_ready``: an exact-duplicate or
  subsumed task is dropped (or merged into the covering sibling) before it
  can be dispatched, while independent tasks dispatch untouched.
* ``clams.planner.reconcile`` owns the replan/supersede aftermath: a
  superseded task's eligible commits are carried forward to the superseding
  task, and live siblings whose prerequisite was superseded are stopped.
"""
from __future__ import annotations

import json

from clams.bus import InMemoryBus
from clams.config import Settings
from clams.db import repo_projects, repo_tasks, repo_workflows
from clams.planner import dedup
from clams.planner.dispatch import dispatch_ready
from clams.planner.reconcile import apply_replanned_plan

BROAD = "Add user authentication with login form validation to the app"
NARROW = "Add login form validation"
UNRELATED = "Update the deployment documentation for the release pipeline"


def _brief(objective, acceptance="done", writable=("src/**",), **over):
    b = {"objective": objective, "acceptance": acceptance,
         "run": ["pytest -q"], "writable": list(writable),
         "repo": "o/r", "base_ref": "main"}
    b.update(over)
    return b


def _wf(db):
    pid = repo_projects.upsert_project(db, "o/r")
    return repo_workflows.create_workflow(db, pid, "adhoc", "g")


def _task(db, wf, seq, title, brief, depends_on=()):
    return repo_tasks.create_task(db, wf, seq, title, brief["objective"],
                                  brief["acceptance"], brief,
                                  list(depends_on))


def _publishes(db):
    return db.execute("SELECT COUNT(*) AS n FROM outbox "
                      "WHERE kind='bus_publish'").fetchone()["n"]


def _events(db, tid):
    return [r["message"] for r in db.execute(
        "SELECT message FROM events WHERE scope='task' AND ref=?",
        (tid,)).fetchall()]


def _entry(title, depends_on=()):
    return {"title": title, "objective": f"obj {title}",
            "acceptance": f"acc {title}",
            "brief": {"objective": title, "run": ["echo x"],
                      "writable": ["*.py"], "repo": "o/r", "base_ref": "main"},
            "depends_on": list(depends_on), "max_attempts": 3}


def _id_of(db, wf, title):
    for r in repo_tasks.list_tasks(db, wf):
        if r["title"] == title:
            return r["task_id"]
    raise AssertionError(f"no task titled {title!r}")


# --- pre-dispatch dedup: an exact duplicate is not dispatched ----------------

def test_dedup_exact_duplicate_not_dispatched(db):
    """A ready task repeating a delivered sibling's work is dropped."""
    s = Settings(_env_file=None)
    wf = _wf(db)
    t1 = _task(db, wf, 1, "auth", _brief(BROAD, "login form rejects bad input"))
    db.execute("UPDATE tasks SET status='success' WHERE task_id=?", (t1,))
    t2 = _task(db, wf, 2, "auth again",
               _brief(BROAD, "login form rejects bad input"))

    assert dispatch_ready(db, InMemoryBus(), s) == []

    assert repo_tasks.get_task(db, t2)["status"] == "cancelled"
    assert "duplicate" in repo_tasks.get_task(db, t2)["error_log"]
    assert _publishes(db) == 0
    assert any("duplicate task dropped before dispatch" in e
               for e in _events(db, t2))
    assert repo_tasks.get_task(db, t1)["status"] == "success"


def test_dedup_short_generic_objectives_are_not_duplicates(db):
    """A one-word objective is a placeholder, not a promise: never deduped."""
    s = Settings(_env_file=None)
    wf = _wf(db)
    t1 = _task(db, wf, 1, "t1", _brief("o", "a"))
    db.execute("UPDATE tasks SET status='success' WHERE task_id=?", (t1,))
    t2 = _task(db, wf, 2, "t2", _brief("o", "a"))
    assert dispatch_ready(db, InMemoryBus(), s) == [t2]


def test_dedup_duplicate_with_live_dependent_is_kept(db):
    """A duplicate the ladder waits on is load-bearing: it stays dispatchable."""
    s = Settings(_env_file=None)
    wf = _wf(db)
    t0 = _task(db, wf, 1, "scaffold",
               _brief("Bootstrap the project scaffold", "scaffold builds"))
    db.execute("UPDATE tasks SET status='success' WHERE task_id=?", (t0,))
    t1 = _task(db, wf, 2, "auth", _brief(BROAD, "login form rejects bad input"),
               depends_on=[1])
    _task(db, wf, 3, "auth again",
          _brief(BROAD, "login form rejects bad input"), depends_on=[2])

    got = dispatch_ready(db, InMemoryBus(), s)
    assert got == [t1]
    assert repo_tasks.get_task(db, t1)["status"] == "dispatched"


# --- pre-dispatch dedup: a subsumed task is merged, not dispatched -----------

def test_dedup_subsumed_task_merged_not_dispatched(db):
    """The narrow task's acceptance folds into the covering sibling; the
    narrow task is cancelled and nothing is dispatched."""
    s = Settings(_env_file=None)
    wf = _wf(db)
    t1 = _task(db, wf, 1, "auth-broad",
               _brief(BROAD, "login form rejects bad input",
                      writable=("src/auth/**",)), depends_on=[9])
    t2 = _task(db, wf, 2, "auth-narrow",
               _brief(NARROW, "also validate the session cookie",
                      writable=("src/auth/**",)))

    assert dispatch_ready(db, InMemoryBus(), s) == []

    assert repo_tasks.get_task(db, t2)["status"] == "cancelled"
    assert "subsumed" in repo_tasks.get_task(db, t2)["error_log"]
    assert _publishes(db) == 0
    covering = json.loads(repo_tasks.get_task(db, t1)["brief_json"])
    assert "also validate the session cookie" in covering["acceptance"]
    assert "login form rejects bad input" in covering["acceptance"]
    assert any("subsumed task merged in" in e for e in _events(db, t1))
    assert any("subsumed task dropped before dispatch" in e
               for e in _events(db, t2))


def test_dedup_subsumed_by_delivered_task_is_dropped(db):
    """Sub-work of an already-successful task is dropped, not merged into a
    finished row."""
    s = Settings(_env_file=None)
    wf = _wf(db)
    t1 = _task(db, wf, 1, "auth-broad",
               _brief(BROAD, "login form rejects bad input",
                      writable=("src/auth/**",)))
    db.execute("UPDATE tasks SET status='success' WHERE task_id=?", (t1,))
    t2 = _task(db, wf, 2, "auth-narrow",
               _brief(NARROW, "also validate the session cookie",
                      writable=("src/auth/**",)))

    assert dispatch_ready(db, InMemoryBus(), s) == []
    assert repo_tasks.get_task(db, t2)["status"] == "cancelled"
    assert "delivered" in repo_tasks.get_task(db, t2)["error_log"]
    assert _publishes(db) == 0


# --- pre-dispatch dedup: independent tasks are unaffected --------------------

def test_dedup_independent_tasks_unaffected(db):
    s = Settings(_env_file=None)
    bus = InMemoryBus()
    wf = _wf(db)
    t1 = _task(db, wf, 1, "auth", _brief(BROAD, "login form rejects bad input"))
    t2 = _task(db, wf, 2, "docs", _brief(UNRELATED, "docs build cleanly"))

    assert dispatch_ready(db, bus, s) == [t1]
    repo_tasks.transition(db, t1, "running")
    repo_tasks.transition(db, t1, "success")
    assert dispatch_ready(db, bus, s) == [t2]
    assert repo_tasks.get_task(db, t2)["status"] == "dispatched"
    for tid in (t1, t2):
        assert repo_tasks.get_task(db, tid)["status"] != "cancelled"


# --- dedup unit-level predicates ----------------------------------------------

def test_dedup_is_duplicate_word_order_irrelevant():
    a = {"objective": "Fix login endpoint bug", "acceptance": "returns 401"}
    b = {"objective": "fix LOGIN endpoint bug!", "acceptance": "returns 401."}
    assert dedup.is_duplicate(a, b)
    assert not dedup.is_duplicate(a, {"objective": "Fix the logout endpoint bug",
                                      "acceptance": "returns 401"})


def test_dedup_is_subsumed_scope_rules():
    broad = {"objective": BROAD, "acceptance": "x", "writable": ["src/**"]}
    narrow = {"objective": NARROW, "acceptance": "y", "writable": ["src/auth/**"]}
    assert dedup.is_subsumed(narrow, broad)
    assert not dedup.is_subsumed(broad, narrow)
    # an unspecified writable scope is universal: it subsumes nothing
    assert not dedup.is_subsumed({"objective": NARROW, "acceptance": "y"},
                                 broad)
    # a wider writable scope is not inside the covering task
    wide = {"objective": NARROW, "acceptance": "y", "writable": ["**"]}
    assert not dedup.is_subsumed(wide, broad)


def test_dedup_merge_brief_unions_scope():
    covering = {"objective": BROAD, "acceptance": "login form rejects bad input",
                "writable": ["src/auth/**"], "run": ["pytest -q"],
                "acceptance_criteria": ["`validate()` returns False"]}
    candidate = {"objective": NARROW, "acceptance": "cookie is validated",
                 "writable": ["src/auth/**", "src/session/**"],
                 "run": ["pytest -q tests/test_auth.py"],
                 "acceptance_criteria": ["`validate()` returns False",
                                         "`cookie()` is httpOnly"]}
    merged = dedup.merge_brief(covering, candidate)
    assert "cookie is validated" in merged["acceptance"]
    assert "login form rejects bad input" in merged["acceptance"]
    assert merged["writable"] == ["src/auth/**", "src/session/**"]
    assert "pytest -q tests/test_auth.py" in merged["run"]
    assert "`cookie()` is httpOnly" in merged["acceptance_criteria"]
    # inputs are never mutated
    assert covering["writable"] == ["src/auth/**"]


# --- supersede: the superseding task inherits eligible commits ----------------

def test_supersede_carries_forward_eligible_commits(db):
    """A replan that renames a task carries the superseded predecessor's
    commit to the superseding task; the dependent keeps waiting on it."""
    wf = _wf(db)
    t1 = _task(db, wf, 1, "Fix the login endpoint", _brief("fix login"))
    t2 = _task(db, wf, 2, "Add logout endpoint", _brief("add logout"),
               depends_on=[1])
    _task(db, wf, 3, "Update the deployment docs", _brief("update docs"))
    db.execute("UPDATE tasks SET status='running', commit_sha='deadbeefcafe01' "
               "WHERE task_id=?", (t1,))

    out = apply_replanned_plan(db, wf, [
        _entry("Fix the login endpoint properly"),
        _entry("Add logout endpoint", [1]),
        _entry("Update the deployment docs"),
    ])

    assert repo_tasks.get_task(db, t1)["status"] == "cancelled"
    successor = _id_of(db, wf, "Fix the login endpoint properly")
    brief = json.loads(repo_tasks.get_task(db, successor)["brief_json"])
    assert brief["prior_commits"] == ["deadbeefcafe01"]
    assert [c["commit_sha"] for c in out["carried_forward"]] == \
        ["deadbeefcafe01"]
    assert any("carried forward commit deadbeefcafe" in e
               for e in _events(db, successor))
    # the dependent waits on the successor (same slot): not stale
    assert repo_tasks.get_task(db, t2)["status"] == "pending"


def test_supersede_no_carry_without_eligible_commit(db):
    """A superseded task that never produced a commit carries nothing; a
    delivered (success) predecessor's commit is already integrated."""
    wf = _wf(db)
    t1 = _task(db, wf, 1, "Fix the login endpoint", _brief("fix login"))
    db.execute("UPDATE tasks SET status='running' WHERE task_id=?", (t1,))

    out = apply_replanned_plan(db, wf, [_entry("Fix the login endpoint properly")])

    assert out["carried_forward"] == []
    successor = _id_of(db, wf, "Fix the login endpoint properly")
    brief = json.loads(repo_tasks.get_task(db, successor)["brief_json"])
    assert "prior_commits" not in brief


def test_supersede_success_predecessor_commit_is_not_carried(db):
    """Delivered work is not superseded work: its commit needs no carry."""
    wf = _wf(db)
    t1 = _task(db, wf, 1, "Fix the login endpoint", _brief("fix login"))
    db.execute("UPDATE tasks SET status='success', commit_sha='cafe01' "
               "WHERE task_id=?", (t1,))

    out = apply_replanned_plan(db, wf, [_entry("Fix the login endpoint properly")])

    assert out["carried_forward"] == []


# --- supersede: stale siblings of superseded work are stopped -----------------

def test_supersede_stops_stale_siblings(db):
    """When the prerequisite is dropped with no successor, live tasks waiting
    on it are stopped; independent tasks are untouched."""
    wf = _wf(db)
    t1 = _task(db, wf, 1, "Fix the login endpoint", _brief("fix login"))
    t2 = _task(db, wf, 2, "Add logout endpoint", _brief("add logout"),
               depends_on=[1])
    t3 = _task(db, wf, 3, "Update the deployment docs", _brief("update docs"))
    db.execute("UPDATE tasks SET status='running', commit_sha='aa11bb22' "
               "WHERE task_id=?", (t1,))

    out = apply_replanned_plan(db, wf, [
        _entry("Add logout endpoint", [1]),
        _entry("Update the deployment docs"),
    ])

    assert repo_tasks.get_task(db, t1)["status"] == "cancelled"
    assert out["stopped_siblings"] == [t2]
    assert repo_tasks.get_task(db, t2)["status"] == "cancelled"
    assert any("stopped: superseded dependency 'Fix the login endpoint'" in e
               for e in _events(db, t2))
    # independent work is unaffected
    assert repo_tasks.get_task(db, t3)["status"] == "pending"


def test_supersede_stops_stale_siblings_cascades(db):
    """A stopped sibling makes the tasks below it stale too."""
    wf = _wf(db)
    t1 = _task(db, wf, 1, "Fix the login endpoint", _brief("fix login"))
    t2 = _task(db, wf, 2, "Add logout endpoint", _brief("add logout"),
               depends_on=[1])
    t3 = _task(db, wf, 3, "Test the logout flow", _brief("test logout"),
               depends_on=[2])
    db.execute("UPDATE tasks SET status='running' WHERE task_id=?", (t1,))

    out = apply_replanned_plan(db, wf, [
        _entry("Add logout endpoint", [1]),
        _entry("Test the logout flow", [2]),
    ])

    assert sorted(out["stopped_siblings"]) == sorted([t2, t3])
    assert repo_tasks.get_task(db, t2)["status"] == "cancelled"
    assert repo_tasks.get_task(db, t3)["status"] == "cancelled"


def test_supersede_independent_replan_stops_nothing(db):
    """A replan that supersedes nothing leaves every live task alone."""
    wf = _wf(db)
    t1 = _task(db, wf, 1, "Fix the login endpoint", _brief("fix login"))
    t2 = _task(db, wf, 2, "Add logout endpoint", _brief("add logout"),
               depends_on=[1])

    out = apply_replanned_plan(db, wf, [
        _entry("Fix the login endpoint"),
        _entry("Add logout endpoint", [1]),
    ])

    assert out["stopped_siblings"] == [] and out["carried_forward"] == []
    assert repo_tasks.get_task(db, t1)["status"] == "pending"
    assert repo_tasks.get_task(db, t2)["status"] == "pending"


# --- supersede: the carry survives a chain of replans -------------------------

def test_supersede_carries_forward_inherited_commits_chain(db):
    """A superseded task hands on what it inherited, not just its own commit.

    Replan A into B, then B into C: C must see A's commit as well as B's, or
    every replan after the first silently drops the oldest work.
    """
    wf = _wf(db)
    t1 = _task(db, wf, 1, "Fix the login endpoint", _brief("fix login"))
    db.execute("UPDATE tasks SET status='running', commit_sha='aa11aa11' "
               "WHERE task_id=?", (t1,))
    apply_replanned_plan(db, wf, [_entry("Fix the login endpoint properly")])
    gen2 = _id_of(db, wf, "Fix the login endpoint properly")
    assert json.loads(repo_tasks.get_task(db, gen2)["brief_json"]
                      )["prior_commits"] == ["aa11aa11"]

    db.execute("UPDATE tasks SET status='running', commit_sha='bb22bb22' "
               "WHERE task_id=?", (gen2,))
    out = apply_replanned_plan(db, wf, [_entry("Fix the login endpoint right")])
    gen3 = _id_of(db, wf, "Fix the login endpoint right")

    brief = json.loads(repo_tasks.get_task(db, gen3)["brief_json"])
    assert brief["prior_commits"] == ["aa11aa11", "bb22bb22"]
    assert [c["commit_sha"] for c in out["carried_forward"]] == \
        ["aa11aa11", "bb22bb22"]
    assert [c["inherited"] for c in out["carried_forward"]] == [True, False]
    assert any("carried forward commit aa11aa11" in e for e in _events(db, gen3))


def test_supersede_carry_forward_does_not_duplicate_known_commits(db):
    """A commit already on the successor's brief is not carried twice."""
    wf = _wf(db)
    t1 = _task(db, wf, 1, "Fix the login endpoint", _brief("fix login"))
    db.execute("UPDATE tasks SET status='running', commit_sha='aa11aa11' "
               "WHERE task_id=?", (t1,))
    apply_replanned_plan(db, wf, [_entry("Fix the login endpoint properly")])
    gen2 = _id_of(db, wf, "Fix the login endpoint properly")
    db.execute("UPDATE tasks SET brief_json=? WHERE task_id=?",
               (json.dumps({**_brief("fix login properly"),
                            "prior_commits": ["aa11aa11"]}), gen2))
    db.execute("UPDATE tasks SET status='running' WHERE task_id=?", (gen2,))

    out = apply_replanned_plan(db, wf, [_entry("Fix the login endpoint right")])
    gen3 = _id_of(db, wf, "Fix the login endpoint right")

    assert [c["commit_sha"] for c in out["carried_forward"]] == ["aa11aa11"]
    brief = json.loads(repo_tasks.get_task(db, gen3)["brief_json"])
    assert brief["prior_commits"] == ["aa11aa11"]


# --- pre-dispatch dedup: a merged brief is the brief that gets gated ----------

def test_dedup_subsumed_merge_revalidates_covering_sibling(db):
    """Merging a subsumed task changes the covering sibling's brief, so the
    criteria gate must judge the merged brief — the one that would ship — and
    not the stale one read at the top of the dispatch pass."""
    s = Settings(_env_file=None)
    wf = _wf(db)
    # the narrow task opts into #313 with a generic criterion; the broad one
    # predates the contract, so it only becomes checkable once merged.
    t1 = _task(db, wf, 1, "auth-narrow",
               _brief(NARROW, "also validate the session cookie",
                      writable=("src/auth/**",),
                      acceptance_criteria=["works"]))
    t2 = _task(db, wf, 2, "auth-broad",
               _brief(BROAD, "login form rejects bad input",
                      writable=("src/auth/**",)))

    assert dispatch_ready(db, InMemoryBus(), s) == []

    assert repo_tasks.get_task(db, t1)["status"] == "cancelled"
    covering = json.loads(repo_tasks.get_task(db, t2)["brief_json"])
    assert covering["acceptance_criteria"] == ["works"]
    assert repo_tasks.get_task(db, t2)["status"] == "blocked"
    assert "language/stack" in (repo_tasks.get_task(db, t2)["error_log"] or "")
    assert _publishes(db) == 0


def test_dedup_subsumed_across_workflows_are_unaffected(db):
    """Dedup compares siblings inside one workflow; two workflows asking for
    the same work both run — cross-workflow duplication is not this gate's."""
    s = Settings(_env_file=None)
    wf_a, wf_b = _wf(db), _wf(db)
    ta = _task(db, wf_a, 1, "auth", _brief(BROAD, "login form rejects bad input"))
    tb = _task(db, wf_b, 1, "auth", _brief(BROAD, "login form rejects bad input"))

    assert sorted(dispatch_ready(db, InMemoryBus(), s)) == sorted([ta, tb])
    for tid in (ta, tb):
        assert repo_tasks.get_task(db, tid)["status"] == "dispatched"
