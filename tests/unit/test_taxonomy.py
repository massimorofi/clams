"""#519/#517: one shared env/infra-vs-task taxonomy module.

The epic's fixes each grew their own classification code; :mod:`clams.taxonomy`
is the single registry they all route through. These tests pin the invariant:
the gate path and the postmortem path import the SAME classification module,
the gate path keeps no second copy, and every representative env failure
classifies as env/infra rather than a task failure.
"""
from __future__ import annotations

from clams import taxonomy
from clams.executor import evidence
from clams.postmortem import report


def test_taxonomy_gate_classes_are_exclusive():
    assert taxonomy.classify_gate_failure({"passed": True}) == ""
    env = {"passed": False,
           "checks": [{"check": "run", "ok": False, "env_failure": True}]}
    assert taxonomy.classify_gate_failure(env) == taxonomy.FAILURE_ENVIRONMENT
    code = {"passed": False,
            "checks": [{"check": "run", "ok": False, "exit": 1}]}
    assert taxonomy.classify_gate_failure(code) == taxonomy.FAILURE_CODE
    inc = {"passed": False,
           "checks": [{"check": "run", "ok": False, "incomplete": True}]}
    assert taxonomy.classify_gate_failure(inc) == taxonomy.FAILURE_INCONCLUSIVE


def test_taxonomy_is_the_single_classification_module():
    """The gate path and the postmortem path share exactly one implementation.

    ``evidence.classify_gate_failure`` must BE the taxonomy function (not a
    re-derived copy), and the postmortem report must reach classification
    through the same module — the #519 consolidation, checked structurally.
    """
    assert evidence.classify_gate_failure is taxonomy.classify_gate_failure
    assert evidence.classify_gate_failure.__module__ == "clams.taxonomy"
    assert evidence.is_environment_failure is taxonomy.is_environment_failure
    assert report.taxonomy is taxonomy


def test_taxonomy_infra_kinds_from_error_signals():
    assert taxonomy.detect_infra_kind(
        message="engine crashed mid-run") == taxonomy.INFRA_KIND_ENGINE_CRASH
    assert taxonomy.detect_infra_kind(
        message="ECONNRESET socket hang up") == taxonomy.INFRA_KIND_API_TRANSPORT
    assert taxonomy.detect_infra_kind(
        message="read timeout after 30s") == taxonomy.INFRA_KIND_CONNECTION_TIMEOUT
    assert taxonomy.detect_infra_kind(
        error_code="infra:budget_limit") == taxonomy.INFRA_KIND_OTHER
    # #517: gate env failures reach postmortem classification as infra too
    assert taxonomy.detect_infra_kind(
        error_code="gate:missing_tool") == taxonomy.INFRA_KIND_OTHER
    assert taxonomy.detect_infra_kind(message="assert 1 == 2") is None
    assert taxonomy.detect_infra_kind(failure_class="infra") == \
        taxonomy.INFRA_KIND_OTHER


def test_taxonomy_provider_budget_limit_is_non_retryable_infra():
    r = taxonomy.classify_provider_error(code="budget_limit",
                                         message="usage limit exceeded",
                                         retryable=False)
    assert r["error_code"] == taxonomy.ERROR_CODE_BUDGET_LIMIT
    assert r["infra"] is True and r["retryable"] is False
    # absent marking defaults to retryable: only explicit False short-circuits
    r2 = taxonomy.classify_provider_error(code="budget_limit", message="")
    assert r2["error_code"] == taxonomy.ERROR_CODE_GENERIC
    assert r2["infra"] is False and r2["retryable"] is True
    r3 = taxonomy.classify_provider_error(status=503)
    assert r3["error_code"] == taxonomy.ERROR_CODE_UNAVAILABLE
    assert r3["infra"] is True and r3["retryable"] is True


def test_taxonomy_postmortem_failure_never_task_when_infra_signalled():
    f = taxonomy.classify_postmortem_failure(
        {"task_id": "t", "error_code": "", "message": "engine crash",
         "failure_class": "exec"})
    assert f["category"] == "infra"
    assert f["finding_type"] == "infra_failure"
    assert f["infra_kind"] == taxonomy.INFRA_KIND_ENGINE_CRASH
    g = taxonomy.classify_postmortem_failure(
        {"task_id": "t", "error_code": "", "message": "assertion failed",
         "failure_class": "gate"})
    assert g["category"] == "task"
    assert g["finding_type"] == "task_failed"


def test_taxonomy_failure_mode_registry():
    """Every env failure mode the epic fixed registers exactly once (#519)."""
    names = set(taxonomy.FAILURE_MODES)
    assert {"missing_tool", "harness_kill", "gate_command_undetected",
            "dependency_install", "provider_budget_limit",
            "engine_transport"} <= names
    assert all(m.failure_class == taxonomy.FAILURE_ENVIRONMENT
               for m in taxonomy.FAILURE_MODES.values())
    assert taxonomy.match_failure_mode(exit_code=127).name == "missing_tool"
    assert taxonomy.match_failure_mode(exit_code=137).name == "harness_kill"
    assert taxonomy.match_failure_mode(
        error_code="budget_limit", message="spend limit",
        retryable=False).name == "provider_budget_limit"
    assert taxonomy.match_failure_mode(
        message="child process was killed").name == "engine_transport"
