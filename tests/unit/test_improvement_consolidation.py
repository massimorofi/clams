"""Semantic (planner-driven) consolidation of the improvements queue.

The deterministic pass groups rows by lexical similarity; proposals that
describe one coherent change in different words score around 0.2 against
each other and never group. ``consolidate_queue`` asks the planner agent to
group them by meaning and applies the grouping through the same auditable
lineage writes — with hard validation: only member ids are taken from the
reply, absorbed rows leave the pending listing, and anything the planner
cannot be honoured for becomes a warning, never a silent drop.
"""
from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

from clams import prompts
from clams.db import repo_improvements as repo
from clams.improvements.compaction import compact_queue
from clams.improvements.consolidate import consolidate_queue


class StubLLM:
    """The scripted-reply double the planner tests use, chat-only."""

    def __init__(self, payload):
        self.payload = payload
        self.calls: list[str] = []

    def chat(self, message, **kwargs):
        self.calls.append(message)
        return SimpleNamespace(run_id="r", session_id="s",
                               final_output=self.payload, usage={})


def _queue(conn: sqlite3.Connection, title: str, detail: str,
           target: str = "clams") -> int:
    pid = repo.insert_proposal(
        conn, title, "enhancement", target,
        source="workflow-postmortem", fingerprint=f"cons-{title[:24]}",
        detail=detail)
    assert pid is not None, f"proposal {title[:24]!r} was not queued"
    return int(pid)


# Three proposals for one coherent change — make the recorded executor
# learnings usable — worded far apart: the deterministic pass scores them
# around 0.2 and leaves them separate; the semantic pass must group them.
LEARNING_A = (
    "Expose recorded executor learnings through a query interface for "
    "orchestrator retrieval",
    "The postmortem loop records executor learnings but nothing can read "
    "them back; add a query interface so the orchestrator can retrieve "
    "them per task.")
LEARNING_B = (
    "Tag learnings with applicability contexts for task-aware retrieval",
    "Recorded learnings carry no context tags, so retrieval cannot tell "
    "which task a learning applies to; tag each learning with its "
    "applicability context.")
LEARNING_C = (
    "Inject recorded executor learnings into task prompts when the task "
    "patches existing code",
    "Tasks that patch existing code never see the learnings recorded for "
    "that area; inject the relevant learnings into the task prompt.")
# A different change in the same target, and a different repository: the
# semantic pass must leave both alone (the claudio row because grouping
# never crosses targets).
ALONE = ("Add a metrics dashboard for workflow latency",
         "Workflow latency is invisible; add a dashboard showing per-stage "
         "durations.")
CLAUDIO = ("Mirror the learning store into Claudio's memory",
           "Claudio agents should read the same learning store the Clams "
           "postmortem loop writes; mirror it into Claudio memory.",
           "claudio")


# ------------------------------------------------------------------ grouping
def test_semantic_group_applies_lineage(db):
    """The acceptance criteria: the planner groups three differently-worded
    proposals for one change; the oldest becomes the successor with the
    merged lineage, the absorbed bodies fold under ``Merged from`` markers,
    and nothing else moves — not the unrelated clams row, not the claudio
    row, not any status."""
    a = _queue(db, *LEARNING_A)
    b = _queue(db, *LEARNING_B)
    c = _queue(db, *LEARNING_C)
    alone = _queue(db, *ALONE)
    claudio = _queue(db, CLAUDIO[0], CLAUDIO[1], target=CLAUDIO[2])
    llm = StubLLM(json.dumps(
        {"groups": [{"member_ids": [b, a, c], "why": "one coherent change"}]}))

    result = consolidate_queue(db, client=llm)

    assert result.error == "" and result.warnings == []
    assert result.scanned == 5 and result.candidates == 5
    assert result.applied[0].successor_id == a
    assert result.absorbed == 2

    successor = repo.get_proposal(db, a)
    assert successor["source_ids"] == [str(a), str(b), str(c)]
    assert successor["superseded_by"] == ""
    assert "Merged from" in successor["detail"]
    for pid in (b, c):
        absorbed = repo.get_proposal(db, pid)
        assert absorbed["superseded_by"] == str(a)
        assert absorbed["status"] == repo.STATUS_PENDING
    for row in (repo.get_proposal(db, alone), repo.get_proposal(db, claudio)):
        assert row["superseded_by"] == ""
        assert row["source_ids"] == []

    # the prompt carried every candidate's id, target and title
    sent = llm.calls[0]
    for token in (f"id: {a}", f"id: {b}", f"id: {c}", f"id: {alone}",
                  f"id: {claudio}", "target: claudio", "query interface",
                  "applicability contexts"):
        assert token in sent


def test_absorbed_rows_leave_the_pending_listing(db):
    """The compaction is visible where the operator looks: the status-filtered
    listing hides absorbed rows, the unfiltered audit view still shows them."""
    a = _queue(db, *LEARNING_A)
    b = _queue(db, *LEARNING_B)
    llm = StubLLM(json.dumps({"groups": [{"member_ids": [a, b]}]}))
    consolidate_queue(db, client=llm)

    pending = repo.list_proposals(db, repo.STATUS_PENDING)
    assert {p["id"] for p in pending} == {a}
    every = repo.list_proposals(db, None)
    assert {p["id"] for p in every} == {a, b}


def test_file_improvements_skips_absorbed_rows(db):
    """An absorbed proposal must not file a second issue: the successor
    carries the merged lineage and files once."""
    from clams.planner.improvements_command import file_improvements

    a = _queue(db, *LEARNING_A)
    b = _queue(db, *LEARNING_B)
    repo.mark_accepted(db, [a, b])
    llm = StubLLM(json.dumps({"groups": [{"member_ids": [a, b]}]}))
    consolidate_queue(db, client=llm)

    result = file_improvements(db, {}, "operator")
    assert result["queued_ids"] == [a]


# ------------------------------------------------------------------ validation
def test_hallucinated_id_drops_the_group(db):
    a = _queue(db, *LEARNING_A)
    _queue(db, *LEARNING_B)
    llm = StubLLM(json.dumps({"groups": [{"member_ids": [a, 99999]}]}))

    result = consolidate_queue(db, client=llm)

    assert result.applied == []
    assert any("99999" in w for w in result.warnings)
    assert repo.get_proposal(db, a)["superseded_by"] == ""


def test_cross_target_group_is_dropped(db):
    """Different repositories are different work: a group that mixes targets
    never applies, however plausible it reads."""
    a = _queue(db, *LEARNING_A)
    claudio = _queue(db, CLAUDIO[0], CLAUDIO[1], target=CLAUDIO[2])
    llm = StubLLM(json.dumps({"groups": [{"member_ids": [a, claudio]}]}))

    result = consolidate_queue(db, client=llm)

    assert result.applied == []
    assert any("mixes targets" in w for w in result.warnings)
    assert repo.get_proposal(db, a)["superseded_by"] == ""


def test_reused_id_drops_the_later_group(db):
    a = _queue(db, *LEARNING_A)
    b = _queue(db, *LEARNING_B)
    c = _queue(db, *LEARNING_C)
    llm = StubLLM(json.dumps(
        {"groups": [{"member_ids": [a, b]}, {"member_ids": [b, c]}]}))

    result = consolidate_queue(db, client=llm)

    assert len(result.applied) == 1
    assert repo.get_proposal(db, b)["superseded_by"] == str(a)
    assert repo.get_proposal(db, c)["superseded_by"] == ""
    assert any("already claimed" in w for w in result.warnings)


def test_singleton_group_is_dropped(db):
    a = _queue(db, *LEARNING_A)
    _queue(db, *LEARNING_B)  # a second candidate so the LLM is actually called
    llm = StubLLM(json.dumps({"groups": [{"member_ids": [a]}]}))

    result = consolidate_queue(db, client=llm)

    assert result.applied == []
    assert any("fewer than two" in w for w in result.warnings)
    assert repo.get_proposal(db, a)["superseded_by"] == ""


def test_string_ids_are_accepted(db):
    """A model that answers with stringified ids still consolidates."""
    a = _queue(db, *LEARNING_A)
    b = _queue(db, *LEARNING_B)
    llm = StubLLM(json.dumps({"groups": [{"member_ids": [str(a), str(b)]}]}))

    result = consolidate_queue(db, client=llm)

    assert result.applied and result.absorbed == 1
    assert repo.get_proposal(db, b)["superseded_by"] == str(a)


# ------------------------------------------------------------------ failure paths
def test_unparsable_reply_warns_and_writes_nothing(db):
    a = _queue(db, *LEARNING_A)
    _queue(db, *LEARNING_B)
    llm = StubLLM("I cannot help with that.")

    result = consolidate_queue(db, client=llm)

    assert result.error == ""
    assert any("no parseable JSON" in w for w in result.warnings)
    assert repo.get_proposal(db, a)["superseded_by"] == ""


def test_missing_groups_key_warns(db):
    a = _queue(db, *LEARNING_A)
    _queue(db, *LEARNING_B)
    llm = StubLLM(json.dumps({"result": "ok"}))

    result = consolidate_queue(db, client=llm)

    assert any("no 'groups' list" in w for w in result.warnings)
    assert repo.get_proposal(db, a)["superseded_by"] == ""


def test_client_failure_is_recorded_not_raised(db):
    a = _queue(db, *LEARNING_A)
    _queue(db, *LEARNING_B)

    class Broken:
        def chat(self, message, **kwargs):
            raise RuntimeError("planner unreachable")

    result = consolidate_queue(db, client=Broken())

    assert "planner unreachable" in result.error
    assert repo.get_proposal(db, a)["superseded_by"] == ""


def test_missing_planner_client_warns(db):
    a = _queue(db, *LEARNING_A)
    _queue(db, *LEARNING_B)
    settings = SimpleNamespace(claudio_planner_url="",
                               claudio_planner_token="")

    result = consolidate_queue(db, settings)

    assert any("no planner agent configured" in w for w in result.warnings)
    assert repo.get_proposal(db, a)["superseded_by"] == ""


# ------------------------------------------------------------------ convergence
def test_single_candidate_skips_the_llm(db):
    _queue(db, *LEARNING_A)
    llm = StubLLM(json.dumps({"groups": []}))

    result = consolidate_queue(db, client=llm)

    assert result.candidates == 1
    assert llm.calls == []


def test_semantic_pass_never_sees_absorbed_rows(db):
    """The deterministic pass runs first at the same button: rows it already
    absorbed are out of scope, so the semantic pass cannot group them again
    and the two stages converge instead of fighting."""
    dup_a = _queue(db, "Add retry to the GitHub client",
                   "The GitHub client fails on transient 5xx responses; wrap "
                   "its calls in a bounded retry.")
    dup_b = _queue(db, "add retry to the github client",
                   "Add a bounded retry around GitHub client calls so "
                   "transient 5xx responses do not fail the workflow.")
    compact_queue(db)
    assert repo.get_proposal(db, dup_b)["superseded_by"] == str(dup_a)

    llm = StubLLM(json.dumps({"groups": []}))
    result = consolidate_queue(db, client=llm)

    assert result.candidates == 1
    assert llm.calls == []


def test_second_pass_converges(db):
    """After a group applies, the absorbed rows leave the pool: a second
    pass over the same queue has nothing left to group and calls no LLM."""
    a = _queue(db, *LEARNING_A)
    b = _queue(db, *LEARNING_B)
    consolidate_queue(db, client=StubLLM(
        json.dumps({"groups": [{"member_ids": [a, b]}]})))

    again = StubLLM(json.dumps({"groups": []}))
    result = consolidate_queue(db, client=again)

    assert result.candidates == 1
    assert again.calls == []
    assert result.applied == []


# ------------------------------------------------------------------ prompt spec
def test_consolidate_prompt_is_registered_and_valid():
    spec = prompts.PROMPTS["consolidate"]
    assert prompts.validate("consolidate", spec.default) is None
    assert spec.placeholders == ("proposals",)
    rendered = spec.default.format(**spec.sample)
    assert "{proposals}" not in rendered
    # the JSON shape in the template survived the brace escaping
    assert '{"groups": [{"member_ids": [<id>, <id>]' in rendered