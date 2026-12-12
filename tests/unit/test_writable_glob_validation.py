"""Pre-dispatch writable-glob validation (#435).

The writable globs a task declares must cover every deliverable its spec
requires — the files it must create or modify and the test file it is
required to produce. A deliverable outside every glob is rejected before
the task reaches an executor, with the offending deliverable named in the
error; a task whose globs cover its deliverables (or declares none)
dispatches unchanged.
"""
from __future__ import annotations

import json

from clams.bus import InMemoryBus
from clams.config import Settings
from clams.db import repo_outbox, repo_projects, repo_tasks, repo_workflows
from clams.planner import deliverable_scope
from clams.planner.dispatch import dispatch_ready


def _brief(**extra):
    brief = {"objective": "o", "acceptance": "a", "run": ["echo x"],
             "writable": ["src/**"], "repo": "o/r", "base_ref": "main"}
    brief.update(extra)
    return brief


def _task(db, brief):
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "g")
    return repo_tasks.create_task(db, wf, 1, "t1", "o", "a", brief)


# ---------------------------------------------------------------- gate unit


def test_covered_deliverables_validate():
    verdict = deliverable_scope.check_brief(
        _brief(writable=["src/**", "tests/**"],
               deliverables=["src/mod.py", "src/pkg/deep.py"],
               test_file="tests/unit/test_mod.py"))
    assert verdict.status == deliverable_scope.VALID
    assert verdict.uncovered == []


def test_uncovered_deliverable_is_rejected_and_named():
    verdict = deliverable_scope.check_brief(
        _brief(deliverables=["src/mod.py", "docs/guide.md"]))
    assert verdict.status == deliverable_scope.REJECTED
    assert verdict.uncovered == ["docs/guide.md"]
    # the error names the offending deliverable and the task's globs
    assert "docs/guide.md" in verdict.reason
    assert "src/**" in verdict.reason


def test_required_test_file_counts_as_deliverable():
    """#435: the test file the task must produce is a required deliverable
    even when the spec did not list it among ``deliverables``."""
    verdict = deliverable_scope.check_brief(
        _brief(deliverables=["src/mod.py"],
               test_file="tests/unit/test_mod.py"))
    assert verdict.status == deliverable_scope.REJECTED
    assert verdict.uncovered == ["tests/unit/test_mod.py"]
    assert "tests/unit/test_mod.py" in verdict.reason


def test_no_declared_deliverables_validates_nothing():
    verdict = deliverable_scope.check_brief(_brief())
    assert verdict.status == deliverable_scope.VALID
    assert verdict.uncovered == []
    assert verdict.reason == ""


def test_bare_string_deliverable_is_accepted():
    verdict = deliverable_scope.check_brief(_brief(deliverables="docs/x.md"))
    assert verdict.status == deliverable_scope.REJECTED
    assert verdict.uncovered == ["docs/x.md"]


# ------------------------------------------------------- dispatch integration


def test_dispatch_succeeds_when_globs_cover_deliverables(db):
    s = Settings(_env_file=None)
    bus = InMemoryBus()
    tid = _task(db, _brief(deliverables=["src/mod.py", "src/pkg/deep.py"],
                           writable=["src/**", "tests/**"],
                           test_file="tests/unit/test_mod.py"))
    assert dispatch_ready(db, bus, s) == [tid]
    assert repo_tasks.get_task(db, tid)["status"] == "dispatched"
    assert len(repo_outbox.claim_due(db)) == 1


def test_dispatch_rejected_when_deliverable_outside_globs(db):
    s = Settings(_env_file=None)
    bus = InMemoryBus()
    tid = _task(db, _brief(deliverables=["src/mod.py", "docs/guide.md"]))
    assert dispatch_ready(db, bus, s) == []
    row = repo_tasks.get_task(db, tid)
    assert row["status"] == "blocked"
    # the rejection error names the offending deliverable and the globs
    assert "docs/guide.md" in row["error_log"]
    assert "src/**" in row["error_log"]
    # nothing was handed to an executor
    assert repo_outbox.claim_due(db) == []


def test_dispatch_rejected_when_required_test_file_outside_globs(db):
    """#435 end-to-end: a task whose required test file falls outside every
    writable glob never reaches an executor."""
    s = Settings(_env_file=None)
    bus = InMemoryBus()
    tid = _task(db, _brief(deliverables=["src/mod.py"],
                           test_file="tests/unit/test_mod.py"))
    assert dispatch_ready(db, bus, s) == []
    row = repo_tasks.get_task(db, tid)
    assert row["status"] == "blocked"
    assert "tests/unit/test_mod.py" in row["error_log"]
    assert repo_outbox.claim_due(db) == []


def test_dispatch_without_declared_deliverables_unchanged(db):
    s = Settings(_env_file=None)
    bus = InMemoryBus()
    tid = _task(db, _brief())
    assert dispatch_ready(db, bus, s) == [tid]
    assert repo_tasks.get_task(db, tid)["status"] == "dispatched"
    rows = repo_outbox.claim_due(db)
    assert len(rows) == 1
    msg = json.loads(rows[0]["payload"])["msg"]
    assert msg["task_id"] == tid


def test_dispatch_message_carries_declared_deliverables(db):
    """The brief rides the dispatch intact: deliverables and the required
    test file survive the contract round-trip."""
    s = Settings(_env_file=None)
    bus = InMemoryBus()
    tid = _task(db, _brief(deliverables=["src/mod.py"],
                           writable=["src/**", "tests/**"],
                           test_file="tests/unit/test_mod.py"))
    assert dispatch_ready(db, bus, s) == [tid]
    row = repo_outbox.claim_due(db)[0]
    brief = json.loads(row["payload"])["msg"]["brief"]
    assert brief["deliverables"] == ["src/mod.py"]
    assert brief["test_file"] == "tests/unit/test_mod.py"
