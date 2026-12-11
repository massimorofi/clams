"""Unit tests for the terminated-workflow self-improvement analyzer.

Everything here runs with a stubbed Claudio client and an in-memory stand-in
for the improvements repository: no network, and no dependency on the
``improvement_proposals`` table existing in the migrated test database.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from clams.db import repo_projects, repo_tasks, repo_workflows
from clams.db.conn import immediate
from clams.improvements import analyzer
from clams.planner import review

# --------------------------------------------------------------- fixtures
POSTMORTEM_TEXT = """# Postmortem wf-1
- task t1 failed twice on a lease timeout while still making progress
- the plan proposed 8 tasks, above the 7-task cap
"""

FEEDBACK_TEXT = ("Claudio: the acceptance criteria were ambiguous about which "
                 "schema migration owned the new column.\n")

VALID_PROPOSALS = [
    {"target": "clams", "kind": "bugfix",
     "title": "Renew the lease while heartbeats show progress",
     "detail": "t1 died on a lease timeout although its session kept growing."},
    {"target": "claudio", "kind": "enhancement",
     "title": "Ask which migration owns a new column",
     "detail": "Feedback: acceptance criteria were ambiguous about the schema."},
]


class StubClient:
    """Stands in for ``ClaudioClient``; records the prompt, returns canned JSON."""

    def __init__(self, payload):
        self.payload = payload if isinstance(payload, str) else json.dumps(payload)
        self.calls: list[tuple[str, dict]] = []

    def chat(self, message, **kwargs):
        self.calls.append((message, kwargs))
        return SimpleNamespace(run_id="r1", session_id="s1",
                               final_output=self.payload, usage={})


class FakeStore:
    """In-memory stand-in for ``clams.db.repo_improvements``.

    Mirrors the repository surface the analyzer uses: ``insert_proposal`` (which
    returns ``None`` for a fingerprint it already holds) and ``list_proposals``.
    """

    def __init__(self):
        self.rows: list[dict] = []

    def insert_proposal(self, conn, title, kind, target, source, fingerprint,
                        *, workflow_id="", detail="", evidence=(), **extra):
        if any(r["fingerprint"] == fingerprint for r in self.rows):
            return None
        proposal_id = f"p{len(self.rows) + 1}"
        self.rows.append({"id": proposal_id, "workflow_id": workflow_id,
                          "source": source, "target": target, "kind": kind,
                          "title": title, "detail": detail,
                          "fingerprint": fingerprint})
        return proposal_id

    def list_proposals(self, conn, status=None, limit=200):
        return [dict(r) for r in self.rows]

    def titles(self):
        return [(r["target"], r["title"]) for r in self.rows]


@dataclass
class StubSettings:
    """The settings the analyzer and the review path actually read."""
    improvements_analysis_enabled: bool = True
    max_replans: int = 0
    claudio_planner_url: str = "http://claudio.invalid:1072"
    claudio_planner_token: str = "token"


@pytest.fixture()
def store(monkeypatch):
    """Route the analyzer at a FakeStore and forbid any real client."""
    fake = FakeStore()
    monkeypatch.setattr(analyzer, "store", fake)
    monkeypatch.setattr(analyzer, "postmortem_provider",
                        lambda conn, wf: POSTMORTEM_TEXT)
    monkeypatch.setattr(analyzer, "feedback_provider",
                        lambda conn, wf: FEEDBACK_TEXT)

    def _no_real_client(*args, **kwargs):
        raise AssertionError("the analyzer must not build a real Claudio client")

    monkeypatch.setattr("clams.claudio_client.ClaudioClient", _no_real_client)
    return fake


@pytest.fixture()
def workflow(db):
    """A running workflow with one task, ready to be driven to a terminal state."""
    project_id = repo_projects.upsert_project(db, "org/repo")
    workflow_id = repo_workflows.create_workflow(
        db, project_id, "adhoc", "ship the improvements analyzer",
        workflow_id="wf-1")
    repo_workflows.set_status(db, workflow_id, "running")
    task_id = repo_tasks.create_task(db, workflow_id, 0, "implement",
                                     "objective", "acceptance", {})
    for status in ("ready", "dispatched", "running", "success"):
        repo_tasks.transition(db, task_id, status)
    # the fix-verification gate reads run checks from the stored result to
    # let the workflow reach 'done' (see clams/fixgate.py)
    db.execute(
        "UPDATE tasks SET result_json=? WHERE task_id=?",
        (json.dumps({"outcome": "success", "evidence": {
            "passed": True,
            "checks": [{"check": "run", "cmd": "pytest", "exit": 0,
                        "output_tail": "1 passed"}]}}), task_id))
    return workflow_id


# --------------------------------------------------------------------- tests
def test_valid_proposals_are_stored_with_the_right_target_and_kind(store, db,
                                                                  workflow):
    """A fixture postmortem + feedback produce proposals stored with the right
    target/kind, through exactly one consolidated Claudio request."""
    client = StubClient(VALID_PROPOSALS)

    result = analyzer.analyze_workflow(db, workflow, StubSettings(), client=client)

    assert result.error == ""
    assert result.skipped_invalid == 0
    assert result.skipped_duplicate == 0
    assert len(client.calls) == 1, "exactly one consolidated analysis request"
    prompt, kwargs = client.calls[0]
    assert "ship the improvements analyzer" in prompt
    assert POSTMORTEM_TEXT.strip() in prompt
    assert FEEDBACK_TEXT.strip() in prompt
    assert kwargs.get("timeout") == analyzer.ANALYSIS_TIMEOUT_S

    assert len(store.rows) == 2
    assert [(r["target"], r["kind"]) for r in store.rows] == [
        ("clams", "bugfix"), ("claudio", "enhancement")]
    assert store.rows[0]["title"] == "Renew the lease while heartbeats show progress"
    assert store.rows[0]["workflow_id"] == "wf-1"
    assert store.rows[0]["source"] == analyzer.SOURCE
    assert store.rows[0]["detail"]
    assert result.created == ["p1", "p2"]


def test_malformed_entries_are_dropped_without_failing_the_run(store, db,
                                                              workflow):
    """Unknown target / empty title (and friends) are skipped, the good ones
    still land, and the run reports success."""
    mixed = VALID_PROPOSALS + [
        {"target": "kubernetes", "kind": "bugfix", "title": "Unknown target",
         "detail": "not a target we accept"},
        {"target": "clams", "kind": "bugfix", "title": "   ", "detail": "empty title"},
        {"target": "clams", "kind": "feature", "title": "Bad kind",
         "detail": "kind must be enhancement or bugfix"},
        {"target": "clams", "kind": "bugfix", "title": "No detail", "detail": ""},
        "not even an object",
    ]
    client = StubClient(mixed)

    result = analyzer.analyze_workflow(db, workflow, StubSettings(), client=client)

    assert result.error == ""
    assert result.skipped_invalid == 5
    assert store.titles() == [(p["target"], p["title"]) for p in VALID_PROPOSALS]
    assert result.created == ["p1", "p2"]


def test_unparsable_answer_is_not_a_failure(store, db, workflow):
    client = StubClient("I could not find any improvements to propose.")

    result = analyzer.analyze_workflow(db, workflow, StubSettings(), client=client)

    assert result.error == ""
    assert result.proposals == []
    assert store.rows == []


def test_proposal_already_stored_for_target_and_title_is_not_inserted_twice(
        store, db, workflow):
    client = StubClient(VALID_PROPOSALS)
    first = analyzer.analyze_workflow(db, workflow, StubSettings(), client=client)
    assert len(store.rows) == 2

    # same target+title again (different case/whitespace) -> nothing new
    dupe = [{"target": "CLAMS", "kind": "bugfix",
             "title": "  renew the lease while  heartbeats show progress ",
             "detail": "re-raised by a later workflow"},
            VALID_PROPOSALS[1]]
    second = analyzer.analyze_workflow(db, workflow, StubSettings(),
                                       client=StubClient(dupe))

    assert first.created and second.error == ""
    assert len(store.rows) == 2, "no second row for the same target+title"
    assert second.skipped_duplicate == 2
    assert second.created_ids == []


def test_flag_off_means_no_analysis_and_no_request(store, monkeypatch):
    monkeypatch.setattr(analyzer, "client_factory",
                        lambda settings: StubClient(VALID_PROPOSALS))

    assert analyzer.flag_enabled(StubSettings()) is True
    assert analyzer.flag_enabled(StubSettings(improvements_analysis_enabled=False)) is False
    assert analyzer.analyze_on_terminal(None, "wf-1",
                                        StubSettings(improvements_analysis_enabled=False)) is None
    assert store.rows == []


def _review_with_hooks(db, workflow, settings):
    """Review + the post-commit terminal hooks, the way the planner loop's
    callers run them: ``review_workflow`` returns the pending terminal
    status and ``review_side_effects`` runs the hooks outside any
    transaction."""
    term = review.review_workflow(db, workflow, settings)
    if term is not None:
        review.review_side_effects(db, workflow, settings, term)


def test_terminal_hooks_run_outside_any_write_transaction(db, store, workflow):
    """The terminal hooks' LLM round-trip must never run inside a write
    transaction.

    Live finding (Dec 2026): the planner's self-heal sweep wrapped
    ``review_workflow`` in ``BEGIN IMMEDIATE``, so the postmortem analysis
    held the SQLite write lock for the whole round-trip — minutes of
    "database is locked" for every other writer, including the improvements
    queue passes and the planner's own heartbeat. ``review_workflow`` now
    only reports the pending transition; ``review_side_effects`` runs the
    hooks after the caller's transaction commits. This pins the contract at
    the seam: the client sees no open transaction while it is called, and
    nothing is requested while one is.
    """
    seen = {}

    class WatchingClient(StubClient):
        def chat(self, message, **kwargs):
            seen["in_transaction"] = db.in_transaction
            return super().chat(message, **kwargs)

    client = WatchingClient(VALID_PROPOSALS)
    monkey_client = pytest.MonkeyPatch()
    monkey_client.setattr(analyzer, "client_factory", lambda s: client)
    try:
        with immediate(db):
            term = review.review_workflow(db, workflow, StubSettings())
            assert term == "done"
            assert client.calls == [], "no LLM call inside the transaction"
        assert db.in_transaction is False
        review.review_side_effects(db, workflow, StubSettings(), term)
    finally:
        monkey_client.undo()

    assert seen.get("in_transaction") is False
    assert len(store.rows) == 2, "the hooks still ran, just post-commit"


def test_terminal_workflow_creates_proposals_once_and_second_pass_creates_none(
        db, store, workflow):
    """Driving a workflow to a terminal state runs the analysis exactly once."""
    settings = StubSettings()
    client = StubClient(VALID_PROPOSALS)
    monkey_client = pytest.MonkeyPatch()
    monkey_client.setattr(analyzer, "client_factory", lambda s: client)
    try:
        assert repo_workflows.get_workflow(db, workflow)["status"] == "running"
        _review_with_hooks(db, workflow, settings)

        assert repo_workflows.get_workflow(db, workflow)["status"] == "done"
        assert len(store.rows) == 2
        assert len(client.calls) == 1

        # a second terminal pass (the review path runs repeatedly in a cycle)
        _review_with_hooks(db, workflow, settings)
        _review_with_hooks(db, workflow, settings)

        assert len(store.rows) == 2, "a second terminal pass creates no proposals"
        assert len(client.calls) == 1, "analysis is not re-requested"
    finally:
        monkey_client.undo()


def test_terminal_workflow_with_flag_off_creates_nothing(db, store, workflow):
    client = StubClient(VALID_PROPOSALS)
    monkey_client = pytest.MonkeyPatch()
    monkey_client.setattr(analyzer, "client_factory", lambda s: client)
    try:
        _review_with_hooks(db, workflow, StubSettings(improvements_analysis_enabled=False))
        assert repo_workflows.get_workflow(db, workflow)["status"] == "done"
        assert store.rows == []
        assert client.calls == []
    finally:
        monkey_client.undo()


def test_analysis_never_breaks_the_terminal_path(db, store, workflow):
    """An unreachable Claudio must not change the workflow's outcome."""
    class Exploding:
        def chat(self, message, **kwargs):
            raise RuntimeError("claudio unreachable")

    monkey_client = pytest.MonkeyPatch()
    monkey_client.setattr(analyzer, "client_factory", lambda s: Exploding())
    try:
        _review_with_hooks(db, workflow, StubSettings())
    finally:
        monkey_client.undo()

    assert repo_workflows.get_workflow(db, workflow)["status"] == "done"
    assert store.rows == []


# ---------------------------------------------------------- analysis timeout
def test_analysis_timeout_resolution(db):
    """The effective timeout is the editable setting when present — and a
    persisted settings_patch override wins over the boot-time object, which
    the API process never sees refreshed — falling back to the historical
    constant for anything unusable."""
    from clams.db.conn import set_runtime_state
    from clams.improvements.analyzer import ANALYSIS_TIMEOUT_S, analysis_timeout_s

    assert analysis_timeout_s() == ANALYSIS_TIMEOUT_S
    assert analysis_timeout_s(StubSettings()) == ANALYSIS_TIMEOUT_S
    assert analysis_timeout_s(
        SimpleNamespace(improvements_analysis_timeout_s=300)) == 300.0
    # garbage and non-positive values fall back rather than disable the bound
    assert analysis_timeout_s(
        SimpleNamespace(improvements_analysis_timeout_s="soon")) == ANALYSIS_TIMEOUT_S
    assert analysis_timeout_s(
        SimpleNamespace(improvements_analysis_timeout_s=0)) == ANALYSIS_TIMEOUT_S

    set_runtime_state(db, "settings_overrides",
                      json.dumps({"improvements_analysis_timeout_s": 450}))
    assert analysis_timeout_s(
        SimpleNamespace(improvements_analysis_timeout_s=300), db) == 450.0
    # a corrupt override blob must not wedge the resolver either
    set_runtime_state(db, "settings_overrides", "{not json")
    assert analysis_timeout_s(
        SimpleNamespace(improvements_analysis_timeout_s=300), db) == 300.0
