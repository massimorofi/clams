"""Per-issue evidence traceability for the gate/test-contract epic.

The task contract records per-issue evidence *only* as in-repo test names —
no GitHub issue is mutated. That makes this suite the sole evidence record,
so this module pins the record itself:

* every child issue of the epic is cited by at least one test file under
  ``tests/`` (the citation is the issue token in a docstring or comment),
  and that citing file defines at least one ``def test_`` — evidence is a
  real collected test, not prose;
* every selector of the gate's ``-k`` verification command matches at least
  one collected test. The pin is static and sound: a selector appearing in a
  test file's path or in one of its ``test_`` function names is exactly what
  ``-k`` matches against (module and function keywords), so a pass here
  proves the live command collects ≥1 test per selector.

If an evidence suite is renamed or deleted without moving its citation, or a
selector loses its last matching test, the epic loses its proof trail and
this test fails — which is the point.

This module deliberately never writes the issue tokens themselves (the
numbers live as ints below), so it cannot satisfy its own citation scan:
every citation must come from the evidence suites it audits.
"""
from __future__ import annotations

import re
from pathlib import Path

TESTS = Path(__file__).resolve().parents[1]

#: the epic's child issues; each must have ≥1 citing test file under tests/
EPIC_ISSUES = (518, 519, 517, 495, 501, 522, 523, 494, 506, 528, 529, 530,
               531, 516)

#: the -k selectors of the gate's second verification command
GATE_K_SELECTORS = (
    "gate_env_setup", "taxonomy", "exit_137", "clean_tree",
    "untracked_or_ignored", "baseline_preexisting", "underscore_filename",
    "pre_dispatch", "semantics_check", "frontend_runner",
    "transcript_budget", "env_failure_not_task",
)

_TEST_DEF_RE = re.compile(r"^def (test_\w+)", re.M)


def _test_files() -> list[Path]:
    return sorted(p for p in TESTS.rglob("*.py") if p.name.startswith("test_"))


def _citing_files(issue: int) -> list[Path]:
    """Test files that cite ``issue`` with a word-bounded ``#NNN`` token and
    actually define a test function."""
    token = re.compile(rf"#{issue}\b")
    out = []
    for path in _test_files():
        text = path.read_text(encoding="utf-8", errors="replace")
        if token.search(text) and _TEST_DEF_RE.search(text):
            out.append(path)
    return out


def test_issue_evidence_every_epic_issue_has_citing_tests():
    missing = [issue for issue in EPIC_ISSUES
               if not _citing_files(issue)]
    assert not missing, (
        f"epic issues {missing} have no citing test file under tests/; "
        "per-issue evidence is in-repo test names, so each issue must be "
        "cited by the suite that evidences it"
    )


def test_issue_evidence_citations_point_at_collected_locations():
    """Each issue has ≥1 citing file in a collected suite directory.

    Top-level ``tests/*.py`` is outside ``testpaths`` (the focused-suite
    location is ``tests/unit``), so an issue whose only citation lives at the
    top level would have evidence that never runs in the gate's first
    command. Each issue must be cited from a file in a suite subdirectory
    (``unit``/``contract``/``integration``/``chaos``).
    """
    offenders: list[str] = []
    for issue in EPIC_ISSUES:
        cited = _citing_files(issue)
        assert cited, f"#{issue} has no citing test file"
        if not any(len(p.relative_to(TESTS).parts) >= 2 for p in cited):
            offenders.append(str(issue))
    assert not offenders, (
        f"issues cited only from uncollected top-level files: {offenders}"
    )


def test_issue_evidence_every_gate_k_selector_matches_a_collected_test():
    files = _test_files()
    names_by_file = {
        p: [m.group(1) for m in _TEST_DEF_RE.finditer(
            p.read_text(encoding="utf-8", errors="replace"))]
        for p in files
    }
    unmatched = []
    for sel in GATE_K_SELECTORS:
        hit = any(sel in str(p.relative_to(TESTS)) or any(
            sel in name for name in names) for p, names in names_by_file.items())
        if not hit:
            unmatched.append(sel)
    assert not unmatched, (
        f"-k selectors with no matching test file or test function: "
        f"{unmatched}; the gate command would collect zero tests for them"
    )
