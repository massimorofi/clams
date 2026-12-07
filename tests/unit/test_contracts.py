"""WP1: message + plan contracts."""
from __future__ import annotations

import json

import pytest

from clams import contracts as c


def _brief(**kw):
    base = dict(objective="obj", acceptance="acc", run=["pytest -q"],
                writable=["src/**"], repo="o/r")
    base.update(kw)
    return c.Brief(**base)


def test_dispatch_roundtrip():
    m = c.TaskDispatch(task_id="t1", workflow_id="w1", attempt=1,
                       lease_token="L", brief=_brief())
    raw = c.dump_message(m)
    parsed = c.parse_message(raw)
    assert isinstance(parsed, c.TaskDispatch)
    assert parsed.brief.run == ["pytest -q"]
    assert parsed.schema_version == 1


def test_unknown_type_rejected():
    with pytest.raises(c.ContractError):
        c.parse_message({"type": "task.teleport"})


def test_unknown_schema_version_rejected():
    with pytest.raises(c.ContractError):
        c.parse_message({"type": "task.cancel", "schema_version": 99,
                         "msg_id": "m", "ts": "t", "task_id": "t",
                         "attempt": 1, "lease_token": "L"})


def test_extra_fields_rejected():
    with pytest.raises(c.ContractError):
        c.parse_message({"type": "task.heartbeat", "msg_id": "m", "ts": "t",
                         "task_id": "t", "attempt": 1, "lease_token": "L",
                         "surprise": 1})


def test_payload_cap_enforced():
    big = _brief(objective="x" * (c.MAX_PAYLOAD_BYTES + 10))
    m = c.TaskDispatch(task_id="t", workflow_id="w", attempt=1,
                       lease_token="L", brief=big)
    with pytest.raises(c.ContractError):
        c.dump_message(m)


def test_result_outcomes():
    r = c.TaskResult(task_id="t", attempt=2, lease_token="L",
                     outcome="needs_input", session_ref="s")
    assert c.parse_message(r.model_dump_json()).outcome == "needs_input"
    with pytest.raises(Exception):
        c.TaskResult(task_id="t", attempt=0, lease_token="L", outcome="success")


def test_brief_requires_run_and_writable():
    with pytest.raises(Exception):
        c.Brief(objective="o", acceptance="a", run=[], writable=["x"], repo="o/r")
    with pytest.raises(Exception):
        c.Brief(objective="o", acceptance="a", run=["x"], writable=[], repo="o/r")


# ------------------------------------------------------------------- plan
def _ptitle(i):
    return f"task {i}"


def _plan(n=3, deps=None):
    deps = deps or {}
    return c.Plan(tasks=[
        c.PlanTask(title=_ptitle(i), objective="o", acceptance="a",
                   run=["pytest"], writable=["src/**"],
                   depends_on=deps.get(i, []))
        for i in range(1, n + 1)
    ])


def test_plan_valid():
    c.validate_plan(_plan())


def test_plan_empty_or_too_big():
    with pytest.raises(c.PlanValidationError):
        c.validate_plan(c.Plan(tasks=[]))
    with pytest.raises(c.PlanValidationError):
        c.validate_plan(_plan(8))


def test_plan_duplicate_titles():
    p = _plan(2)
    p.tasks[1].title = p.tasks[0].title
    with pytest.raises(c.PlanValidationError):
        c.validate_plan(p)


def test_plan_forward_dependency_rejected():
    p = _plan(3, deps={1: [2]})
    with pytest.raises(c.PlanValidationError):
        c.validate_plan(p)


def test_plan_self_dependency_rejected():
    p = _plan(2, deps={2: [2]})
    with pytest.raises(c.PlanValidationError):
        c.validate_plan(p)


def test_plan_needs_run_and_writable():
    p = _plan(1)
    p.tasks[0].run = ["  "]
    with pytest.raises(c.PlanValidationError):
        c.validate_plan(p)


def test_is_vacuous_check():
    assert c.is_vacuous_check("grep -rq 'improvements/analyze' .")
    assert c.is_vacuous_check("if command -v go >/dev/null 2>&1; then go build; fi")
    assert c.is_vacuous_check("command -v node && npm test")
    assert c.is_vacuous_check("make test 2>&1 | grep -q FAILED")
    # legitimate patterns must NOT match
    assert not c.is_vacuous_check("! grep -rIl '^<<<<<<< ' . --exclude-dir=.git")
    assert not c.is_vacuous_check("pytest -q")
    assert not c.is_vacuous_check("go build ./... && go test ./... -count=1")
    assert not c.is_vacuous_check("test -f mod.py && echo ok")
    assert not c.is_vacuous_check("git log --grep=TODO")
    assert not c.is_vacuous_check("git merge-base --is-ancestor clams/wf/x HEAD")


def test_is_vacuous_check_piped_grep_polarity():
    """A grep after a pipe is judged by polarity (claudio#283): asserting a
    success marker a passing run emits is honest verification; asserting a
    failure marker passes exactly when the run is broken."""
    assert not c.is_vacuous_check(
        "go test -v -count=1 -run 'TestBashOutputCap' ./... "
        "| grep -q -- '--- PASS: TestBashOutputCap'")
    assert not c.is_vacuous_check("pytest -q tests/test_x.py | grep -q '1 passed'")
    assert not c.is_vacuous_check("pytest -q | grep -q 'BUILD SUCCESS'")
    # failure/neutral markers keep the check vacuous
    assert c.is_vacuous_check("pytest -q | grep -q 'no such file'")
    assert c.is_vacuous_check("pytest -q | grep -q 'error'")
    # non-grep commands in pipe position stay vacuous regardless
    assert c.is_vacuous_check("cat x | command -v go")
    assert c.is_vacuous_check("cat x | if true; then echo ok; fi")


def test_is_vacuous_check_scoped_grep_is_honest():
    """#325: a grep reading explicit plain files fails when the file or its
    content is missing — honest verification, not a tree-wide search."""
    assert not c.is_vacuous_check(
        "grep -qiE '^#+[[:space:]].*telegram' README.md")
    assert not c.is_vacuous_check("grep -qF 'exact sentence' docs/guide.md")
    assert not c.is_vacuous_check(
        "test -f README.md && grep -q 'setup' README.md")
    assert not c.is_vacuous_check("grep -q alpha a.txt && grep -q beta b.txt")
    # tree-walking and non-file operands stay vacuous (fail closed)
    assert c.is_vacuous_check("grep -rq 'x' .")
    assert c.is_vacuous_check("grep -q X docs/")
    assert c.is_vacuous_check("grep -q X .")
    assert c.is_vacuous_check("grep -q X *.md")
    assert c.is_vacuous_check("grep -q X README.md && grep -rq Y .")
    assert c.is_vacuous_check("grep -q --include=*.py X")
    # a failure swallow makes even a scoped grep vacuous
    assert c.is_vacuous_check("grep -q X README.md || true")
    assert c.is_vacuous_check("grep -q X README.md || echo ok")


def test_plan_rejects_vacuous_verification():
    """clams#272: a check that can exit zero with the feature absent made
    Clams close issues as implemented while the served UI had no button.
    #325: the error is a VacuousCheckError so the planner loop can tell a
    repairable planner mistake from a structurally invalid plan."""
    assert issubclass(c.VacuousCheckError, c.PlanValidationError)
    for bad in ["grep -rq 'analysis-button' .",
                "if command -v go >/dev/null 2>&1; then go test ./...; fi",
                "command -v node && npm test"]:
        p = _plan(1)
        p.tasks[0].run = [bad]
        with pytest.raises(c.VacuousCheckError, match="without proving"):
            c.validate_plan(p)


def test_plan_accepts_scoped_grep_verification():
    """#325: the check that blocked workflow 9149ce0d (issue #319) is a
    file-scoped content check and must validate."""
    p = _plan(1)
    p.tasks[0].run = ["grep -qiE '^#+[[:space:]].*telegram' README.md"]
    c.validate_plan(p)  # must not raise


def test_plan_accepts_real_and_negated_checks():
    """The deterministic resolution plan and ordinary checks still validate."""
    for good in ["pytest -q",
                 "go build ./... && go test ./... -count=1",
                 "! grep -rIl '^<<<<<<< ' . --exclude-dir=.git",
                 "git merge-base --is-ancestor clams/wf/x HEAD",
                 "test -f mod.py && echo ok"]:
        p = _plan(1)
        p.tasks[0].run = [good]
        c.validate_plan(p)


def test_plan_parses_from_llm_json():
    raw = json.dumps({"tasks": [{
        "title": "t", "objective": "o", "acceptance": "a",
        "run": ["make test"], "writable": ["app/**"], "depends_on": []}]})
    plan = c.Plan.model_validate(json.loads(raw))
    c.validate_plan(plan)


def test_claudio_client_timeout_sentinel():
    """timeout=None must mean NO timeout (long agentic task runs), while
    omitting it keeps the client default."""
    from clams.claudio_client import ClaudioClient
    c = ClaudioClient("http://x", "t", timeout=600.0)
    assert c._client().timeout.read == 600.0          # default
    assert c._client(timeout=None).timeout.read is None   # explicit none
    assert c._client(timeout=30).timeout.read == 30    # explicit number
