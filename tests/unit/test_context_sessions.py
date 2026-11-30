"""Tests for session allocation/rollover and the tier-2 ContextService cache.

Everything runs on a temp SQLite DB and a fake engine client: no network, no
Claudio server, no executor.
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from clams.context.capsule import count_tokens  # noqa: E402
from clams.context.events import ContextEvent  # noqa: E402
from clams.context.providers.builtin import BuiltinContextProvider  # noqa: E402
from clams.context.service import ContextService  # noqa: E402
from clams.context.sessions import (  # noqa: E402
    EXECUTOR_SCOPE,
    PLANNER_SCOPE,
    SessionRegistry,
)
from clams.contracts import TaskResult  # noqa: E402
from clams.db import connect, migrate  # noqa: E402
from clams.db.repo_projects import upsert_project  # noqa: E402
from clams.db.repo_workflows import create_workflow, get_workflow  # noqa: E402


class FakeEngineClient:
    """Stands in for the Claudio session API. Records calls, touches nothing."""

    def __init__(self):
        self.created: list[dict] = []
        self.deleted: list[str] = []
        self._n = 0

    def create_session(self, *, workflow_id: str, scope: str,
                       generation: int) -> str:
        self._n += 1
        self.created.append({"workflow_id": workflow_id, "scope": scope,
                             "generation": generation})
        return f"claudio-sess-{self._n}"

    def delete_session(self, session_ref: str) -> None:
        self.deleted.append(session_ref)


@pytest.fixture()
def conn(tmp_path):
    db = connect(str(tmp_path / "clams.db"))
    migrate(db)
    yield db
    db.close()


@pytest.fixture()
def workflow(conn):
    pid = upsert_project(conn, "acme/app")
    return create_workflow(conn, pid, "adhoc", "Ship the thing",
                           workflow_id="wf-1")


@pytest.fixture()
def settings(tmp_path):
    return SimpleNamespace(
        work_root=str(tmp_path / "work"),
        context_budget_tokens=24000,
        workspace_lock_timeout_s=0.05,
        workflow_session_mode="per_workflow",
        memory_promote=False,
        context_section_budgets={},
    )


@pytest.fixture()
def engine():
    return FakeEngineClient()


@pytest.fixture()
def service(conn, settings, engine):
    provider = BuiltinContextProvider(conn, settings)
    return ContextService(conn, settings=settings, provider=provider,
                          engine=engine)


def _row(conn, wf):
    return get_workflow(conn, wf)


def _result(outcome="success", *, sha="a" * 40, task_id="t1", **kw):
    return TaskResult(task_id=task_id, attempt=1, lease_token="lease-1",
                      outcome=outcome, commit_sha=sha, **kw)


# ------------------------------------------------------------- session_for
def test_session_for_returns_the_stored_ref_on_a_second_call(
        conn, service, workflow, engine):
    first = service.session_for(workflow)
    second = service.session_for(workflow)

    assert first == second
    assert first == "claudio-sess-1"
    # Allocated once, then read back from the DB.
    assert len(engine.created) == 1
    assert _row(conn, workflow)["session_ref"] == first


def test_session_for_persists_the_ref_on_the_workflow_row(conn, service,
                                                         workflow):
    ref = service.session_for(workflow)
    assert _row(conn, workflow)["session_ref"] == ref
    assert _row(conn, workflow)["session_gen"] == 1


def test_session_for_without_an_engine_is_deterministic(conn, settings,
                                                        workflow):
    provider = BuiltinContextProvider(conn, settings)
    svc = ContextService(conn, settings=settings, provider=provider, engine=None)
    assert svc.session_for(workflow) == f"clams:{workflow}:planner:g1"
    assert svc.session_for(workflow) == f"clams:{workflow}:planner:g1"


# ------------------------------------------------------ invalidate_session
def test_invalidate_session_returns_a_new_ref_and_bumps_gen_by_exactly_one(
        conn, service, workflow):
    old_ref = service.session_for(workflow)
    gen_before = _row(conn, workflow)["session_gen"]

    new_ref = service.invalidate_session(workflow, reason="compacted")

    gen_after = _row(conn, workflow)["session_gen"]
    assert new_ref != old_ref
    assert gen_after == gen_before + 1
    assert _row(conn, workflow)["session_ref"] == new_ref


def test_invalidate_session_writes_a_checkpoint_event_with_the_reason(
        conn, service, workflow):
    service.session_for(workflow)
    service.invalidate_session(workflow, reason="session exceeded max tokens")

    events = service.events(workflow, kinds=("checkpoint",))
    checkpoints = [e for e in events if e.kind == "checkpoint"]
    assert checkpoints, "rollover must be recorded as a checkpoint event"
    assert checkpoints[-1].payload["reason"] == "session exceeded max tokens"
    assert checkpoints[-1].payload["scope"] == PLANNER_SCOPE


def test_invalidate_session_rolls_the_engine_and_reuses_the_new_ref(
        conn, service, workflow, engine):
    old_ref = service.session_for(workflow)
    new_ref = service.invalidate_session(workflow, reason="stale")
    assert old_ref in engine.deleted
    assert service.session_for(workflow) == new_ref
    assert len(engine.created) == 2


def test_invalidate_on_a_never_allocated_workflow_still_bumps_gen_by_one(
        conn, service, workflow):
    assert _row(conn, workflow)["session_gen"] == 0
    ref = service.invalidate_session(workflow, reason="reset")
    assert ref
    assert _row(conn, workflow)["session_gen"] == 1


# ------------------------------------------------------------------ scopes
def test_sessions_are_scoped_per_workflow_and_per_planner_scope(
        conn, service, workflow):
    planner = service.session_for(workflow, PLANNER_SCOPE)
    executor = service.session_for(workflow, EXECUTOR_SCOPE)
    assert planner != executor
    assert service.session_for(workflow, PLANNER_SCOPE) == planner
    assert service.session_for(workflow, EXECUTOR_SCOPE) == executor

    rolled = service.invalidate_session(workflow, EXECUTOR_SCOPE,
                                        reason="agent wedged")
    assert rolled != executor
    # The planner scope is untouched by an executor rollover.
    assert service.session_for(workflow, PLANNER_SCOPE) == planner


def test_registry_scopes_are_independent_rows(conn, settings, workflow,
                                              engine):
    provider = BuiltinContextProvider(conn, settings)
    reg = SessionRegistry(conn, provider=provider, engine=engine,
                          settings=settings)
    a = reg.session_for(workflow, "planner")
    b = reg.session_for(workflow, "planner")
    assert a.session_ref == b.session_ref
    assert a.allocated is True and b.allocated is False
    c = reg.invalidate_session(workflow, "planner", reason="x")
    assert c.session_gen == a.session_gen + 1
    assert reg.generation(workflow, "planner") == c.session_gen


# --------------------------------------------------------- advance_checkpoint
def test_advance_checkpoint_is_a_noop_for_a_failed_result(conn, service,
                                                          workflow):
    service.set_checkpoint(workflow, "b" * 40, reason="baseline")
    before = _row(conn, workflow)["checkpoint_sha"]
    assert before == "b" * 40

    outcome = service.advance_checkpoint(workflow, _result("failed",
                                                           sha="c" * 40))

    assert outcome.advanced is False
    assert _row(conn, workflow)["checkpoint_sha"] == before
    assert service.checkpoint_sha(workflow) == before


def test_record_result_does_not_advance_the_checkpoint_on_failure(
        conn, service, workflow):
    service.set_checkpoint(workflow, "b" * 40)
    events = service.record_result(workflow, _result("failed", sha="c" * 40,
                                                      error_code="claudio:timeout"))
    assert [e.kind for e in events] == ["failure"]
    assert _row(conn, workflow)["checkpoint_sha"] == "b" * 40


def test_record_result_advances_the_checkpoint_on_success(conn, service,
                                                          workflow):
    service.record_result(workflow, _result("success", sha="d" * 40))
    assert _row(conn, workflow)["checkpoint_sha"] == "d" * 40
    kinds = [e.kind for e in service.events(workflow)]
    assert "change" in kinds and "checkpoint" in kinds


def test_advance_checkpoint_advances_on_success(conn, service, workflow):
    result = service.advance_checkpoint(workflow, _result("success",
                                                          sha="e" * 40))
    assert result.advanced is True
    assert service.checkpoint_sha(workflow) == "e" * 40


def test_advance_checkpoint_needs_a_sha(conn, service, workflow):
    assert service.advance_checkpoint(workflow, _result("success", sha="")).advanced is False


# -------------------------------------------------------------- capsule cache
def test_capsule_is_cached_into_context_summary_and_tokens(conn, service,
                                                           workflow, settings):
    service.session_for(workflow)
    service.provider.append(ContextEvent.build(
        "objective", "Ship the thing", "Deliver the context service.",
        workflow_id=workflow))

    cap = service.capsule(workflow)
    row = _row(conn, workflow)

    assert row["context_summary"] == cap.text
    assert row["context_tokens"] == cap.tokens
    assert row["context_tokens"] > 0
    assert count_tokens(row["context_summary"]) == row["context_tokens"]
    assert "Ship the thing" in row["context_summary"]


def test_record_result_refreshes_the_cached_capsule(conn, service, workflow):
    service.record_result(workflow, _result("success", sha="f" * 40))
    row = _row(conn, workflow)
    assert row["context_tokens"] > 0
    assert row["context_summary"]


def test_cached_capsule_matches_the_rendered_one(conn, service, workflow):
    service.provider.append(ContextEvent.build(
        "decision", "Use sqlite", "Tier 2 stays in SQLite.",
        workflow_id=workflow))
    summary, tokens = service.cached_capsule(workflow)
    assert summary == "" and tokens == 0
    service.capsule(workflow)
    summary, tokens = service.cached_capsule(workflow)
    assert "Use sqlite" in summary
    assert tokens == count_tokens(summary)


# ---------------------------------------------------------------- tier-2 only
def test_service_is_the_only_writer_of_tier2_columns(conn, service, workflow):
    with pytest.raises(ValueError, match="tier-2"):
        service._write_tier2(workflow, goal="not ours")


def test_workspace_for_caches_the_deterministic_path(conn, service, workflow,
                                                     settings):
    path = service.workspace_for(workflow, "acme/app")
    assert path.name == f"wf-{workflow}"
    assert path.parent == Path(settings.work_root) / "acme_app"
    assert _row(conn, workflow)["workspace_path"] == str(path)


def test_lock_for_returns_a_bounded_lock_on_the_workspace(conn, service,
                                                          workflow, settings):
    lock = service.lock_for(workflow, "acme/app")
    assert lock.path == service.workspace_for(workflow, "acme/app") / ".clams.lock"
    assert lock.timeout_s == pytest.approx(settings.workspace_lock_timeout_s)


def test_service_survives_a_closed_provider_engine_absence(conn, settings,
                                                          workflow):
    """No engine and no memory promotion: still allocates and caches."""
    svc = ContextService(conn, settings=settings,
                         provider=BuiltinContextProvider(conn, settings))
    ref = svc.session_for(workflow)
    assert ref.startswith("clams:")
    svc.record_result(workflow, _result("success", sha="9" * 40))
    assert _row(conn, workflow)["checkpoint_sha"] == "9" * 40
