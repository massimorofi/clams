"""The ``file_improvements`` command kind: decided proposals -> GitHub issues.

Runs the real planner drain and the real outbox relay against a migrated
database with a fake GitHub client, so the whole loop is covered: enqueue ->
deliver -> proposal marked ``filed``.
"""
from __future__ import annotations

import json

from clams.db import repo_commands, repo_improvements as repo, repo_outbox
from clams.outbox import OutboxRelay
from clams.planner.improvements_command import LABEL, schedule


class FakeGitHub:
    """Stands in for :class:`clams.github.client.GitHubClient`."""

    def __init__(self, *, number=7, url=None):
        self.calls: list[dict] = []
        self.number = number
        self._url = url

    def create_issue(self, repo, title, body, labels):
        self.calls.append({"repo": repo, "title": title, "body": body,
                           "labels": list(labels)})
        return {"number": self.number,
                "html_url": self._url or f"https://github.com/{repo}/issues/"
                                         f"{self.number}"}


def _proposal(db, target, status, *, title="Tolerate flaky pytest runs",
              detail="Retry the pytest step once on exit code 1.",
              workflow_id="wf-1", evidence=None):
    return repo.insert_proposal(
        db, title, "bugfix", target, detail=detail, source="workflow-postmortem",
        workflow_id=workflow_id, fingerprint=f"{target}:{title}",
        evidence=evidence if evidence is not None else
        [{"source": "workflow-postmortem", "workflow_id": workflow_id}],
        status=status)


def _drain(db):
    from clams.planner.commands import drain_commands
    return drain_commands(db)


def _outbox_issues(db):
    return [dict(r) for r in db.execute(
        "SELECT * FROM outbox WHERE kind='gh_issue' ORDER BY outbox_id").fetchall()]


def _payload(row):
    return json.loads(row["payload"])


# ------------------------------------------------------------------ enqueue
def test_accepted_proposals_enqueue_one_issue_each_routed_by_target(db):
    """One accepted 'clams' + one accepted 'claudio' proposal -> exactly one
    issue-creation outbox row each, in the right project, labelled, with the
    proposal detail in the body."""
    clams_id = _proposal(db, "clams", "accepted",
                         detail="Retry the pytest step once on exit code 1.")
    claudio_id = _proposal(db, "claudio", "accepted",
                           title="Cap the planner's turn budget",
                           detail="The planner burns turns re-reading files.")

    schedule(db)
    assert _drain(db) == 1

    rows = _outbox_issues(db)
    assert len(rows) == 2, "exactly one issue-creation entry per proposal"

    by_target = {_payload(r)["target"]: _payload(r) for r in rows}
    assert set(by_target) == {"clams", "claudio"}
    assert by_target["clams"]["repo"] == "massimorofi/clams"
    assert by_target["claudio"]["repo"] == "massimorofi/claudio"

    assert by_target["clams"]["labels"] == [LABEL]
    assert by_target["claudio"]["labels"] == [LABEL]

    assert by_target["clams"]["proposal_id"] == clams_id
    assert by_target["claudio"]["proposal_id"] == claudio_id
    assert by_target["clams"]["title"] == "Tolerate flaky pytest runs"
    assert "Retry the pytest step once on exit code 1." in by_target["clams"]["body"]
    assert "The planner burns turns re-reading files." in by_target["claudio"]["body"]
    # workflow evidence travels with the detail
    assert "wf-1" in by_target["clams"]["body"]

    # accepted rows are still awaiting delivery: not filed yet
    assert repo.get_proposal(db, clams_id)["status"] == "accepted"
    assert repo.get_proposal(db, claudio_id)["status"] == "accepted"


def test_refused_proposal_produces_no_outbox_entry_and_is_deleted(db):
    _proposal(db, "clams", "refused", detail="nope")
    keep = _proposal(db, "claudio", "accepted", detail="yes")

    schedule(db)
    assert _drain(db) == 1

    queued = _outbox_issues(db)
    assert len(queued) == 1, "only the accepted proposal may be queued"
    assert _payload(queued[0])["proposal_id"] == keep
    left = db.execute("SELECT id FROM improvement_proposals").fetchall()
    assert [r["id"] for r in left] == [keep], "refused row must be gone"


# ------------------------------------------------------------------- filing
def test_successful_issue_creation_marks_proposal_filed_with_url(db):
    pid = _proposal(db, "clams", "accepted")
    schedule(db)
    _drain(db)

    gh = FakeGitHub(number=42, url="https://github.com/massimorofi/clams/issues/42")
    counts = OutboxRelay(bus=None, gh_client=gh).relay_once(db)
    db.commit()

    assert counts["sent"] == 1 and counts["failed"] == 0 and counts["dead"] == 0
    assert gh.calls and gh.calls[0]["repo"] == "massimorofi/clams"
    assert gh.calls[0]["labels"] == [LABEL]

    proposal = repo.get_proposal(db, pid)
    assert proposal["status"] == "filed"
    assert proposal["issue_url"] == "https://github.com/massimorofi/clams/issues/42"


def test_filed_and_pending_proposals_are_not_refiled(db):
    filed = _proposal(db, "clams", "accepted")
    pending = _proposal(db, "claudio", "pending", detail="not decided yet")
    schedule(db)
    _drain(db)
    OutboxRelay(bus=None, gh_client=FakeGitHub()).relay_once(db)
    db.commit()
    assert repo.get_proposal(db, filed)["status"] == "filed"
    assert len(_outbox_issues(db)) == 1

    # a second run files nothing: 'filed' is terminal, 'pending' is undecided
    schedule(db)
    _drain(db)
    assert len(_outbox_issues(db)) == 1, "nothing new may be queued"
    assert repo.get_proposal(db, filed)["status"] == "filed"
    assert repo.get_proposal(db, pending)["status"] == "pending"


def test_redelivered_outbox_row_does_not_refile(db):
    """At-least-once delivery: a second delivery of the same row is a no-op."""
    pid = _proposal(db, "claudio", "accepted")
    schedule(db)
    _drain(db)
    row = _outbox_issues(db)[0]
    gh = FakeGitHub(number=9)
    relay = OutboxRelay(bus=None, gh_client=gh)
    relay._dispatch(row, db)
    db.commit()
    assert repo.get_proposal(db, pid)["status"] == "filed"
    relay._dispatch(row, db)
    db.commit()
    assert repo.get_proposal(db, pid)["status"] == "filed"
    assert repo.get_proposal(db, pid)["issue_url"].endswith("/issues/9")


def test_failed_delivery_leaves_proposal_accepted_for_retry(db):
    pid = _proposal(db, "clams", "accepted")
    schedule(db)
    _drain(db)

    class Broken:
        def create_issue(self, *a, **k):
            raise RuntimeError("boom")

    counts = OutboxRelay(bus=None, gh_client=Broken(), max_attempts=5).relay_once(db)
    db.commit()
    assert counts["failed"] == 1
    assert repo.get_proposal(db, pid)["status"] == "accepted"
    assert repo.get_proposal(db, pid)["issue_url"] == ""


def test_command_is_registered_and_idempotent_per_proposal(db):
    """The planner dispatches the kind, and the idempotency key dedups."""
    _proposal(db, "clams", "accepted")
    cid = schedule(db)
    assert _drain(db) == 1
    assert repo_commands.get(db, cid)["status"] == "applied"

    # same proposal, second command: the outbox key dedups the enqueue
    schedule(db)
    _drain(db)
    assert len(_outbox_issues(db)) == 1
    assert repo_outbox.counts(db).get("pending", 0) == 1



def test_issue_url_falls_back_to_the_issue_number(db):
    """No ``html_url`` but a real number -> the canonical URL is stored."""
    pid = _proposal(db, "claudio", "accepted")
    schedule(db)
    _drain(db)

    class NumberOnly:
        def create_issue(self, repo_name, title, body, labels):
            return {"number": 13}

    counts = OutboxRelay(bus=None, gh_client=NumberOnly()).relay_once(db)
    db.commit()

    assert counts["sent"] == 1
    assert repo.get_proposal(db, pid)["issue_url"] == \
        "https://github.com/massimorofi/claudio/issues/13"


def test_issue_without_a_usable_url_is_not_marked_filed(db):
    """Neither ``html_url`` nor a number must fail the delivery.

    ``filed`` is terminal: storing a dead ".../issues/None" link would mark the
    proposal done and no retry could ever repair it. Failing the row leaves it
    ``accepted`` so the relay retries.
    """
    pid = _proposal(db, "clams", "accepted")
    schedule(db)
    _drain(db)

    class NoUrl:
        def create_issue(self, *a, **k):
            return {}

    counts = OutboxRelay(bus=None, gh_client=NoUrl(),
                         max_attempts=5).relay_once(db)
    db.commit()

    assert counts["sent"] == 0 and counts["failed"] == 1
    proposal = repo.get_proposal(db, pid)
    assert proposal["status"] == "accepted"
    assert proposal["issue_url"] == ""
