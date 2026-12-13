"""One shared env/infra-vs-task failure taxonomy (#519, #517, #495).

Every fix in the env-failure epic grew its own classification code —
provider budget limits, gate command detection, dependency install,
postmortem infra classification, the #312 gate taxonomy — so the same
"whose fault is this failure?" decision was re-derived per module and could
drift. This module is the single registry that decision lives in: the gate
path (:mod:`clams.executor.evidence`, :mod:`clams.gate_verdict`) and the
postmortem path (:mod:`clams.postmortem.report`) both import from here, and
neither keeps a private copy of the logic.

Three gate failure classes (the #312 taxonomy, moved out of
``executor.evidence`` verbatim so there is exactly one implementation):

* ``code`` — complete failing evidence; the work is wrong, the retry ladder
  applies;
* ``environment`` — a prerequisite is missing from the gate environment, the
  harness killed the suite (#495), or the gate could not run at all; retrying
  cannot help, so the ladder is aborted and the task blocked with a root
  cause;
* ``inconclusive`` — the gate never saw a complete verdict (truncated log, no
  exit code); rerun the check for free.

Infra kinds for postmortem reporting (#424's vocabulary, ported so the
postmortem and the dispatch-time classifiers agree): engine crashes, API
transport faults, connection timeouts, and "other" infra (a provider budget
limit, a gate environment gap). A failure that names any of these is infra
*no matter which coarse class the attempt row stored* — that re-derivation is
the epic invariant: env/infra failures must never surface as task failures.

The failure-mode registry below is the extension point: a new env failure
mode registers once here (``register_failure_mode``) and every consumer —
gate verdict, error code, postmortem finding — branches on the same class.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Optional

# ---------------------------------------------------------------------------
# Gate failure classes (the #312 taxonomy)
# ---------------------------------------------------------------------------

#: the work is wrong — complete failing evidence the agent must fix
#: (the retry ladder applies: the budget is consumed)
FAILURE_CODE = "code"
#: a prerequisite is missing from the gate environment, the harness killed
#: the suite process (#495), or the gate could not run at all — retrying
#: cannot help; the remaining budget is never spent
FAILURE_ENVIRONMENT = "environment"
#: the gate never observed a complete verdict (truncated/partial output, no
#: exit code) — rerun the check before treating it as a code defect; never
#: charged as a code failure and never charged against the attempt budget
FAILURE_INCONCLUSIVE = "inconclusive"

#: the three failure classes; precedence runs in this order
FAILURE_CLASSES = (FAILURE_ENVIRONMENT, FAILURE_INCONCLUSIVE, FAILURE_CODE)

#: the shell's "command not found" status. A check that dies this way is an
#: environment gap, not bad work: no retry of the identical command can pass.
ENV_EXIT_CODE = 127

#: the shell status of a process killed by SIGKILL (128 + 9). A suite that
#: dies this way was killed by the harness or the kernel, not by a failing
#: test — the tests never got to render a verdict (#495).
HARNESS_KILL_EXIT = 137

#: `/bin/sh: 1: npm: not found` / `bash: npm: command not found`.
#: End-of-line anchored and last-match-wins: a script may echo informational
#: "X: not found" text mid-run (an optional-dependency probe), but the shell's
#: own error for the command that produced exit 127 is the last such line.
MISSING_TOOL_RE = re.compile(
    r"([\w.+-]+): (?:not found|command not found)[ \t]*$", re.M)

#: some shells and wrappers print the phrase without setting 127.
COMMAND_NOT_FOUND_RE = re.compile(r"command not found", re.I)

#: output markers that say the SIGKILL came from the kernel's OOM killer
#: rather than an external `kill -9` or a harness timeout.
_OOM_RE = re.compile(r"out of memory|oom[-_ ]?kill|killed process", re.I)

#: output markers that say a harness time limit fired before the kill.
_TIMEOUT_RE = re.compile(r"timed? out|timeout|deadline exceeded", re.I)


def is_environment_failure(exit_code: Optional[int], output: str = "") -> bool:
    """True when a failed check failed because the environment lacks a tool.

    Exit 127 is the shell's "command not found" status; the phrase alone also
    counts, because a wrapper (``set -o pipefail``, a make recipe) can surface
    it under a different exit code.
    """
    if exit_code == ENV_EXIT_CODE:
        return True
    return bool(COMMAND_NOT_FOUND_RE.search(output or ""))


def classify_harness_kill(returncode: Optional[int], output: str = "",
                          timed_out: bool = False) -> str:
    """Why a suite process was SIGKILLed (exit 137), or '' when it wasn't.

    A harness kill is neither a test failure nor (necessarily) an OOM: the
    observed case (18dfc887, #400) burned a whole attempt diagnosing an
    exit-137 run whose cgroup had no memory limit and whose host had 82 GB
    free. The gate captures the most specific reason it can see — a timeout
    limit, an OOM kill, or a bare external SIGKILL — so the kill is reported
    distinctly from test failures and is never charged to the work (#495).
    """
    if returncode != HARNESS_KILL_EXIT:
        return ""
    if timed_out:
        return "timeout limit: the harness killed the suite at its time limit"
    if _OOM_RE.search(output or ""):
        return "oom: the kernel OOM killer terminated the suite process"
    if _TIMEOUT_RE.search(output or ""):
        return ("timeout limit: the run reported a timeout before it was "
                "killed (exit 137)")
    return "external kill: the suite process was SIGKILLed (exit 137)"


def classify_gate_failure(evidence: Optional[dict[str, Any]]) -> str:
    """The one failure class of a gate verdict: code | environment |
    inconclusive ('' when the verdict passed).

    Precedence is fixed so the classes stay mutually exclusive: an environment
    gap outranks everything (the missing binary can be what cut the log
    short), and only a verdict whose *every* failing check was cut off
    (``incomplete``: no exit code at all, or ``truncated``: output killed
    mid-stream) is inconclusive — one complete failing check proves the work
    wrong and makes it a code failure. A harness kill (``harness_kill``,
    exit 137, #495) is an environment failure: the suite never rendered a
    verdict of its own, so the work is not proven wrong.
    """
    if (evidence or {}).get("passed"):
        return ""
    checks = [c for c in ((evidence or {}).get("checks") or [])
              if isinstance(c, dict)]
    if any(c.get("missing_tool") or c.get("env_failure")
           or c.get("harness_kill") for c in checks):
        return FAILURE_ENVIRONMENT
    failing = [c for c in checks if not c.get("ok")]
    if failing and all(c.get("incomplete") or c.get("truncated")
                       for c in failing):
        return FAILURE_INCONCLUSIVE
    return FAILURE_CODE


# ---------------------------------------------------------------------------
# Infra kinds (postmortem vocabulary, #424/#517)
# ---------------------------------------------------------------------------

INFRA_KIND_API_TRANSPORT = "api_transport"
INFRA_KIND_ENGINE_CRASH = "engine_crash"
INFRA_KIND_CONNECTION_TIMEOUT = "connection_timeout"
#: infra-class failure that is not one of the engine/transport kinds
#: (a provider budget limit, a gate environment gap) — still infra.
INFRA_KIND_OTHER = "other"

INFRA_KINDS = (INFRA_KIND_API_TRANSPORT, INFRA_KIND_ENGINE_CRASH,
               INFRA_KIND_CONNECTION_TIMEOUT, INFRA_KIND_OTHER)

#: coarse attempt-row failure classes that mean env/infra. The producer is
#: ``db.repo_attempts.classify_failure`` (which stores them on the row);
#: the consumers are ``detect_infra_kind``'s fallback and the postmortem
#: report's attempt scan. A bare ``("infra", "config")`` re-inlined at a
#: consumer is a second copy of this classification — the tuple below is
#: the one source both sides test against.
FAILURE_CLASS_INFRA = "infra"
FAILURE_CLASS_CONFIG = "config"

#: the recorded classes the postmortem lumps into ``infra_failure`` findings
POSTMORTEM_INFRA_FAILURE_CLASSES = (FAILURE_CLASS_INFRA, FAILURE_CLASS_CONFIG)

#: error-code prefixes that always mean infra (mirrors
#: ``db.repo_attempts._INFRA_ERROR_CODES`` and retryDispatch).
INFRA_CODE_PREFIXES = ("infra:", "claudio:")

# ---------------------------------------------------------------------------
# Error-code vocabulary (#519)
#
# The complete set of error-code strings the classification decisions match
# on, defined exactly once. The gate path (``executor.evidence``), the
# executor runner, and the dispatch DB layer (``db.repo_tasks``,
# ``db.repo_attempts``) all import these names instead of re-inlining the
# strings: a second copy of the vocabulary is a second copy of the
# classification, free to drift from the taxonomy that decides with it.
# ---------------------------------------------------------------------------

#: the gate's missing-tool environment gap (exit 127 / "command not found").
ERROR_CODE_GATE_MISSING_TOOL = "gate:missing_tool"
#: the gate's inconclusive verdict (truncated/partial output: it never saw a
#: complete verdict) — rerun the check for free; never charged as a code
#: failure and never against the attempt budget.
ERROR_CODE_GATE_INCONCLUSIVE = "gate:inconclusive"
#: Clams itself is misconfigured (bad credentials, broken config).
ERROR_CODE_CLAUDIO_CONFIG = "claudio:config"
ERROR_CODE_INFRA_CONFIG = "infra:config"
#: provider budget/usage limit marked non-retryable (#409).
ERROR_CODE_BUDGET_LIMIT = "infra:budget_limit"
#: the claudio container is down/unreachable — transient infra, requeue free.
ERROR_CODE_UNAVAILABLE = "claudio:unavailable"
ERROR_CODE_AUTH = "claudio:auth"
ERROR_CODE_GENERIC = "claudio:error"

#: prefix of the root-cause sentence recorded on a task blocked by a missing
#: environment prerequisite; the gate owns the full sentence, this is its
#: stable head that the DB layer matches back on.
ENV_ROOT_CAUSE_PREFIX = "environment prerequisite missing"

#: error classes that fail identically on every retry (broken config, bad
#: credentials, missing tool) — the retry ladder is skipped and the task
#: goes straight to ``failed`` with an actionable alert.
CONFIG_CLASS_ERRORS = (ERROR_CODE_AUTH, ERROR_CODE_CLAUDIO_CONFIG,
                       ERROR_CODE_INFRA_CONFIG, ERROR_CODE_GATE_MISSING_TOOL)

#: transient infrastructure faults (claudio container down/unreachable):
#: not the agent's fault — requeue WITHOUT burning the attempt.
INFRA_ERROR_CODES = (ERROR_CODE_UNAVAILABLE,)

#: subset of ``CONFIG_CLASS_ERRORS`` that is an *environment* gap: a
#: verification command whose binary is absent (exit 127). Like every
#: config-class error it skips the retry ladder, but parks the task on
#: 'blocked' with a root cause instead of 'failed' — the work was never
#: wrong, the prerequisite is missing.
ENV_CLASS_ERRORS = (ERROR_CODE_GATE_MISSING_TOOL,)

#: error codes of gate/provider env failures fixed at dispatch time (#517):
#: the gate's missing-tool env gap and the provider budget limit must reach
#: postmortem reporting as infra, not as task failures.
ENV_ERROR_CODES = (ERROR_CODE_GATE_MISSING_TOOL, ERROR_CODE_BUDGET_LIMIT)

#: engine crashes: the agent engine (or its child process) died mid-run.
#: Deliberately specific — a task whose own app crashes is a code defect and
#: would not name "engine"/"child process"/a fatal signal here.
ENGINE_CRASH_RE = re.compile(
    r"\bengine[\s_-]+(?:crash\w*|died|exited|terminated|failure)\b"
    r"|\bchild[\s_-]+process[\s_-]+(?:crashed|exited|died|was[\s_-]+killed)\b"
    r"|\b(?:segfault|core[\s_-]+dumped)\b|\bSIG(?:SEGV|ABRT|KILL)\b"
    r"|\bpanic:|out of memory|\bOOM\b", re.I)

#: API transport errors: the wire between orchestrator and provider broke.
#: Checked before connection timeouts so "gateway timeout" counts as
#: transport, not as a plain connection timeout.
API_TRANSPORT_RE = re.compile(
    r"\b(?:ECONNRESET|ECONNREFUSED|EHOSTUNREACH|ENETUNREACH|ECONNABORTED"
    r"|EPIPE)\b|socket[\s_-]+hang[\s_-]?up"
    r"|connection[\s_-]+(?:reset|closed|aborted|error)"
    r"|\btransport[\s_-]+(?:error|failure)\b|api[\s_-]+transport"
    r"|fetch failed|premature close|bad gateway|service unavailable"
    r"|gateway timeout|upstream connect error|\bHTTP 5\d\d\b", re.I)

#: connection timeouts: the call never completed within its deadline.
CONNECTION_TIMEOUT_RE = re.compile(
    r"\b(?:ETIMEDOUT|ESOCKETTIMEDOUT)\b"
    r"|connection[\s_-]+(?:timed[\s_-]?out|timeout)"
    r"|connect[\s_-]+timeout|read[\s_-]+timeout|request[\s_-]+timeout"
    r"|deadline exceeded|timed out after", re.I)

_BUDGET_LIMIT_CODE_RE = re.compile(
    r"^(budget|usage[_-]?limit|usage[_-]?quota|quota|spend[_-]?limit)"
    r"[_-]?.*$", re.I)
_BUDGET_LIMIT_MESSAGE_RE = re.compile(
    r"\b(budget|usage limit|spend limit|quota (?:exceeded|exhausted)"
    r"|out of (?:budget|credit))\b", re.I)


def detect_infra_kind(error_code: str = "", message: str = "",
                      failure_class: str = "") -> Optional[str]:
    """Infra kind of one failure from its error code and message, or None.

    The recorded coarse ``failure_class`` is only a fallback: a failure whose
    message or error code names an engine crash, a transport fault, a
    connection timeout, a provider budget limit, or a gate environment gap
    is infra no matter which class the attempt row happened to store — that
    re-derivation is exactly the noise this removes (#424, #517).
    """
    haystack = f"{error_code or ''} {message or ''}"
    if ENGINE_CRASH_RE.search(haystack):
        return INFRA_KIND_ENGINE_CRASH
    if API_TRANSPORT_RE.search(haystack):
        return INFRA_KIND_API_TRANSPORT
    if CONNECTION_TIMEOUT_RE.search(haystack):
        return INFRA_KIND_CONNECTION_TIMEOUT
    ec = error_code or ""
    if ec.startswith(INFRA_CODE_PREFIXES) or ec in ENV_ERROR_CODES:
        return INFRA_KIND_OTHER
    if _BUDGET_LIMIT_CODE_RE.match(ec) \
            or _BUDGET_LIMIT_MESSAGE_RE.search(haystack):
        return INFRA_KIND_OTHER
    # Fallback: trust the recorded class only when it already says
    # infra/config (the postmortem lumps both into infra_failure findings).
    if failure_class in POSTMORTEM_INFRA_FAILURE_CLASSES:
        return INFRA_KIND_OTHER
    return None


def is_infra_failure(error_code: str = "", message: str = "",
                     failure_class: str = "") -> bool:
    """True when the failure is env/infra — never a task failure."""
    return detect_infra_kind(error_code, message, failure_class) is not None


def classify_postmortem_failure(failure: dict[str, Any]) -> dict[str, Any]:
    """Classify one recorded failure for the postmortem report.

    Accepts ``{task_id, attempt, error_code, message, failure_class}`` and
    returns it with ``category`` (``infra`` | ``task``), the report
    ``finding_type`` (``infra_failure`` | ``task_failed``, mirroring
    :mod:`clams.postmortem.report` ``FINDING_TYPES``) and, for infra, the
    ``infra_kind``. Engine/transport and other infra events go under infra;
    everything else (gate rejections, assertion failures, unmet acceptance
    criteria) is a genuine task failure.
    """
    kind = detect_infra_kind(str(failure.get("error_code") or ""),
                             str(failure.get("message") or ""),
                             str(failure.get("failure_class") or ""))
    out = dict(failure)
    if kind is None:
        out["category"] = "task"
        out["finding_type"] = "task_failed"
    else:
        out["category"] = "infra"
        out["finding_type"] = "infra_failure"
        out["infra_kind"] = kind
    return out


# ---------------------------------------------------------------------------
# Provider error classification (#409) — the budget-limit case
# ---------------------------------------------------------------------------

# The error-code strings this classifier returns are defined once in the
# error-code vocabulary section above (ERROR_CODE_BUDGET_LIMIT,
# ERROR_CODE_UNAVAILABLE, ERROR_CODE_AUTH, ERROR_CODE_GENERIC).


def classify_provider_error(status: int = 0, code: str = "",
                            message: str = "",
                            retryable: Optional[bool] = None) -> dict[str, Any]:
    """Map a provider error onto an error code + retry decision (#409).

    A budget/usage-limit error the provider explicitly marks
    ``retryable: false`` can never succeed again until an operator
    intervenes: it is a NON-RETRYABLE infra failure — no retry ladder, no
    re-dispatch. Absent marking defaults to retryable: only an explicit
    ``retryable: False`` may short-circuit the ladder.
    """
    retryable_flag = True if retryable is None else bool(retryable)
    if retryable is False and (_BUDGET_LIMIT_CODE_RE.match(code or "")
                               or _BUDGET_LIMIT_MESSAGE_RE.search(
                                   f"{code} {message}")):
        return {"error_code": ERROR_CODE_BUDGET_LIMIT,
                "retryable": False, "infra": True}
    if status in (401, 403):
        return {"error_code": ERROR_CODE_AUTH, "retryable": False,
                "infra": True}
    if code == "unavailable" or status == 503:
        return {"error_code": ERROR_CODE_UNAVAILABLE, "retryable": True,
                "infra": True}
    return {"error_code": ERROR_CODE_GENERIC, "retryable": retryable_flag,
            "infra": False}


# ---------------------------------------------------------------------------
# Failure-mode registry (#519)
#
# One place where every known env failure mode declares its class and its
# matcher, so a new failure mode registers once and every consumer (gate
# verdict, error code, postmortem) branches on the same taxonomy instead of
# re-deriving "is this the agent's fault?" from prose.
# ---------------------------------------------------------------------------

class FailureMode:
    """One registered env/infra failure mode: a stable name, the class it
    forces, and a matcher over the failure signals (exit code, output,
    error code, message)."""

    __slots__ = ("name", "failure_class", "matcher", "description")

    def __init__(self, name: str, failure_class: str,
                 matcher: Callable[..., bool], description: str) -> None:
        self.name = name
        self.failure_class = failure_class
        self.matcher = matcher
        self.description = description


#: the env failure modes the epic fixed, each registered exactly once:
#:  * missing_tool (#315) — exit 127 / "command not found"
#:  * harness_kill (#495) — exit 137, the suite was SIGKILLed
#:  * gate_command_undetected (#412) — no test runner could be detected
#:  * dependency_install (#415) — a branch-added manifest failed to install
#:  * provider_budget_limit (#409) — provider spend cap, retryable: false
#:  * engine_transport (#424) — engine crash / API transport / conn timeout
FAILURE_MODES: dict[str, FailureMode] = {}


def register_failure_mode(mode: FailureMode) -> FailureMode:
    """Register one failure mode in the shared taxonomy (idempotent by name)."""
    FAILURE_MODES[mode.name] = mode
    return mode


register_failure_mode(FailureMode(
    "missing_tool", FAILURE_ENVIRONMENT,
    lambda exit_code=None, output="", **_: is_environment_failure(
        exit_code, output),
    "a prerequisite binary is absent (exit 127 / 'command not found')"))
register_failure_mode(FailureMode(
    "harness_kill", FAILURE_ENVIRONMENT,
    lambda exit_code=None, output="", **_: classify_harness_kill(
        exit_code, output) != "",
    "the suite process was SIGKILLed by the harness (exit 137)"))
register_failure_mode(FailureMode(
    "gate_command_undetected", FAILURE_ENVIRONMENT,
    lambda undetected=False, **_: bool(undetected),
    "no test runner could be detected for the repository"))
register_failure_mode(FailureMode(
    "dependency_install", FAILURE_ENVIRONMENT,
    lambda install_failed=False, **_: bool(install_failed),
    "a branch-added dependency manifest failed to install"))
register_failure_mode(FailureMode(
    "provider_budget_limit", FAILURE_ENVIRONMENT,
    lambda error_code="", message="", retryable=None, **_: (
        classify_provider_error(code=error_code, message=message,
                                retryable=retryable)["error_code"]
        == ERROR_CODE_BUDGET_LIMIT),
    "provider budget/usage limit marked non-retryable"))
register_failure_mode(FailureMode(
    "engine_transport", FAILURE_ENVIRONMENT,
    lambda error_code="", message="", **_: detect_infra_kind(
        error_code, message) in (INFRA_KIND_ENGINE_CRASH,
                                 INFRA_KIND_API_TRANSPORT,
                                 INFRA_KIND_CONNECTION_TIMEOUT),
    "engine crash, API transport fault, or connection timeout"))


def match_failure_mode(**signals: Any) -> Optional[FailureMode]:
    """The first registered mode matching the given failure signals."""
    for mode in FAILURE_MODES.values():
        try:
            if mode.matcher(**signals):
                return mode
        except TypeError:
            continue
    return None
