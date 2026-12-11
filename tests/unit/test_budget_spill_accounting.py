"""Spill ↔ budget glue: spilled output is accounted at its full size.

The spill work (``EvidenceGate._record_output``) keeps only a bounded
``output_tail`` in the transcript entry but records the complete length as
``output_chars``; the session budget (``clams.executor.budget``) must count
that complete length, so a session that printed megabytes warns even though
the transcript only kept the excerpts. ``evidence_output_chars`` is the
bridge between the two halves and had no direct test; these pin it, the
crossing it drives end to end (evidence → full-size accounting → warning),
the settings fallbacks, and the re-arm on falling back below the threshold.
"""
from __future__ import annotations

from clams.executor.budget import (
    DEFAULT_TRANSCRIPT_BUDGET_CHARS,
    DEFAULT_WARN_FRACTION,
    WARNING_HEADER,
    TranscriptBudget,
    budget_warning_text,
    evidence_output_chars,
)


def _run_check(**fields):
    entry = {"check": "run", "ok": True}
    entry.update(fields)
    return entry


def test_spilled_output_counted_at_full_size_not_excerpt():
    """A spilled entry contributes ``output_chars`` (the full size), not the
    bounded ``output_tail`` the transcript actually kept."""
    evidence = {"checks": [
        _run_check(output_tail="x" * 50, output_tail_truncated=True,
                   output_chars=4000),
    ]}
    assert evidence_output_chars(evidence) == 4000


def test_unspilled_output_counted_at_tail_length():
    """Normal-sized output has no ``output_chars``; its tail is the whole
    output, so the excerpt length is the true contribution."""
    evidence = {"checks": [
        _run_check(output_tail="y" * 120),
    ]}
    assert evidence_output_chars(evidence) == 120


def test_non_run_checks_and_malformed_entries_are_ignored():
    """Only ``run:`` entries are command output; missing evidence, empty
    checks and non-dict entries contribute nothing and never raise."""
    evidence = {"checks": [
        _run_check(output_tail="a" * 10, output_chars=99),
        {"check": "diff", "output_tail": "b" * 500},
        "not-a-dict",
        _run_check(output_tail=""),          # empty tail, no output_chars
        _run_check(output_tail="c", output_chars=0),   # zero/negative ignored
        _run_check(output_tail="d", output_chars=-5),
        _run_check(output_tail="e", output_chars="77"),  # non-numeric ignored
    ]}
    # 99 (spilled, full size) + 0 (empty tail) + 1 (len "c": output_chars=0
    # falls back to tail) + 1 (len "d") + 1 (len "e": string output_chars
    # falls back to tail)
    assert evidence_output_chars(evidence) == 99 + 0 + 1 + 1 + 1
    assert evidence_output_chars(None) == 0
    assert evidence_output_chars({}) == 0
    assert evidence_output_chars({"checks": None}) == 0


def test_spilled_output_drives_session_across_warn_threshold():
    """End-to-end glue: gate evidence with one oversized (spilled) command
    feeds the session budget at full size and trips the near-budget warning
    that the bounded excerpts alone would have hidden."""
    budget = TranscriptBudget(budget_chars=1000, warn_fraction=0.8)  # 800
    evidence = {"checks": [
        # transcript kept only 60 chars, but the command printed 900
        _run_check(output_tail="z" * 60, output_tail_truncated=True,
                   output_chars=900),
    ]}
    excerpt_only = sum(len(c.get("output_tail") or "")
                       for c in evidence["checks"])
    assert excerpt_only < budget.threshold, (
        "counting only excerpts must NOT trip the warning — that is the bug "
        "this pins the absence of")
    used = budget.add("sess-1", evidence_output_chars(evidence))
    assert used == 900
    warning = budget.warning_for("sess-1")
    assert warning.startswith(WARNING_HEADER)
    assert "900 chars" in warning, "warning must name the full produced size"
    assert budget.warning_for("sess-1") == "", "once per crossing still holds"


def test_falling_back_below_threshold_rearms_the_warning():
    """A session whose accounted usage drops back under the threshold (e.g.
    its transcript was compacted) re-arms: the next crossing warns again."""
    tb = TranscriptBudget(budget_chars=1000, warn_fraction=0.8)
    tb.add("s", 850)
    assert tb.warning_for("s") != ""
    assert tb.warning_for("s") == ""
    # simulate the session shrinking below the threshold and crossing again
    tb._usage["s"] = 100
    assert tb.warning_for("s") == "", "below threshold: silent"
    tb.add("s", 750)  # back across 800: fresh crossing
    assert tb.warning_for("s") != "", "re-crossing after fallback must re-warn"


def test_from_settings_uses_defaults_when_attributes_absent():
    class _Bare:
        pass

    tb = TranscriptBudget.from_settings(_Bare())
    assert tb.budget_chars == DEFAULT_TRANSCRIPT_BUDGET_CHARS
    assert tb.warn_fraction == DEFAULT_WARN_FRACTION


def test_from_settings_reads_configured_values():
    class _Cfg:
        transcript_budget_chars = 5000
        transcript_warn_fraction = 0.5

    tb = TranscriptBudget.from_settings(_Cfg())
    assert tb.threshold == 2500
    tb.add("s", 2500)
    assert tb.warning_for("s") != ""


def test_non_positive_budget_disables_the_warning_entirely():
    """A configured-away budget (<= 0) never warns, however verbose the
    session gets — the accounting keeps working, the injection stops."""
    tb = TranscriptBudget(budget_chars=0)
    assert not tb.enabled
    tb.add("s", 10 ** 9)
    assert tb.warning_for("s") == ""
    assert tb.is_near_budget("s") is False


def test_warning_text_reports_full_percentage_of_budget():
    text = budget_warning_text(used=200_000, budget=250_000, threshold=200_000)
    assert "80% used" in text
    assert text.startswith(WARNING_HEADER)
