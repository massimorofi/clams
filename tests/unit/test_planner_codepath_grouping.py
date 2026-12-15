"""Umbrella grouping by runtime code path (planner grouping step).

The heuristic this pins: issues that trace to the *same runtime code path*
are merged into one umbrella workflow carrying a shared acceptance criterion;
issues on distinct code paths are never merged on symptom similarity alone,
and an issue that traces to no code at all is never merged with anything.

Tracing primitives live in :mod:`clams.planner.criteria`
(``code_path`` / ``same_code_path``); the grouping step itself is
:func:`clams.planner.plan.group_by_code_path`.
"""
from __future__ import annotations

from clams.planner import criteria
from clams.planner.plan import group_by_code_path


def _empty_input():
    return {
        "title": "parser crashes on empty input",
        "objective": "Fix src/engine/core.py so empty input returns []",
        "acceptance_criteria": [
            "`python -m pytest -q tests/test_core.py` exits 0"],
    }


def _timeout_same_file():
    """Different symptom, same runtime code path (named in the text)."""
    return {
        "title": "parser hangs on huge input",
        "objective": "Bound src/engine/core.py recursion depth",
        "acceptance_criteria": [
            "`python -m pytest -q tests/test_core.py -k huge` exits 0"],
    }


def _gateway_timeout():
    """Same symptom wording as the parser timeout, different code path."""
    return {
        "title": "gateway hangs on huge input",
        "objective": "The request hangs in src/engine/gateway.py",
        "acceptance_criteria": [
            "`python -m pytest -q tests/test_gateway.py` exits 0"],
    }


# ---------------------------------------------------------------------------
# merging on a shared runtime code path
# ---------------------------------------------------------------------------

def test_same_code_path_issues_merge_into_one_umbrella_workflow():
    groups = group_by_code_path([_empty_input(), _timeout_same_file()])
    assert len(groups) == 1
    umbrella = groups[0]
    assert umbrella["code_path"] == "src/engine/core.py"
    assert umbrella["members"] == ["parser crashes on empty input",
                                   "parser hangs on huge input"]


def test_umbrella_carries_shared_acceptance_criteria():
    groups = group_by_code_path([_empty_input(), _timeout_same_file()])
    assert len(groups) == 1
    shared = groups[0]["acceptance"]
    # both members' criteria are folded into the umbrella's shared list,
    # de-duplicated, in input order
    assert shared == [
        "`python -m pytest -q tests/test_core.py` exits 0",
        "`python -m pytest -q tests/test_core.py -k huge` exits 0"]
    assert len(shared) == len(set(shared))


def test_duplicate_criteria_are_folded_not_repeated():
    a = _empty_input()
    b = _empty_input()
    b["title"] = "second report of the same crash"
    groups = group_by_code_path([a, b])
    assert len(groups) == 1
    assert groups[0]["acceptance"] == [
        "`python -m pytest -q tests/test_core.py` exits 0"]


def test_explicit_and_text_derived_traces_merge():
    """One issue declares its path outright; the other names the same file in
    its text — they trace to the same runtime code path and merge."""
    declared = {"title": "explicit trace", "code_path": "src/engine/core.py",
                "acceptance": "`python -m pytest -q tests/test_core.py` exits 0"}
    groups = group_by_code_path([declared, _empty_input()])
    assert len(groups) == 1
    assert groups[0]["code_path"] == "src/engine/core.py"
    assert groups[0]["members"] == ["explicit trace",
                                    "parser crashes on empty input"]


def test_symbol_anchor_traces_to_its_module():
    """``mod.py::parse`` and ``mod.py`` are the same runtime code path."""
    assert criteria.same_code_path("src/engine/core.py::parse",
                                   "src/engine/core.py")
    a = {"title": "parse returns None", "code_path": "src/engine/core.py::parse",
         "acceptance": "`python -m pytest -q tests/test_core.py` exits 0"}
    groups = group_by_code_path([a, _empty_input()])
    assert len(groups) == 1


def test_package_path_and_module_inside_it_are_the_same_code_path():
    assert criteria.same_code_path("src/engine", "src/engine/core.py")
    assert criteria.same_code_path("src/engine/core.py", "src/engine")
    a = {"title": "engine misbehaves", "code_path": "src/engine",
         "acceptance": "`python -m pytest -q tests/test_core.py` exits 0"}
    groups = group_by_code_path([a, _empty_input()])
    assert len(groups) == 1


# ---------------------------------------------------------------------------
# never merging on symptom similarity alone
# ---------------------------------------------------------------------------

def test_distinct_code_paths_are_not_merged_on_symptom_similarity():
    """Two issues with near-identical symptom wording but different runtime
    code paths stay separate workflows."""
    groups = group_by_code_path([_timeout_same_file(), _gateway_timeout()])
    assert len(groups) == 2
    assert [g["code_path"] for g in groups] == ["src/engine/core.py",
                                                "src/engine/gateway.py"]
    # each kept its own acceptance; nothing was folded across paths
    assert groups[0]["members"] == ["parser hangs on huge input"]
    assert groups[1]["members"] == ["gateway hangs on huge input"]


def test_symptom_only_issues_are_never_merged():
    """Identical symptom text, no code path anywhere: no umbrella."""
    a = {"title": "the app crashes randomly",
         "symptoms": "the app crashes randomly under load",
         "acceptance": "`python -m pytest -q tests/test_app.py` exits 0"}
    b = {"title": "the app crashes randomly again",
         "symptoms": "the app crashes randomly under load",
         "acceptance": "`python -m pytest -q tests/test_app.py` exits 0"}
    groups = group_by_code_path([a, b])
    assert len(groups) == 2
    assert all(g["code_path"] == "" for g in groups)


def test_same_code_path_requires_a_traced_path():
    """An empty trace matches nothing — not even another empty trace."""
    assert not criteria.same_code_path("", "")
    assert not criteria.same_code_path("", "src/engine/core.py")
    assert criteria.code_path({"title": "it works fine sometimes"}) == ""


def test_shared_test_command_is_not_a_shared_code_path():
    """The verification surface names where work is checked, not the runtime
    path it traces: two fixes verified by the same suite but on different
    files must not merge, and the objective's file wins the trace."""
    a = {"title": "fix core", "objective": "Fix src/engine/core.py parsing",
         "acceptance": "`python -m pytest -q tests/test_engine.py` exits 0"}
    b = {"title": "fix gateway", "objective": "Fix src/engine/gateway.py retry",
         "acceptance": "`python -m pytest -q tests/test_engine.py` exits 0"}
    groups = group_by_code_path([a, b])
    assert len(groups) == 2
    assert criteria.code_path(a) == "src/engine/core.py"


# ---------------------------------------------------------------------------
# tracing primitives and grouping bookkeeping
# ---------------------------------------------------------------------------

def test_code_path_is_derived_from_the_issue_text():
    assert criteria.code_path(_empty_input()) == "src/engine/core.py"
    assert criteria.code_path(
        {"body": "The retry loop in src/engine/gateway.py never backs off"}
    ) == "src/engine/gateway.py"
    # './' prefixes and symbol anchors normalize away
    assert criteria.code_path({"code_path": "./src/engine/core.py::parse"}) \
        == "src/engine/core.py"


def test_explicit_code_path_declaration_wins_over_text():
    spec = {"title": "fix src/engine/gateway.py",
            "objective": "Fix src/engine/gateway.py retry",
            "code_path": "src/engine/core.py"}
    assert criteria.code_path(spec) == "src/engine/core.py"


def test_single_issue_group_keeps_its_own_acceptance():
    groups = group_by_code_path([_empty_input()])
    assert groups == [{
        "code_path": "src/engine/core.py",
        "title": "parser crashes on empty input",
        "objective": "Fix src/engine/core.py so empty input returns []",
        "acceptance": ["`python -m pytest -q tests/test_core.py` exits 0"],
        "members": ["parser crashes on empty input"]}]


def test_grouping_preserves_input_order_and_handles_empty_input():
    assert group_by_code_path([]) == []
    assert group_by_code_path(None) == []
    gateway = _gateway_timeout()
    groups = group_by_code_path([gateway, _empty_input(), _timeout_same_file()])
    assert [g["code_path"] for g in groups] == ["src/engine/gateway.py",
                                                "src/engine/core.py"]
    assert groups[1]["members"] == ["parser crashes on empty input",
                                    "parser hangs on huge input"]


def test_umbrella_acceptance_stays_concrete():
    """The folded shared criteria still satisfy the #313 concreteness gate —
    an umbrella must stay dispatchable, not dilute its acceptance."""
    groups = group_by_code_path([_empty_input(), _timeout_same_file()])
    assert groups[0]["acceptance"]
    assert all(criteria.is_concrete(c) for c in groups[0]["acceptance"])
