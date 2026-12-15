"""Gate-evidence reuse cache — a passing verdict is valid for the exact inputs
that produced it, so a repeat gate request over identical inputs does not pay
for the gate commands again.

The gate is deterministic for a fixed input: same evaluated commit, same base
ref, same changed-file set, same provisioned toolchain state, same run
commands. When a task is redelivered (crash between gate pass and ack,
duplicate dispatch under at-least-once delivery) or re-gated after the agent
changed nothing, re-running the checks proves nothing new — it just burns
single-capacity runner minutes. The cache keys prior PASS evidence on:

  * ``commit_sha`` — the exact evaluated commit (``evaluated_commit``), and
  * the gate-input fingerprint over ``base_ref``, the changed-file set
    (measured against the base ref), the provisioned toolchain state, the
    brief's run commands, and the ``request_id`` naming the gate request
    itself (the runner passes ``task_id:attempt``).

The request identity is part of the key because evidence belongs to a
*request*, not just to a tree: two different tasks can stand on the same HEAD
with the same changed-file set (a zero-diff verification task right behind
the task that committed), and the second task's verdict is not proven by the
first task's gate run.

A repeat request whose key matches prior PASS evidence returns that evidence
verbatim (flagged ``reused``) with **zero gate commands executed**; because
the returned verdict is a pass, the runner marks the task complete without
re-running anything. Any single fingerprint component changing produces a
different key, so the entry is invalidated by construction and a fresh gate
run happens.

Reuse is refused — fail-closed — for anything that is not a complete pass:
``inconclusive`` (the gate never saw a full verdict), ``environment`` (a
prerequisite was missing; the identical command would fail identically), and
``code`` failures are never stored and never returned. An entry without an
exact evaluated commit SHA is not reusable either: evidence that cannot name
the commit it measured is not evidence.

The cache is process-local and in-memory by design: the runner is the only
consumer, it is single-capacity, and a runner restart re-pays the gate rather
than trusting stale state across processes.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Optional

from .evidence import OUTCOME_PASSED, EvidenceGate

#: flag set on evidence returned from the cache instead of a fresh gate run
REUSE_FLAG = "reused"

#: name of the key a reused verdict was served from, recorded for the audit
REUSE_KEY_FIELD = "reuse_key"


def _norm_set(values: Optional[Any]) -> list[str]:
    """Sorted de-duplicated string list — order-insensitive set semantics."""
    return sorted({str(v) for v in (values or []) if str(v)})


def toolchain_state_from_evidence(evidence: Optional[dict[str, Any]]
                                  ) -> list[str]:
    """The provisioned toolchain state a gate verdict recorded.

    The preflight's ``provisioned`` list and any per-check ``auto_installed``
    names, merged and sorted — the tools the gate had to bring into the
    environment to produce this verdict. Callers pass this back as the
    ``toolchain_state`` fingerprint component so a verdict recorded against a
    provisioned tool is only reused while that provisioning is still in
    effect.
    """
    state: set[str] = set()
    for c in (evidence or {}).get("checks") or []:
        if not isinstance(c, dict):
            continue
        for field in ("provisioned", "auto_installed"):
            raw = str(c.get(field) or "")
            state.update(t.strip() for t in raw.split(",") if t.strip())
    return sorted(state)


def is_reusable(evidence: Optional[dict[str, Any]]) -> bool:
    """True only for a complete PASS verdict that may ever be reused.

    Anything else — failed, inconclusive, environment-class, or a pass that
    cannot name its evaluated commit — is refused: only a verdict the gate
    actually observed, in full, over the exact inputs, is evidence worth
    keeping.
    """
    if not isinstance(evidence, dict):
        return False
    if not evidence.get("passed"):
        return False
    if evidence.get("outcome") not in (None, OUTCOME_PASSED):
        return False
    if evidence.get("failure_class"):
        return False
    if not str(evidence.get("evaluated_commit") or "").strip():
        return False
    return True


def gate_input_fingerprint(*, base_ref: str,
                           changed_files: Optional[list[str]] = None,
                           toolchain_state: Optional[list[str]] = None,
                           run_commands: Optional[list[str]] = None,
                           request_id: str = "") -> str:
    """Stable hash over the gate inputs (everything but the commit SHA).

    ``changed_files`` and ``toolchain_state`` are sets (order-insensitive);
    ``run_commands`` keeps its order — the gate runs them in sequence and a
    reordered brief is a different verification.
    """
    payload = json.dumps({
        "base_ref": str(base_ref or ""),
        "changed_files": _norm_set(changed_files),
        "toolchain_state": _norm_set(toolchain_state),
        "run_commands": [str(c) for c in (run_commands or [])],
        "request_id": str(request_id or ""),
    }, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def reuse_key(*, commit_sha: str, base_ref: str,
              changed_files: Optional[list[str]] = None,
              toolchain_state: Optional[list[str]] = None,
              run_commands: Optional[list[str]] = None,
              request_id: str = "") -> str:
    """Full cache key: exact evaluated commit SHA + gate-input fingerprint.

    Every fingerprint component is hashed into the key, so changing any single
    one (commit, base ref, changed-file set, toolchain state, run commands,
    request identity) yields a different key and the prior entry can never be
    served for it — invalidation is by construction, not by bookkeeping.
    """
    fp = gate_input_fingerprint(base_ref=base_ref, changed_files=changed_files,
                                toolchain_state=toolchain_state,
                                run_commands=run_commands,
                                request_id=request_id)
    return f"{commit_sha}:{fp}"


def key_from_evidence(evidence: dict[str, Any]) -> str:
    """The reuse key a verdict was (or would be) recorded under, derived from
    the evidence payload itself ('' when it is not reusable). The run
    commands are read back from the verdict's own ``run`` check entries, in
    execution order."""
    if not is_reusable(evidence):
        return ""
    run_commands = [str(c.get("cmd") or "")
                    for c in evidence.get("checks") or []
                    if isinstance(c, dict) and c.get("check") == "run"]
    return reuse_key(
        commit_sha=str(evidence.get("evaluated_commit") or ""),
        base_ref=str(evidence.get("base_ref") or ""),
        changed_files=evidence.get("changed_files_vs_base"),
        toolchain_state=toolchain_state_from_evidence(evidence),
        run_commands=run_commands)


class EvidenceReuseCache:
    """In-memory store of passing gate evidence keyed by :func:`reuse_key`."""

    def __init__(self) -> None:
        self._entries: dict[str, dict[str, Any]] = {}

    def record(self, evidence: dict[str, Any], *,
               key: Optional[str] = None) -> Optional[str]:
        """Store a PASS verdict under its reuse key; returns the key, or None
        when the verdict is not reusable (non-passing evidence never enters
        the cache). ``key`` overrides the evidence-derived key — used by
        :func:`gate_with_reuse` so the stored key is exactly the request key
        the lookup will recompute."""
        k = key or key_from_evidence(evidence)
        if not k or not is_reusable(evidence):
            return None
        entry = dict(evidence)
        entry.pop(REUSE_FLAG, None)
        entry.pop(REUSE_KEY_FIELD, None)
        self._entries[k] = entry
        return k

    def lookup_key(self, key: str) -> Optional[dict[str, Any]]:
        """The cached PASS evidence for ``key`` (a copy), or None.

        Defensive: an entry that is not reusable is refused even if it got
        into the store some other way.
        """
        entry = self._entries.get(key)
        if entry is None or not is_reusable(entry):
            return None
        return dict(entry)

    def lookup(self, *, commit_sha: str, base_ref: str,
               changed_files: Optional[list[str]] = None,
               toolchain_state: Optional[list[str]] = None,
               run_commands: Optional[list[str]] = None,
               request_id: str = ""
               ) -> Optional[dict[str, Any]]:
        """Lookup by fingerprint components (see :func:`reuse_key`)."""
        if not str(commit_sha or "").strip():
            return None
        return self.lookup_key(reuse_key(
            commit_sha=commit_sha, base_ref=base_ref,
            changed_files=changed_files, toolchain_state=toolchain_state,
            run_commands=run_commands, request_id=request_id))

    def invalidate(self, key: str) -> bool:
        """Drop one entry; True when it existed."""
        return self._entries.pop(key, None) is not None

    def invalidate_inputs(self, *, commit_sha: str, base_ref: str,
                          changed_files: Optional[list[str]] = None,
                          toolchain_state: Optional[list[str]] = None,
                          run_commands: Optional[list[str]] = None,
                          request_id: str = "") -> bool:
        """Drop the entry a request would hit; True when it existed."""
        if not str(commit_sha or "").strip():
            return False
        return self.invalidate(reuse_key(
            commit_sha=commit_sha, base_ref=base_ref,
            changed_files=changed_files, toolchain_state=toolchain_state,
            run_commands=run_commands, request_id=request_id))

    def clear(self) -> None:
        self._entries.clear()

    def __contains__(self, key: str) -> bool:
        return key in self._entries

    def __len__(self) -> int:
        return len(self._entries)


def head_has_passing_evidence(cache: EvidenceReuseCache, *, commit_sha: str,
                              base_ref: str,
                              changed_files: Optional[list[str]] = None,
                              toolchain_state: Optional[list[str]] = None,
                              run_commands: Optional[list[str]] = None,
                              request_id: str = "") -> bool:
    """True when ``commit_sha`` already carries matching passing gate
    evidence — a task whose current HEAD answers this way is complete without
    running any gate command."""
    return cache.lookup(commit_sha=commit_sha, base_ref=base_ref,
                        changed_files=changed_files,
                        toolchain_state=toolchain_state,
                        run_commands=run_commands,
                        request_id=request_id) is not None


def request_key(gate: EvidenceGate, worktree: Path, brief: dict[str, Any],
                base_ref: str,
                toolchain_state: Optional[list[str]] = None,
                request_id: str = "") -> str:
    """The reuse key for a gate request against ``worktree`` — computed from
    the worktree's current HEAD and its changed-file set against ``base_ref``
    (plain git reads, no gate command runs). '' when the key cannot be
    established: no readable HEAD means no reuse, fail-closed."""
    try:
        commit_sha = gate.wt.head_commit(worktree)
    except Exception:  # noqa: BLE001
        return ""
    if not str(commit_sha or "").strip():
        return ""
    try:
        changed = gate.wt.changed_files(worktree, base_ref)
    except Exception:  # noqa: BLE001
        changed = []
    return reuse_key(commit_sha=commit_sha, base_ref=base_ref,
                     changed_files=changed, toolchain_state=toolchain_state,
                     run_commands=list(brief.get("run") or []),
                     request_id=request_id)


def gate_with_reuse(gate: EvidenceGate, worktree: Path, brief: dict[str, Any],
                    base_ref: str, cache: EvidenceReuseCache, *,
                    scope_base: Optional[str] = None,
                    checkpoint_sha: Optional[str] = None,
                    decision_event: Optional[dict[str, Any]] = None,
                    toolchain_state: Optional[list[str]] = None,
                    request_id: str = "",
                    prior_attempt_head: Optional[str] = None,
                    prior_failure_classification: Optional[str] = None,
                    agent_summary: Optional[str] = None
                    ) -> dict[str, Any]:
    """Run the evidence gate, serving a prior PASS verdict when the request
    key matches (see the module docstring).

    ``prior_attempt_head`` (the head the previous attempt left on this branch,
    supplied on a retry) is forwarded to the gate so the #405/#503
    re-verify-then-accept path can accept an already-committed fix with no
    new commit.

    On a hit the cached evidence is returned flagged ``reused`` with zero
    gate commands executed — the verdict is a pass, so the caller marks the
    task complete exactly as for a fresh pass. On a miss the gate runs, and a
    passing verdict is recorded under the request key so the next identical
    request is free. Non-passing verdicts are never recorded.
    """
    key = request_key(gate, worktree, brief, base_ref,
                      toolchain_state=toolchain_state,
                      request_id=request_id)
    if key:
        cached = cache.lookup_key(key)
        if cached is not None:
            cached[REUSE_FLAG] = True
            cached[REUSE_KEY_FIELD] = key
            return cached
    evidence = gate.run(worktree, brief, base_ref, scope_base=scope_base,
                        checkpoint_sha=checkpoint_sha,
                        decision_event=decision_event,
                        prior_attempt_head=prior_attempt_head,
                        prior_failure_classification=(
                            prior_failure_classification),
                        agent_summary=agent_summary)
    if key:
        cache.record(evidence, key=key)
    return evidence
