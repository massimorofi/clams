"""Standalone unit tests for the analyst's transcript fallback evidence.

Stdlib-only: ``python3 tests/test_analyst_evidence_fallback.py`` runs with no
third-party packages. The analyzer is driven against an in-memory sqlite DB
holding the minimal tables it reads (``workflows``, ``tasks``), a stub Claudio
client that records the prompt, and an in-memory improvements store — no
network, no migrations, no pytest.

Covers:
  (a) an empty postmortem AND empty feedback produce a non-empty evidence
      bundle with task-results, tool-activity and diff-summary sections, and
      that bundle reaches the analyst prompt;
  (b) present postmortem or feedback evidence takes precedence — the prompt
      carries it and no fallback section is injected.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from clams.improvements import analyzer  # noqa: E402

WF = "wf-fallback"

WORKFLOWS_SCHEMA = """
CREATE TABLE workflows (
    workflow_id TEXT PRIMARY KEY,
    goal TEXT DEFAULT '',
    status TEXT DEFAULT ''
)
"""

TASKS_SCHEMA = """
CREATE TABLE tasks (
    task_id TEXT PRIMARY KEY,
    workflow_id TEXT,
    sequence_index INTEGER DEFAULT 0,
    title TEXT DEFAULT '',
    status TEXT DEFAULT 'pending',
    attempt INTEGER DEFAULT 0,
    max_attempts INTEGER DEFAULT 3,
    error_log TEXT DEFAULT '',
    result_json TEXT DEFAULT '{}',
    commit_sha TEXT DEFAULT '',
    branch TEXT DEFAULT '',
    brief_json TEXT DEFAULT '{}',
    updated_at TEXT DEFAULT ''
)
"""

SUCCESS_RESULT = {
    "outcome": "success",
    "commit_sha": "abc1234",
    "branch": "clams/wf-fallback/t1",
    "evidence": {
        "passed": True,
        "checks": [
            {"check": "run", "cmd": "python3 -m pytest -q", "exit": 0,
             "ok": True, "output_tail": "5 passed in 1.2s"},
            {"check": "commits", "count": 1, "ok": True},
        ],
        "changed_files": ["src/clams/demo.py", "tests/test_demo.py"],
    },
    "log_tail": "all good",
}

FAILED_RESULT = {
    "outcome": "failed",
    "evidence": {
        "passed": False,
        "checks": [
            {"check": "run", "cmd": "make lint", "exit": 2, "ok": False,
             "output_tail": "src/clams/demo.py:1:1: E501 line too long"},
        ],
        "changed_files": [],
    },
    "log_tail": "lint failed",
}


def make_db() -> sqlite3.Connection:
    """In-memory DB with one successful and one failed task for WF."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(WORKFLOWS_SCHEMA)
    conn.execute(TASKS_SCHEMA)
    conn.execute(
        "INSERT INTO workflows(workflow_id, goal, status) VALUES (?, ?, ?)",
        (WF, "ship the demo change", "done"))
    conn.execute(
        "INSERT INTO tasks(task_id, workflow_id, sequence_index, title, "
        "status, attempt, error_log, result_json, commit_sha, branch) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("t1", WF, 0, "implement the demo change", "success", 1, "",
         json.dumps(SUCCESS_RESULT), "abc1234", "clams/wf-fallback/t1"))
    conn.execute(
        "INSERT INTO tasks(task_id, workflow_id, sequence_index, title, "
        "status, attempt, error_log, result_json, commit_sha, branch) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("t2", WF, 1, "lint and verify", "failed", 3,
         "make lint exited 2", json.dumps(FAILED_RESULT), "", ""))
    conn.commit()
    return conn


class StubClient:
    """Stands in for ``ClaudioClient``; records the prompt, returns '[]'."""

    def __init__(self):
        self.prompts: list[str] = []

    def chat(self, message, **kwargs):
        self.prompts.append(message)
        return SimpleNamespace(run_id="r1", session_id="s1",
                               final_output="[]", usage={})


class FakeStore:
    """In-memory stand-in for the improvements repository."""

    def __init__(self):
        self.rows: list[dict] = []

    def insert_proposal(self, conn, title, kind, target, source, fingerprint,
                        *, workflow_id="", detail="", evidence=(), **extra):
        self.rows.append({"id": f"p{len(self.rows) + 1}", "title": title,
                          "workflow_id": workflow_id})
        return self.rows[-1]["id"]

    def list_proposals(self, conn, status=None, limit=200):
        return [dict(r) for r in self.rows]


class FallbackBundleTests(unittest.TestCase):
    """(a) The bundle itself: non-empty, with all three sections filled."""

    def setUp(self):
        self.conn = make_db()
        self.addCleanup(self.conn.close)

    def test_bundle_is_non_empty_with_all_three_sections(self):
        bundle = analyzer.build_transcript_evidence(self.conn, WF)
        self.assertTrue(bundle)
        for section in analyzer.TRANSCRIPT_SECTIONS:
            self.assertIn(section, bundle)
        self.assertEqual(
            set(analyzer.TRANSCRIPT_SECTIONS),
            {"task-results", "tool-activity", "diff-summary"})

        titles = {t["title"] for t in bundle["task-results"]}
        self.assertIn("implement the demo change", titles)
        self.assertIn("lint and verify", titles)
        statuses = {t["title"]: t["status"] for t in bundle["task-results"]}
        self.assertEqual(statuses["implement the demo change"], "success")
        self.assertEqual(statuses["lint and verify"], "failed")
        outcomes = {t["title"]: t["outcome"] for t in bundle["task-results"]}
        self.assertEqual(outcomes["implement the demo change"], "success")

        cmds = {a["cmd"] for a in bundle["tool-activity"]}
        self.assertIn("python3 -m pytest -q", cmds)
        self.assertIn("make lint", cmds)
        lint = next(a for a in bundle["tool-activity"] if a["cmd"] == "make lint")
        self.assertEqual(lint["exit"], 2)
        self.assertFalse(lint["ok"])

        diff = bundle["diff-summary"]
        self.assertIn("src/clams/demo.py", diff["changed_files"])
        self.assertIn("tests/test_demo.py", diff["changed_files"])
        self.assertEqual(diff["file_count"], 2)
        self.assertIn("abc1234", diff["commits"])
        self.assertTrue(diff["diffstat"])

    def test_rendered_bundle_mentions_every_section(self):
        bundle = analyzer.build_transcript_evidence(self.conn, WF)
        rendered = analyzer.render_transcript_evidence(bundle)
        self.assertTrue(rendered.strip())
        for marker in ("task-results", "tool-activity", "diff-summary"):
            self.assertIn(marker, rendered)
        self.assertIn("implement the demo change", rendered)
        self.assertIn("python3 -m pytest -q", rendered)
        self.assertIn("src/clams/demo.py", rendered)

    def test_missing_workflow_yields_empty_sections_not_an_error(self):
        bundle = analyzer.build_transcript_evidence(self.conn, "wf-unknown")
        self.assertEqual(bundle["task-results"], [])
        self.assertEqual(bundle["tool-activity"], [])
        self.assertEqual(bundle["diff-summary"]["changed_files"], [])


class PromptPrecedenceTests(unittest.TestCase):
    """(a)+(b) The wiring: fallback only when both evidence sources are empty."""

    def setUp(self):
        self.conn = make_db()
        self.addCleanup(self.conn.close)
        self.saved = (analyzer.postmortem_provider, analyzer.feedback_provider,
                      analyzer.postmortem_generator)
        self.client = StubClient()
        self.store = FakeStore()
        # The workflow below is 'done', so the merged analyzer first tries the
        # records-derived postmortem (clams.improvements.postmortem); stub it
        # to "nothing reportable" so these tests exercise the transcript
        # fallback exactly as designed for a record-less/completed workflow.
        analyzer.postmortem_generator = lambda conn, wf: ""

        def _restore():
            (analyzer.postmortem_provider,
             analyzer.feedback_provider,
             analyzer.postmortem_generator) = self.saved
        self.addCleanup(_restore)

    def _analyze(self, postmortem: str, feedback: str):
        analyzer.postmortem_provider = lambda conn, wf: postmortem
        analyzer.feedback_provider = lambda conn, wf: feedback
        result = analyzer.analyze_workflow(
            self.conn, WF, None, client=self.client, store=self.store)
        self.assertEqual(result.error, "")
        self.assertEqual(len(self.client.prompts), 1)
        return self.client.prompts[0]

    def test_empty_postmortem_and_feedback_inject_the_fallback(self):
        prompt = self._analyze("", "")
        self.assertIn("## Execution evidence (workflow transcript)", prompt)
        # task-level results
        self.assertIn("implement the demo change", prompt)
        self.assertIn("lint and verify", prompt)
        # tool activity
        self.assertIn("python3 -m pytest -q", prompt)
        self.assertIn("make lint", prompt)
        # diff summary
        self.assertIn("src/clams/demo.py", prompt)
        self.assertIn("diffstat", prompt)
        # the empty-source placeholders are untouched
        self.assertIn("(no postmortem available)", prompt)
        self.assertIn("(no feedback available)", prompt)

    def test_postmortem_evidence_takes_precedence(self):
        prompt = self._analyze("PM-TEXT: the lease was too short", "")
        self.assertIn("PM-TEXT: the lease was too short", prompt)
        self.assertNotIn("## Execution evidence (workflow transcript)", prompt)
        self.assertNotIn("python3 -m pytest -q", prompt)

    def test_feedback_evidence_takes_precedence(self):
        prompt = self._analyze("", "FB-TEXT: acceptance was ambiguous")
        self.assertIn("FB-TEXT: acceptance was ambiguous", prompt)
        self.assertNotIn("## Execution evidence (workflow transcript)", prompt)
        self.assertNotIn("make lint", prompt)

    def test_whitespace_only_evidence_still_triggers_the_fallback(self):
        prompt = self._analyze("   \n ", "")
        self.assertIn("## Execution evidence (workflow transcript)", prompt)


if __name__ == "__main__":
    unittest.main()