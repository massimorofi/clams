"""Source/docs co-conflict detection in the landing conflict-resolution flow.

When a landing's conflict set contains at least one source file (under
``src/``) *and* at least one documentation file (``README.md`` or
``docs/*.md``), the conflicting docs are flagged for re-verification against
the resolved code and an explicit ``Docs re-verification`` step is surfaced
in the preview/wizard output. Source-only or docs-only conflict sets emit no
such step.

Runnable without installation: ``PYTHONPATH=src python -m pytest
tests/test_docs_coclict.py -q``.
"""
from __future__ import annotations

import pytest

from clams_admin import wizard
from clams_admin.model import Deployment
from clams_admin.preview import (
    DOCS_REVERIFICATION_TITLE,
    detect_docs_reverification,
    docs_reverification_step,
    is_docs_conflict,
    is_source_conflict,
)

MIXED_CONFLICTS = [
    "src/clams/executor/worktree.py",
    "docs/landing.md",
    "README.md",
]


# --------------------------------------------------------------------------
# (a) mixed source + docs conflict set -> flag naming the doc paths
# --------------------------------------------------------------------------
def test_mixed_source_and_docs_conflict_flags_docs():
    flagged = detect_docs_reverification(MIXED_CONFLICTS)
    assert flagged == ["README.md", "docs/landing.md"]


def test_mixed_conflict_step_lists_doc_paths():
    step = docs_reverification_step(MIXED_CONFLICTS)
    assert step is not None
    assert step[0] == DOCS_REVERIFICATION_TITLE
    body = "\n".join(step)
    assert "README.md" in body
    assert "docs/landing.md" in body


# --------------------------------------------------------------------------
# (b) source-only conflict set -> no flag
# --------------------------------------------------------------------------
def test_source_only_conflict_set_yields_no_flag():
    conflicts = ["src/clams/executor/worktree.py", "src/clams_admin/preview.py"]
    assert detect_docs_reverification(conflicts) == []
    assert docs_reverification_step(conflicts) is None


# --------------------------------------------------------------------------
# (c) docs-only conflict set -> no flag
# --------------------------------------------------------------------------
def test_docs_only_conflict_set_yields_no_flag():
    conflicts = ["README.md", "docs/landing.md", "docs/guide.md"]
    assert detect_docs_reverification(conflicts) == []
    assert docs_reverification_step(conflicts) is None


# --------------------------------------------------------------------------
# classification details
# --------------------------------------------------------------------------
def test_path_classification():
    assert is_source_conflict("src/clams/db.py")
    assert not is_source_conflict("docs/src.md")
    assert not is_source_conflict("src")
    assert is_docs_conflict("README.md")
    assert is_docs_conflict("docs/nested/guide.md")
    assert not is_docs_conflict("docs/notes.txt")
    # a README under src/ is source, not docs
    assert is_source_conflict("src/clams/README.md")
    assert not is_docs_conflict("src/clams/README.md")


def test_no_conflicts_means_no_step():
    assert docs_reverification_step(None) is None
    assert detect_docs_reverification([]) == []


# --------------------------------------------------------------------------
# wizard wiring: the Review step surfaces the docs re-verification step
# --------------------------------------------------------------------------
class _FakeConsole:
    """Minimal console stand-in: replays scripted answers, records prints."""

    def __init__(self, answers):
        self._answers = list(answers)
        self.printed: list[str] = []

    def ask(self, prompt, choices=None, default=None):
        if self._answers:
            return self._answers.pop(0)
        return default if default is not None else ""

    def print(self, *args, **kwargs):
        self.printed.append(" ".join(str(a) for a in args))

    def print_err(self, *args, **kwargs):
        self.print(*args)

    def rule(self, *args, **kwargs):
        self.print(*args)


def _section_answers() -> list[str]:
    """One plausible answer per wizard question, then Cancel at Review."""
    answers: list[str] = []
    for _, questions in wizard.SECTIONS:
        for question in questions:
            if question.secret:
                continue  # prompted via getpass, not console.ask
            if question.choices:
                answers.append(question.choices[0])
            elif question.kind == "int":
                answers.append("1")
            elif question.kind == "bool":
                answers.append("yes")
            elif question.kind == "list":
                answers.append("a, b")
            else:
                answers.append("x")
    answers.append("Cancel")
    return answers


def _run_review(console, conflicts, monkeypatch):
    monkeypatch.setattr(wizard.getpass, "getpass", lambda prompt="": "")
    action, _deployment = wizard.run_wizard(
        Deployment(), console, conflicts=conflicts
    )
    assert action == "cancel"
    return "\n".join(console.printed)


def test_wizard_surfaces_docs_reverification_step(monkeypatch):
    console = _FakeConsole(_section_answers())
    output = _run_review(console, MIXED_CONFLICTS, monkeypatch)
    assert DOCS_REVERIFICATION_TITLE in output
    assert "README.md" in output
    assert "docs/landing.md" in output


def test_wizard_omits_step_for_source_only_conflicts(monkeypatch):
    console = _FakeConsole(_section_answers())
    output = _run_review(
        console, ["src/clams/executor/worktree.py"], monkeypatch
    )
    assert DOCS_REVERIFICATION_TITLE not in output
