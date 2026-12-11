#!/bin/sh
# verify_fix_gate.sh - static gate for the fix-verification work (issue #201).
#
# The gate is Python — it lives in the running system, not in a parallel
# language nothing compiles or serves (the former Go reference package was
# removed; keeping dead parallel code is exactly the clams#272 truth bug).
# This script verifies the gate structurally with POSIX sh + python3, so it
# runs anywhere without the project venv. It exits non-zero unless ALL of the
# following hold:
#
#   0. The pre-gate semantics check passes: scripts/pre-gate-semantics.sh runs
#      AHEAD of the gate checks below — when the change set touches analysis
#      semantics paths it runs the scope and behavior suites and fails fast
#      with their output (superseded-behavior assertions surface before the
#      gate, not at it); when semantics are unchanged it exits 0 without
#      running them. PRE_GATE_FORCE_SEMANTICS=1 forces that path.
#   1. docs/issue-201-root-cause.md exists and is non-empty.
#   2. src/clams/fixgate.py defines the gate: validate_evidence,
#      normalize_issue_ref, missing_kinds, apply_gate, and both failure
#      codes (fix_verification_missing / fix_verification_rejected).
#   3. The planner's sole success edge is guarded: in
#      src/clams/planner/review.py the fix-verification gate runs BEFORE the
#      workflow status is set to 'done', and the rejection path moves the
#      workflow to 'failed' with a recorded structured reason (set_failure),
#      an error event and an alert.
#   4. The vacuous-check detector the gate reuses is still there:
#      src/clams/contracts.py defines _VACUOUS_RUN_RE and is_vacuous_check.
#   5. The persistence half exists: repo_workflows.set_failure and
#      migrations/028_workflow_failure_reason.sql.
#   6. tests/unit/test_fixgate.py exists and exercises the gate.
#
# Any missing marker fails the script.

set -u

ROOT=$(cd "$(dirname "$0")/.." && pwd)

if ! command -v python3 >/dev/null 2>&1; then
    echo "FAIL: python3 is required but not available" >&2
    exit 1
fi

# --- 0. pre-gate semantics check (runs AHEAD of the gate) --------------------
# Superseded-behavior assertions must surface before the gate, not at it:
# when the change set touches analysis-semantics paths, run the repo's scope
# and behavior suites first and fail fast with their output. When semantics
# are unchanged the script exits 0 without running them. Set
# PRE_GATE_FORCE_SEMANTICS=1 to force the semantics-changed path.
if ! sh "$ROOT/scripts/pre-gate-semantics.sh"; then
    echo "FAIL: pre-gate semantics check failed (see its output above)" >&2
    exit 1
fi

python3 - "$ROOT" <<'PY'
import os
import re
import sys

root = sys.argv[1]
DOC = os.path.join(root, "docs", "issue-201-root-cause.md")
GATE = os.path.join(root, "src", "clams", "fixgate.py")
REVIEW = os.path.join(root, "src", "clams", "planner", "review.py")
CONTRACTS = os.path.join(root, "src", "clams", "contracts.py")
REPO = os.path.join(root, "src", "clams", "db", "repo_workflows.py")
MIGRATION = os.path.join(root, "migrations",
                         "028_workflow_failure_reason.sql")
TEST = os.path.join(root, "tests", "unit", "test_fixgate.py")

failures = []


def fail(msg):
    failures.append(msg)
    print("FAIL: " + msg)


def ok(msg):
    print("PASS: " + msg)


def read(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return None


# --- 1. root-cause document ------------------------------------------------
doc = read(DOC)
if doc is None:
    fail("docs/issue-201-root-cause.md is missing")
elif not doc.strip():
    fail("docs/issue-201-root-cause.md is empty")
else:
    ok("docs/issue-201-root-cause.md is non-empty (%d bytes)" % len(doc))

# --- 2. the gate module ------------------------------------------------------
gate_src = read(GATE)
if gate_src is None:
    fail("src/clams/fixgate.py is missing (the fix-verification gate)")
else:
    for name in ("validate_evidence", "normalize_issue_ref", "missing_kinds",
                 "apply_gate"):
        if re.search(r"\bdef\s+" + name + r"\b", gate_src):
            ok("fixgate defines " + name)
        else:
            fail("fixgate is missing " + name)
    for code in ("fix_verification_missing", "fix_verification_rejected"):
        if code in gate_src:
            ok("fixgate declares failure code " + code)
        else:
            fail("fixgate does not declare failure code " + code)
    if "is_vacuous_check" in gate_src:
        ok("fixgate reuses the vacuous-check detector")
    else:
        fail("fixgate does not reuse contracts.is_vacuous_check")

# --- 3. the sole success edge is guarded -------------------------------------
review_src = read(REVIEW)
if review_src is None:
    fail("src/clams/planner/review.py is missing")
else:
    call = re.search(r"fixgate\.apply_gate\(", review_src)
    done = review_src.find('set_status(conn, workflow_id, "done")')
    if call is None:
        fail("review.py never calls fixgate.apply_gate: 'done' is not "
             "guarded by the fix-verification gate")
    elif done < 0:
        fail("review.py has no set_status(..., \"done\") success edge to guard")
    elif call.start() > done:
        fail("the gate runs AFTER the success transition: 'done' is "
             "reachable without fix evidence")
    else:
        ok("the fix-verification gate runs before the 'done' transition")
    failed = re.search(r'set_status\(conn, workflow_id,\s*"failed"\)',
                       review_src)
    if failed is None or "set_failure(conn, workflow_id, failure)" not in review_src:
        fail("the gate rejection path does not fail the workflow with a "
             "recorded structured reason (set_status failed + set_failure)")
    elif "append_event" not in review_src or "raise_alert" not in review_src:
        fail("the gate rejection path records no error event / alert")
    else:
        ok("gate rejections land in 'failed' with a recorded reason, "
           "event and alert")

# --- 4. the vacuous-check detector stays in contracts ------------------------
contracts_src = read(CONTRACTS)
if contracts_src is None:
    fail("src/clams/contracts.py is missing")
elif "_VACUOUS_RUN_RE" not in contracts_src or \
        not re.search(r"\bdef\s+is_vacuous_check\b", contracts_src):
    fail("contracts.py no longer defines _VACUOUS_RUN_RE / is_vacuous_check "
         "(the gate's vacuous-verification seed)")
else:
    ok("contracts.py keeps the vacuous-check detector")

# --- 5. persistence half ------------------------------------------------------
repo_src = read(REPO)
if repo_src is None or not re.search(r"\bdef\s+set_failure\b", repo_src):
    fail("repo_workflows.set_failure is missing (the structured reason "
         "has nowhere to be recorded)")
else:
    ok("repo_workflows.set_failure exists")
migration = read(MIGRATION)
if migration is None or "failure_reason_json" not in migration:
    fail("migrations/028_workflow_failure_reason.sql is missing or does not "
         "add failure_reason_json")
else:
    ok("migration 028 adds workflows.failure_reason_json")

# --- 6. gate tests ------------------------------------------------------------
test_src = read(TEST)
if test_src is None:
    fail("tests/unit/test_fixgate.py (gate unit tests) is missing")
else:
    tests = re.findall(r"\bdef\s+(test_\w+)\s*\(", test_src)
    if not tests:
        fail("test_fixgate.py contains no test functions")
    elif "apply_gate" not in test_src and "validate_evidence" not in test_src:
        fail("test_fixgate.py does not exercise the gate "
             "(no call to apply_gate/validate_evidence)")
    else:
        ok("gate unit tests exist: %d test function(s) exercising the gate"
           % len(tests))

if failures:
    print("verify_fix_gate: %d check(s) failed" % len(failures))
    sys.exit(1)
print("verify_fix_gate: all checks passed")
PY
status=$?
exit $status
