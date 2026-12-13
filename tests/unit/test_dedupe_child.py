"""dedupe-child: pre-dispatch child-goal dedupe (clams.planner.dedupe_child).

When a task is proposed for a child goal another task of the same workflow
already owns — same ``child_id`` and the same task kind (or, with no kind,
the same normalized objective) — the dispatcher must not run it twice. The
gate runs in ``dispatch_ready``:

  (a) proposal while an equivalent task for the same child is open -> the
      duplicate is closed and never dispatched in parallel with its original;
  (b) proposal after an equivalent task for the same child succeeded -> the
      new proposal is closed as superseded-already-done, not re-run (the
      #296 triple land tasks / #400 duplicate confirm tasks pattern, reusing
      the already-done terminal closure of the issue-level dedupe);
  (c) a genuinely different task for the same child (different kind) ->
      dispatched normally.

The three required cases are driven end-to-end through ``dispatch_ready``
with a real DB — the outbox ``bus_publish`` rows are the "dispatch call" the
assertions count. The gate command ``npm test -- dedupe-child`` runs
``pytest -k dedupe-child``; ``-k`` matches parametrize ids as keywords, so
the end-to-end cases carry the selector in their ids — a hyphenated test
*filename* is not an importable Python module name (#506) and pytest 9 skips
such files in directory scans.

The gate itself (signature rules, fail-open cases, first-wins slot rule) is
also exercised directly against ``dedupe_child.check_task``.
"""
from __future__ import annotations

import pytest

from clams.bus import InMemoryBus
from clams.config import Settings
from clams.db import repo_projects, repo_tasks, repo_workflows
from clams.planner import dedupe_child
from clams.planner.dispatch import dispatch_ready

LAND_A = "Land the widget change onto the main branch"
LAND_B = "Land widget change on main now"
LAND_SAME = "Land the widget change onto the main branch"
CONFIRM = "Confirm the landed widget change passes its checks"
GENERIC = "do it"


def _brief(objective, *, child=None, kind=None, acceptance="a", **over):
    b = {"objective": objective, "acceptance": acceptance,
         "run": ["pytest -q"], "writable": ["src/**"],
         "repo": "o/r", "base_ref": "main"}
    if child is not None:
        b["child_id"] = child
    if kind is not None:
        b["kind"] = kind
    b.update(over)
    return b


def _wf(db):
    pid = repo_projects.upsert_project(db, "o/r")
    return repo_workflows.create_workflow(db, pid, "adhoc", "g")


#: legal transition chains from a freshly created (pending) task
_CHAINS = {
    "pending": [],
    "ready": ["ready"],
    "dispatched": ["ready", "dispatched"],
    "running": ["ready", "dispatched", "running"],
    "success": ["ready", "dispatched", "running", "success"],
    "failed": ["ready", "dispatched", "failed"],
    "blocked": ["ready", "blocked"],
    "cancelled": ["ready", "cancelled"],
}


def _task(db, wf, seq, title, brief, status="ready"):
    """One task in ``wf``, driven to ``status`` through legal transitions."""
    tid = repo_tasks.create_task(db, wf, seq, title, brief["objective"],
                                 brief["acceptance"], brief)
    for dst in _CHAINS[status]:
        repo_tasks.transition(db, tid, dst)
    db.commit()
    return tid


def _publishes(db):
    return db.execute("SELECT COUNT(*) AS n FROM outbox "
                      "WHERE kind='bus_publish'").fetchone()["n"]


def _events(db, tid):
    return [r["message"] for r in db.execute(
        "SELECT message FROM events WHERE scope='task' AND ref=?",
        (tid,)).fetchall()]


# ------------------------- end-to-end through dispatch_ready (a/b/c)

@pytest.mark.parametrize(
    "case",
    ["open", "open-inflight", "succeeded", "different"],
    ids=["dedupe-child-a-open-equivalent-no-parallel-dispatch",
         "dedupe-child-a-open-inflight-equivalent-closed",
         "dedupe-child-b-succeeded-superseded-not-run",
         "dedupe-child-c-different-kind-dispatches"])
def test_dispatch_ready_child_dedupe(case, db):
    """(a) equivalent task open -> duplicate closed, no parallel dispatch;
    (b) equivalent task succeeded -> closed as superseded-already-done, not
    run; (c) different kind for the same child -> dispatched normally."""
    wf = _wf(db)
    if case == "open":
        orig = _task(db, wf, 1, "land-widget",
                     _brief(LAND_A, child="c1", kind="land"))
        cand = _task(db, wf, 2, "land-widget-again",
                     _brief(LAND_B, child="c1", kind="land"))
    elif case == "open-inflight":
        # the original is mid-flight: the duplicate must still be closed,
        # not left ready to be dispatched on a later pass
        orig = _task(db, wf, 1, "land-widget",
                     _brief(LAND_A, child="c1", kind="land"),
                     status="running")
        cand = _task(db, wf, 2, "land-widget-again",
                     _brief(LAND_B, child="c1", kind="land"))
    elif case == "succeeded":
        orig = _task(db, wf, 1, "land-widget",
                     _brief(LAND_A, child="c1", kind="land"),
                     status="success")
        cand = _task(db, wf, 2, "land-widget-again",
                     _brief(LAND_B, child="c1", kind="land"))
    else:  # different: same child, different kind -> not the same work
        orig = _task(db, wf, 1, "confirm-widget",
                     _brief(CONFIRM, child="c1", kind="confirm"),
                     status="success")
        cand = _task(db, wf, 2, "land-widget",
                     _brief(LAND_A, child="c1", kind="land"))

    dispatched = dispatch_ready(db, InMemoryBus(), Settings(_env_file=None))
    cand_row = repo_tasks.get_task(db, cand)

    if case == "open":
        # the original owns the slot and runs; the duplicate never does
        assert dispatched == [orig]
        assert repo_tasks.get_task(db, orig)["status"] == "dispatched"
        assert cand_row["status"] == "cancelled"
        assert "duplicate-open" in cand_row["error_log"]
        assert "c1" in cand_row["error_log"]
        # no parallel dispatch: exactly one dispatch message, the original's
        assert _publishes(db) == 1
        assert any("equivalent task for "
                   "the same child goal is already open" in e
                   for e in _events(db, cand))
    elif case == "open-inflight":
        assert dispatched == []
        assert cand_row["status"] == "cancelled"
        assert "duplicate-open" in cand_row["error_log"]
        assert _publishes(db) == 0
    elif case == "succeeded":
        assert dispatched == []
        assert cand_row["status"] == "cancelled"
        assert "superseded-already-done" in cand_row["error_log"]
        assert "land-widget" in cand_row["error_log"]  # names the delivered task
        # not run: no dispatch message was ever queued
        assert _publishes(db) == 0
        assert any("superseded-already-done" in e for e in _events(db, cand))
        # the succeeded original is untouched
        assert repo_tasks.get_task(db, orig)["status"] == "success"
    else:
        assert dispatched == [cand]
        assert cand_row["status"] == "dispatched"
        assert _publishes(db) == 1


def test_dispatch_ready_goal_signature_duplicate_closed(db):
    """With no declared kind, the objective token set is the signature: a
    same-child same-goal proposal is closed while the original is open.

    The acceptances differ in incomparable tokens so the #314 exact-duplicate
    and subsume rules stay silent — it is the child-goal gate that catches
    this pair.
    """
    wf = _wf(db)
    orig = _task(db, wf, 1, "land",
                 _brief(LAND_SAME, child="c9", acceptance="alpha"))
    cand = _task(db, wf, 2, "land-2",
                 _brief(LAND_SAME, child="c9", acceptance="beta"))

    assert dispatch_ready(db, InMemoryBus(),
                          Settings(_env_file=None)) == [orig]
    assert repo_tasks.get_task(db, cand)["status"] == "cancelled"
    assert "duplicate-open" in repo_tasks.get_task(db, cand)["error_log"]


def test_dispatch_ready_task_without_child_id_unaffected(db):
    """A brief with no child_id is not dedupable: dispatch proceeds."""
    wf = _wf(db)
    t1 = _task(db, wf, 1, "a", _brief(LAND_A))
    t2 = _task(db, wf, 2, "b", _brief(CONFIRM))

    assert dispatch_ready(db, InMemoryBus(),
                          Settings(_env_file=None)) == [t1]
    assert repo_tasks.get_task(db, t2)["status"] == "ready"


# ------------------------------------------------ gate: verdict logic

def _sibling_verdict(db, sib_status, sib_brief, cand_brief):
    wf = _wf(db)
    _task(db, wf, 1, "sib", sib_brief, status=sib_status)
    cand = _task(db, wf, 2, "cand", cand_brief)
    return dedupe_child.check_task(db, repo_tasks.get_task(db, cand))


def test_open_sibling_same_kind_is_duplicate(db):
    v = _sibling_verdict(db, "ready", _brief(LAND_A, child="c1", kind="land"),
                         _brief(LAND_B, child="c1", kind="land"))
    assert v.status == dedupe_child.DUPLICATE_OPEN
    assert "c1" in v.reason


def test_succeeded_sibling_same_kind_is_superseded(db):
    v = _sibling_verdict(db, "success",
                         _brief(LAND_A, child="c1", kind="land"),
                         _brief(LAND_B, child="c1", kind="land"))
    assert v.status == dedupe_child.SUPERSEDED
    assert "superseded-already-done" in v.reason


def test_kind_matching_is_case_insensitive(db):
    v = _sibling_verdict(db, "success",
                         _brief(LAND_A, child="c1", kind="Land"),
                         _brief(LAND_B, child="c1", kind="land"))
    assert v.status == dedupe_child.SUPERSEDED


def test_different_kind_same_child_is_valid(db):
    v = _sibling_verdict(db, "success",
                         _brief(CONFIRM, child="c1", kind="confirm"),
                         _brief(LAND_A, child="c1", kind="land"))
    assert v.status == dedupe_child.VALID


def test_same_kind_different_child_is_valid(db):
    v = _sibling_verdict(db, "success",
                         _brief(LAND_A, child="c1", kind="land"),
                         _brief(LAND_B, child="c2", kind="land"))
    assert v.status == dedupe_child.VALID


def test_no_child_id_is_valid(db):
    v = _sibling_verdict(db, "success", _brief(LAND_A, kind="land"),
                         _brief(LAND_B, kind="land"))
    assert v.status == dedupe_child.VALID


def test_goal_signature_used_when_no_kind(db):
    v = _sibling_verdict(db, "ready", _brief(LAND_SAME, child="c1"),
                         _brief(LAND_SAME, child="c1"))
    assert v.status == dedupe_child.DUPLICATE_OPEN


def test_generic_objective_without_kind_is_valid(db):
    """A kindless task whose objective is too generic to compare (#314's
    floor) is never called a duplicate."""
    v = _sibling_verdict(db, "ready", _brief(GENERIC, child="c1"),
                         _brief(GENERIC, child="c1"))
    assert v.status == dedupe_child.VALID


def test_kind_and_goal_signatures_do_not_cross(db):
    """One task declares a kind, the other only a goal: not compared."""
    v = _sibling_verdict(db, "ready", _brief(LAND_SAME, child="c1"),
                         _brief(LAND_SAME, child="c1", kind="land"))
    assert v.status == dedupe_child.VALID


@pytest.mark.parametrize("status", ["failed", "blocked", "cancelled"])
def test_undelivered_sibling_does_not_hold_the_slot(db, status):
    """Re-running work whose earlier attempt never landed is legitimate."""
    v = _sibling_verdict(db, status, _brief(LAND_A, child="c1", kind="land"),
                         _brief(LAND_B, child="c1", kind="land"))
    assert v.status == dedupe_child.VALID


def test_later_sibling_does_not_close_the_earlier_task(db):
    """First-wins: only *earlier* tasks hold the slot."""
    wf = _wf(db)
    cand = _task(db, wf, 1, "first", _brief(LAND_A, child="c1", kind="land"))
    _task(db, wf, 2, "second", _brief(LAND_B, child="c1", kind="land"))
    v = dedupe_child.check_task(db, repo_tasks.get_task(db, cand))
    assert v.status == dedupe_child.VALID


def test_malformed_brief_is_valid(db):
    wf = _wf(db)
    _task(db, wf, 1, "sib", _brief(LAND_A, child="c1", kind="land"))
    cand = _task(db, wf, 2, "cand", _brief(LAND_B, child="c1", kind="land"))
    db.execute("UPDATE tasks SET brief_json='{broken' WHERE task_id=?",
               (cand,))
    assert dedupe_child.check_task(
        db, repo_tasks.get_task(db, cand)).status == dedupe_child.VALID


def test_signature_helpers():
    assert dedupe_child.child_id_of({"child_id": " c1 "}) == "c1"
    assert dedupe_child.child_id_of({"child_id": "  "}) is None
    assert dedupe_child.child_id_of({}) is None
    assert dedupe_child.kind_of({"kind": "Land"}) == "land"
    assert dedupe_child.kind_of({}) is None
    assert dedupe_child.goal_signature(
        {"child_id": "c1", "kind": "land", "objective": "x"}) \
        == ("c1", "kind", "land")
    assert dedupe_child.goal_signature({"kind": "land", "objective": "x"}) is None
    assert dedupe_child.goal_signature(
        {"child_id": "c1", "objective": GENERIC}) is None
