"""Post-pruning recoverability: after the transcript is pruned, the full
command output is still recoverable from the spilled artifact, byte for byte.

The output-budget group lands three guarantees that only pay off together:
oversized ``run:`` output is spilled to a durable artifact at evidence-
collection time (spill-before-prune, #296), the payload-cap trim ladder cuts
the in-entry excerpt but keeps the ``output_artifact`` pointer (result cap,
#296), and a spill failure is surfaced instead of silently degrading (#410).
This file pins the payoff of the success path: once the transcript entry has
been pruned — excerpt shrunk to the stage-1 bound, or dropped entirely at
stage 2 — the complete output is recoverable by reading the spilled file
back and comparing it byte for byte to the original.

Byte for byte is the strict reading: ``read_bytes()`` against
``original.encode("utf-8")``, so a re-encoded, re-newlined, or reordered
copy fails. Recovery is proven through the real machinery end to end: a
real ``EvidenceGate.run`` over a real git worktree produces the artifacts,
the real ``ExecutorRunner._emit_result`` ladder prunes the transcript, and
the published (pruned) payload's pointers are followed back to the full
text. The ordering itself is pinned by ``test_spill_before_prune.py``; the
pointer's survival by ``test_result_cap.py``; the failure path by
``test_output_spill_failure.py``. This file is the recover-the-bytes proof.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from clams import contracts
from clams.config import Settings
from clams.contracts import Brief, TaskDispatch
from clams.executor.evidence import OUTPUT_TAIL_LIMIT, EvidenceGate
from clams.executor.runner import ExecutorRunner
from clams.executor.worktree import WorktreeManager

# Hermetic git: never depend on an ambient global/system gitconfig, nor on
# git's auto-detected committer identity (there is none in a bare container).
GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "clams-test",
    "GIT_AUTHOR_EMAIL": "clams-test@invalid",
    "GIT_COMMITTER_NAME": "clams-test",
    "GIT_COMMITTER_EMAIL": "clams-test@invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}

#: number of run commands in the end-to-end fixture; together their bounded
#: excerpts exceed the 16 KiB payload cap, so the ladder must prune
RUN_CMDS = 10

#: lines per command's output — one command's output alone is over the limit
LINES = 400

#: committed into the fixture repo; prints a deterministic per-command
#: payload to stdout, identical to what _payload() computes in-process
GEN_OUTPUT_SRC = (
    "import sys\n"
    "idx = sys.argv[1]\n"
    f"sys.stdout.write(''.join(f'cmd {{idx}} line {{i}}\\n' "
    f"for i in range({LINES})))\n"
)


def _payload(cmd_index: int) -> str:
    """The exact text ``gen_output.py <cmd_index>`` writes to stdout."""
    return "".join(f"cmd {cmd_index} line {i}\n" for i in range(LINES))


def _git(*args, cwd: Path) -> str:
    env = {**os.environ, **GIT_IDENTITY}
    return subprocess.run(["git", *args], cwd=str(cwd), check=True,
                          capture_output=True, text=True, env=env).stdout.strip()


@pytest.fixture(autouse=True)
def _no_ambient_clams(monkeypatch):
    """`Settings` reads CLAMS_* from the process env; a runner host may set them."""
    for key in [k for k in os.environ if k.startswith("CLAMS_")]:
        monkeypatch.delenv(key, raising=False)


@pytest.fixture()
def repo(tmp_path):
    """A real git repo whose one task commit adds the output generator."""
    ws = tmp_path / "repo"
    ws.mkdir()
    _git("init", "-b", "main", cwd=ws)
    _git("config", "user.email", "t@t", cwd=ws)
    _git("config", "user.name", "t", cwd=ws)
    (ws / "base.txt").write_text("base\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "base", cwd=ws)
    base_sha = _git("rev-parse", "HEAD", cwd=ws)
    (ws / "gen_output.py").write_text(GEN_OUTPUT_SRC)
    (ws / "this_task.py").write_text("VALUE = 1\n")
    _git("add", ".", cwd=ws)
    _git("commit", "-m", "this task", cwd=ws)
    return ws, base_sha


def _gate(tmp_path) -> EvidenceGate:
    wt = WorktreeManager(str(tmp_path / "workroot"))
    return EvidenceGate(wt, scratch_dir=tmp_path / "spill")


class RecBus:
    def __init__(self):
        self.published = []

    def publish(self, stream, payload):
        contracts.parse_message(payload)  # enforces the cap like the real bus
        self.published.append((stream, payload))

    def ack(self, stream, group, id):
        pass


def _runner() -> ExecutorRunner:
    r = ExecutorRunner.__new__(ExecutorRunner)
    r.s = Settings(_env_file=None)
    r.bus = RecBus()
    r.executor_id = "e"
    return r


def _dispatch() -> TaskDispatch:
    return TaskDispatch(
        task_id="t1", workflow_id="w1", attempt=1, lease_token="l" * 12,
        brief=Brief(objective="o", acceptance="a", run=["x"],
                    writable=["*.py"], repo="o/r"))


def _spilled_entry(gate, original: str, cmd_index: int = 0) -> dict:
    """A green run-check whose oversized output went through the real spill."""
    entry: dict = {"check": "run", "cmd": f"pytest -q -k case{cmd_index}",
                   "exit": 0, "ok": True}
    gate._record_output(entry, original, cmd_index=cmd_index)
    assert "output_artifact" in entry and "spill_error" not in entry
    return entry


# --------------------------------------------------------------------------
# End to end: real gate run -> real trim ladder -> byte-for-byte recovery
# --------------------------------------------------------------------------


def test_full_output_recovers_byte_for_byte_after_pruning(tmp_path, repo):
    """A real gate run whose oversized output forces the payload-cap ladder
    to prune the transcript: every pruned entry still names its artifact, and
    each artifact reads back byte for byte as the command's full original
    output — the transcript's pruning cost nothing that cannot be recovered."""
    ws, base_sha = repo
    gate = _gate(tmp_path)
    cmds = [f'"{sys.executable}" gen_output.py {i}' for i in range(RUN_CMDS)]
    ev = gate.run(ws, {"run": cmds, "writable": ["*.py"], "forbidden": []},
                  base_ref=base_sha)
    assert ev["passed"] is True, ev.get("reason")
    run_checks = [c for c in ev["checks"] if c.get("check") == "run"]
    assert len(run_checks) == RUN_CMDS
    # every oversized output spilled, none failed
    for c in run_checks:
        assert "output_artifact" in c and "spill_error" not in c
    # untrimmed, the transcript cannot fit the payload cap at all: pruning
    # is not optional here, the ladder WILL run on this evidence
    assert len(json.dumps(ev).encode()) > contracts.MAX_PAYLOAD_BYTES

    r = _runner()
    r._emit_result(_dispatch(), "success", session_ref="s", branch="b",
                   evidence=ev)
    _stream, payload = r.bus.published[0]
    assert len(payload.encode()) <= contracts.MAX_PAYLOAD_BYTES
    msg = json.loads(payload)
    assert msg["evidence"].get("trimmed")
    pruned = [c for c in msg["evidence"]["checks"] if c.get("check") == "run"]
    assert len(pruned) == RUN_CMDS
    assert len({c["output_artifact"] for c in pruned}) == RUN_CMDS, (
        "each command spilled to its own artifact")

    for c in pruned:
        idx = int(str(c["cmd"]).rsplit(None, 1)[1])
        original = _payload(idx)
        # the transcript entry really was pruned: it no longer holds the
        # full output, so recovery below is from the artifact alone
        assert len(c.get("output_tail", "")) < len(original)
        # byte for byte: exact bytes of the original, not a re-encoded or
        # re-newlined approximation
        assert Path(c["output_artifact"]).read_bytes() == original.encode(
            "utf-8")


# --------------------------------------------------------------------------
# Each prune stage of the ladder, pinned separately
# --------------------------------------------------------------------------


def test_recovery_after_the_excerpt_shrink_stage(tmp_path):
    """Stage 1 of the ladder cuts every excerpt to its last 300 chars; the
    artifact pointer rides along untouched and the file still holds the
    complete original, byte for byte."""
    gate = _gate(tmp_path)
    original = _payload(0)
    entry = _spilled_entry(gate, original)
    ev = {"passed": True, "checks": [entry]}

    shrunk = ExecutorRunner._shrink_evidence(ev, 300)["checks"][0]
    assert shrunk["output_tail"] == "..." + original[-OUTPUT_TAIL_LIMIT:][-300:]
    assert shrunk["output_artifact"] == entry["output_artifact"]
    assert Path(shrunk["output_artifact"]).read_bytes() == original.encode(
        "utf-8")


def test_recovery_after_the_excerpt_drop_stage(tmp_path):
    """Stage 2 discards every ``output_tail`` — the transcript entry keeps
    no output text at all. The artifact is then the only copy left, and it
    must still be the complete original byte for byte."""
    gate = _gate(tmp_path)
    original = _payload(0)
    entry = _spilled_entry(gate, original)
    ev = {"passed": True, "checks": [entry]}

    shrunk = ExecutorRunner._shrink_evidence(ev, 0)["checks"][0]
    assert "output_tail" not in shrunk, "the stage really drops the excerpt"
    assert shrunk["output_artifact"] == entry["output_artifact"]
    assert Path(shrunk["output_artifact"]).read_bytes() == original.encode(
        "utf-8")


# --------------------------------------------------------------------------
# Byte-for-byte is literal: exact bytes, not "same text after normalizing"
# --------------------------------------------------------------------------


def test_byte_for_byte_fidelity_of_tricky_content(tmp_path):
    """Non-ASCII text, tabs, quotes, backslashes and a missing final
    newline: the artifact's bytes equal the original's UTF-8 bytes exactly,
    including the absent trailing newline a line-based copy would add."""
    gate = _gate(tmp_path)
    unit = 'héllo wörld ✓\ttab "quote" back\\slash 日本語\nlast line no newline'
    original = unit * (OUTPUT_TAIL_LIMIT // len(unit) + 2)
    assert len(original) > OUTPUT_TAIL_LIMIT
    entry: dict = {}
    gate._record_output(entry, original, cmd_index=0)

    raw = Path(entry["output_artifact"]).read_bytes()
    assert raw == original.encode("utf-8")
    assert not raw.endswith(b"\n"), (
        "the original has no trailing newline; a byte-exact copy cannot add one")
    # the transcript excerpt is only the bounded tail — the artifact is the
    # sole complete copy, which is what makes this recovery meaningful
    assert entry["output_tail"] == original[-OUTPUT_TAIL_LIMIT:]
    assert entry["output_tail_truncated"] is True


def test_each_command_recovers_its_own_output(tmp_path):
    """Several oversized commands spill to distinct artifacts; after the
    transcript is pruned, each pointer reads back its own command's bytes —
    no cross-contamination, no shared or overwritten file."""
    gate = _gate(tmp_path)
    originals = {i: _payload(i) for i in range(3)}
    entries = [_spilled_entry(gate, originals[i], cmd_index=i)
               for i in range(3)]
    ev = {"passed": True, "checks": entries}
    pruned = ExecutorRunner._shrink_evidence(ev, 300)["checks"]

    paths = [c["output_artifact"] for c in pruned]
    assert len(set(paths)) == 3
    for i, c in enumerate(pruned):
        assert Path(c["output_artifact"]).read_bytes() == originals[i].encode(
            "utf-8")
