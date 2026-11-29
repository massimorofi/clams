"""The §8.2 context capsule: fixed sections, budgets, drop order, attribution.

The four acceptance criteria are each a named test here:

* ``test_two_renders_of_the_same_events_are_byte_identical``
* ``test_total_tokens_never_exceed_the_budget``
* ``test_overflow_line_appears_when_events_exceed_the_budget``
* ``test_advisory_section_is_present_only_when_advisories_are_supplied``
"""
from __future__ import annotations

import re
from types import SimpleNamespace

from clams.context import capsule
from clams.context.capsule import (DEFAULT_SECTION_BUDGETS, SECTION_ORDER,
                                   SECTION_TITLES, Capsule, build_capsule,
                                   count_tokens, render)
from clams.context.events import ContextEvent

ATTR_RE = re.compile(r" \((t\d+|attempt \d+|advisory)\)$")
MARKER_RE = re.compile(r"^- \.\.\. \d+ more \(truncated\)$")


def ev(kind, title, body="", **kw):
    kw.setdefault("workflow_id", "wf-1")
    return ContextEvent(kind=kind, title=title, body=body, **kw)


def sample_events():
    """A fresh (never shared) event list covering every section of a capsule."""
    return [
        ev("objective", "Ship password reset", "Reset by email link.",
           task_id="t1", seq=1),
        ev("change", "Added reset token table", task_id="t1", seq=2),
        ev("change", "Wired the mailer transport", task_id="t2", seq=3),
        ev("checkpoint", "Reset request endpoint green", task_id="t2", seq=4),
        ev("decision", "Use SQLite over Postgres", "One writer, no network hop.",
           task_id="t2", payload={"key": "store"}, seq=5),
        ev("convention", "Never log raw tokens", task_id="t3", seq=6),
        ev("plan", "Implement the confirm handler", "Validate the token, then "
           "rotate the password.", task_id="t4", seq=7),
        ev("failure", "confirm handler raised KeyError", "KeyError: 'token'",
           task_id="t4", payload={"attempt": 2}, seq=8),
    ]


ADVISORIES = [{"title": "prefer uv", "body": "pip is slow in this image."}]


def content_lines(text):
    return [line for line in text.split("\n") if line.startswith("- ")]


def section_body(text, name):
    """The lines under one section header (stopping at the next header)."""
    header = SECTION_TITLES[name]
    if header not in text:
        return []
    block = text.split(header, 1)[1]
    out = []
    for line in block.split("\n"):
        if line.startswith("## "):
            break
        if line.startswith("- "):
            out.append(line)
    return out


# ------------------------------------------------------- acceptance criteria
def test_two_renders_of_the_same_events_are_byte_identical():
    first = render(sample_events(), 2000, memories=ADVISORIES)
    second = render(sample_events(), 2000, memories=ADVISORIES)
    assert first.encode("utf-8") == second.encode("utf-8")
    # A render must not depend on the identity of the list either.
    events = sample_events()
    snapshot = [(e.kind, e.title, e.task_id, dict(e.payload)) for e in events]
    assert render(events, 2000, memories=ADVISORIES).encode() == \
        first.encode("utf-8")
    # ... and it must not mutate the events it was handed.
    assert [(e.kind, e.title, e.task_id, dict(e.payload)) for e in events] == \
        snapshot


def test_total_tokens_never_exceed_the_budget():
    events = sample_events() + [
        ev("change", f"Completed step {i}", "x" * 40, task_id=f"t{i}",
           seq=100 + i)
        for i in range(5, 40)
    ]
    for budget in (1, 3, 7, 20, 40, 80, 120, 200, 320, 500, 777, 1000, 2000):
        text = render(events, budget, memories=ADVISORIES)
        assert count_tokens(text) <= budget, (budget, count_tokens(text), text)


def test_overflow_line_appears_when_events_exceed_the_budget():
    events = [ev("objective", "Ship password reset", task_id="t1")]
    events += [ev("change", f"Completed step {i}", task_id=f"t{i}", seq=10 + i)
               for i in range(1, 30)]
    assert MARKER_RE.search(render(events, 20_000)) is None
    text = render(events, 200)
    markers = [line for line in text.split("\n") if MARKER_RE.match(line)]
    assert markers, text
    # One section's overflow is exactly one line, not one per dropped entry.
    assert len(section_body(text, "ledger")) == \
        len([line for line in section_body(text, "ledger")
             if not MARKER_RE.match(line)]) + 1
    assert markers[0].startswith("- ... ")
    assert markers[0].endswith(" more (truncated)")


def test_advisory_section_is_present_only_when_advisories_are_supplied():
    events = sample_events()
    without = render(events, 2000)
    assert "Advisory" not in without
    assert SECTION_TITLES["advisory"] not in without

    with_advisory = render(events, 2000, memories=ADVISORIES)
    assert SECTION_TITLES["advisory"] in with_advisory
    assert "prefer uv: pip is slow in this image. (advisory)" in with_advisory
    assert all(line.endswith("(advisory)")
               for line in section_body(with_advisory, "advisory")
               if not MARKER_RE.match(line))
    # An empty advisory iterable is "not supplied", not an empty section.
    assert "Advisory" not in render(events, 2000, memories=[])


# ------------------------------------------------------------- section order
def test_sections_are_rendered_in_the_fixed_order():
    text = render(sample_events(), 2000, memories=ADVISORIES)
    positions = [text.index(SECTION_TITLES[name]) for name in SECTION_ORDER]
    assert positions == sorted(positions)
    assert SECTION_ORDER == ("workflow", "ledger", "decisions", "current",
                             "failure", "advisory")


def test_every_section_is_present_when_there_is_content_for_it():
    text = render(sample_events(), 2000, memories=ADVISORIES)
    for name in SECTION_ORDER:
        assert SECTION_TITLES[name] in text, name


def test_sections_without_content_are_omitted_rather_than_left_empty():
    text = render([ev("change", "Added the token table", task_id="t1")], 2000)
    assert SECTION_TITLES["ledger"] in text
    assert SECTION_TITLES["failure"] not in text
    assert SECTION_TITLES["current"] not in text


# ------------------------------------------------------------------ budgets
def test_default_section_budgets_match_the_spec():
    assert DEFAULT_SECTION_BUDGETS == {"workflow": 150, "ledger": 600,
                                       "decisions": 500, "current": 400,
                                       "failure": 400, "advisory": 300}
    assert capsule.section_budgets(None) == DEFAULT_SECTION_BUDGETS


def test_section_budgets_are_overridable_via_settings():
    settings = SimpleNamespace(context_section_budgets={"ledger": 60,
                                                        "advisory": 20})
    budgets = capsule.section_budgets(settings)
    assert budgets["ledger"] == 60 and budgets["advisory"] == 20
    assert budgets["decisions"] == DEFAULT_SECTION_BUDGETS["decisions"]

    events = [ev("objective", "Ship password reset", task_id="t1")]
    events += [ev("change", f"Completed step {i}", task_id=f"t{i}", seq=10 + i)
               for i in range(1, 30)]
    text = render(events, 20_000, settings=settings)
    ledger_cost = count_tokens(SECTION_TITLES["ledger"]) + sum(
        count_tokens(line) for line in section_body(text, "ledger"))
    assert ledger_cost <= 60
    # A plain mapping works too, and unknown keys are ignored.
    assert capsule.section_budgets(
        {"ledger": 12})["ledger"] == 12
    assert capsule.section_budgets(
        {"context_section_budgets": {"nonsense": 5, "current": 9}}
    )["current"] == 9


def test_a_section_that_fits_its_own_budget_has_no_overflow_line():
    text = render(sample_events(), 20_000, memories=ADVISORIES)
    assert not any(MARKER_RE.match(line) for line in text.split("\n"))
    assert build_capsule(sample_events(), 20_000).truncated is False


# --------------------------------------------------------------- drop order
def test_overall_overflow_drops_the_oldest_ledger_entries_first():
    events = sample_events() + [
        ev("change", f"Completed step {i}", task_id=f"t{i}", seq=100 + i)
        for i in range(5, 20)
    ]
    full = build_capsule(events, 20_000, memories=ADVISORIES)
    # Tighten the total just enough that the ledger has to give.
    tight = build_capsule(events, full.tokens - 40, memories=ADVISORIES)
    assert tight.truncated
    ledger = section_body(tight.text, "ledger")
    assert any(MARKER_RE.match(line) for line in ledger)
    # The oldest completed steps are the ones that went.
    assert "Completed step 5" not in tight.text
    assert "Completed step 19" in tight.text
    # Nothing outside the ledger was touched: the other sections are intact.
    for name in ("workflow", "decisions", "current", "failure", "advisory"):
        assert section_body(tight.text, name) == section_body(full.text, name)
    assert count_tokens(tight.text) <= tight.budget_tokens


def test_ledger_keeps_its_newest_entries_when_trimmed_by_its_own_budget():
    events = [ev("objective", "Ship password reset", task_id="t1")]
    events += [ev("change", f"Completed step {i}", task_id=f"t{i}", seq=10 + i)
               for i in range(1, 25)]
    text = render(events, 20_000,
                  settings={"ledger": 90, "workflow": 150})
    ledger = [line for line in section_body(text, "ledger")
              if not MARKER_RE.match(line)]
    assert ledger, text
    assert "Completed step 24" in ledger[-1]
    assert not any("Completed step 1 " in line for line in ledger)


# -------------------------------------------------------------------- dedup
def test_decisions_are_deduped_by_key_with_the_newest_winning():
    events = [
        ev("decision", "Use SQLite over Postgres", "cheap", task_id="t1",
           payload={"key": "store"}, seq=1),
        ev("decision", "Use Vitess over SQLite", "scale", task_id="t2",
           payload={"key": "store"}, seq=2),
        ev("decision", "Use JWT sessions", task_id="t2",
           payload={"key": "sessions"}, seq=3),
    ]
    text = render(events, 2000)
    decisions = section_body(text, "decisions")
    assert len(decisions) == 2
    assert any("Use Vitess over SQLite" in line for line in decisions)
    assert not any("Use SQLite over Postgres" in line for line in decisions)
    assert any("Use JWT sessions" in line for line in decisions)


def test_decisions_without_an_explicit_key_dedup_on_title():
    events = [
        ev("convention", "Never log raw tokens", "first", task_id="t1", seq=1),
        ev("convention", "Never log raw tokens", "restated", task_id="t2",
           seq=2),
    ]
    decisions = section_body(render(events, 2000), "decisions")
    assert len(decisions) == 1
    assert "restated" in decisions[0]


# -------------------------------------------------------------- attribution
def test_every_content_line_is_attributable():
    text = render(sample_events(), 2000, memories=ADVISORIES)
    lines = [line for line in content_lines(text)
             if not MARKER_RE.match(line)]
    assert lines
    for line in lines:
        assert ATTR_RE.search(line), line


def test_attributions_use_task_number_attempt_and_advisory():
    text = render(sample_events(), 2000, memories=ADVISORIES)
    assert "(t1)" in text and "(t4)" in text
    assert "(attempt 2)" in text
    assert "(advisory)" in text


def test_failure_lines_are_attributed_by_attempt_number():
    events = [ev("failure", "boom", "traceback", task_id="t7",
                 payload={"attempt": 3})]
    failure = section_body(render(events, 2000), "failure")
    assert failure == ["- boom: traceback (attempt 3)"]


def test_failures_default_to_attempt_one():
    events = [ev("failure", "boom", task_id="t7")]
    assert section_body(render(events, 2000), "failure") == ["- boom (attempt 1)"]


def test_non_numeric_task_ids_still_get_a_task_number():
    events = [ev("change", "Added the mailer", task_id="mailer-slice"),
              ev("change", "Added the token table", task_id="token-slice")]
    ledger = section_body(render(events, 2000), "ledger")
    assert ledger[0].endswith("(t1)") and ledger[1].endswith("(t2)")


# --------------------------------------------------------- advisory wording
def test_advisory_block_is_explicitly_not_authoritative():
    text = render(sample_events(), 2000, memories=ADVISORIES)
    header = next(line for line in text.split("\n")
                  if line.startswith("## Advisory"))
    assert "not authoritative" in header
    assert SECTION_TITLES["advisory"] == header


def test_advisory_memories_accept_events_mappings_and_strings():
    text = render(sample_events(), 2000,
                  memories=[ev("convention", "Use uv", "pip is slow"),
                            {"title": "Style", "body": "no abbreviations"},
                            "plain hint"])
    advisory = section_body(text, "advisory")
    assert [line.rsplit(" ", 1)[1] for line in advisory] == ["(advisory)"] * 3
    assert any("- plain hint (advisory)" == line for line in advisory)


# ------------------------------------------------------------------- purity
def test_render_is_a_pure_function_of_its_arguments():
    """No I/O, no clock, no model: the module must not reach outside itself."""
    source = open(capsule.__file__, encoding="utf-8").read()
    body = source.split('"""', 2)[2] if source.count('"""') >= 2 else source
    for forbidden in ("import time", "import datetime", "from datetime",
                      "import random", "uuid", "open(", "socket", "requests",
                      "subprocess", "os.environ", "llm", "claudio_client"):
        assert forbidden not in body, forbidden


def test_empty_input_renders_nothing():
    assert render([], 2000) == ""
    assert build_capsule([], 2000).text == ""


def test_zero_budget_renders_nothing_and_stays_within_budget():
    assert render(sample_events(), 0) == ""
    assert count_tokens(render(sample_events(), 0)) <= 0


def test_tiny_budget_still_respects_the_cap():
    for budget in (1, 2, 4, 6, 9):
        text = render(sample_events(), budget, memories=ADVISORIES)
        assert count_tokens(text) <= budget, (budget, text)


# -------------------------------------------------------------- Capsule type
def test_build_capsule_exposes_the_render_metadata():
    capsule_obj = build_capsule(sample_events(), 2000, memories=ADVISORIES)
    assert isinstance(capsule_obj, Capsule)
    assert capsule_obj.text == render(sample_events(), 2000,
                                      memories=ADVISORIES)
    assert str(capsule_obj) == capsule_obj.text
    assert capsule_obj.tokens == count_tokens(capsule_obj.text)
    assert capsule_obj.budget_tokens == 2000
    assert capsule_obj.within_budget
    assert capsule_obj.truncated is False
    assert capsule_obj.dropped_entries == 0
    assert capsule_obj.section_names == SECTION_ORDER
    assert capsule_obj.has_section("failure")
    assert not capsule_obj.has_section("nonexistent")
    assert capsule_obj.lines("failure") == \
        ("- confirm handler raised KeyError: KeyError: 'token' (attempt 2)",)
    assert capsule_obj.lines("nonexistent") == ()
    assert dict(capsule_obj.section_budgets)["ledger"] == 600


def test_capsule_reports_truncation_and_dropped_count():
    events = [ev("change", f"Completed step {i}", task_id=f"t{i}", seq=10 + i)
              for i in range(1, 30)]
    capsule_obj = build_capsule(events, 200)
    assert capsule_obj.truncated is True
    assert capsule_obj.dropped_entries > 0
    assert capsule_obj.tokens <= capsule_obj.budget_tokens
    marker = next(line for line in capsule_obj.text.split("\n")
                  if MARKER_RE.match(line))
    assert int(marker.split()[2]) == capsule_obj.dropped_entries
