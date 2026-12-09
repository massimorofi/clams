#!/bin/sh
# pre-gate-semantics.sh - pre-gate check for analysis-semantics changes.
#
# Why: when a change set redefines what the improvement analysis pass means
# (its selection scope, its stamping, its determinism contract), the tests
# that pin the OLD semantics fail at the gate — the executor discovers the
# superseded-behavior assertions only when the gate re-runs the suites.
# This script surfaces those failures BEFORE the gate: it detects whether the
# change set touches analysis-semantics paths and, if it does, prints and
# actually runs the repo's existing scope and behavior suites, failing fast
# with their output. When semantics are unchanged it exits 0 without running
# them, so the pre-gate stays free on every unrelated change.
#
# The two suites (the repo's existing scope and behavior test suites for the
# analysis pass, src/clams/improvements/analysis.py):
#   scope    -> tests/test_analysis_scope.py
#               "which improvements a pass selects, and what it stamps"
#   behavior -> tests/test_analysis_determinism.py
#               "byte-identical repeated runs; stable lineage/hash values"
#
# Behaviour (non-interactive; never reads stdin, safe for CI):
#   * change set = uncommitted tracked changes (git diff HEAD) + untracked
#     files + committed changes vs the base ref (git diff <base>...HEAD).
#   * base ref = $PRE_GATE_BASE_REF if resolvable, else origin/main, else
#     main; if none resolve, only the working-tree change set is considered.
#   * if any changed path matches an analysis-semantics prefix below, the
#     scope suite runs first, then the behavior suite; the first failure
#     aborts with that suite's exit status and its output on stdout/stderr.
#   * PRE_GATE_FORCE_SEMANTICS=1 forces the semantics-changed path (so the
#     behaviour is testable on a clean tree).
#   * PRE_GATE_PYTHON overrides the interpreter; otherwise .venv/bin/python
#     is used when present (the Makefile's PY), else python3.
#
# Exits: 0 when semantics are unchanged or both suites pass; non-zero when a
# suite fails or the check cannot run (no git / no pytest on the forced path)
# — a silent skip would hide exactly the superseded assertions this guards.

set -u

ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$ROOT" || exit 1

log() {
    printf 'pre-gate-semantics: %s\n' "$1"
}

# --- analysis-semantics paths -----------------------------------------------
# Prefix/whole-path matches against the change set; grep -E alternation, so
# paths with spaces survive. Editing the suites themselves counts as a
# semantics change: that is where the superseded-behavior assertions live.
SEMANTICS_RE='^(src/clams/improvements/|src/clams/api/improvements_api\.py|src/clams/db/repo_improvements\.py|tests/test_analysis_scope\.py|tests/test_analysis_determinism\.py)'

SCOPE_SUITE="tests/test_analysis_scope.py"
BEHAVIOR_SUITE="tests/test_analysis_determinism.py"

# --- decide whether semantics changed ---------------------------------------
if [ "${PRE_GATE_FORCE_SEMANTICS:-0}" = "1" ]; then
    semantics_changed=1
    log "semantics-changed path forced by PRE_GATE_FORCE_SEMANTICS=1"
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
    if [ -n "$matched" ]; then
        semantics_changed=1
        log "change set touches analysis-semantics paths:"
        printf '%s\n' "$matched" | sed 's/^/  /'
    else
        semantics_changed=0
        log "analysis semantics unchanged; skipping the scope/behavior suites"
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
    "$PY" -m pytest "$suite"
    status=$?
    if [ "$status" -ne 0 ]; then
        log "FAIL: $label suite failed (exit $status): $PY -m pytest $suite"
        exit "$status"
    fi
    log "ok: $label suite passed"
}

run_suite "scope" "$SCOPE_SUITE"
run_suite "behavior" "$BEHAVIOR_SUITE"
log "semantics suites passed"
exit 0
