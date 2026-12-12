"""Oversized ``run:`` command output spills to a durable artifact file.

The evidence gate used to cut a check's output to its last 2000 chars and
throw the rest away (claudio#133: a whole-suite pytest gate produced output
far over the cap; the tail alone hid the actual collection error). Now the
full output is written to a scratch artifact under the durable work root and
the transcript entry keeps only a bounded excerpt plus ``output_artifact``
pointing at the file, so the complete output stays recoverable. Output
within the limit passes through byte-identical and creates no artifact.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from clams.executor.evidence import (OUTPUT_TAIL_LIMIT, SPILL_SUBDIR,
                                     EvidenceGate)
from clams.executor.worktree import WorktreeManager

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


def expected_output(n: int) -> str:
    """Exactly what make_output.py prints for n lines."""
    return "".join(f"line {i}\n" for i in range(n))


@pytest.fixture()
def repo(tmp_path):
    """A committed repo whose checker prints a deterministic N-line output."""
    ws = tmp_path / "repo"
    ws.mkdir()
    _git("init", "-b", "main", cwd=ws)
    _git("config", "user.email", "t@t", cwd=ws)
    _git("config", "user.name", "t", cwd=ws)
    (ws / "base.txt").write_text("base\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "base", cwd=ws)
    base_sha = _git("rev-parse", "HEAD", cwd=ws)
    (ws / "make_output.py").write_text(
        "import sys\n"
        "for i in range(int(sys.argv[1])):\n"
        "    print(f'line {i}')\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "task: output checker", cwd=ws)
    return ws, base_sha


def _brief(n_lines: int) -> dict:
    return {"run": [f'"{sys.executable}" make_output.py {n_lines}'],
            "writable": ["*.py"], "forbidden": []}


def _run_gate(repo, n_lines: int, scratch_dir=None) -> dict:
    ws, base_sha = repo
    wt = WorktreeManager(str(ws.parent / "workroot"))
    gate = (EvidenceGate(wt, scratch_dir=scratch_dir)
            if scratch_dir is not None else EvidenceGate(wt))
    return gate.run(ws, _brief(n_lines), base_ref=base_sha)


def _run_check(ev: dict) -> dict:
    entries = [c for c in ev["checks"] if c.get("check") == "run"]
    assert len(entries) == 1
    return entries[0]


def test_oversized_output_spills_full_output_to_scratch_file(repo, tmp_path):
    """The complete original output lands in a file on disk, byte-exact."""
    n = 1000  # ~8.9 KB, well over OUTPUT_TAIL_LIMIT
    full = expected_output(n)
    assert len(full) > OUTPUT_TAIL_LIMIT
    scratch = tmp_path / "spill"

    ev = _run_gate(repo, n, scratch_dir=scratch)
    assert ev["passed"] is True, ev["reason"]
    entry = _run_check(ev)

    artifact = Path(entry["output_artifact"])
    assert artifact.exists(), "scratch artifact file was not created"
    assert artifact.read_text(encoding="utf-8") == full, (
        "artifact must contain the complete original output")


def test_transcript_holds_bounded_excerpt_and_artifact_path(repo, tmp_path):
    """The evidence entry keeps only a bounded excerpt plus the file path."""
    n = 1000
    full = expected_output(n)
    scratch = tmp_path / "spill"

    ev = _run_gate(repo, n, scratch_dir=scratch)
    entry = _run_check(ev)

    tail = entry["output_tail"]
    assert len(tail) <= OUTPUT_TAIL_LIMIT, "transcript excerpt must be bounded"
    assert tail == full[-OUTPUT_TAIL_LIMIT:], (
        "excerpt must be the tail of the original output")
    assert entry["output_artifact"] == str(scratch / Path(
        entry["output_artifact"]).name)
    # the excerpt alone is not the full output: recovery needs the artifact
    assert len(entry["output_artifact"]) > 0


def test_small_output_passes_through_unchanged(repo, tmp_path):
    """Output within the limit is stored verbatim; no artifact, no scratch dir."""
    n = 10  # ~78 bytes, under the limit
    full = expected_output(n)
    assert len(full) <= OUTPUT_TAIL_LIMIT
    scratch = tmp_path / "spill"

    ev = _run_gate(repo, n, scratch_dir=scratch)
    assert ev["passed"] is True, ev["reason"]
    entry = _run_check(ev)

    assert entry["output_tail"] == full
    assert "output_artifact" not in entry
    assert not scratch.exists(), (
        "normal-sized output must not create the scratch directory")


def test_default_scratch_dir_is_under_work_root(repo, tmp_path):
    """Without an explicit scratch dir, artifacts live beside the worktrees."""
    ws, _ = repo
    work_root = ws.parent / "workroot"
    gate = EvidenceGate(WorktreeManager(str(work_root)))
    assert gate.scratch_dir == work_root / SPILL_SUBDIR

    ev = _run_gate(repo, 1000)
    entry = _run_check(ev)
    artifact = Path(entry["output_artifact"])
    assert artifact.exists()
    assert artifact.parent == work_root / SPILL_SUBDIR


def test_spill_failure_degrades_to_bounded_excerpt(repo, tmp_path):
    """An unwritable scratch dir must not fail a green check: the entry keeps
    the bounded excerpt and simply omits the artifact path."""
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    scratch = blocker / "spill"  # mkdir under a regular file raises OSError

    ev = _run_gate(repo, 1000, scratch_dir=scratch)
    assert ev["passed"] is True, ev["reason"]
    entry = _run_check(ev)
    assert len(entry["output_tail"]) <= OUTPUT_TAIL_LIMIT
    assert "output_artifact" not in entry
