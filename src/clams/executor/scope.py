"""Writable-scope enforcement: changed files must fit the brief's globs."""
from __future__ import annotations

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Iterable


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Glob -> regex where `**` spans path separators and `*` does not."""
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("/**/", i):
            out.append("(?:.*/)?")
            i += 4
            continue
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        ch = pattern[i]
        if ch == "*":
            out.append("[^/]*")
        elif ch == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(ch))
        i += 1
    return re.compile("".join(out))


def _matches(path: str, pattern: str) -> bool:
    p = PurePosixPath(path)
    pat = PurePosixPath(pattern)
    # "src/**" style: any depth below prefix; also allow bare dir prefix
    if pattern.endswith("/**") or pattern.endswith("/"):
        prefix = pattern.rstrip("/*")
        return p == PurePosixPath(prefix) or prefix in [x.as_posix() for x in p.parents] \
            or str(p).startswith(prefix + "/")
    if "**" in pattern:
        # mid-path "**" (e.g. "benchmark/results/**/judge.json"). PurePosixPath
        # .match() treats "**" as "*", so it matched a single directory level
        # and charged a task its own writable files (claudio#133 T5: 172 of 176
        # "violations" were files the brief explicitly allowed).
        return bool(_glob_to_regex(pattern).fullmatch(path))
    try:
        return p.match(pattern)
    except ValueError:
        return False


#: patterns that mean "everything" — LLM plans routinely emit
#: forbidden: ["*"] alongside specific writable globs to mean "nothing
#: *beyond* writable". A catch-all must not veto an explicitly writable file;
#: specific forbidden patterns (e.g. "*.env", "src/secret.py") always veto.
_CATCHALL = {"*", "**", "*/**"}


def is_writable(path: str, writable: Iterable[str], forbidden: Iterable[str]) -> bool:
    w = list(writable)
    f = [pat for pat in forbidden if pat.strip("/") not in _CATCHALL]
    if any(_matches(path, pat) for pat in f):
        return False
    return any(_matches(path, pat) for pat in w)


def check_scope(changed_files: list[str], writable: list[str],
                forbidden: list[str]) -> tuple[bool, list[str]]:
    """Returns (ok, violations). Empty changed_files is a violation upstream
    (the gate requires >=1 commit); here it simply passes."""
    violations = [f for f in changed_files
                  if not is_writable(f, writable, forbidden)]
    return (not violations), violations


#: The gate/harness code — the modules that *judge* an attempt's work rather
#: than being the work. A feature task whose diff reaches one of these is not
#: automatically wrong (the harness does get fixed), but the change must be
#: deliberate and visible, not something that emerged from retry pressure.
#: Kept as bare suffixes so a copy under any directory is caught, matching the
#: ``**/<name>`` forbidden-path spelling the briefs use.
HARNESS_GATE_FILES: tuple[str, ...] = (
    "taxonomy.py",
    "gate_baseline.py",
    "pre_gate_semantics.py",
    "executor/runner.py",
    "executor/evidence.py",
    "db/repo_attempts.py",
    "db/repo_tasks.py",
)


def is_harness_file(path: str) -> bool:
    """True when ``path`` names one of the gate/harness modules.

    Suffix matching on whole path components: ``src/clams/taxonomy.py`` and a
    root-level ``taxonomy.py`` both flag, while ``test_taxonomy.py`` or
    ``notexecutor/runner.py`` do not (component-wise compare, not substring).
    """
    parts = PurePosixPath(path).parts
    for harness in HARNESS_GATE_FILES:
        hparts = PurePosixPath(harness).parts
        if len(parts) >= len(hparts) and parts[-len(hparts):] == hparts:
            return True
    return False


def check_harness_scope(changed_files: list[str]) -> tuple[bool, list[str]]:
    """Returns (ok, flagged) where ``flagged`` lists the changed files that
    touch gate/harness code.

    Separate from :func:`check_scope` on purpose: writable-globs decide what
    a task *may* change; this decides what deserves a second look. Callers
    surface the flagged list (e.g. as an evidence note) so harness edits are
    deliberate and visible instead of silently riding along with a feature
    diff.
    """
    flagged = [f for f in changed_files if is_harness_file(f)]
    return (not flagged), flagged
