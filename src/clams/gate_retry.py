"""Retry re-verify-then-accept gate rule (issue #405).

Root cause (#405): the gate's ``commits`` check mandates >= 1 commit on the
task branch vs the attempt's baseline. On a *retry* that mandate is the wrong
question. Attempt 2 is seeded from attempt 1's branch (retry work reuse), so
when attempt 1 already committed the correct fix — the #405 case: fix commit
``c59b5e8`` on the branch, the required commands passing — the work is done
and the only thing missing is the gate admitting it. Demanding a *new*
substantive in-scope commit anyway pushed the attempt-2 agent to hunt for a
"residual gap" to justify a commit, i.e. to fabricate work the task never
asked for.

The fix: on a retry attempt whose branch head still equals the prior attempt's
head (no new commit was made), the gate does not mandate a new commit. It
first re-runs the task's required commands against the current branch state
(the gate's run-command step already does exactly this) and **accepts** the
already-committed fix when they all pass. A retry whose required commands
fail still fails the gate — the re-verify path rescues proven-good state,
nothing else. Fail-closed on every unknown: no prior head (not a retry, or
the prior head is unreadable), no run commands, or any failing run command
all leave the original commits mandate in force.

The rule is deliberately narrow: it only ever *relaxes* the commits check,
and only for the exact state the prior attempt left behind (head unchanged).
Scope, clean-tree and every other gate check keep running and keep deciding.
Rejections carry the #312 record shape (``criterion`` / ``expected`` /
``observed`` / ``evaluated_commit``) that :mod:`clams.gate_verdict` and the
evidence gate use, mirroring how :mod:`clams.gate_changed_since` ships the
#421 check as a standalone module the gate calls.
"""
from __future__ import annotations

from typing import Any, Optional

#: criterion identifier for this check (#312 record shape, like
#: ``CRITERION_CHANGED_SINCE`` in :mod:`clams.gate_changed_since`)
CRITERION_RETRY_REVERIFY = "retry_reverify"

#: what the rule required, stated once for every rejection record
_EXPECTED = ("on a retry whose branch head equals the prior attempt's head, "
             "the task's required commands re-run against the current branch "
             "state and all pass; the already-committed fix is then accepted "
             "and no new commit is mandated")


def retry_reverify_decision(*, head: str, prior_attempt_head: Optional[str],
                            run_checks: Optional[list[dict[str, Any]]],
                            evaluated_commit: str = "") -> dict[str, Any]:
    """Decide the re-verify-then-accept path for one retry gate evaluation.

    ``head`` is the branch head the gate is evaluating, ``prior_attempt_head``
    the head the previous attempt left on this branch (empty/None when this is
    not a retry or the prior head is unknown), and ``run_checks`` the gate's
    own ``check == "run"`` entries from re-running the brief's required
    commands against the current tree — in execution order.

    Returns ``{"applies": bool, "accepted": bool, "commands_passed": bool,
    "reason": str, "rejections": [...]}``. ``applies`` is True only for a
    retry whose head is unchanged from the prior attempt's head — the exact
    "fix already committed, no new commit made" state. ``accepted`` additionally
    requires that at least one required command ran and every one of them
    passed. When the rule applies but cannot accept, the rejection names the
    failing re-verification in the #312 record shape; when it does not apply
    the gate's original commits mandate stays in force and no rejection is
    added here (the commits check records its own).
    """
    head = str(head or "")
    prior = str(prior_attempt_head or "")
    applies = bool(prior) and head == prior

    ran = [c for c in (run_checks or []) if isinstance(c, dict)]
    commands_passed = bool(ran) and all(bool(c.get("ok")) for c in ran)

    if not applies:
        return {"applies": False, "accepted": False,
                "commands_passed": commands_passed, "reason": "",
                "rejections": []}

    if commands_passed:
        return {"applies": True, "accepted": True, "commands_passed": True,
                "reason": (
                    f"retry re-verify: branch head {head[:12]} equals the "
                    "prior attempt's head and all "
                    f"{len(ran)} required command(s) passed against the "
                    "current branch state — the already-committed fix is "
                    "accepted, no new commit required"),
                "rejections": []}

    failed = [str(c.get("cmd") or c.get("detail") or "required command")
              for c in ran if not c.get("ok")]
    shown = ", ".join(failed[:5]) or "(no required command was run)"
    return {"applies": True, "accepted": False,
            "commands_passed": False,
            "reason": (
                f"retry re-verify: branch head {head[:12]} equals the prior "
                f"attempt's head but the required commands did not all pass "
                f"against the current branch state (failed: {shown}); the "
                "already-committed fix is not accepted and the commits "
                "mandate stays in force"),
            "rejections": [{
                "criterion": CRITERION_RETRY_REVERIFY,
                "expected": _EXPECTED,
                "observed": (f"head unchanged from the prior attempt "
                             f"({head[:12]}) but re-verification failed: "
                             f"{shown}")[:500],
                "evaluated_commit": evaluated_commit or head,
            }]}
