"""Child-issue coverage map pin.

The goal epic's acceptance criteria require an in-repo coverage map naming,
for every child issue of the epic, the test node id that exercises it or an
explicit ``not-planned`` note. A prose claim like that rots silently the
moment a suite is renamed or deleted, so the claim lives as data —
``docs/child-issue-coverage-map.md`` — and this module is the machine
check over it:

* every child issue id appears in the map **exactly once** (no gaps, no
  duplicates, no stray mentions in prose);
* every entry is either a pytest node id or an explicit ``not-planned:``
  note — the map can never silently drop an issue;
* every referenced node id is **actually collected by pytest** (a renamed
  or deleted test fails here, not in the next gate run);
* the file owning a node id cites the issue it covers, so a row cannot
  point at an unrelated test to satisfy the pin.

Stdlib + pytest only; the collection check shells out to
``pytest --collect-only`` once per module (a few seconds) rather than
trusting the map's own bookkeeping.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
MAP_PATH = REPO_ROOT / "docs" / "child-issue-coverage-map.md"

#: The goal epic's full child list. Each id must appear exactly once in the
#: map — implemented (node id) or explicitly not-planned.
CHILD_ISSUES = (
    407, 408, 491, 492, 493,
    494, 495, 496, 499, 500, 501, 502, 503, 504, 505, 506, 507, 508, 509,
    510, 511, 512, 516, 517, 518, 519, 522, 523, 524, 525, 527, 528, 529,
    530, 531,
)

#: Directories pytest actually collects (pyproject testpaths). A node id
#: outside these is never run, so it may not carry coverage.
COLLECTED_TEST_DIRS = (
    "tests/unit", "tests/contract", "tests/integration", "tests/chaos",
    "tests_admin",
)

_ROW_RE = re.compile(r"^\|\s*#(\d+)\s*\|\s*([^|]*?)\s*\|\s*([^|]*?)\s*\|\s*$")
_NODE_RE = re.compile(r"^`(tests/[^:]+\.py::[^`]+)`$")
_NOT_PLANNED_RE = re.compile(r"^not-planned:\s*\S")


def _map_text_and_rows() -> tuple[str, list[tuple[int, str, str]]]:
    """Raw map text plus its parsed ``(issue, track, entry)`` rows."""
    assert MAP_PATH.is_file(), (
        f"coverage map missing at {MAP_PATH} — the epic's child-issue "
        "coverage claim must live in the repo, not only in prose")
    text = MAP_PATH.read_text(encoding="utf-8")
    rows = [(int(m.group(1)), m.group(2), m.group(3))
            for m in (_ROW_RE.match(line) for line in text.splitlines()) if m]
    return text, rows


@pytest.fixture(scope="module")
def collected_node_ids() -> set[str]:
    """Every test node id pytest collects from the repo's testpaths."""
    env = dict(os.environ)
    env.pop("PYTEST_CURRENT_TEST", None)
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "tests",
         "-p", "no:cacheprovider"],
        cwd=REPO_ROOT, capture_output=True, text=True, env=env, timeout=600,
    )
    ids = {line.strip() for line in proc.stdout.splitlines() if "::" in line}
    assert ids, (
        f"inner pytest --collect-only produced no node ids "
        f"(exit {proc.returncode}):\n{proc.stdout[-1500:]}\n{proc.stderr[-1500:]}")
    return ids


def test_map_lists_each_child_issue_exactly_once():
    """Each epic child issue appears in the map exactly once — no gaps,
    no duplicates, and no stray ``#<id>`` mention elsewhere in the file
    (the count is over the whole text, prose included)."""
    text, rows = _map_text_and_rows()
    ids = [issue for issue, _, _ in rows]
    assert sorted(ids) == sorted(CHILD_ISSUES), (
        "map rows drifted from the epic's child list: "
        f"missing={sorted(set(CHILD_ISSUES) - set(ids))}, "
        f"unexpected={sorted(set(ids) - set(CHILD_ISSUES))}, "
        f"duplicated={sorted({i for i in ids if ids.count(i) > 1})}")
    for issue in CHILD_ISSUES:
        hits = len(re.findall(rf"#\s*{issue}\b", text))
        assert hits == 1, f"#{issue} appears {hits}x in the map; expected exactly 1"


def test_every_map_entry_is_a_node_id_or_an_explicit_not_planned_note():
    """No row may be blank, vague, or point at an uncollected location:
    either a ``path::test`` node id under a collected testpath, or an
    explicit ``not-planned: <reason>`` note."""
    _, rows = _map_text_and_rows()
    for issue, _track, entry in rows:
        node = _NODE_RE.match(entry)
        if node:
            rel = node.group(1).split("::", 1)[0]
            path = REPO_ROOT / rel
            assert path.is_file(), f"#{issue}: node id file does not exist: {rel}"
            assert any(rel.startswith(prefix + "/")
                       for prefix in COLLECTED_TEST_DIRS), (
                f"#{issue}: {rel} is outside the collected testpaths — it "
                "would never run")
        else:
            assert _NOT_PLANNED_RE.match(entry), (
                f"#{issue}: entry is neither a node id nor an explicit "
                f"'not-planned: <reason>' note: {entry!r}")


def test_every_referenced_node_id_is_collected_by_pytest(collected_node_ids):
    """The map's node ids are not folklore: pytest must actually collect
    each one on this tree."""
    _, rows = _map_text_and_rows()
    node_ids = [m.group(1) for _, _, entry in rows
                if (m := _NODE_RE.match(entry))]
    assert node_ids, "map defines no node ids"
    stale = [n for n in node_ids if n not in collected_node_ids]
    assert not stale, (
        f"map references node ids pytest does not collect: {stale} — "
        "the test was renamed/deleted or the id is misspelled")


def test_node_id_files_cite_their_issue():
    """Each mapped file cites the issue number it covers, so a row cannot
    satisfy the pin by pointing at an unrelated test."""
    _, rows = _map_text_and_rows()
    for issue, _track, entry in rows:
        node = _NODE_RE.match(entry)
        if not node:
            continue  # explicit not-planned note — nothing to cite
        rel = node.group(1).split("::", 1)[0]
        text = (REPO_ROOT / rel).read_text(encoding="utf-8", errors="replace")
        assert re.search(rf"#\s*{issue}\b", text), (
            f"{rel} is mapped to #{issue} but never cites #{issue}")
