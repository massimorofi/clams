"""Deterministic evidence gate (§7.6) — Clams-run, never model text.

Checks, all mandatory:
  * every ``run:`` command exits 0 (empty output is flagged, not fatal)
  * >= 1 commit on the task branch vs base_ref
  * changed files subset of writable globs and disjoint from forbidden
  * ``git status --porcelain`` empty (everything committed)
Any check missing/unparseable => FAIL (fail-closed).

Every rejection also carries a structured record (issue #312): the failed
criterion identifier, the expected evidence, the observed evidence, and the
commit the gate evaluated — see :func:`rejection_records`. The records ride
inside the evidence dict, so they are persisted verbatim into
``tasks.result_json`` by the planner's ``task.result`` handler and readable
by downstream consumers without re-running the gate or parsing the free-text
``reason``.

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

import re
import subprocess
from pathlib import Path
from typing import Any, Optional

from ..contracts import is_vacuous_check
from .provision import AUTO_INSTALL as _AUTO_INSTALL, apt_install as _apt_install
from .provision import preflight_toolchains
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

# --------------------------------------------------------------------------
# Structured rejection records (issue #312)
#
# ``reason`` is a human-readable sentence; a consumer that had to branch on
# *why* the gate refused was parsing prose. Every failed check now also yields
# a machine-readable record: the failed criterion identifier, what the gate
# expected, what it actually observed, and the commit the gate evaluated.
# --------------------------------------------------------------------------

#: One sentence per criterion stating what the gate required of the evidence.
CRITERION_EXPECTED: dict[str, str] = {
    "preflight": ("every toolchain binary the brief declares is available "
                  "in the gate environment (or provisionable by the gate)"),
    "run_commands": "the brief declares at least one run command",
    "run": "the run command exits 0",
    "commits": "at least 1 commit on the task branch vs the baseline",
    "scope": ("changed files stay inside the writable globs and outside "
              "forbidden paths"),
    "clean_tree": "git status --porcelain is empty (everything committed)",
}

#: cap for the observed field: the record must stay small enough to survive
#: the runner's payload trimming alongside every other rejection.
_OBSERVED_MAX = 500


def _observed_for_check(check: dict[str, Any]) -> str:
    """What the gate actually saw, for one failed check."""
    name = str(check.get("check", ""))
    detail = str(check.get("detail") or "").strip()
    if name == "run":
        parts: list[str] = []
        cmd = str(check.get("cmd") or "").strip()
        if cmd:
            parts.append(f"command {cmd!r}")
        if detail:
            parts.append(detail)
        elif check.get("exit") is not None:
            parts.append(f"exit {check['exit']}")
        tail = str(check.get("output_tail") or "").strip()
        if tail:
            parts.append(f"output tail: {tail[-200:]}")
        observed = "; ".join(parts) or "run command failed"
    elif name == "commits":
        if check.get("count") is not None:
            observed = (f"{check['count']} commit(s) ahead of baseline "
                        f"{check.get('baseline', '')}")
            if detail:
                observed += f" ({detail})"
        else:
            observed = detail or "commit count unreadable"
    elif name == "scope":
        violations = check.get("violations") or []
        if violations:
            shown = ", ".join(str(v) for v in list(violations)[:10])
            if len(violations) > 10:
                shown += f" (+{len(violations) - 10} more)"
            observed = f"out-of-scope changes: {shown}"
        else:
            observed = detail or "scope check failed"
    elif name == "clean_tree":
        observed = (f"uncommitted changes: {detail}" if detail
                    else "working tree not clean")
    else:
        observed = detail or "check failed"
    return observed[:_OBSERVED_MAX]


def rejection_records(checks: Optional[list[dict[str, Any]]],
                      evaluated_commit: str = "") -> list[dict[str, str]]:
    """One structured record per failed check ([] when every check passed).

    Each record: ``criterion`` (the failed criterion identifier), ``expected``
    (the evidence the gate required), ``observed`` (the evidence it actually
    got) and ``evaluated_commit`` (the commit the gate was looking at). All
    four are non-empty for every record the gate produces on a real worktree.
    """
    out: list[dict[str, str]] = []
    for c in checks or []:
        if not isinstance(c, dict) or c.get("ok"):
            continue
        name = str(c.get("check", ""))
        out.append({
            "criterion": name,
            "expected": CRITERION_EXPECTED.get(name, "the gate check passes"),
            "observed": _observed_for_check(c),
            "evaluated_commit": evaluated_commit,
        })
    return out


def _missing_tool_name(output: str) -> str:
    ms = _MISSING_TOOL_RE.findall(output or "")
    return ms[-1] if ms else ""


class EvidenceGate:
    def __init__(self, wt: WorktreeManager,
                 command_timeout_s: Optional[int] = 900):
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

        # 0. toolchain preflight (#315): every binary the brief *declares*
        # must be available before a single check command runs. A missing one
        # that the gate cannot provision is an environment gap — the identical
        # command fails identically on every retry — so the run aborts here,
        # env-class, before any attempt is consumed, with a root cause naming
        # the prerequisite and how to provide it.
        pre = preflight_toolchains(brief)
        pre_entry: dict[str, Any] = {"check": "preflight", "ok": pre["ok"],
                                     "declared": pre["declared"]}
        if pre["provisioned"]:
            pre_entry["provisioned"] = ",".join(pre["provisioned"])
        if not pre["ok"]:
            tool = pre["missing"][0]
            pre_entry.update(ok=False, missing_tool=tool, env_failure=True,
                             exit=ENV_EXIT_CODE, detail=pre["root_cause"])
            checks.append(pre_entry)
            try:
                evaluated_commit = self.wt.head_commit(worktree)
            except Exception:  # noqa: BLE001
                evaluated_commit = ""
            return {"passed": False,
                    "reason": f"preflight: {pre['root_cause']}"[:1000],
                    "checks": checks,
                    "rejections": rejection_records(checks, evaluated_commit),
                    "root_cause": environment_root_cause(checks),
                    "changed_files": []}
        if pre["provisioned"]:
            # a clean no-op preflight adds no evidence; a provisioning it
            # performed is audit-relevant, so only that case is recorded
            checks.append(pre_entry)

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
                entry["output_tail"] = output[-2000:]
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
        rejections: list[dict[str, str]] = []
        if not passed:
            # the commit the gate evaluated: HEAD of the worktree it just
            # measured. Best-effort — a worktree whose HEAD cannot be read
            # still gets its rejection records, with an empty commit.
            try:
                evaluated_commit = self.wt.head_commit(worktree)
            except Exception:  # noqa: BLE001
                evaluated_commit = ""
            rejections = rejection_records(checks, evaluated_commit)
        return {"passed": passed, "reason": reason[:1000], "checks": checks,
                "rejections": rejections,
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
