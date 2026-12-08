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

import logging
import re
import subprocess
import uuid
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("clams.executor.evidence")

from ..contracts import is_vacuous_check
from .scope import check_scope
from .worktree import WorktreeManager

#: `/bin/sh: 1: npm: not found` / `bash: npm: command not found`.
#: End-of-line anchored and last-match-wins: a script may echo informational
#: "X: not found" text mid-run (an optional-dependency probe), but the shell's
#: own error for the command that produced exit 127 is the last such line.
_MISSING_TOOL_RE = re.compile(
    r"([\w.+-]+): (?:not found|command not found)[ \t]*$", re.M)

#: the shell's "command not found" status. A check that dies this way is an
#: environment gap, not bad work: no retry of the identical command can pass.
ENV_EXIT_CODE = 127

#: some shells and wrappers print the phrase without setting 127.
_COMMAND_NOT_FOUND_RE = re.compile(r"command not found", re.I)

#: error_code the runner reports for an environment gap; mirrors
#: ``db.repo_tasks.ENV_CLASS_ERRORS`` (the executor never touches the DB, so
#: the literal is duplicated rather than imported).
GATE_ENV_ERROR_CODE = "gate:missing_tool"

#: prefix of the root-cause sentence recorded on a task blocked by an
#: environment gap; mirrors ``db.repo_attempts.ENV_ROOT_CAUSE_PREFIX``.
ENV_ROOT_CAUSE_PREFIX = "environment prerequisite missing"

#: Max characters of a ``run:`` command's output kept in the evidence entry
#: (the transcript). Output over this limit used to be silently cut away; now
#: the full text is spilled to a durable artifact file and the entry keeps a
#: bounded excerpt plus ``output_artifact`` pointing at the file, so a whole
#: pytest-suite failure stays recoverable instead of being truncated away.
OUTPUT_TAIL_LIMIT = 2000

#: Subdirectory of the work root holding spilled command output. It lives
#: beside (never inside) the task worktrees: worktrees are removed after a
#: gate pass, and the artifact must outlive them to stay recoverable.
SPILL_SUBDIR = ".clams-output-spill"


def is_environment_failure(exit_code: Optional[int], output: str = "") -> bool:
    """True when a failed check failed because the environment lacks a tool.

    Exit 127 is the shell's "command not found" status; the phrase alone also
    counts, because a wrapper (``set -o pipefail``, a make recipe) can surface
    it under a different exit code.
    """
    if exit_code == ENV_EXIT_CODE:
        return True
    return bool(_COMMAND_NOT_FOUND_RE.search(output or ""))


def environment_root_cause(checks: Optional[list[dict[str, Any]]]) -> str:
    """The root cause naming the missing command and its exit code, or ''.

    ``'environment prerequisite missing: npm not found (exit 127)'`` — the
    sentence a human needs on the task record: which binary, which exit code.
    Falls back to the command's own program name when the shell did not print
    one (``sh -c`` on a bare path exits 127 silently).
    """
    for c in checks or []:
        if not isinstance(c, dict) or c.get("ok") or not c.get("env_failure"):
            continue
        program = str(c.get("missing_tool") or "").strip()
        if not program:
            argv = str(c.get("cmd") or "").strip().split()
            program = argv[0] if argv else "unknown command"
        return (f"{ENV_ROOT_CAUSE_PREFIX}: {program} not found "
                f"(exit {c.get('exit', ENV_EXIT_CODE)})")
    return ""


def gate_error_code(evidence: dict[str, Any]) -> str:
    """The runner's ``error_code`` for a failed gate verdict.

    Environment gaps get the env-class code (the ladder cannot fix them);
    everything else keeps the generic ``gate:<reason>`` code so the retry
    budget still applies.
    """
    checks = (evidence or {}).get("checks") or []
    if any(isinstance(c, dict) and (c.get("missing_tool") or c.get("env_failure"))
           for c in checks):
        return GATE_ENV_ERROR_CODE
    return f"gate:{str((evidence or {}).get('reason') or '')[:40]}"

#: Binaries the gate may install itself when a plan's check needs one that is
#: absent (binary -> apt packages). The executor container runs as root with
#: network access by design: the operator's call is that isolation buys the
#: freedom to install whatever a repo needs (claudio-vscode #1 burned 18
#: gate attempts on `npm: not found` before the image shipped node).
#: Deliberately a small allowlist — names must be Debian's, and a wrong guess
#: must never install an unrelated binary that shadows the missing one.
_AUTO_INSTALL = {
    "npm": ("nodejs", "npm"),
    "node": ("nodejs", "npm"),
    "rg": ("ripgrep",),
    "jq": ("jq",),
    "make": ("make",),
    "cmake": ("cmake",),
    "gcc": ("gcc",),
    "g++": ("g++",),
    "sqlite3": ("sqlite3",),
    "curl": ("curl",),
    "wget": ("wget",),
    "ffmpeg": ("ffmpeg",),
    "pandoc": ("pandoc",),
    "dot": ("graphviz",),
}


def _missing_tool_name(output: str) -> str:
    ms = _MISSING_TOOL_RE.findall(output or "")
    return ms[-1] if ms else ""


def _apt_install(packages: tuple[str, ...]) -> bool:
    """Best-effort one-shot apt install for a check's missing tool.

    Timeouts stay well under the runner's 600s running lease: the heartbeat
    is stopped while the gate runs, so a slow mirror must fail back into the
    gate's own bookkeeping, not into a lease expiry that requeues the task
    under a still-running attempt.
    """
    try:
        r = subprocess.run(["apt-get", "update"], capture_output=True,
                           text=True, timeout=120)
        if r.returncode != 0:
            return False
        r = subprocess.run(
            ["apt-get", "install", "-y", "--no-install-recommends", *packages],
            capture_output=True, text=True, timeout=300)
        return r.returncode == 0
    except Exception:  # noqa: BLE001 - install is best-effort
        return False


class EvidenceGate:
    def __init__(self, wt: WorktreeManager,
                 command_timeout_s: Optional[int] = 900,
                 scratch_dir: Optional[str | Path] = None):
        # A per-command timeout is mandatory, not optional: without one a hung
        # check (network stall during npm install) wedges the single-capacity
        # runner indefinitely with no event and no lease expiry.
        self.wt = wt
        self.command_timeout_s = command_timeout_s
        self._installed: set[str] = set()
        # failed installs are memoized too: a dead mirror must cost one apt
        # attempt per tool per task, not one per check (each attempt is
        # minutes of single-capacity runner stall)
        self._install_failed: set[str] = set()
        # Where oversized command output is spilled so the full text survives
        # the transcript's bounded excerpt. Defaults beside the worktrees (the
        # durable work root), not inside them: a passed task's worktree is
        # removed, and the artifact must outlive it.
        self.scratch_dir = (Path(scratch_dir) if scratch_dir is not None
                            else Path(wt.work_root) / SPILL_SUBDIR)

    def _exec(self, cmd: str, worktree: Path) -> tuple[Optional[int], str, str]:
        """Run one check command. Returns (rc, output, error_detail).

        error_detail is non-empty only when the process never produced an
        exit code (timeout / unrunnable); rc is None in that case.
        """
        try:
            proc = subprocess.run(
                cmd, shell=True, cwd=str(worktree),
                capture_output=True, text=True,
                timeout=self.command_timeout_s, env=self._env())
            return proc.returncode, (proc.stdout or "") + (proc.stderr or ""), ""
        except subprocess.TimeoutExpired:
            return None, "", f"timeout > {self.command_timeout_s}s"
        except Exception as exc:  # noqa: BLE001
            return None, "", f"unrunnable: {exc}"

    def _record_output(self, entry: dict[str, Any], output: str, *,
                       cmd_index: int) -> None:
        """Put a command's output into the evidence entry, spilling overflow.

        Output within ``OUTPUT_TAIL_LIMIT`` is stored verbatim — normal-sized
        output is untouched. Anything larger keeps only a bounded excerpt in
        the entry and the full text goes to a scratch artifact file whose path
        is recorded as ``output_artifact``. A spill failure (read-only volume,
        disk full) must never fail an otherwise-green check, so it degrades
        back to the old truncation with a warning.
        """
        if len(output) <= OUTPUT_TAIL_LIMIT:
            entry["output_tail"] = output
            return
        entry["output_tail"] = output[-OUTPUT_TAIL_LIMIT:]
        # Full size of the command's output, recorded even when the spill
        # itself fails: the transcript keeps only the bounded excerpt, but
        # the session still produced all of it, and the per-session
        # transcript budget (executor.budget) accounts spilled output at
        # this size so a verbose session warns before it outgrows the agent.
        entry["output_chars"] = len(output)
        try:
            self.scratch_dir.mkdir(parents=True, exist_ok=True)
            path = self.scratch_dir / f"run{cmd_index}-{uuid.uuid4().hex[:12]}.txt"
            path.write_text(output, encoding="utf-8", errors="replace")
        except OSError as exc:
            log.warning("output spill to %s failed: %s", self.scratch_dir, exc)
            return
        entry["output_artifact"] = str(path)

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
        for cmd_index, cmd in enumerate(run_cmds):
            entry: dict[str, Any] = {"check": "run", "cmd": cmd}
            # Audit flag, not a verdict: the command still runs and its exit
            # code still decides, but the recorded evidence shows that this
            # check could have passed with the feature absent.
            if is_vacuous_check(cmd):
                entry["vacuous"] = True
            rc, output, err = self._exec(cmd, worktree)
            if rc == 127 and not err:
                # A missing binary is an environment gap, not the agent's
                # fault: the gate container is root with network, so it
                # installs allowlisted tools and reruns the check. Bounded at
                # two installs per check, re-parsing after every rerun — the
                # rerun may exit 127 on a *different* tool than the first pass
                # (`npm ci && rg ...` with both absent), and a stale name would
                # tag an installed tool and skip the one still missing.
                installed_here: list[str] = []
                for _ in range(2):
                    tool = _missing_tool_name(output)
                    if (not tool or tool not in _AUTO_INSTALL
                            or tool in self._installed
                            or tool in self._install_failed):
                        break
                    if not _apt_install(_AUTO_INSTALL[tool]):
                        self._install_failed.add(tool)
                        break
                    self._installed.add(tool)
                    installed_here.append(tool)
                    rc, output, err = self._exec(cmd, worktree)
                    if rc != 127 or err:
                        break
                if installed_here:
                    entry["auto_installed"] = ",".join(installed_here)
                if rc == 127 and not err:
                    tool = _missing_tool_name(output)
                    if tool:
                        # still missing (not allowlisted, install failed, or a
                        # third tool): tag it so the runner fails the task
                        # fast instead of burning the attempt ladder on a
                        # check that can only repeat (claudio-vscode #1: 3
                        # attempts x 2 plans all died on `npm: not found`).
                        entry["missing_tool"] = tool
            if not err and rc != 0 and is_environment_failure(rc, output):
                # Environment gap, not bad work: the same command in the same
                # image fails identically on every retry, so the ladder is
                # aborted (see ``gate_error_code``) and the task is blocked
                # with a root cause naming the missing prerequisite.
                entry["env_failure"] = True
                if "missing_tool" not in entry:
                    tool = _missing_tool_name(output)
                    if tool:
                        entry["missing_tool"] = tool
            if err:
                entry.update(ok=False, detail=err)
            else:
                entry["exit"] = rc
                self._record_output(entry, output, cmd_index=cmd_index)
                # The exit code is the verdict. Requiring non-empty output made
                # any silent-by-design command unsatisfiable: claudio#133 T4
                # burned 3 attempts on `git commit -q ... || true`, which
                # succeeded, printed nothing, and was therefore "failed".
                # Emptiness is recorded as a flag for the planner, never fatal.
                entry["ok"] = rc == 0
                if rc != 0:
                    entry["detail"] = f"exit {rc}"
                elif not output.strip():
                    entry["empty_output"] = True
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
                "root_cause": "" if passed else environment_root_cause(checks),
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
