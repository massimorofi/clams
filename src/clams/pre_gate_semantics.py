"""Gate-side caller for the pre-gate behavior-semantics check (#529).

scripts/pre-gate-semantics.sh generalizes the pre-gate trigger to ANY
behavior-semantics change (src/clams/**, config/agents/**, scripts/**), but
nothing in the production path invoked it — the generalization existed only
as a tested island, the same failure mode the #518/#523 wirings fixed for
``gate_env_setup`` and ``gate_baseline``. This module is the wiring:
:class:`clams.executor.evidence.EvidenceGate.run` calls
:func:`evaluate_pre_gate_semantics` before the gate's run commands, so
superseded-behavior assertions surface pre-gate instead of late inside the
run-command loop.

The trigger logic (which paths fire, which suites run, fail-fast ordering)
stays in the shell script — ONE source of truth; this module only invokes
the script and interprets its machine-readable status line
(``pre-gate-semantics: status=skipped|passed|failed``). It deliberately
re-implements none of the path matching: a second inline copy of the trigger
would drift from the script exactly like a second copy of the failure
taxonomy drifted from :mod:`clams.taxonomy`.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any, Optional

#: The script is part of the repo under test; a worktree without it simply
#: has no semantics check (other projects may not carry it).
SCRIPT_REL = Path("scripts") / "pre-gate-semantics.sh"

#: The suites are ordinary pytest runs; bound them generously but finitely
#: — a hung semantics suite must not hang the gate verdict.
DEFAULT_TIMEOUT_SECONDS = 900

_STATUS_RE = re.compile(
    r"^pre-gate-semantics: status=(skipped|passed|failed)\s*$", re.M)
_SUITES_RUN_RE = re.compile(
    r"^pre-gate-semantics: suites_run=(\d+)\s*$", re.M)
_FAIL_RE = re.compile(r"^pre-gate-semantics: FAIL: (.*)$", re.M)

CHECK_NAME = "semantics_check"


def evaluate_pre_gate_semantics(
        worktree: Path | str,
        base_ref: Optional[str] = None,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS) -> Optional[dict[str, Any]]:
    """Run the worktree's pre-gate semantics check; return an evidence entry.

    Returns ``None`` when there is nothing to record: no script in the
    worktree, or the script decided the change set touches no
    behavior-semantics path (``status=skipped``). Otherwise a check dict
    named ``semantics_check`` — ``ok=True`` when the triggered suites
    passed, ``ok=False`` with a detail when one failed or the check could
    not run (fail-loud: a silent skip would hide exactly the superseded
    assertions this guards).
    """
    script = Path(worktree) / SCRIPT_REL
    if not script.is_file():
        return None

    env = dict(os.environ)
    if base_ref:
        # The gate knows the task's own baseline; without this the script
        # falls back to origin/main/main, which on a seeded retry worktree
        # is not the ref this task's diff starts from.
        env.setdefault("PRE_GATE_BASE_REF", str(base_ref))

    try:
        proc = subprocess.run(["sh", str(script)], cwd=str(worktree),
                              capture_output=True, text=True, env=env,
                              timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        tail = exc.stdout if isinstance(exc.stdout, str) else ""
        return {"check": CHECK_NAME, "ok": False, "incomplete": True,
                "detail": f"pre-gate semantics check timed out "
                          f"after {timeout}s",
                "output_tail": (tail or "")[-2000:]}
    except OSError as exc:
        return {"check": CHECK_NAME, "ok": False, "incomplete": True,
                "detail": f"pre-gate semantics check could not run: {exc}"}

    output = (proc.stdout or "") + (proc.stderr or "")
    statuses = _STATUS_RE.findall(output)
    status = statuses[-1] if statuses else None

    if proc.returncode != 0:
        fails = _FAIL_RE.findall(output)
        detail = fails[-1] if fails else (
            f"pre-gate semantics check exited {proc.returncode}")
        entry: dict[str, Any] = {"check": CHECK_NAME, "ok": False,
                                 "exit": proc.returncode,
                                 "detail": detail[:500]}
        if status == "failed":
            entry["status"] = "failed"
        entry["output_tail"] = output[-2000:]
        return entry

    if status == "skipped":
        # Behavior semantics unchanged: record nothing, so the verdict shape
        # of a docs/test-only/frontend task is exactly what it was before.
        return None

    entry = {"check": CHECK_NAME, "ok": True}
    runs = _SUITES_RUN_RE.findall(output)
    if runs:
        entry["suites_run"] = int(runs[-1])
    if status != "passed":
        # rc 0 without the marker (a script older than the contract): the
        # suites ran and passed — record it, but say the marker was absent
        # rather than inventing a suite count.
        entry["status_marker"] = "absent"
    return entry
