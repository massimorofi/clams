"""Oversized ``run:`` output survives transcript pruning — at its full size.

The transcript entry for one ``run:`` command is bounded (``OUTPUT_TAIL_LIMIT``
chars kept); the spill work (``EvidenceGate._record_output``) writes the
complete output to a durable artifact under the work root (``SPILL_SUBDIR``,
beside — never inside — the task worktrees, which the runner removes after a
gate pass) and records the true size as ``output_chars``. The per-session
transcript budget (``clams.executor.budget``) must then account that gate run
at the FULL produced size, not the bounded excerpt: a session that printed
megabytes is near budget even though its transcript only kept the excerpts,
and the oversized output itself is still recoverable after the transcript was
pruned.

These are integrated tests (#531): each drives the real ``EvidenceGate``
end-to-end over a real tmp git repo (the fake executor's worktree — no
network, no real agent sessions) with a brief whose ``run:`` command prints
more than
``OUTPUT_TAIL_LIMIT`` chars, and asserts the artifact, the bounded entry and
the budget accounting from the actual gate verdict.

The spill-failure half is pinned too: when the scratch dir is unwritable the
entry records ``spill_error`` and keeps a BOUNDED excerpt (never the full
oversized text) with the true ``output_chars`` — the degraded record stays
honest, and the budget still sees the full size.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from clams.executor.budget import (WARNING_HEADER, TranscriptBudget,
                                   evidence_output_chars)
from clams.executor.evidence import OUTPUT_TAIL_LIMIT, SPILL_SUBDIR, EvidenceGate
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


def _gate(tmp_path, scratch_dir=None) -> EvidenceGate:
    wt = WorktreeManager(str(tmp_path / "workroot"))
    return (EvidenceGate(wt, scratch_dir=scratch_dir)
            if scratch_dir is not None else EvidenceGate(wt))


def _run_check(ev: dict) -> dict:
    entries = [c for c in ev["checks"] if c.get("check") == "run"]
    assert len(entries) == 1
    return entries[0]


def _blocked_scratch(tmp_path) -> Path:
    """A scratch path whose mkdir always raises OSError, even for root:
    a directory under a regular file (permission bits would not — root
    bypasses them)."""
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    return blocker / "spill"


# --------------------------------------------------------------------------
# Green path: the artifact holds the full output; the entry stays bounded;
# the budget accounts the full size; the output outlives the transcript.
# --------------------------------------------------------------------------


def test_transcript_budget_retention_spills_oversized_output_to_artifact(repo,
                                                                         tmp_path):
    """End to end through the real gate: a run command printing over
    ``OUTPUT_TAIL_LIMIT`` chars spills the COMPLETE output to an artifact
    file, and the verdict still passes."""
    n = OUTPUT_TAIL_LIMIT * 3          # 6000 chars, well over the limit
    full = "x" * n
    scratch = tmp_path / "spill"

    ev = _gate(tmp_path, scratch).run(repo[0], _brief(n), base_ref=repo[1])

    assert ev["passed"] is True, ev["reason"]
    entry = _run_check(ev)
    artifact = Path(entry["output_artifact"])
    assert artifact.exists(), "the spilled output must exist as an artifact"
    assert artifact.read_text(encoding="utf-8") == full, (
        "the artifact must contain the FULL output, not the excerpt")
    assert artifact.parent == scratch


def test_transcript_budget_retention_entry_keeps_bounded_excerpt_and_true_size(
        repo, tmp_path):
    """The transcript entry keeps only the bounded excerpt — flagged as a cut
    — while ``output_chars`` records the true full size for accounting."""
    n = OUTPUT_TAIL_LIMIT * 3
    full = "x" * n
    scratch = tmp_path / "spill"

    ev = _gate(tmp_path, scratch).run(repo[0], _brief(n), base_ref=repo[1])
    entry = _run_check(ev)

    assert entry["output_tail"] == full[-OUTPUT_TAIL_LIMIT:]
    assert len(entry["output_tail"]) <= OUTPUT_TAIL_LIMIT, (
        "the transcript excerpt must stay bounded")
    assert entry["output_tail_truncated"] is True
    assert entry["output_chars"] == n, (
        "the entry must record the true produced size, not the excerpt size")


def test_transcript_budget_retention_artifact_lives_under_spill_subdir_by_default(
        repo, tmp_path):
    """With no explicit scratch dir the artifact lands in ``SPILL_SUBDIR``
    under the work root — beside the worktrees, so it outlives them."""
    n = OUTPUT_TAIL_LIMIT * 3
    gate = _gate(tmp_path)
    assert gate.scratch_dir == Path(gate.wt.work_root) / SPILL_SUBDIR

    ev = gate.run(repo[0], _brief(n), base_ref=repo[1])
    entry = _run_check(ev)

    artifact = Path(entry["output_artifact"])
    assert artifact.exists()
    assert artifact.parent == Path(gate.wt.work_root) / SPILL_SUBDIR


def test_transcript_budget_retention_full_output_survives_worktree_removal(
        repo, tmp_path):
    """The oversized output SURVIVES transcript pruning: the entry only kept
    the bounded excerpt, and the worktree is gone (a passed task's worktree
    is removed) — the complete output is still recoverable from the artifact
    outside the worktree."""
    n = OUTPUT_TAIL_LIMIT * 3
    full = "x" * n
    scratch = tmp_path / "spill"
    ws = repo[0]

    ev = _gate(tmp_path, scratch).run(ws, _brief(n), base_ref=repo[1])
    entry = _run_check(ev)
    artifact = Path(entry["output_artifact"])
    assert len(entry["output_tail"]) < len(full), (
        "the transcript entry is the pruned copy")
    assert not artifact.is_relative_to(ws), (
        "the artifact must live outside the worktree to outlive it")

    shutil.rmtree(ws)  # what the runner does after a gate pass
    assert artifact.read_text(encoding="utf-8") == full, (
        "the full output must survive pruning of the transcript and removal "
        "of the worktree")


def test_transcript_budget_retention_budget_accounts_full_size_not_excerpt(
        repo, tmp_path):
    """``evidence_output_chars`` on the real verdict returns the FULL produced
    size (``output_chars``), not the bounded excerpt the transcript kept, and
    the session budget accumulates that full size."""
    n = OUTPUT_TAIL_LIMIT * 3
    scratch = tmp_path / "spill"

    ev = _gate(tmp_path, scratch).run(repo[0], _brief(n), base_ref=repo[1])
    entry = _run_check(ev)

    used = evidence_output_chars(ev)
    assert used == n, "accounting must see the full produced size"
    assert used > len(entry["output_tail"]), (
        "accounting the excerpt instead is the regression this pins out")

    tb = TranscriptBudget(budget_chars=1000, warn_fraction=0.8)
    assert tb.add("sess-1", used) == n
    assert tb.usage("sess-1") == n
    assert tb.is_near_budget("sess-1")


def test_transcript_budget_retention_megabyte_session_accounted_at_full_size(
        repo, tmp_path):
    """A session that printed a megabyte is accounted at a megabyte under the
    DEFAULT budget: the transcript entry stays bounded at
    ``OUTPUT_TAIL_LIMIT`` chars, yet the warning crosses because accounting
    uses ``output_chars``."""
    n = 1_000_000
    scratch = tmp_path / "spill"

    ev = _gate(tmp_path, scratch).run(repo[0], _brief(n), base_ref=repo[1])
    assert ev["passed"] is True, ev["reason"]
    entry = _run_check(ev)
    assert len(entry["output_tail"]) <= OUTPUT_TAIL_LIMIT

    tb = TranscriptBudget()  # defaults: 250_000 chars, warn at 0.8 → 200_000
    used = tb.add("sess-1", evidence_output_chars(ev))
    assert used == n, "a megabyte of output must be accounted as a megabyte"
    assert tb.is_near_budget("sess-1")
    warning = tb.warning_for("sess-1")
    assert warning.startswith(WARNING_HEADER)
    assert f"{n} chars" in warning, "the warning must name the full size"


def test_transcript_budget_retention_small_output_never_spills(repo, tmp_path):
    """Output within the limit passes through verbatim: no artifact, no
    truncation flag, and accounting sees its (full) length."""
    n = 100
    assert n <= OUTPUT_TAIL_LIMIT
    scratch = tmp_path / "spill"

    ev = _gate(tmp_path, scratch).run(repo[0], _brief(n), base_ref=repo[1])
    entry = _run_check(ev)

    assert entry["output_tail"] == "x" * n
    assert "output_artifact" not in entry
    assert "output_tail_truncated" not in entry
    assert evidence_output_chars(ev) == n
    assert not scratch.exists(), (
        "normal-sized output must not create the scratch directory")


# --------------------------------------------------------------------------
# Spill failure: the degraded record stays honest — bounded excerpt (never
# the full text), explicit spill_error, true output_chars — and the budget
# still accounts the full size.
# --------------------------------------------------------------------------


def test_transcript_budget_retention_spill_failure_keeps_bounded_excerpt(
        repo, tmp_path):
    """When the scratch dir is unwritable the check still passes, the entry
    records ``spill_error`` and keeps a BOUNDED excerpt — never the full
    oversized text — with the true ``output_chars``."""
    n = OUTPUT_TAIL_LIMIT * 3
    full = "x" * n
    scratch = _blocked_scratch(tmp_path)

    ev = _gate(tmp_path, scratch).run(repo[0], _brief(n), base_ref=repo[1])

    assert ev["passed"] is True, "a failed spill must not fail a green check"
    entry = _run_check(ev)
    assert "output_artifact" not in entry
    assert entry.get("spill_error"), "the spill failure must be recorded"
    assert str(scratch) in str(entry["spill_error"])
    # the pin: the excerpt stays bounded — the full oversized text must never
    # leak back into the transcript entry when the spill fails
    assert len(entry["output_tail"]) <= OUTPUT_TAIL_LIMIT
    assert entry["output_tail"] != full
    assert entry["output_tail"] == full[-OUTPUT_TAIL_LIMIT:]
    assert entry["output_tail_truncated"] is True
    assert entry["output_chars"] == n


def test_transcript_budget_retention_spill_failure_still_accounted_at_full_size(
        repo, tmp_path):
    """Even with no artifact, the budget accounts the run at its full size:
    ``output_chars`` is recorded before the spill is attempted, so the
    session's near-budget warning still crosses on the true produced volume."""
    n = OUTPUT_TAIL_LIMIT * 3
    scratch = _blocked_scratch(tmp_path)

    ev = _gate(tmp_path, scratch).run(repo[0], _brief(n), base_ref=repo[1])
    entry = _run_check(ev)
    assert entry.get("spill_error")

    used = evidence_output_chars(ev)
    assert used == n, (
        "a failed spill must not shrink the accounted transcript usage")
    tb = TranscriptBudget(budget_chars=1000, warn_fraction=0.8)
    tb.add("sess-1", used)
    assert tb.warning_for("sess-1").startswith(WARNING_HEADER)
