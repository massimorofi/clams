#!/bin/sh
# verify_fix_gate.sh - static gate for the fix-verification work (issue #201).
#
# The gate environment has no Go toolchain (invoking `go` exits 127), so this
# script verifies the fix-verification gate structurally with POSIX sh +
# python3. It exits non-zero unless ALL of the following hold:
#
#   1. docs/issue-201-root-cause.md exists and is non-empty.
#   2. The Go success-transition path (Workflow.Complete in
#      internal/workflow/workflow.go) is guarded by a fix-evidence check:
#      `w.status = StatusSuccess` may only execute inside a conditional
#      whose condition tests the accepted-evidence set.
#   3. The failure path assigns a non-empty structured failure reason
#      (`w.failure = <reason>` with a non-nil reason whose Code is set)
#      and moves the workflow to StatusFailed.
#   4. The gate unit test file internal/workflow/workflow_test.go exists
#      and exercises the gate (Test functions calling Complete()).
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
DOC = os.path.join(root, "docs", "issue-201-root-cause.md")
GATE = os.path.join(root, "internal", "workflow", "workflow.go")
EVIDENCE = os.path.join(root, "internal", "workflow", "evidence.go")
TEST = os.path.join(root, "internal", "workflow", "workflow_test.go")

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


def strip_go(src):
    """Remove comments and string/rune literals so brace matching is safe."""
    out = []
    i, n = 0, len(src)
    while i < n:
        c = src[i]
        if c == "/" and i + 1 < n and src[i + 1] == "/":
            j = src.find("\n", i)
            i = n if j < 0 else j
            continue
        if c == "/" and i + 1 < n and src[i + 1] == "*":
            j = src.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        if c in ('"', "`", "'"):
            q = c
            i += 1
            while i < n:
                if q == '"' and src[i] == "\\":
                    i += 2
                    continue
                if src[i] == q:
                    i += 1
                    break
                i += 1
            out.append('""')
            continue
        out.append(c)
        i += 1
    return "".join(out)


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


# --- 1. root-cause document ------------------------------------------------
doc = read(DOC)
if doc is None:
    fail("docs/issue-201-root-cause.md is missing")
elif not doc.strip():
    fail("docs/issue-201-root-cause.md is empty")
else:
    ok("docs/issue-201-root-cause.md is non-empty (%d bytes)" % len(doc))

# --- Go sources present (language must stay Go) -----------------------------
gate_src = read(GATE)
if gate_src is None:
    fail("internal/workflow/workflow.go is missing (Go sources must be kept)")
evid_src = read(EVIDENCE)
if evid_src is None:
    fail("internal/workflow/evidence.go is missing (Go sources must be kept)")

if gate_src is not None:
    clean = strip_go(gate_src)

    body = func_body(
        clean, r"func\s+\(\s*\w+\s+\*Workflow\s*\)\s+Complete\s*\(\s*\)\s+error\s*\{")
    if body is None:
        fail("no Workflow.Complete() gate function found in workflow.go")
    else:
        # --- 2. success transition guarded by the evidence check -----------
        succ = re.search(r"\bw\.status\s*=\s*StatusSuccess\b", body)
        if not succ:
            fail("success-transition marker 'w.status = StatusSuccess' "
                 "is absent from Complete()")
        else:
            # Walk the body tracking if-conditions; the success assignment
            # must sit inside a conditional testing the accepted evidence.
            stack = []
            guarded = False
            evaluated = False
            for m in re.finditer(r"\bif\b|\bfor\b|\bswitch\b|[{}]", body):
                if not evaluated and m.start() >= succ.end():
                    conds = [c for kind, _, c in stack if kind == "if"]
                    guarded = any("accepted" in c or "evidence" in c
                                  for c in conds)
                    evaluated = True
                tok = m.group(0)
                if tok == "if":
                    stack.append(["if", m.end(), ""])
                elif tok in ("for", "switch"):
                    stack.append([tok, m.end(), ""])
                elif tok == "{":
                    if stack and stack[-1][0] in ("if", "for", "switch") \
                            and not stack[-1][2]:
                        stack[-1][2] = body[stack[-1][1]:m.start()]
                    else:
                        stack.append(["block", m.end(), ""])
                elif tok == "}":
                    if stack:
                        stack.pop()
            if not guarded:
                fail("success transition in Complete() is NOT guarded by a "
                     "fix-evidence check (no enclosing if-condition tests "
                     "the accepted-evidence set)")
            elif guarded:
                ok("success transition is guarded by the fix-evidence check")

        # --- 3. failure path sets a non-empty structured reason ------------
        assigns = re.findall(r"\bw\.failure\s*=\s*([^\n;]+)", body)
        non_nil = [a for a in assigns if a.strip() != "nil"]
        if not non_nil:
            fail("failure path does not assign a failure reason "
                 "('w.failure = <reason>' with a non-nil value is absent)")
        elif not re.search(r"\b\w*[Rr]eason\.Code\s*=\s*\w+|\bCode\s*:\s*\w+",
                           body):
            fail("failure reason is not structured: no non-empty Code is "
                 "assigned to the failure reason")
        elif not re.search(r"\bw\.status\s*=\s*StatusFailed\b", body):
            fail("failure path does not transition to StatusFailed")
        else:
            ok("failure path assigns a non-empty structured failure reason "
               "and transitions to failed")

    pkg_clean = clean
    if evid_src is not None:
        pkg_clean = clean + "\n" + strip_go(evid_src)
    if not re.search(r"\bfunc\s+ValidateEvidence\b", pkg_clean):
        fail("ValidateEvidence (fix-evidence validation) is missing from the "
             "workflow package sources")
    else:
        ok("ValidateEvidence is present")

# --- 4. gate unit tests ------------------------------------------------------
test_src = read(TEST)
if test_src is None:
    fail("internal/workflow/workflow_test.go (gate unit tests) is missing")
else:
    tests = re.findall(r"\bfunc\s+(Test\w+)\s*\(", test_src)
    if not tests:
        fail("workflow_test.go contains no Test functions")
    elif "Complete(" not in test_src:
        fail("workflow_test.go does not exercise the gate (no call to "
             "Complete())")
    else:
        ok("gate unit tests exist: %d Test function(s) exercising Complete()"
           % len(tests))

if failures:
    print("verify_fix_gate: %d check(s) failed" % len(failures))
    sys.exit(1)
print("verify_fix_gate: all checks passed")
PY
status=$?
exit $status
