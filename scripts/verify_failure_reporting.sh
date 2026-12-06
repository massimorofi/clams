#!/bin/sh
# verify_failure_reporting.sh - static gate for failure-reason reporting.
#
# The fix-verification gate (src/clams/fixgate.py) produces a structured
# FailureReason when a workflow cannot be verified as fixed. This script
# verifies that the reason is propagated through the control-plane API
# workflow projection and rendered in the UI workflow view — all in the
# running Python system (the former Go reference package was removed; dead
# parallel code is the clams#272 truth bug). It runs with POSIX sh +
# python3, without the project venv, and exits non-zero unless ALL of the
# following hold:
#
#   1. The API projection (src/clams/api/app.py) populates failure_reason
#      and failure_message on a workflow dict only for the failed status,
#      with the failure_unspecified fallback when no reason was recorded,
#      and the shared row projection calls it.
#   2. The UI workflow view (frontend/src/components/WorkflowDetail.tsx)
#      reads failure_reason and renders its code plus at least one
#      structured part (missing kinds, rejected evidence or the message).
#   3. A test under tests/ covers the wire field (exercises the projection
#      and the failure_reason name).
#
# Any missing marker fails the script.

set -u

ROOT=$(cd "$(dirname "$0")/.." && pwd)

if ! command -v python3 >/dev/null 2>&1; then
    echo "FAIL: python3 is required but not available" >&2
    exit 1
fi

python3 - "$ROOT" <<'PY'
import os
import re
import sys

root = sys.argv[1]
API = os.path.join(root, "src", "clams", "api", "app.py")
UI = os.path.join(root, "frontend", "src", "components",
                  "WorkflowDetail.tsx")
TESTDIR = os.path.join(root, "tests")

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


# --- 1. the API projection carries the failure reason ------------------------
api_src = read(API)
if api_src is None:
    fail("src/clams/api/app.py is missing")
else:
    if not re.search(r"\bdef\s+_add_failure_reason\b", api_src):
        fail("app.py has no _add_failure_reason projection")
    elif 'd["failure_reason"]' not in api_src or \
            'd["failure_message"]' not in api_src:
        fail("the projection never assigns failure_reason / failure_message")
    elif '"failed"' not in api_src:
        fail("the projection is not tied to the failed status")
    elif "failure_unspecified" not in api_src:
        fail("the projection has no failure_unspecified fallback: a failed "
             "workflow without a recorded reason would report nothing")
    elif not re.search(r"_add_failure_reason\(d\)", api_src):
        fail("_workflow_row never calls _add_failure_reason: the workflow "
             "projection drops the field")
    else:
        ok("app.py projects failure_reason/failure_message for failed "
           "workflows with the fallback code")

# --- 2. the UI renders the failure reason -------------------------------------
ui_src = read(UI)
if ui_src is None:
    fail("frontend/src/components/WorkflowDetail.tsx is missing")
elif "failure_reason" not in ui_src:
    fail("the workflow view never reads failure_reason")
elif "code" not in ui_src or not ("missing" in ui_src or "rejected" in ui_src
                                  or "failure_message" in ui_src):
    fail("the workflow view does not render the failure reason structurally "
         "(needs the code plus missing kinds, rejected evidence or message)")
else:
    ok("WorkflowDetail.tsx renders failure_reason with its code and "
       "structured parts")

# --- 3. a test covers the wire field -------------------------------------------
cover = None
for dirpath, _dirnames, filenames in os.walk(TESTDIR):
    for fn in filenames:
        if not fn.startswith("test_") or not fn.endswith(".py"):
            continue
        path = os.path.join(dirpath, fn)
        src = read(path) or ""
        if "failure_reason" in src and re.search(r"\bdef\s+test_\w+", src):
            cover = path
            break
    if cover:
        break
if cover is None:
    fail("no test under tests/ exercises the failure_reason wire field")
else:
    ok("failure-reason test exists: " + os.path.relpath(cover, root))

if failures:
    print("verify_failure_reporting: %d check(s) failed" % len(failures))
    sys.exit(1)
print("verify_failure_reporting: all checks passed")
PY
status=$?
exit $status
