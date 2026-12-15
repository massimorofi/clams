"""Near-budget transcript warning: fires on crossing, silent below, once per crossing.

The #531 regression suite: the executor receives the approaching-budget
warning at the configured threshold and not before.

Focused unit tests for the warning emitted to the executor when cumulative
command output approaches the transcript budget (``budget × warn_fraction``)
before hard pruning occurs. The warning names both the threshold and the
session's current output size, and fires only once per crossing — a session
that stays near budget is not nagged on every prompt, while a fresh crossing
(a rolled-over session starting from zero) warns again.
"""
from __future__ import annotations

from clams.executor.budget import WARNING_HEADER, TranscriptBudget


def test_warning_fires_when_output_crosses_warn_threshold():
    """Crossing budget × warn_fraction emits the warning, naming the
    threshold and the current output size."""
    tb = TranscriptBudget(budget_chars=1000, warn_fraction=0.8)  # threshold 800
    tb.add("s", 850)  # cumulative command output crosses the warn threshold
    warning = tb.warning_for("s")
    assert warning, "warning must fire once output crosses the warn threshold"
    assert warning.startswith(WARNING_HEADER)
    assert "800 chars" in warning, "warning must state the warn threshold"
    assert "850 chars" in warning, "warning must state the current output size"


def test_no_warning_below_threshold():
    """Output that stays under budget × warn_fraction never warns."""
    tb = TranscriptBudget(budget_chars=1000, warn_fraction=0.8)  # threshold 800
    tb.add("s", 799)  # just under the threshold
    assert tb.warning_for("s") == "", "no warning below the warn threshold"


def test_warns_only_once_per_crossing():
    """The first call after crossing warns; later calls on the same crossing
    stay silent, even as usage keeps growing."""
    tb = TranscriptBudget(budget_chars=1000, warn_fraction=0.8)
    tb.add("s", 850)
    assert tb.warning_for("s") != "", "first call after crossing must warn"
    assert tb.warning_for("s") == "", "same crossing must not warn twice"
    tb.add("s", 500)  # still the same crossing: no repeat warning
    assert tb.warning_for("s") == ""


def test_fresh_crossing_arms_the_warning_again():
    """A rolled-over session (new ref, usage starting at zero) is a fresh
    crossing and warns on its own threshold."""
    tb = TranscriptBudget(budget_chars=1000, warn_fraction=0.8)
    tb.add("sess-1", 900)
    assert tb.warning_for("sess-1") != ""
    assert tb.warning_for("sess-1") == "", "sess-1 already warned this crossing"
    tb.add("sess-2", 900)  # new session crosses: warns again
    assert tb.warning_for("sess-2") != ""
