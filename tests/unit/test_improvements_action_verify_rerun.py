"""Verify-before-done on the improvement *action* flow.

The action flow (:mod:`clams.improvements.actions`) may only mark a learning
action ``done`` after rerunning the command that originally failed and
produced that learning:

* the rerun exits 0 -> the action closes and the learning reaches ``done``;
* the rerun still fails (non-zero exit or a raising runner) -> the action is
  **not** marked done: :func:`apply_action` raises ``ActionError`` (409), the
  learning stays ``pending`` for a retry, and the failed verification outcome
  is recorded on the row.

The rerun goes through the injectable
:data:`clams.db.repo_learnings.invocation_runner` and the GitHub call through
:data:`clams.improvements.actions.client_factory`, so nothing here needs a
network or a real failing command.
"""
from __future__ import annotations

import json

import pytest

from clams.db import connect, migrate, repo_learnings as rl
from clams.improvements import actions


class StubGitHub:
    """Stands in for the GitHub client; records what was created."""

    def __init__(self):
        self.issues: list[dict] = []
        self.files: list[dict] = []

    def create_issue(self, repo, title, body, labels):
        number = len(self.issues) + 10
        self.issues.append({"repo": repo, "title": title})
        return {"number": number,
                "html_url": f"https://github.com/{repo}/issues/{number}"}

    def create_file(self, repo, path, content, message, branch=None):
        self.files.append({"repo": repo, "path": path})
        return {"content": {"sha": "blob-sha"},
                "commit": {"sha": "commit-sha",
                           "html_url": f"https://github.com/{repo}/commit/x"}}


class StubRerunner:
    """Stub rerun of the saved failing invocation; answers a fixed outcome."""

    def __init__(self, outcome=0):
        self.calls: list[tuple[str, object]] = []
        self.outcome = outcome

    def __call__(self, invocation, settings):
        self.calls.append((invocation, settings))
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


class _Settings:
    improvement_repos = None
    github_token = "stub"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    conn = connect(str(tmp_path / "verify-rerun.db"))
    migrate(conn)
    rl.ensure_schema(conn)
    github = StubGitHub()
    rerunner = StubRerunner(0)
    monkeypatch.setattr(actions, "client_factory", lambda settings: github)
    monkeypatch.setattr(rl, "invocation_runner", rerunner)
    yield conn, github, rerunner
    conn.close()


SAVED_INVOCATION = "pytest tests/unit"
SAVED_SETTINGS = {"LEARNED_SETTING": "learned-value"}


def _learning(conn, invocation=SAVED_INVOCATION):
    """A pending learning that retained the command that originally failed."""
    return rl.insert_learning(
        conn, rl.SOURCE_EXECUTOR,
        "Always re-run the failing command before closing the lesson",
        invocation=invocation, settings=SAVED_SETTINGS)


def _status(conn, learning_id):
    return rl.get_learning(conn, learning_id)["status"]


def _verification(conn, learning_id):
    raw = rl.get_learning(conn, learning_id)["verification"]
    return json.loads(raw) if raw else None


# ------------------------------------------- done only after a passing rerun

@pytest.mark.parametrize("action, project",
                         [("create_issue", "claudio"),
                          ("create_skill", "clams")])
def test_action_done_only_after_rerun_exits_zero(env, action, project):
    """(a) the action reaches done only when the rerun of the previously
    failing command now exits 0 — and the rerun is the *saved* command."""
    conn, github, rerunner = env
    learning_id = _learning(conn)

    result = actions.apply_action(conn, _Settings(), learning_id, action,
                                  project)

    # the command that originally failed was rerun, with its learned settings
    assert rerunner.calls == [(SAVED_INVOCATION, SAVED_SETTINGS)]
    assert result["status"] == rl.STATUS_DONE
    assert result["verification"]["status"] == rl.VERIFICATION_PASSED
    assert _status(conn, learning_id) == rl.STATUS_DONE
    if action == "create_issue":
        assert len(github.issues) == 1
    else:
        assert len(github.files) == 1


def test_dismiss_done_only_after_rerun_exits_zero(env):
    conn, _github, rerunner = env
    learning_id = _learning(conn)

    result = actions.apply_action(conn, _Settings(), learning_id, "dismiss",
                                  None)

    assert rerunner.calls == [(SAVED_INVOCATION, SAVED_SETTINGS)]
    assert result["status"] == rl.STATUS_DONE
    assert _status(conn, learning_id) == rl.STATUS_DONE


# ------------------------------------------- still-failing rerun keeps it open

@pytest.mark.parametrize("action, project",
                         [("create_issue", "claudio"),
                          ("create_skill", "clams"),
                          ("dismiss", None)])
def test_action_not_done_when_rerun_still_fails(env, action, project):
    """(b) a rerun that still exits non-zero does not mark the action done:
    the learning stays pending and the failed outcome is recorded."""
    conn, _github, rerunner = env
    rerunner.outcome = 1
    learning_id = _learning(conn)

    with pytest.raises(actions.ActionError) as excinfo:
        actions.apply_action(conn, _Settings(), learning_id, action, project)

    assert excinfo.value.status == 409
    assert "rerun" in str(excinfo.value)
    assert rerunner.calls, "the saved failing command must be rerun"
    assert _status(conn, learning_id) == rl.STATUS_PENDING
    stored = _verification(conn, learning_id)
    assert stored["status"] == rl.VERIFICATION_FAILED
    assert stored["exit_code"] == 1


def test_raising_rerun_keeps_action_open(env):
    """A rerun that blows up counts as a failed verification, not a done."""
    conn, _github, rerunner = env
    rerunner.outcome = RuntimeError("command not found")
    learning_id = _learning(conn)

    with pytest.raises(actions.ActionError) as excinfo:
        actions.apply_action(conn, _Settings(), learning_id, "create_issue",
                             "claudio")

    assert excinfo.value.status == 409
    assert _status(conn, learning_id) == rl.STATUS_PENDING
    assert _verification(conn, learning_id)["status"] == rl.VERIFICATION_FAILED


def test_failed_action_can_be_retried_and_then_closes(env):
    """Once the fix really works (rerun exits 0), the retried action closes."""
    conn, _github, rerunner = env
    learning_id = _learning(conn)

    rerunner.outcome = 1
    with pytest.raises(actions.ActionError):
        actions.apply_action(conn, _Settings(), learning_id, "create_issue",
                             "claudio")
    assert _status(conn, learning_id) == rl.STATUS_PENDING

    rerunner.outcome = 0
    result = actions.apply_action(conn, _Settings(), learning_id,
                                  "create_issue", "claudio")
    assert result["status"] == rl.STATUS_DONE
    assert _status(conn, learning_id) == rl.STATUS_DONE


# ------------------------------------------------------------- unchanged paths

def test_learning_without_a_saved_invocation_closes_without_a_rerun(env):
    """A learning that recorded no failing command has nothing to rerun; the
    action closes as before and the rerunner is never touched."""
    conn, _github, rerunner = env
    learning_id = _learning(conn, invocation=None)

    result = actions.apply_action(conn, _Settings(), learning_id,
                                  "create_issue", "claudio")

    assert rerunner.calls == []
    assert result["status"] == rl.STATUS_DONE
    assert result["verification"]["status"] == rl.VERIFICATION_NO_INVOCATION
    assert _status(conn, learning_id) == rl.STATUS_DONE
