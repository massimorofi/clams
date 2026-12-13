"""Clean-main baseline: pre-existing failures never cost an attempt (#523).

The attempt-1 gate failure on #434 was caused by tests (``test_bus``,
``test_workflows_collapse``) that the agent could only confirm were
pre-existing by re-running them on a clean main checkout with an identical
failure set — an attempt spent rediscovering that the repo was already red.
This module computes that baseline **once** and subtracts it from gate
verdicts:

* :func:`collect_failing_tests` — the failing test ids of a suite run,
  parsed from pytest's short summary (``FAILED <nodeid> - ...``);
* :func:`baseline_preexisting_failures` — run the suite on a clean-main
  checkout and record its failing ids (the baseline);
* :func:`partition_failures` — split a task's failures into
  ``pre_existing`` (in the baseline) and ``introduced`` (the task's own);
* :func:`check_is_baselined` — whether one failing check is fully covered
  by the baseline; the verdict path (:func:`clams.gate_verdict
  .verdict_from_report`) uses it to *exclude* baselined failures from the
  gate verdict (#523), so a red the repo already had cannot fail a task;
* :func:`annotate_verdict_with_baseline` — mark a gate verdict's failing
  checks with the split, so the retry context says *which* failures the
  change actually caused; when every failure is pre-existing the verdict is
  reported ``pre_existing`` (the gate still fails fail-closed, but the blame
  record is correct and the attempt is not charged to the work);
* :func:`circuit_break_allowed` — #401's breaker stops a task that repeats
  the identical failed check across attempts; before it fires, the repeated
  checks are compared against the baseline: failures that reproduce
  identically on clean main are a repo/environment condition the task
  cannot fix, so the breaker must not kill the task over them (route them
  to the existing env_blocked/pre-existing handling instead).

The suite runner is injectable (``run``) so the logic is testable without
paying for a real pytest run; the default runner shells out.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Callable, Optional

#: default suite command — the gate's own unit suite
DEFAULT_SUITE_COMMAND = "python -m pytest tests/unit"

_FAILED_LINE_RE = re.compile(r"^FAILED\s+(\S+?)(?:\s+-|$)", re.M)
_ERROR_LINE_RE = re.compile(r"^ERROR\s+(\S+?)(?:\s+-|$)", re.M)


def collect_failing_tests(output: str) -> list[str]:
    """Failing test ids from pytest output's short summary section.

    Picks up both ``FAILED path::test - reason`` and collection ``ERROR``
    lines; order preserved, duplicates removed.
    """
    seen: dict[str, None] = {}
    for m in _FAILED_LINE_RE.finditer(output or ""):
        seen.setdefault(m.group(1), None)
    for m in _ERROR_LINE_RE.finditer(output or ""):
        seen.setdefault(m.group(1), None)
    return list(seen)


def _default_runner(command: str, cwd: Path) -> str:
    try:
        proc = subprocess.run(command, shell=True, cwd=str(cwd),
                              capture_output=True, text=True, timeout=3600)
        return (proc.stdout or "") + (proc.stderr or "")
    except Exception as exc:  # noqa: BLE001
        return f"baseline run failed: {exc}"


def baseline_preexisting_failures(
        clean_main_dir: Path | str,
        command: str = DEFAULT_SUITE_COMMAND,
        run: Optional[Callable[[str, Path], str]] = None) -> dict[str, Any]:
    """The failing-test-id baseline of a clean main checkout.

    ``clean_main_dir`` is a checkout of the base ref with no task changes —
    exactly the re-run the #434 agent had to do by hand. Returns
    ``{"failing": [...], "command": ..., "dir": ...}``; the caller persists
    it (e.g. as JSON) and reuses it until the base ref moves.
    """
    runner = run or _default_runner
    directory = Path(clean_main_dir)
    output = runner(command, directory)
    return {"failing": collect_failing_tests(output),
            "command": command, "dir": str(directory)}


def check_is_baselined(check: dict[str, Any], baseline: set[str]) -> bool:
    """True when a failing check is fully covered by the clean-main baseline.

    Two ways a check is covered: its own recorded id (``test``/``cmd``/
    ``check`` field) is in the baseline, or the failing test ids parsed from
    its recorded output are non-empty and *all* in the baseline — a suite
    command whose every failure reproduces on untouched main says nothing
    about this change, so the verdict path excludes it (#523).
    """
    if not baseline:
        return False
    for key in ("test", "cmd", "check"):
        ident = str(check.get(key) or "").strip()
        if ident and ident in baseline:
            return True
    failing = collect_failing_tests(str(check.get("output") or ""))
    return bool(failing) and all(f in baseline for f in failing)


def partition_failures(failing: list[str],
                       baseline: list[str] | set[str]) -> dict[str, list[str]]:
    """Split failures into pre-existing (in the baseline) and introduced."""
    base = set(baseline or [])
    pre_existing = [f for f in failing if f in base]
    introduced = [f for f in failing if f not in base]
    return {"pre_existing": pre_existing, "introduced": introduced}


def annotate_verdict_with_baseline(evidence: dict[str, Any],
                                   baseline: list[str] | set[str]) -> dict[str, Any]:
    """Classify a failed verdict's failures against the clean-main baseline.

    Adds ``baseline_pre_existing`` / ``baseline_introduced`` lists and, when
    every failure is pre-existing, marks the verdict ``pre_existing`` with a
    root cause naming the baseline — the attempt is never charged for a red
    the repo already had. A verdict with no failures is returned untouched.
    Mutates and returns ``evidence``.
    """
    if not isinstance(evidence, dict) or evidence.get("passed"):
        return evidence
    failing = [str(c.get("cmd") or c.get("check") or "")
               for c in (evidence.get("checks") or [])
               if isinstance(c, dict) and not c.get("ok")]
    split = partition_failures(failing, baseline)
    evidence["baseline_pre_existing"] = split["pre_existing"]
    evidence["baseline_introduced"] = split["introduced"]
    if split["pre_existing"] and not split["introduced"]:
        evidence["pre_existing"] = True
        evidence["root_cause"] = (
            "pre-existing failure: every failing check also fails on the "
            "clean-main baseline; not caused by this change")
    return evidence


def load_baseline_file(path: Path | str) -> list[str]:
    """Read a persisted baseline JSON (the shape ``baseline_preexisting_
    failures`` returns: ``{"failing": [...], ...}``).

    Best-effort by contract: a missing, unreadable, or malformed file yields
    ``[]`` — an unknown baseline must never crash a gate verdict, and the
    consumers treat an empty baseline as "no exclusion evidence".
    """
    try:
        data = Path(path).read_text(encoding="utf-8")
        parsed = json.loads(data)
    except (OSError, ValueError):
        return []
    if isinstance(parsed, dict):
        parsed = parsed.get("failing")
    if not isinstance(parsed, list):
        return []
    return [str(x) for x in parsed]


def baseline_from_env(environ: Optional[dict[str, str]] = None
                      ) -> Optional[list[str]]:
    """The persisted clean-main baseline named by ``CLAMS_GATE_BASELINE_FILE``.

    The gate computes the baseline once (a full suite run on a clean main
    checkout) and persists it as JSON; the runner points at that file here so
    verdicts subtract it without paying for a re-run per task. Unset or
    unreadable → ``None``: the verdict is annotated exactly as before.
    """
    env = environ if environ is not None else os.environ
    path = str(env.get("CLAMS_GATE_BASELINE_FILE") or "").strip()
    if not path:
        return None
    return load_baseline_file(path) or None


def circuit_break_allowed(repeated_checks: list[str],
                          baseline: list[str] | set[str]) -> bool:
    """May #401's identical-repeat circuit breaker fire?

    False when the repeated failing checks are all in the clean-main
    baseline: an identical failure that reproduces on untouched main is a
    repo/environment condition, not a task looping on its own mistake —
    breaking the task over it kills work the agent can never fix. True when
    at least one repeated check is NOT pre-existing (the task is genuinely
    stuck) or the baseline is unknown (fail-open to the breaker's original
    behavior: an empty baseline must not silently disable protection).
    """
    if not repeated_checks:
        return True
    base = set(baseline or [])
    if not base:
        return True
    return any(c not in base for c in repeated_checks)
