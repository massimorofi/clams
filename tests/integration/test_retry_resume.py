"""Retry work reuse: a retry resumes attempt 1's engine session and its prompt
carries the capsule's *Previous failure* section, and the retry workspace
policy keeps / resets the tree per attempt."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from clams import commands, contracts                       # noqa: E402
from clams.config import Settings                           # noqa: E402
from clams.db import repo_tasks, repo_workflows             # noqa: E402
from clams.planner.dispatch import build_dispatch_brief     # noqa: E402

SESSION = "11111111-2222-3333-4444-555555555555"
CHECKPOINT = "0" * 40
CAPSULE = ("## Workflow\nrepo o/r goal: do the thing\n\n"
           "## Previous failure\n- [failed] T1: gate `pytest -q` exit 1\n\n"
           "## Advisory (not authoritative)\nnone\n")


class Resp:
    def __init__(self, out: str) -> None:
        self.final_output = out
        self.usage: dict[str, int] = {}


class FakeClaudio:
    """Records every chat call so the session id the agent was sent is visible."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def session_exists(self, session_id: str) -> bool:
        return bool(session_id)

    def chat(self, message, session_id=None, approval_mode=None,
             workspace_dir=None, timeout=None) -> Resp:
        self.calls.append({"message": message, "session_id": session_id,
                           "approval_mode": approval_mode,
                           "workspace_dir": workspace_dir})
        return Resp("done the work")


def _settings(tmp_path) -> Settings:
    return Settings(_env_file=None, heartbeat_interval_s=1,
                    executor_alive_interval_s=0,
                    work_root=str(tmp_path / "work"),
                    claudio_workspace_root=str(tmp_path / "work"),
                    executor_capacity=1, db_path=str(tmp_path / "c.db"),
                    context_max_wire_bytes=6144)


def _task(conn, tmp_path, *, attempt=1):
    conn.execute("INSERT INTO projects(project_id, repo) VALUES(1,'o/r')")
    repo_workflows.create_workflow(conn, 1, "adhoc", "do the thing",
                                   workflow_id="wf-1")
    conn.execute(
        "UPDATE workflows SET session_ref=?, context_summary=?, "
        "workspace_path=?, checkpoint_sha=? WHERE workflow_id='wf-1'",
        (SESSION, CAPSULE, str(tmp_path / "wf-1"), CHECKPOINT))
    brief = {
        "schema_version": contracts.SCHEMA_VERSION, "objective": "do the thing",
        "acceptance": "a file exists", "run": ["pytest -q"],
        "writable": ["src/**"], "forbidden": [], "repo": "o/r",
        "base_ref": "main", "max_turns": 5}
    tid = repo_tasks.create_task(conn, "wf-1", 1, "T1", "do the thing",
                                 "a file exists", brief, depends_on=[],
                                 max_attempts=3)
    # claim_for_dispatch bumps attempt by one, so seed it one lower
    conn.execute("UPDATE tasks SET attempt=?, status='ready' WHERE task_id=?",
                 (attempt - 1, tid))
    conn.commit()
    return tid


def _dispatch(conn, settings, tid) -> dict:
    claimed = repo_tasks.claim_for_dispatch(conn, tid, settings.lease_dispatch_s)
    return build_dispatch_brief(conn, claimed, settings)


def test_retry_reuses_attempt1_session_and_carries_capsule_failure(db, tmp_path):
    settings = _settings(tmp_path)
    tid = _task(db, tmp_path, attempt=1)
    b1 = _dispatch(db, settings, tid)
    assert b1["session_ref"] == SESSION
    assert b1["workspace"] == str(tmp_path / "wf-1")
    assert b1["checkpoint_sha"] == CHECKPOINT
    assert b1["context_capsule"] == CAPSULE.strip()
    assert not (b1.get("prior_failure") or "").startswith("### Previous failure")

    # attempt 1 fails the gate; the planner requeues it (claim bumps to 2)
    db.execute("UPDATE tasks SET attempt=1, status='ready', lease_token=NULL"
               " WHERE task_id=?", (tid,))
    db.commit()
    b2 = _dispatch(db, settings, tid)

    fake = FakeClaudio()
    p1 = commands.build_task_prompt(db, contracts.Brief(**b1))
    fake.chat(p1, session_id=b1["session_ref"], approval_mode="off",
              workspace_dir=b1["workspace"], timeout=None)
    p2 = commands.build_task_prompt(db, contracts.Brief(**b2))
    fake.chat(p2, session_id=b2["session_ref"], approval_mode="off",
              workspace_dir=b2["workspace"], timeout=None)

    assert [c["session_id"] for c in fake.calls] == [SESSION, SESSION]
    assert "### Previous failure" in p2
    assert "gate `pytest -q` exit 1" in p2
    assert "### Previous failure" not in p1


def test_retry_failure_block_falls_back_to_gate_summary(db, tmp_path):
    # no capsule section yet -> the gate summary is used, never a bare blob
    block = commands.retry_failure_block("## Workflow\nnothing yet\n",
                                         "gate `pytest` exit 1")
    assert block.startswith("### Previous failure\n")
    assert "gate `pytest` exit 1" in block
    assert commands.retry_failure_block("", "") == ""


def test_retry_workspace_policy_matrix():
    keep = commands.retry_workspace_policy(
        attempt=2, retry_keep_dirty=True, has_uncommitted=True,
        checkpoint_sha=CHECKPOINT)
    assert keep.action == "keep" and keep.keep_uncommitted

    reset3 = commands.retry_workspace_policy(
        attempt=3, retry_keep_dirty=True, has_uncommitted=True,
        checkpoint_sha=CHECKPOINT)
    assert reset3.action == "reset" and reset3.base_ref == CHECKPOINT

    clean2 = commands.retry_workspace_policy(
        attempt=2, retry_keep_dirty=True, has_uncommitted=False,
        checkpoint_sha=CHECKPOINT)
    assert clean2.action == "reset"

    nodirty = commands.retry_workspace_policy(
        attempt=2, retry_keep_dirty=False, has_uncommitted=True,
        checkpoint_sha=CHECKPOINT)
    assert nodirty.action == "reset"

    first = commands.retry_workspace_policy(attempt=1, base_ref="main")
    assert first.action == "fresh" and first.base_ref == "main"


def _git(*args, cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True,
                          text=True, check=True).stdout


@pytest.mark.parametrize("attempt,expected", [(2, True), (3, False)])
def test_apply_retry_workspace_policy(db, tmp_path, attempt, expected):
    ws = tmp_path / "repo"
    ws.mkdir()
    _git("init", "-q", cwd=ws)
    _git("config", "user.email", "c@t.invalid", cwd=ws)
    _git("config", "user.name", "c", cwd=ws)
    (ws / "kept.py").write_text("kept\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-qm", "base", cwd=ws)
    sha = _git("rev-parse", "HEAD", cwd=ws).strip()
    (ws / "dirty.py").write_text("uncommitted\n")
    assert commands.has_uncommitted_work(ws)

    policy = commands.retry_workspace_policy(
        attempt=attempt, retry_keep_dirty=True, has_uncommitted=True,
        checkpoint_sha=sha)
    commands.apply_retry_workspace_policy(ws, policy)

    assert (ws / "kept.py").exists()
    assert (ws / "dirty.py").exists() is expected
    assert ws.exists()
