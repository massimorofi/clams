"""Pre-dispatch already-done detector (#332, #431).

A task is dispatched, paid for, and gated even when the work it asks for is
already true of the current HEAD: the gate commands already pass on the tree
as it stands (#332), or the deliverables the brief names — expected files,
expected commits, referenced test suites — are already present (#431). The
detector answers that question *before* dispatch, so the runner can skip a
task that is already done instead of spending an agent session and a gate run
to rediscover it.

Three sources, in order of cost:

  1. **Gate-evidence cache (c71e8cb, #306)** — when a fresh PASS verdict
     already exists for this exact request (same evaluated commit, same
     gate-input fingerprint via :func:`clams.executor.reuse.request_key`),
     the detector reports already-done from the cache with **zero gate
     commands executed**. No duplicate gate run is issued. Symmetrically,
     when step 2 runs the brief's gate commands fresh and they all pass,
     that PASS verdict is written back into the same cache under the same
     request key (via :meth:`clams.executor.reuse.EvidenceReuseCache.record`
     — the identical key/serialization the gate path uses), so a following
     :func:`clams.executor.reuse.gate_with_reuse` for the same inputs is
     served from the cache instead of re-paying the gate.
  2. **Gate commands against current HEAD (#332)** — the brief's ``run:``
     commands are executed in the worktree as it stands; all exiting 0 means
     the verification the task would have produced is already true.
  3. **Deliverable spec (#431)** — the brief may declare expected deliverables
     via ``expected_files`` (paths that must exist), ``expected_commits``
     (commit SHAs/prefixes or message substrings that must be reachable from
     HEAD), and ``expected_test_suites`` (commands that must exit 0). A
     declared group is satisfied when every entry in it is present/passing;
     the deliverables count as already implemented when at least one group
     is declared and every declared group is satisfied.

Fail-closed throughout: an unreadable HEAD, an empty ``run:`` list, or a
group that cannot be evaluated yields not-done, never a free pass. Only a
fresh all-passing gate run is written back — a not-done verdict never
enters the cache (``record`` refuses non-passing evidence in any case).
The write-back entry is flagged ``pre_dispatch``: it attests to the brief's
run commands on the evaluated commit — what the detector actually observed —
not to the full gate's scope/commit/clean-tree checks.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from .evidence import OUTCOME_PASSED, EvidenceGate
from .reuse import EvidenceReuseCache, request_key
from .worktree import WorktreeManager

#: verdict values
ALREADY_DONE = "already_done"
NOT_DONE = "not_done"

#: reason identifiers (stable, machine-readable)
REASON_CACHE_HIT = "gate_evidence_cached"
REASON_GATE_PASSING = "gate_commands_already_passing"
REASON_FILES_PRESENT = "expected_files_present"
REASON_COMMITS_PRESENT = "expected_commits_present"
REASON_TESTS_PASSING = "expected_test_suites_passing"

#: where the gate verdict came from
GATE_SOURCE_CACHE = "cache"
GATE_SOURCE_FRESH = "fresh"
GATE_SOURCE_NONE = "none"

#: marks a task result the runner produced without dispatching any attempt
AUTO_COMPLETE_MARKER = "pre_dispatch_auto_complete"


def auto_complete_reason(detection: dict[str, Any]) -> str:
    """Reason string identifying a task result as a pre-dispatch
    auto-completion, naming the evaluated HEAD and the detector's reasons."""
    reasons = ", ".join(str(r) for r in (detection.get("reasons") or []))
    head = str(detection.get("head_commit") or "")[:10]
    return (f"pre-dispatch auto-completion: already done on HEAD {head}"
            + (f" ({reasons})" if reasons else ""))


def auto_complete_evidence(detection: dict[str, Any]) -> dict[str, Any]:
    """Shape a detector verdict into gate-shaped evidence for a task the
    runner completed before dispatch.

    Carries the gate and deliverable blocks the detector observed (the proof
    the work was already true of the evaluated commit) plus the identifying
    reason string. This is the pre-dispatch verdict, flagged as such; a fresh
    all-passing gate run is additionally written back into the reuse cache
    (see the module docstring), which this evidence is not.
    """
    return {
        "passed": True,
        "outcome": "passed",
        "reason": auto_complete_reason(detection),
        "auto_complete": AUTO_COMPLETE_MARKER,
        "evaluated_commit": str(detection.get("head_commit") or ""),
        "reasons": list(detection.get("reasons") or []),
        "gate": detection.get("gate") or {},
        "deliverables": detection.get("deliverables") or {},
    }


def _git(worktree: Path, *args: str) -> subprocess.CompletedProcess:
    # the exit code is the answer here (absent commit / non-ancestor is a
    # normal outcome), never an exception to raise
    return subprocess.run(["git", *args], check=False, cwd=str(worktree),
                          capture_output=True, text=True)


def _head_commit(worktree: Path) -> str:
    proc = _git(worktree, "rev-parse", "HEAD")
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _commit_present(worktree: Path, token: str) -> bool:
    """True when ``token`` names a commit reachable from HEAD — either an
    exact/abbreviated SHA or a substring of a commit message."""
    token = str(token or "").strip()
    if not token:
        return False
    proc = _git(worktree, "rev-parse", "--verify", "--quiet",
                f"{token}^{{commit}}")
    if proc.returncode == 0:
        sha = proc.stdout.strip()
        return _git(worktree, "merge-base", "--is-ancestor", sha,
                    "HEAD").returncode == 0
    proc = _git(worktree, "log", "--fixed-strings", f"--grep={token}",
                "--format=%H", "--max-count=1")
    return proc.returncode == 0 and bool(proc.stdout.strip())


def _command_passes(worktree: Path, cmd: str) -> bool:
    try:
        proc = subprocess.run(str(cmd), check=False, shell=True,
                              cwd=str(worktree),
                              capture_output=True, text=True, timeout=900)
        return proc.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def _group(declared: list[str], present: list[str]) -> dict[str, Any]:
    missing = [d for d in declared if d not in present]
    return {"declared": len(declared), "present": present, "missing": missing,
            "satisfied": bool(declared) and not missing}


def _pass_evidence(gate: EvidenceGate, worktree: Path, head: str,
                   base_ref: str, run_commands: list[str]) -> dict[str, Any]:
    """Shape a fresh all-passing gate run into the PASS verdict the reuse
    cache stores — the same serialization :func:`gate_with_reuse` records,
    so the gate path's lookup serves it verbatim. Flagged ``pre_dispatch``:
    it attests to the brief's run commands on ``head``, not to the full
    gate's scope/commit/clean-tree checks."""
    try:
        changed = gate.wt.changed_files(worktree, base_ref)
    except Exception:  # noqa: BLE001
        changed = []
    return {
        "passed": True,
        "outcome": OUTCOME_PASSED,
        "reason": "",
        "evaluated_commit": head,
        "base_ref": base_ref,
        "changed_files_vs_base": changed,
        "checks": [{"check": "run", "cmd": cmd, "ok": True, "exit": 0}
                   for cmd in run_commands],
        "pre_dispatch": True,
    }


def detect_already_done(
        worktree: Path | str, brief: dict[str, Any],
        base_ref: str = "HEAD", *,
        gate: EvidenceGate | None = None,
        cache: EvidenceReuseCache | None = None,
        request_id: str = "",
        toolchain_state: list[str] | None = None) -> dict[str, Any]:
    """Report whether the task described by ``brief`` is already done on the
    current HEAD of ``worktree`` — see the module docstring.

    Returns a dict with ``verdict`` (``already_done`` | ``not_done``),
    ``already_done`` (bool), ``reasons`` (stable identifiers), ``head_commit``,
    a ``gate`` block (``source`` cache|fresh|none, ``passed``, ``commands_run``
    — the proof that a cache hit issues no duplicate gate run) and a
    ``deliverables`` block per group.
    """
    worktree = Path(worktree)
    brief = brief or {}
    run_commands = [str(c) for c in (brief.get("run") or [])]
    head = _head_commit(worktree)

    result: dict[str, Any] = {
        "verdict": NOT_DONE, "already_done": False, "reasons": [],
        "head_commit": head,
        "gate": {"source": GATE_SOURCE_NONE, "passed": False,
                 "commands_run": 0, "commands": run_commands},
        "deliverables": {
            "files": _group([], []), "commits": _group([], []),
            "test_suites": _group([], []),
        },
    }
    if not head:
        # fail-closed: no readable HEAD means no evidence of anything
        return result

    # 1. reuse cache (c71e8cb): a fresh PASS verdict for this exact request
    #    already exists — report done without issuing any gate command.
    #    The same request key is reused below to write back a fresh PASS.
    key = ""
    if cache is not None:
        gate = gate or EvidenceGate(WorktreeManager(str(worktree)))
        key = request_key(gate, worktree, brief, base_ref,
                          toolchain_state=toolchain_state,
                          request_id=request_id)
        if key and cache.lookup_key(key) is not None:
            result["gate"] = {"source": GATE_SOURCE_CACHE, "passed": True,
                              "commands_run": 0, "commands": run_commands}
            result["verdict"] = ALREADY_DONE
            result["already_done"] = True
            result["reasons"] = [REASON_CACHE_HIT]
            return result

    # 2. gate commands against the current worktree/HEAD (#332)
    gate_ok = False
    if run_commands:
        gate = gate or EvidenceGate(WorktreeManager(str(worktree)))
        executed = 0
        gate_ok = True
        for cmd in run_commands:
            rc, _out, err = gate._exec(cmd, worktree)
            executed += 1
            if err or rc != 0:
                gate_ok = False
        result["gate"] = {"source": GATE_SOURCE_FRESH, "passed": gate_ok,
                          "commands_run": executed,
                          "commands": run_commands}
        # write-back (#306): a fresh all-passing gate run is the same
        # evidence the gate path caches — record it under the request key
        # the gate path recomputes, so gate_with_reuse serves the identical
        # request from the cache with zero commands. Non-passing verdicts
        # are never recorded (``record`` refuses them; we do not call it).
        if gate_ok and cache is not None and key:
            cache.record(_pass_evidence(gate, worktree, head, base_ref,
                                        run_commands), key=key)

    reasons: list[str] = []
    if gate_ok:
        reasons.append(REASON_GATE_PASSING)

    # 3. deliverable spec (#431)
    expected_files = [str(f) for f in (brief.get("expected_files") or [])]
    expected_commits = [str(c) for c in (brief.get("expected_commits") or [])]
    expected_suites = [str(s) for s in (brief.get("expected_test_suites") or [])]

    files_present = [f for f in expected_files
                     if (worktree / f).exists()]
    commits_present = [c for c in expected_commits
                       if _commit_present(worktree, c)]
    result["deliverables"]["files"] = _group(expected_files, files_present)
    result["deliverables"]["commits"] = _group(expected_commits,
                                               commits_present)

    suites_group: dict[str, Any]
    if not expected_suites:
        suites_group = _group([], [])
    elif gate_ok:
        # the gate already decided; do not claim suites pass without running
        suites_group = {"declared": len(expected_suites), "present": [],
                        "missing": [], "satisfied": None, "not_run": True}
    else:
        # only pay for the suites when the cheaper evidence did not decide
        suites_present = [s for s in expected_suites
                          if _command_passes(worktree, s)]
        suites_group = _group(expected_suites, suites_present)
    result["deliverables"]["test_suites"] = suites_group

    if not gate_ok:
        declared_groups = [g for g in (result["deliverables"]["files"],
                                       result["deliverables"]["commits"],
                                       suites_group) if g["declared"]]
        deliverables_done = bool(declared_groups) and all(
            g["satisfied"] for g in declared_groups)
        if deliverables_done:
            if result["deliverables"]["files"]["satisfied"]:
                reasons.append(REASON_FILES_PRESENT)
            if result["deliverables"]["commits"]["satisfied"]:
                reasons.append(REASON_COMMITS_PRESENT)
            if suites_group["satisfied"]:
                reasons.append(REASON_TESTS_PASSING)
        if deliverables_done:
            result["verdict"] = ALREADY_DONE
            result["already_done"] = True
            result["reasons"] = reasons
            return result

    if gate_ok:
        result["verdict"] = ALREADY_DONE
        result["already_done"] = True
    result["reasons"] = reasons
    return result
