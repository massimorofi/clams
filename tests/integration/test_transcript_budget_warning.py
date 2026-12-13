"""The near-budget transcript warning fires exactly at its threshold.

``TranscriptBudget`` tracks one executor session's cumulative transcript
usage and, once it crosses ``budget × warn_fraction``, hands the runner the
warning block to inject into the executor's prompt. The threshold semantics
are the contract:

  * fires exactly at the threshold (``>=``), stays silent below it,
  * fires once per crossing — a session that stays near budget is not nagged
    on every prompt,
  * re-arms when usage falls back below the threshold (a fresh crossing
    warns again),
  * a non-positive budget disables the warning entirely,
  * usage and the warn mark are keyed per session: one session's warning
    never silences another session's own crossing,
  * ``from_settings`` reads ``transcript_budget_chars`` /
    ``transcript_warn_fraction`` off the settings, defaulting to
    250_000 chars / 0.8.

One test drives the real code path end to end with the fake executor
(#531): a real
``EvidenceGate`` over a tmp git repo runs a brief whose ``run:`` command
prints more than ``OUTPUT_TAIL_LIMIT`` chars, and the verdict is fed through
``TranscriptBudget`` via ``evidence_output_chars`` — the warning crosses on
real gate output precisely because spilled output is accounted at its full
size, which the bounded excerpt alone would have hidden below the threshold.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from clams.executor.budget import (
    DEFAULT_TRANSCRIPT_BUDGET_CHARS,
    DEFAULT_WARN_FRACTION,
    WARNING_HEADER,
    TranscriptBudget,
    evidence_output_chars,
)
from clams.executor.evidence import OUTPUT_TAIL_LIMIT, EvidenceGate
from clams.executor.worktree import WorktreeManager

# Hermetic git: never depend on an ambient global/system gitconfig, nor on git's
# auto-detected committer identity (there is none in a bare container, where
# `git commit` would fail while passing on a developer machine).
GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "clams-test",
    "GIT_AUTHOR_EMAIL": "clams-test@invalid",
    "GIT_COMMITTER_NAME": "clams-test",
    "GIT_COMMITTER_EMAIL": "clams-test@invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_COUNT": "1",
    "GIT_CONFIG_KEY_0": "safe.directory",
    "GIT_CONFIG_VALUE_0": "*",
}


def _git(*args, cwd):
    env = {**os.environ, **GIT_IDENTITY}
    return subprocess.run(["git", *args], cwd=str(cwd), check=True,
                          capture_output=True, text=True, env=env).stdout.strip()


@pytest.fixture()
def repo(tmp_path):
    """A committed repo whose checker prints exactly N chars (deterministic)."""
    ws = tmp_path / "repo"
    ws.mkdir()
    _git("init", "-b", "main", cwd=ws)
    _git("config", "user.email", "t@t", cwd=ws)
    _git("config", "user.name", "t", cwd=ws)
    (ws / "base.txt").write_text("base\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "base", cwd=ws)
    base_sha = _git("rev-parse", "HEAD", cwd=ws)
    (ws / "emit_output.py").write_text(
        "import sys\n"
        "sys.stdout.write('x' * int(sys.argv[1]))\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "task: oversized output checker", cwd=ws)
    return ws, base_sha


def _brief(n_chars: int) -> dict:
    return {"run": [f'"{sys.executable}" emit_output.py {n_chars}'],
            "writable": ["*.py"], "forbidden": []}


# --------------------------------------------------------------------------
# Threshold semantics on the public API
# --------------------------------------------------------------------------


def test_transcript_budget_warning_fires_exactly_at_threshold():
    """Usage that reaches ``budget × warn_fraction`` warns — the boundary is
    ``>=`` — and the block names the threshold and the current size."""
    tb = TranscriptBudget(budget_chars=1000, warn_fraction=0.8)  # threshold 800
    assert tb.threshold == 800
    tb.add("s", 800)  # exactly at the threshold
    warning = tb.warning_for("s")
    assert warning, "crossing (reaching) the threshold must warn"
    assert warning.startswith(WARNING_HEADER)
    assert "800 chars" in warning, "the warning must state the threshold"
    assert "1000 chars" in warning, "the warning must state the budget"


def test_transcript_budget_warning_stays_silent_below_threshold():
    """One char under the threshold and the session is not near budget."""
    tb = TranscriptBudget(budget_chars=1000, warn_fraction=0.8)  # threshold 800
    tb.add("s", 799)
    assert tb.is_near_budget("s") is False
    assert tb.warning_for("s") == "", "below the threshold: never warn"


def test_transcript_budget_warning_fires_once_per_crossing():
    """The first call after crossing warns; later calls stay silent while
    usage remains at or above the threshold, however much it grows."""
    tb = TranscriptBudget(budget_chars=1000, warn_fraction=0.8)
    tb.add("s", 850)
    assert tb.warning_for("s") != "", "first call after crossing must warn"
    assert tb.warning_for("s") == "", "the same crossing must not warn twice"
    tb.add("s", 500)  # still the same crossing: no repeat nagging
    assert tb.warning_for("s") == ""


def test_transcript_budget_warning_rearms_when_usage_falls_below_threshold():
    """A session whose accounted usage drops back under the threshold (e.g.
    its transcript was compacted) re-arms: the next crossing warns again."""
    tb = TranscriptBudget(budget_chars=1000, warn_fraction=0.8)
    tb.add("s", 850)
    assert tb.warning_for("s") != ""
    assert tb.warning_for("s") == ""
    tb._usage["s"] = 100  # simulate the transcript shrinking below threshold
    assert tb.warning_for("s") == "", "below the threshold: silent again"
    tb.add("s", 750)  # back across 800: a fresh crossing
    assert tb.warning_for("s") != "", "re-crossing after a fallback must re-warn"


def test_transcript_budget_warning_disabled_when_budget_non_positive():
    """A configured-away budget (0 or negative) never warns, however verbose
    the session gets — the accounting keeps working, the injection stops."""
    for budget in (0, -1):
        tb = TranscriptBudget(budget_chars=budget, warn_fraction=0.8)
        assert tb.enabled is False
        tb.add("s", 10 ** 9)
        assert tb.is_near_budget("s") is False
        assert tb.warning_for("s") == "", "a disabled budget must never warn"


def test_transcript_budget_warning_is_keyed_per_session():
    """One session's warning never silences another's: usage and the warn
    mark are tracked per session_ref, so each session crosses on its own."""
    tb = TranscriptBudget(budget_chars=1000, warn_fraction=0.8)
    tb.add("sess-1", 900)
    assert tb.warning_for("sess-1") != "", "sess-1 crossed: it warns"
    assert tb.warning_for("sess-1") == "", "sess-1 already warned"
    # sess-2 is untouched by sess-1's crossing
    assert tb.usage("sess-2") == 0
    assert tb.warning_for("sess-2") == "", "sess-2 has not crossed: silent"
    tb.add("sess-2", 900)  # sess-2 crosses on its own: it warns, not silenced
    assert tb.warning_for("sess-2") != "", (
        "another session's warning must not silence this session's crossing")


# --------------------------------------------------------------------------
# from_settings: configured values and the documented defaults
# --------------------------------------------------------------------------


def test_transcript_budget_from_settings_reads_configured_values():
    """``from_settings`` picks up ``transcript_budget_chars`` and
    ``transcript_warn_fraction`` and the warning fires on their product."""
    class _Cfg:
        transcript_budget_chars = 5000
        transcript_warn_fraction = 0.5

    tb = TranscriptBudget.from_settings(_Cfg())
    assert tb.budget_chars == 5000
    assert tb.warn_fraction == 0.5
    assert tb.threshold == 2500
    tb.add("s", 2500)
    assert tb.warning_for("s") != ""


def test_transcript_budget_from_settings_defaults_to_250000_and_08():
    """A settings object without the fields falls back to the documented
    defaults: 250_000 chars budget, warning at 80% (200_000 chars)."""
    class _Bare:
        pass

    tb = TranscriptBudget.from_settings(_Bare())
    assert tb.budget_chars == DEFAULT_TRANSCRIPT_BUDGET_CHARS == 250_000
    assert tb.warn_fraction == DEFAULT_WARN_FRACTION == 0.8
    assert tb.threshold == 200_000
    tb.add("s", 199_999)
    assert tb.warning_for("s") == ""
    tb.add("s", 1)
    assert tb.warning_for("s") != ""


# --------------------------------------------------------------------------
# End to end: the warning crosses on REAL gate output
# --------------------------------------------------------------------------


def test_transcript_budget_warning_crosses_on_real_gate_output(repo, tmp_path):
    """The fake executor's gate run drives the warning: a ``run:`` command
    printing 3x ``OUTPUT_TAIL_LIMIT`` spills, so the transcript entry kept
    only the bounded excerpt — accounting the excerpts would stay BELOW the
    threshold and never warn, while accounting the real verdict at full size
    crosses it and warns once."""
    n = OUTPUT_TAIL_LIMIT * 3          # 6000 chars produced
    scratch = tmp_path / "spill"
    wt = WorktreeManager(str(tmp_path / "workroot"))
    gate = EvidenceGate(wt, scratch_dir=scratch)

    ev = gate.run(repo[0], _brief(n), base_ref=repo[1])
    assert ev["passed"] is True, ev["reason"]
    entry = [c for c in ev["checks"] if c.get("check") == "run"][0]
    assert entry["output_tail_truncated"] is True
    assert Path(entry["output_artifact"]).exists()

    # threshold between the excerpt (2000) and the full size (6000): only
    # full-size accounting can cross it
    tb = TranscriptBudget(budget_chars=n, warn_fraction=0.8)  # threshold 4800
    excerpt_only = len(str(entry["output_tail"] or ""))
    assert excerpt_only < tb.threshold, (
        "excerpt-only accounting must NOT trip the warning — that is the "
        "regression this pins the absence of")

    used = tb.add("sess-1", evidence_output_chars(ev))
    assert used == n
    warning = tb.warning_for("sess-1")
    assert warning.startswith(WARNING_HEADER)
    assert f"{n} chars" in warning, "the warning must name the real size"
    assert f"{tb.threshold} chars" in warning
    assert tb.warning_for("sess-1") == "", "once per crossing still holds"
