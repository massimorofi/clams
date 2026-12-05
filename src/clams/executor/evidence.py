"""Deterministic evidence gate (§7.6) — Clams-run, never model text.

Checks, all mandatory:
  * every ``run:`` command exits 0 (empty output is flagged, not fatal)
  * >= 1 commit on the task branch vs base_ref
  * changed files subset of writable globs and disjoint from forbidden
  * ``git status --porcelain`` empty (everything committed)
Any check missing/unparseable => FAIL (fail-closed).

A ``run:`` command that can exit zero without proving the feature works —
a tree-wide string search (``grep -rq``), a tool-existence guard
(``command -v``), or an ``if ...; then ...; fi`` wrapper — is flagged
``vacuous`` on its check entry so the recorded evidence shows the
verification proved nothing. Plans are already rejected at plan time
(``contracts.validate_plan``); the flag is the audit trail for anything
that slips through an operator prompt override or predates the rule
(clams#272: two grep checks passed while the served UI had no Analysis
button, and a go-build guard skipped entirely because the toolchain was
absent).
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Optional

from ..contracts import is_vacuous_check
from .scope import check_scope
from .worktree import WorktreeManager


class EvidenceGate:
    def __init__(self, wt: WorktreeManager,
                 command_timeout_s: Optional[int] = None):
        self.wt = wt
        self.command_timeout_s = command_timeout_s

    def run(self, worktree: Path, brief: dict[str, Any],
            base_ref: str, scope_base: Optional[str] = None,
            checkpoint_sha: Optional[str] = None,
            decision_event: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """`checkpoint_sha` anchors "did this task do any work" (>=1 commit).

        The baseline used to be `base_ref` — the workflow's starting commit — so
        in per_workflow mode task 3 was measured against the state before task 1
        and credited (or charged) for work its predecessors had already landed.
        The workflow checkpoint is the state the context says we are on, so the
        diff is taken from there and it moves forward only when a gate passes
        (the runner owns that advance). `base_ref` remains the fallback for a
        workflow with no checkpoint yet.

        `scope_base` anchors "what may this task touch" and is the ref the
        worktree was SEEDED from. They differ on retry work reuse: attempt N
        starts from attempt N-1's branch, so charging a task every file its
        predecessors committed makes the scope check unsatisfiable — the
        violations are already on the branch it was handed and no agent edit
        can remove them (claudio#133 T5: 172 of 176 files).

        `decision_event`: a task that legitimately changes nothing (a verification
        or audit step) can never satisfy ">=1 commit". A zero diff is accepted
        only when the caller supplies the decision event that records *why* no
        change was needed — an empty diff with no decision behind it stays a fail,
        so a session that silently did nothing cannot pass the gate.
        """
        baseline = checkpoint_sha or base_ref
        scope_base = scope_base or baseline
        checks: list[dict[str, Any]] = []
        passed = True

        # 1. run: commands
        run_cmds = brief.get("run") or []
        if not run_cmds:
            checks.append({"check": "run_commands", "ok": False,
                           "detail": "no run commands in brief"})
            passed = False
        for cmd in run_cmds:
            entry: dict[str, Any] = {"check": "run", "cmd": cmd}
            # Audit flag, not a verdict: the command still runs and its exit
            # code still decides, but the recorded evidence shows that this
            # check could have passed with the feature absent.
            if is_vacuous_check(cmd):
                entry["vacuous"] = True
            try:
                proc = subprocess.run(
                    cmd, shell=True, cwd=str(worktree),
                    capture_output=True, text=True,
                    timeout=self.command_timeout_s, env=self._env())
                output = (proc.stdout or "") + (proc.stderr or "")
                entry["exit"] = proc.returncode
                entry["output_tail"] = output[-2000:]
                # The exit code is the verdict. Requiring non-empty output made
                # any silent-by-design command unsatisfiable: claudio#133 T4
                # burned 3 attempts on `git commit -q ... || true`, which
                # succeeded, printed nothing, and was therefore "failed".
                # Emptiness is recorded as a flag for the planner, never fatal.
                entry["ok"] = proc.returncode == 0
                if proc.returncode != 0:
                    entry["detail"] = f"exit {proc.returncode}"
                elif not output.strip():
                    entry["empty_output"] = True
            except subprocess.TimeoutExpired:
                entry.update(ok=False, detail=f"timeout > {self.command_timeout_s}s")
            except Exception as exc:  # noqa: BLE001
                entry.update(ok=False, detail=f"unrunnable: {exc}")
            checks.append(entry)
            passed = passed and entry["ok"]

        # 2. >= 1 commit since the checkpoint (zero diff needs a decision)
        try:
            ahead = self.wt.commits_ahead(worktree, baseline)
            ok = ahead >= 1
            entry: dict[str, Any] = {"check": "commits", "count": ahead,
                                     "ok": ok or bool(decision_event),
                                     "baseline": baseline,
                                     "baseline_kind": ("checkpoint_sha"
                                                       if checkpoint_sha
                                                       else "base_ref")}
            if not ok and decision_event:
                entry["zero_diff"] = True
                entry["decision"] = str(
                    (decision_event or {}).get("detail", ""))[:300]
            elif not ok:
                entry["detail"] = "no commit on branch"
            checks.append(entry)
            passed = passed and entry["ok"]
        except Exception as exc:  # noqa: BLE001
            checks.append({"check": "commits", "ok": False,
                           "detail": f"unparseable: {exc}"})
            passed = False

        # 3. scope
        try:
            changed = self.wt.changed_files(worktree, scope_base)
            ok, violations = check_scope(
                changed, brief.get("writable") or [],
                brief.get("forbidden") or [])
            checks.append({"check": "scope", "changed": changed, "ok": ok,
                           **({"violations": violations} if violations else {})})
            passed = passed and ok
        except Exception as exc:  # noqa: BLE001
            changed = []
            checks.append({"check": "scope", "ok": False,
                           "detail": f"unparseable: {exc}"})
            passed = False

        # 4. clean tree
        try:
            dirty = self.wt.status_porcelain(worktree).strip()
            ok = not dirty
            checks.append({"check": "clean_tree", "ok": ok,
                           **({"detail": dirty[:500]} if not ok else {})})
            passed = passed and ok
        except Exception as exc:  # noqa: BLE001
            checks.append({"check": "clean_tree", "ok": False,
                           "detail": f"unparseable: {exc}"})
            passed = False

        reason = "" if passed else "; ".join(
            f"{c['check']}: {c.get('detail', 'failed')}"
            for c in checks if not c.get("ok"))
        return {"passed": passed, "reason": reason[:1000], "checks": checks,
                "changed_files": changed}

    def _env(self) -> dict[str, str]:
        import os
        from .worktree import trust_env
        # brief run: commands may call git; the trees are agent-owned while
        # the gate runs as root -> same trust config as the worktree ops
        env = trust_env(dict(os.environ))
        env.update(self.wt.git_env)
        # The gate must measure the repo the way a clean checkout would. The
        # runner container exports Clams' own wiring (CLAMS_DB_PATH=/data/...,
        # CLAMS_REDIS_URL, CLAMS_API_HOST, ...), and pydantic-settings reads
        # the process environment — so a repo test that compares shipped
        # defaults against .env.example fails on an untouched tree. Live
        # finding: #209/#191/#206 all blocked on test_env_parity's
        # `assert './data' == '/data'` burning every attempt of three
        # workflows, while the agent's own verification stayed green because
        # the Claudio container has no CLAMS_* vars. A repo's conftest scrub
        # only helps worktrees cut from a base that contains it; the gate's
        # own environment is Clams' to own, so scrub here as well.
        for key in [k for k in env if k.startswith("CLAMS_")]:
            del env[key]
        return env
