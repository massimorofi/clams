#!/bin/sh
# pre-gate-semantics.sh - pre-gate check for behavior-semantics changes.
#
# Why: when a change set redefines what the code means (selection scope,
# stamping, determinism contracts, gate/scope rules), the tests that pin the
# OLD semantics fail at the gate — the executor discovers the
# superseded-behavior assertions only when the gate re-runs the suites.
# This script surfaces those failures BEFORE the gate.
#
# #529 generalized the trigger: originally only analysis-semantics paths
# (src/clams/improvements/**) fired. Now ANY change that alters behavior
# semantics — shipped code under src/clams/, the executor agent config, or
# the gate scripts themselves — runs the relevant existing scope/behavior
# suites early, so late gate failures are caught pre-gate across the board.
# Docs, frontend, and test-only changes do not fire the check.
#
# Two tiers of suites:
#   analysis-semantics (the original #326 case):
#     tests/test_analysis_scope.py        "what a pass selects and stamps"
#     tests/test_analysis_determinism.py  "byte-identical repeated runs"
#   general behavior-semantics (#529):
#     tests/unit/test_scope_evidence.py       "what the scope gate allows"
#     tests/test_gate_changed_since_421.py    "changed-since scope rules"
#   Both lists are overridable (PRE_GATE_ANALYSIS_SUITES /
#   PRE_GATE_BEHAVIOR_SUITES, space-separated) so the trigger logic is
#   testable on synthetic repos.
#
# Behaviour (non-interactive; never reads stdin, safe for CI):
#   * change set = uncommitted tracked changes (git diff HEAD) + untracked
#     files + committed changes vs the base ref (git diff <base>...HEAD).
#   * base ref = $PRE_GATE_BASE_REF if resolvable, else origin/main, else
#     main; if none resolve, only the working-tree change set is considered.
#   * if any changed path matches an analysis-semantics prefix below, the
#     analysis scope/behavior suites run; else if any changed path matches
#     the general behavior-semantics prefixes (#529), the general scope/
#     behavior suites run; the first failure aborts with that suite's exit
#     status and its output on stdout/stderr.
#   * PRE_GATE_FORCE_SEMANTICS=1 forces the analysis-semantics path and
#     PRE_GATE_FORCE_BEHAVIOR=1 the general behavior-semantics path (so the
#     behaviour is testable on a clean tree).
#   * PRE_GATE_PYTHON overrides the interpreter; otherwise .venv/bin/python
#     is used when present (the Makefile's PY), else python3.
#
# Exits: 0 when semantics are unchanged or both suites pass; non-zero when a
# suite fails or the check cannot run (no git / no pytest on the forced path)
# — a silent skip would hide exactly the superseded assertions this guards.
#
# Machine-readable contract (consumed by clams.pre_gate_semantics, the gate
# wiring added for #529): exactly one final line
#   pre-gate-semantics: status=skipped|passed|failed
# is printed on every exit path — skipped = change set touches no
# behavior-semantics path, passed = the triggered suites ran and passed
# (with a suites_run=<n> line before it), failed = a suite or the check
# itself failed. The exit code stays the primary signal; the marker lets
# the gate distinguish "skipped" from "ran and passed" without parsing
# prose.

set -u

ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$ROOT" || exit 1

log() {
    printf 'pre-gate-semantics: %s\n' "$1"
}

# The status marker rides on every exit path, including the early failure
# exits below; `failed` is the default so an unexpected death still prints
# a status line (fail-loud, same philosophy as the exit codes).
STATUS=failed
print_status() {
    printf 'pre-gate-semantics: status=%s\n' "$STATUS"
}
trap print_status EXIT

# --- analysis-semantics paths -----------------------------------------------
# Prefix/whole-path matches against the change set; grep -E alternation, so
# paths with spaces survive. Editing the suites themselves counts as a
# semantics change: that is where the superseded-behavior assertions live.
SEMANTICS_RE='^(src/clams/improvements/|src/clams/api/improvements_api\.py|src/clams/db/repo_improvements\.py|tests/test_analysis_scope\.py|tests/test_analysis_determinism\.py)'

# --- general behavior-semantics paths (#529) --------------------------------
# Any change to shipped behavior: the Python package, the executor agent
# config, or the gate scripts themselves. Docs, frontend and test-only
# changes cannot supersede behavior assertions, so they do not fire.
BEHAVIOR_RE='^(src/clams/|config/agents/|scripts/)'

# Space-separated suite lists; overridable for testing on synthetic repos.
ANALYSIS_SUITES="${PRE_GATE_ANALYSIS_SUITES:-tests/test_analysis_scope.py tests/test_analysis_determinism.py}"
BEHAVIOR_SUITES="${PRE_GATE_BEHAVIOR_SUITES:-tests/unit/test_scope_evidence.py tests/test_gate_changed_since_421.py}"

# --- decide whether semantics changed ---------------------------------------
if [ "${PRE_GATE_FORCE_SEMANTICS:-0}" = "1" ]; then
    semantics_changed=1
    SUITES=$ANALYSIS_SUITES
    log "semantics-changed path forced by PRE_GATE_FORCE_SEMANTICS=1"
elif [ "${PRE_GATE_FORCE_BEHAVIOR:-0}" = "1" ]; then
    semantics_changed=1
    SUITES=$BEHAVIOR_SUITES
    log "behavior-semantics path forced by PRE_GATE_FORCE_BEHAVIOR=1"
else
    if ! command -v git >/dev/null 2>&1; then
        log "FAIL: git is required to detect the change set"
        exit 1
    fi
    if ! git rev-parse --git-dir >/dev/null 2>&1; then
        log "FAIL: not a git repository; cannot detect the change set"
        exit 1
    fi

    base=""
    for ref in "${PRE_GATE_BASE_REF:-}" origin/main main; do
        [ -n "$ref" ] || continue
        if git rev-parse --verify --quiet "$ref" >/dev/null 2>&1; then
            base=$ref
            break
        fi
    done

    changed=$(
        git diff --name-only HEAD 2>/dev/null
        if [ -n "$base" ]; then
            git diff --name-only "$base"...HEAD 2>/dev/null
        fi
        git ls-files --others --exclude-standard 2>/dev/null
    )

    matched=$(printf '%s\n' "$changed" | grep -E "$SEMANTICS_RE" || true)
    behavior_matched=$(printf '%s\n' "$changed" | grep -E "$BEHAVIOR_RE" || true)
    if [ -n "$matched" ]; then
        semantics_changed=1
        SUITES=$ANALYSIS_SUITES
        log "change set touches analysis-semantics paths:"
        printf '%s\n' "$matched" | sed 's/^/  /'
    elif [ -n "$behavior_matched" ]; then
        # #529: any behavior-semantics change, not only the analysis case
        semantics_changed=1
        SUITES=$BEHAVIOR_SUITES
        log "change set touches behavior-semantics paths:"
        printf '%s\n' "$behavior_matched" | sed 's/^/  /'
    else
        semantics_changed=0
        STATUS=skipped
        log "behavior semantics unchanged; skipping the scope/behavior suites"
        exit 0
    fi
fi

# --- run the scope and behavior suites, failing fast -------------------------
if [ -n "${PRE_GATE_PYTHON:-}" ]; then
    PY=$PRE_GATE_PYTHON
elif [ -x "$ROOT/.venv/bin/python" ]; then
    PY="$ROOT/.venv/bin/python"
else
    PY=python3
fi

if ! "$PY" -m pytest --version >/dev/null 2>&1; then
    log "FAIL: '$PY -m pytest' is not available; cannot run the semantics suites"
    exit 1
fi

run_suite() {
    label=$1
    suite=$2
    log "running $label suite: $PY -m pytest $suite"
    # Output is streamed, not captured: on failure the suite's own report is
    # the evidence, and it must reach the caller verbatim (fail fast).
    # -p no:cacheprovider: this check runs INSIDE the gate (the #529 wiring),
    # and a .pytest_cache/ it left behind would be untracked dirt the gate's
    # own clean_tree check (#501) would charge to the task. The pre-gate
    # check must not dirty the tree it guards.
    "$PY" -m pytest -p no:cacheprovider "$suite"
    status=$?
    if [ "$status" -ne 0 ]; then
        log "FAIL: $label suite failed (exit $status): $PY -m pytest $suite"
        exit "$status"
    fi
    log "ok: $label suite passed"
    SUITES_RUN=$((SUITES_RUN + 1))
}

SUITES_RUN=0
for suite in $SUITES; do
    run_suite "scope/behavior" "$suite"
done
STATUS=passed
log "suites_run=$SUITES_RUN"
log "semantics suites passed"
exit 0
