"""Manifest-aware merge-conflict resolution brief.

When package.json or package-lock.json is among the conflicted files, the
resolution brief must explicitly require a machine-verifiable verification of
the merged manifest — a runnable lockfile check (`npm ci --dry-run` or
`npm ls`) plus confirmation that the merged package.json scripts are runnable
— instead of manual eyeballing. With no manifest among the conflicts the
brief must be unchanged.
"""
from __future__ import annotations

import json

from clams.config import Settings
from clams.db import repo_projects, repo_tasks, repo_workflows
from clams.planner.review import (
    _manifest_conflict,
    _resolution_plan,
    enqueue_conflict_resolution,
)

#: the phrases the machine-check instruction must contain (per the brief spec:
#: a runnable lockfile check naming npm ci --dry-run / npm ls, and a
#: requirement to verify the merged scripts run)
LOCKFILE_CHECKS = ("npm ci --dry-run", "npm ls")


def _done_workflow(db):
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "g")
    repo_workflows.set_status(db, wf, "done")
    return wf


def _brief_for(db, conflicted):
    s = Settings(_env_file=None)
    wf = _done_workflow(db)
    built = _resolution_plan(db, wf, repo_workflows.get_workflow(db, wf), s,
                             conflicted=conflicted,
                             detail="CONFLICT (content): Merge conflict in x")
    assert built is not None
    return built[1]["tasks"][0]["brief"]


def _brief_text(brief) -> str:
    return brief["objective"] + "\n" + brief["acceptance"]


def _assert_machine_check_required(text: str) -> None:
    assert any(c in text for c in LOCKFILE_CHECKS), text
    assert "package.json scripts" in text and "runnable" in text, text
    assert "eyeballing" in text, text  # the manual-visual pass is excluded


def test_package_json_conflict_requires_machine_check(db):
    brief = _brief_for(db, ["package.json", "src/app.py"])
    _assert_machine_check_required(_brief_text(brief))


def test_package_lock_conflict_requires_machine_check(db):
    brief = _brief_for(db, ["package-lock.json"])
    _assert_machine_check_required(_brief_text(brief))


def test_nested_manifest_conflict_requires_machine_check(db):
    """A workspace manifest (frontend/package.json) counts like a root one."""
    assert _manifest_conflict(["frontend/package.json"])
    brief = _brief_for(db, ["frontend/package-lock.json", "docs/a.md"])
    _assert_machine_check_required(_brief_text(brief))


def test_no_manifest_conflict_brief_unchanged(db):
    """Without a manifest among the conflicts the brief carries no
    manifest-check instruction — the text is what it was before."""
    conflicted = ["docker-compose.yml", "frontend/src/App.tsx"]
    brief = _brief_for(db, conflicted)
    text = _brief_text(brief)
    for phrase in (*LOCKFILE_CHECKS, "Manifest conflict", "machine-verified",
                   "package.json"):
        assert phrase not in text, (phrase, text)
    # the pre-existing brief content is intact
    assert "docker-compose.yml" in text
    assert "no conflict markers remain" in brief["acceptance"]
    assert brief["writable"] == ["**"] and brief["base_ref"] == "main"


def test_enqueue_stores_manifest_check_in_task_brief(db):
    """End to end: the resolution workflow's persisted brief carries the
    mandate when the recorded conflict includes a manifest."""
    s = Settings(_env_file=None)
    wf = _done_workflow(db)
    wf2 = enqueue_conflict_resolution(db, wf, repo_workflows.get_workflow(
        db, wf), s, conflicted=["package.json"],
        detail="CONFLICT (content): Merge conflict in package.json")
    assert wf2 is not None
    brief = json.loads(repo_tasks.list_tasks(db, wf2)[0]["brief_json"])
    _assert_machine_check_required(_brief_text(brief))


def test_manifest_conflict_survives_recover_path(db):
    """The `integrate --agent` command path carries no file list; the brief
    must still get the manifest check from the recovered conflict evidence."""
    s = Settings(_env_file=None)
    wf = _done_workflow(db)
    from clams import contracts
    from clams.planner.review import apply_event
    m = contracts.WorkflowIntegrated(
        workflow_id=wf, base_ref="main", ok=False,
        detail="CONFLICT (content): Merge conflict in package.json\n"
               "CONFLICT (content): Merge conflict in package-lock.json")
    apply_event(db, m, "mi", s)  # policy 'question' records the event data
    wf2 = enqueue_conflict_resolution(
        db, wf, repo_workflows.get_workflow(db, wf), s)
    brief = json.loads(repo_tasks.list_tasks(db, wf2)[0]["brief_json"])
    _assert_machine_check_required(_brief_text(brief))
