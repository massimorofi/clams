"""Merge-conflict handling: question on the issue, agent resolution workflow.

Live finding: #191/#209 finished but their automatic merge-to-base conflicted
with main (docker-compose.yml, App.tsx, add/add docs), so their work stranded
on the integration refs and 9 task branches littered origin. The conflict path
now (per CLAMS_MERGE_CONFLICT_POLICY) asks on the workflow's issue, and the
answer — `integrate --agent` — creates a pre-planned resolution workflow whose
agent performs the merge as gate-checked task work.
"""
from __future__ import annotations

import json

from clams import contracts
from clams.config import Settings
from clams.db import repo_outbox, repo_projects, repo_tasks, repo_workflows
from clams.planner.review import (
    _conflict_files,
    _recover_conflict,
    apply_event,
    enqueue_conflict_resolution,
)

# the real alert text from #209's failed merge (b0f00c40, 2026-12-02 12:32)
REAL_DETAIL = (
    "git merge --no-edit failed 1: Auto-merging docker-compose.yml\n"
    "CONFLICT (content): Merge conflict in docker-compose.yml\n"
    "Auto-merging docs/ui_redesign_v2_verification.md\n"
    "CONFLICT (add/add): Merge conflict in "
    "docs/ui_redesign_v2_verification.md\n"
    "Auto-merging frontend/e2e/smoke.spec.ts\n"
    "Auto-merging frontend/src/App.tsx\n"
    "CONFLICT (content): Merge conflict in frontend/src/App.tsx\n"
    "Auto-merging frontend/src/api.ts")


def _needs_landing_workflow(db, s):
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "github", "g",
                                        gh_issue_number=42)
    repo_workflows.set_status(db, wf, "running")
    brief = {"objective": "o", "acceptance": "a", "run": ["echo x"],
             "writable": ["*.py"], "repo": "o/r", "base_ref": "main"}
    repo_tasks.create_task(db, wf, 1, "t1", "o", "a", brief)
    repo_workflows.set_status(db, wf, "needs_landing")
    return wf


def _integrated_fail(db, s, wf, msg_id="mi", gh_enabled=False):
    m = contracts.WorkflowIntegrated(workflow_id=wf, base_ref="main",
                                     ok=False, detail=REAL_DETAIL)
    return apply_event(db, m, msg_id, s, gh_enabled=gh_enabled)


def test_conflict_files_parsed_from_real_git_output():
    assert _conflict_files(REAL_DETAIL) == [
        "docker-compose.yml", "docs/ui_redesign_v2_verification.md",
        "frontend/src/App.tsx"]
    assert _conflict_files("") == []
    assert _conflict_files("protected branch rejected the push") == []


def test_conflict_alerts_and_events_files(db):
    s = Settings(_env_file=None)
    wf = _needs_landing_workflow(db, s)
    assert _integrated_fail(db, s, wf) == "applied"
    msgs = [e["message"] for e in db.execute(
        "SELECT message FROM events WHERE scope='workflow' AND ref=?",
        (wf,)).fetchall()]
    assert any("docker-compose.yml" in m for m in msgs)
    # the alert still names both recovery paths
    from clams.db import repo_alerts
    assert "--agent" in repo_alerts.list_open(db)[0]["message"]


def test_question_policy_posts_gh_comment_only_when_gh_enabled(db):
    s = Settings(_env_file=None)  # policy default: question
    wf = _needs_landing_workflow(db, s)
    _integrated_fail(db, s, wf, gh_enabled=False)
    assert repo_outbox.claim_due(db) == []  # no GitHub -> no comment
    _integrated_fail(db, s, wf, msg_id="mi2", gh_enabled=True)
    due = repo_outbox.claim_due(db)
    kinds = [d["kind"] for d in due]
    assert "gh_comment" in kinds
    body = next(json.loads(d["payload"])["body"] for d in due
                if d["kind"] == "gh_comment")
    assert "--agent" in body and "docker-compose.yml" in body
    # and no resolution workflow was created behind the operator's back
    assert db.execute("SELECT COUNT(*) n FROM workflows").fetchone()["n"] == 1


def test_auto_policy_creates_resolution_workflow(db):
    s = Settings(_env_file=None, merge_conflict_policy="auto")
    wf = _needs_landing_workflow(db, s)
    _integrated_fail(db, s, wf)
    rows = db.execute(
        "SELECT workflow_id FROM workflows WHERE workflow_id != ?",
        (wf,)).fetchall()
    assert len(rows) == 1
    wf2 = rows[0]["workflow_id"]
    assert repo_workflows.get_workflow(db, wf2)["status"] == "running"
    tasks = repo_tasks.list_tasks(db, wf2)
    assert len(tasks) == 1
    brief = json.loads(tasks[0]["brief_json"])
    integ = contracts.integration_branch(wf)
    assert integ in " ".join(brief["run"])
    assert integ in brief["objective"]
    assert brief["writable"] == ["**"] and brief["base_ref"] == "main"
    # the task is promotable to ready with no dependencies
    repo_tasks.promote_ready(db)
    assert repo_tasks.get_task(db, tasks[0]["task_id"])["status"] == "ready"


def test_alert_policy_is_legacy_silence(db):
    s = Settings(_env_file=None, merge_conflict_policy="alert")
    wf = _needs_landing_workflow(db, s)
    _integrated_fail(db, s, wf, gh_enabled=True)
    assert db.execute("SELECT COUNT(*) n FROM workflows").fetchone()["n"] == 1
    assert [d["kind"] for d in repo_outbox.claim_due(db)] == []


def test_integrate_agent_command_creates_resolution(db):
    from clams.db import repo_commands
    from clams.planner.commands import drain_commands
    s = Settings(_env_file=None)
    wf = _needs_landing_workflow(db, s)
    cid = repo_commands.insert_command(db, "integrate", {"agent": True},
                                       "operator", target=wf)
    assert drain_commands(db) == 1
    row = repo_commands.get(db, cid)
    assert row["status"] == "applied", row["result"]
    result = json.loads(row["result"] or "{}")
    assert "resolution_workflow" in result
    assert repo_workflows.get_workflow(
        db, result["resolution_workflow"])["status"] == "running"


def test_plain_integrate_command_unchanged(db):
    from clams.db import repo_commands
    from clams.planner.commands import drain_commands
    s = Settings(_env_file=None)
    wf = _needs_landing_workflow(db, s)
    cid = repo_commands.insert_command(db, "integrate", {}, "operator",
                                       target=wf)
    assert drain_commands(db) == 1
    assert repo_commands.get(db, cid)["status"] == "applied"
    assert repo_workflows.get_workflow(db, wf)["status"] == "needs_landing"
    assert db.execute("SELECT COUNT(*) n FROM workflows").fetchone()["n"] == 1
    kinds = [d["kind"] for d in repo_outbox.claim_due(db)]
    assert "bus_publish" in kinds  # the WorkflowIntegrate request


def test_command_path_recovers_conflict_context(db):
    """`integrate --agent` carries no merge output; the resolution task must
    still get the conflicted files from the recorded failure — live finding:
    the #191 agent burned turns rediscovering conflicts it was never told."""
    s = Settings(_env_file=None)
    wf = _needs_landing_workflow(db, s)
    _integrated_fail(db, s, wf)  # records the event (with data) + the alert
    wf2 = enqueue_conflict_resolution(
        db, wf, repo_workflows.get_workflow(db, wf), s)
    obj = json.loads(repo_tasks.list_tasks(db, wf2)[0]["brief_json"])[
        "objective"]
    assert "docker-compose.yml" in obj
    assert "CONFLICT" in obj  # the merge output travelled with the file list


def test_recover_conflict_falls_back_to_alert_text(db):
    """Conflicts recorded before the event carried data are still recoverable
    by parsing the alert message (which embeds the raw git output)."""
    s = Settings(_env_file=None)
    wf = _needs_landing_workflow(db, s)
    from clams.db import repo_alerts
    repo_alerts.raise_alert(db, "workflow", "error",
                            f"workflow {wf}: could not merge into main: "
                            f"{REAL_DETAIL[:600]}")
    files, detail = _recover_conflict(db, wf)
    assert "frontend/src/App.tsx" in files
    assert "CONFLICT" in detail


def test_enqueue_stamps_deterministic_marker(db):
    """The resolution workflow's plan_json carries the marker + source so a
    replan can rebuild the brief without the LLM."""
    s = Settings(_env_file=None)
    wf = _needs_landing_workflow(db, s)
    _integrated_fail(db, s, wf)
    wf2 = enqueue_conflict_resolution(
        db, wf, repo_workflows.get_workflow(db, wf), s)
    plan = json.loads(repo_workflows.get_workflow(db, wf2)["plan_json"])
    assert plan["deterministic"] == "merge_conflict_resolution"
    assert plan["source_workflow"] == wf
    assert len(plan["tasks"]) == 1


class _NoLLM:
    def chat(self, *a, **k):
        raise AssertionError(
            "deterministic workflow must not reach the planning LLM")


def test_replan_of_resolution_workflow_skips_llm(db):
    """A failed resolution task replans to the SAME hand-built brief — the
    live finding was the LLM replan discarding it and minting an
    unsatisfiable gate (--is-ancestor ... refs/heads/main in a worktree)."""
    from clams.planner.plan import plan_workflow
    from clams.planner.review import review_workflow
    s = Settings(_env_file=None, merge_conflict_policy="auto")
    wf = _needs_landing_workflow(db, s)
    _integrated_fail(db, s, wf)
    wf2 = repo_workflows.list_by_status(db, "running")[0]["workflow_id"]
    # the resolution agent fails its task -> review replans
    db.execute("UPDATE tasks SET status='failed' WHERE workflow_id=?", (wf2,))
    review_workflow(db, wf2, s)
    assert repo_workflows.get_workflow(db, wf2)["status"] == "planning"

    assert plan_workflow(db, _NoLLM(), s, wf2, "o/r", "main") == "running"
    assert repo_workflows.get_workflow(db, wf2)["status"] == "running"
    task = repo_tasks.list_tasks(db, wf2)[0]
    assert task["status"] == "pending"      # revived for another attempt
    assert task["attempt"] == 0
    brief = json.loads(task["brief_json"])
    integ = contracts.integration_branch(wf)
    assert any(integ in c for c in brief["run"])
    assert "docker-compose.yml" in brief["objective"]  # evidence re-recovered
    # and the marker survives, so a second failure replans deterministically
    assert json.loads(
        repo_workflows.get_workflow(db, wf2)["plan_json"])["deterministic"]


def test_enqueue_conflict_resolution_needs_repo(db):
    s = Settings(_env_file=None)
    pid = repo_projects.upsert_project(db, "")  # project without a repo
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "g")
    repo_workflows.set_status(db, wf, "needs_landing")
    assert enqueue_conflict_resolution(db, wf, repo_workflows.get_workflow(
        db, wf), s) is None
