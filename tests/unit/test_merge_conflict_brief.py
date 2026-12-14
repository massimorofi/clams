"""Pins for the merge-conflict-resolution brief generator and its call site.

The scalar tie-break rule for single-valued fields must live in the
generator source (not in docs or fixtures) and must surface in every
generated brief, alongside the ``preserving BOTH sides`` guidance for
list and other mergeable fields. The production call site
``clams.planner.review._resolution_plan`` must obtain its brief from
``build_resolution_brief`` — an inline copy that bypasses the generator
fails the call-site pin below.
"""
from __future__ import annotations

from pathlib import Path

from clams import contracts
from clams.config import Settings
from clams.db import repo_projects, repo_workflows
from clams.planner import merge_conflict_brief, review
from clams.planner.merge_conflict_brief import (
    SCALAR_TIE_BREAK_RULE, build_resolution_brief, build_resolution_objective)
from clams.planner.review import _resolution_plan

#: The sentinel phrase the acceptance criteria pin the generated brief on.
SENTINEL = "unless the workflow explicitly bumped it"

_GENERATOR_KWARGS = dict(
    workflow_id="wf-1", repo="o/r", base_ref="main",
    integration_ref="clams/integration/wf-1")


def _manifest_brief() -> dict:
    return build_resolution_brief(
        **_GENERATOR_KWARGS, conflicted=["package.json"],
        detail="CONFLICT (content): Merge conflict in package.json")


def _plain_brief() -> dict:
    return build_resolution_brief(
        **_GENERATOR_KWARGS, conflicted=["docker-compose.yml"],
        detail="CONFLICT (content): Merge conflict in docker-compose.yml")


def _brief_text(brief: dict) -> str:
    return "\n".join(v for v in brief.values() if isinstance(v, str))


# (a) the generator: build_resolution_brief's returned string carries the
# scalar tie-break sentinel and keeps the both-sides guidance.

def test_build_resolution_brief_carries_scalar_rule_and_both_sides():
    objective = _manifest_brief()["objective"]
    assert SENTINEL in objective
    assert "preserving BOTH sides" in objective


def test_build_resolution_brief_records_deviation_reason():
    objective = _manifest_brief()["objective"]
    assert "record the reason in the resolution notes" in objective


def test_scalar_rule_names_the_package_json_version_example():
    objective = _manifest_brief()["objective"]
    assert "version" in objective and "package.json" in objective


def test_sentinel_present_without_manifest_and_no_manifest_wording():
    # The scalar rule is general: it is emitted even when no manifest is
    # conflicted — and such a brief must stay free of manifest wording.
    objective = _plain_brief()["objective"]
    assert SENTINEL in objective
    assert "preserving BOTH sides" in objective
    assert "package.json" not in _brief_text(_plain_brief())


def test_sentinel_appears_exactly_once_in_generated_brief():
    # The rule is one constant so the brief never carries a second copy.
    assert SENTINEL in _brief_text(_manifest_brief())
    assert _brief_text(_manifest_brief()).count(SENTINEL) == 1
    assert SCALAR_TIE_BREAK_RULE.count(SENTINEL) == 1


def test_rule_text_lives_in_the_generator_source():
    source = Path(merge_conflict_brief.__file__).read_text(encoding="utf-8")
    assert SENTINEL in source


def test_report_instruction_is_generator_owned_not_call_site():
    # The structured MERGE_RESOLUTION report instruction is generator-owned:
    # every resolution objective ends with it — manifest conflict or not —
    # and no inline copy of its text survives at the review.py call site.
    for brief in (_manifest_brief(), _plain_brief()):
        objective = brief["objective"]
        assert "MERGE_RESOLUTION:" in objective
        assert objective.endswith(
            merge_conflict_brief.RESOLUTION_REPORT_INSTRUCTIONS)
    review_source = Path(review.__file__).read_text(encoding="utf-8")
    assert (merge_conflict_brief.RESOLUTION_REPORT_INSTRUCTIONS
            not in review_source)


# (b) the production call site: review._resolution_plan must obtain its
# brief from build_resolution_brief, so its emitted brief carries the
# same sentinel.

def test_resolution_plan_emits_brief_from_generator(db):
    s = Settings(_env_file=None)
    pid = repo_projects.upsert_project(db, "o/r")
    wf = repo_workflows.create_workflow(db, pid, "adhoc", "g")
    repo_workflows.set_status(db, wf, "done")
    conflicted = ["package.json"]
    detail = "CONFLICT (content): Merge conflict in package.json"
    built = _resolution_plan(db, wf, repo_workflows.get_workflow(db, wf), s,
                             conflicted=conflicted, detail=detail)
    assert built is not None
    _goal, plan = built
    brief = plan["tasks"][0]["brief"]
    assert SENTINEL in brief["objective"]
    assert "preserving BOTH sides" in brief["objective"]
    # the call site does not bypass the generator: what it emits is exactly
    # what build_resolution_brief returns for the same conflict context
    assert brief == build_resolution_brief(
        workflow_id=wf, repo="o/r", base_ref="main",
        integration_ref=contracts.integration_branch(wf),
        conflicted=conflicted, detail=detail)
    assert (brief["objective"] == build_resolution_objective(
        workflow_id=wf, base_ref="main",
        integration_ref=contracts.integration_branch(wf),
        conflicted=conflicted, detail=detail))
