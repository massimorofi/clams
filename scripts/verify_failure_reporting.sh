#!/bin/sh
# verify_failure_reporting.sh - static gate for failure-reason reporting.
#
# The fix-verification gate (internal/workflow) produces a structured
# FailureReason when a workflow cannot be verified as fixed. This script
# verifies that the reason is propagated through the control-plane API
# status/detail responses and rendered in the UI workflow view.
#
# The gate environment has no Go toolchain (invoking `go` exits 127), so
# everything is checked structurally with POSIX sh + python3. It exits
# non-zero unless ALL of the following hold:
#
#   1. The API response serialization (internal/workflow/api.go) declares a
#      failure-reason field with the `failure_reason` JSON tag on the
#      status/detail response struct, and the projection function includes
#      it for failed workflows (assigns FailureReason under a StatusFailed
#      condition) and serializes the detail as JSON.
#   2. A UI view/template under ui/ or web/ renders that field: it reads
#      failure_reason and renders its code plus at least one structured
#      part (missing kinds, rejected evidence or the message).
#   3. A Go test under internal/ covers the API field (a Test function
#      exercising the status/detail projection and the failure_reason wire
#      name).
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
API = os.path.join(root, "internal", "workflow", "api.go")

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


def func_body(src, header_re):
    """Return the brace-delimited body of the first func matching header_re."""
    m = re.search(header_re, src)
    if not m:
        return None
    start = src.find("{", m.end() - 1)
    if start < 0:
        return None
    depth = 0
    for i in range(start, len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[start:i + 1]
    return None


def struct_body(src, name):
    """Return the brace-delimited body of `type <name> struct { ... }`."""
    m = re.search(r"\btype\s+" + re.escape(name) + r"\s+struct\s*\{", src)
    if not m:
        return None
    start = m.end() - 1
    depth = 0
    for i in range(start, len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[start:i + 1]
    return None


def walk(dirs, pred):
    out = []
    for base in dirs:
        for dirpath, _dirnames, filenames in os.walk(base):
            for fn in filenames:
                if pred(fn):
                    out.append(os.path.join(dirpath, fn))
    return out


# --- 1. API response serialization carries the failure reason ---------------
api_src = read(API)
if api_src is None:
    fail("internal/workflow/api.go is missing (control-plane API "
         "serialization for workflow status/detail)")
else:
    struct = struct_body(api_src, "StatusDetail")
    if struct is None:
        fail("no StatusDetail response struct found in internal/workflow/api.go")
    elif not re.search(r"json:\"failure_reason[^\"]*\"", struct):
        fail("the API response serialization has no failure-reason field: "
             "StatusDetail carries no `failure_reason` JSON tag")
    else:
        ok("StatusDetail declares the failure_reason field "
           "(json:\"failure_reason...\")")

    body = func_body(
        api_src, r"func\s+DetailFor\s*\(\s*\w+\s+\*Workflow\s*\)")
    if body is None:
        fail("no DetailFor(*Workflow) projection found in api.go")
    elif "StatusFailed" not in body:
        fail("DetailFor does not special-case failed workflows: the "
             "failure-reason field is not tied to the failed status")
    elif not re.search(r"\.\s*FailureReason\s*=", body):
        fail("DetailFor never assigns FailureReason: the failure-reason "
             "field is not populated for failed workflows")
    else:
        ok("DetailFor includes the failure reason for failed workflows")

    handler = func_body(
        api_src, r"func\s+WorkflowDetailHandler\b")
    if handler is None:
        fail("no WorkflowDetailHandler HTTP handler found in api.go")
    elif not re.search(r"json\.NewEncoder|json\.Marshal", handler):
        fail("WorkflowDetailHandler does not serialize the detail as JSON")
    else:
        ok("WorkflowDetailHandler serializes the status/detail response")

# --- 2. UI view renders the failure reason ------------------------------------
ui_files = walk(
    [os.path.join(root, "ui"), os.path.join(root, "web")],
    lambda fn: fn.endswith((".html", ".js", ".templ", ".go")))
ui_files = [p for p in ui_files if not p.endswith("_test.go")]
if not ui_files:
    fail("no UI view/template files found under ui/ or web/")
else:
    renderer = None
    for path in ui_files:
        src = read(path) or ""
        if "failure_reason" not in src:
            continue
        if "code" in src and ("missing" in src or "rejected" in src
                              or "message" in src):
            renderer = path
            break
    if renderer is None:
        fail("no UI view/template renders the failure-reason field: no file "
             "under ui/ or web/ reads failure_reason and renders its code "
             "plus a structured part (missing/rejected/message)")
    else:
        ok("UI view renders failure_reason: "
           + os.path.relpath(renderer, root))

# --- 3. test covering the API field -------------------------------------------
test_files = walk([os.path.join(root, "internal")],
                  lambda fn: fn.endswith("_test.go"))
cover = None
for path in test_files:
    src = read(path) or ""
    if ("failure_reason" in src and re.search(r"\bfunc\s+Test\w+", src)
            and ("DetailFor" in src or "StatusDetail" in src)):
        cover = path
        break
if cover is None:
    fail("no test covers the API failure-reason field: no *_test.go under "
         "internal/ exercises DetailFor/StatusDetail and the failure_reason "
         "wire field")
else:
    ok("API field test exists: " + os.path.relpath(cover, root))

if failures:
    print("verify_failure_reporting: %d check(s) failed" % len(failures))
    sys.exit(1)
print("verify_failure_reporting: all checks passed")
PY
status=$?
exit $status
