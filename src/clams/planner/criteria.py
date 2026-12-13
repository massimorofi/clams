"""Task-spec acceptance gate (#313).

The premise validator (#311) proves the files and symbols a task names exist;
it says nothing about *what the task promises to deliver*. A spec whose
acceptance is the word "works" is unexecutable in a different way: the
executor can satisfy it by changing nothing, and the completion gate has no
declared criterion to check against, so it falls back to generic pass
conditions (a command exited zero, a commit exists) that a no-op clears.

This gate closes that gap. Every task spec that opts into the #313 contract
declares:

* a ``language``/``stack`` — what the work is written in; and
* ``acceptance_criteria`` (alias ``required_outputs``) — the concrete,
  checkable outputs the task must produce.

The gate returns one of three verdicts:

* ``valid``    — the spec declares a stack and at least one concrete
  criterion, and the declared stack agrees with the codebase evidence.
* ``rejected`` — the spec is missing the stack or the required outputs, or a
  declared criterion is generic ("works", "it is done"): there is nothing
  for the completion gate to verify, so the task must not be dispatched.
* ``drift``    — the declared stack conflicts with what the workspace
  actually contains (a "go" task dropped onto a Python tree); the mismatch is
  flagged so a planner that invented the wrong stack never ships work into the
  wrong toolchain.

Deliberately conservative, mirroring :mod:`clams.planner.premise`: a brief
that predates the contract (carries none of the new keys) validates nothing
and passes through untouched, and a missing or empty workspace can prove no
drift. A false rejection costs more than a missed one.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

VALID = "valid"
REJECTED = "rejected"
DRIFT = "drift"

#: directories never scanned for stack evidence
_EXCLUDED_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__",
                  ".pytest_cache", ".mypy_cache", ".ruff_cache", "dist",
                  "build", "target", ".tox"}

#: canonical stack id -> (marker files, source extensions) that prove it is
#: actually present in the workspace
_STACK_EVIDENCE: dict[str, tuple[set[str], set[str]]] = {
    "python": ({"pyproject.toml", "setup.py", "setup.cfg", "requirements.txt"},
               {".py", ".pyi"}),
    "go": ({"go.mod", "go.sum"}, {".go"}),
    "javascript": ({"package.json"}, {".js", ".jsx", ".mjs", ".cjs"}),
    "typescript": ({"tsconfig.json"}, {".ts", ".tsx"}),
    "rust": ({"Cargo.toml"}, {".rs"}),
    "java": ({"pom.xml", "build.gradle"}, {".java"}),
    "kotlin": ({"build.gradle.kts"}, {".kt"}),
    "ruby": ({"Gemfile"}, {".rb"}),
    "php": ({"composer.json"}, {".php"}),
    "cpp": ({"CMakeLists.txt"}, {".cpp", ".cc", ".cxx", ".hpp"}),
    "c": ({"CMakeLists.txt"}, {".c", ".h"}),
    "csharp": (set(), {".cs", ".csproj"}),
}

#: spellings of a stack the planner may write, mapped to the canonical id
_ALIASES = {
    "py": "python", "python": "python", "python3": "python",
    "golang": "go", "go": "go",
    "js": "javascript", "node": "javascript", "nodejs": "javascript",
    "javascript": "javascript",
    "ts": "typescript", "typescript": "typescript",
    "rs": "rust", "rust": "rust",
    "java": "java", "kotlin": "kotlin", "kt": "kotlin",
    "rb": "ruby", "ruby": "ruby",
    "php": "php",
    "c": "c", "cpp": "cpp", "c++": "cpp",
    "c#": "csharp", "csharp": "csharp", "dotnet": "csharp",
}

#: criteria that assert nothing a check could falsify
_GENERIC = {
    "works", "it works", "this works", "working", "functioning", "functions",
    "fine", "good", "done", "finished", "complete", "completed", "correct",
    "proper", "properly", "ok", "okay", "all good", "no errors", "no bugs",
    "looks good", "as expected", "successful", "success", "passes", "passing",
    "operational", "ready", "nicely", "correctly", "it is done", "it works fine",
    "the feature works", "everything works", "it works correctly",
}

#: a bare "it works" / "the code is good" phrased as a sentence, not a word
_GENERIC_PHRASE = re.compile(
    r"^(?:it|this|that|the\s+(?:code|feature|app|api|command|test|tests|"
    r"build|output|result|function|method)\s+)?(?:works?|functions?|runs?|"
    r"is\s+(?:fine|good|correct|done|complete|finished|ok|okay|working|"
    r"proper|ready|as\s+expected)|passes?|succeeds?)$", re.IGNORECASE)

#: a criterion is concrete when it names something a check can observe: a
#: command, a file, a symbol, an exit code, a returned value, a count.
_CONCRETE_TOKEN = re.compile(
    r"`|\.(?:py|pyi|go|ts|tsx|js|jsx|rs|java|rb|php|md|json|ya?ml|toml|sql|c|"
    r"h|cpp|cs)\b|\bexit\s*\d|\bpytest\b|\bgo\s+test\b|\bnpm\b|\bcargo\b|"
    r"\breturn(?:s|ed)?\b|\braise[sd]?\b|\bmust\b|\bshould\b|==|->|=>|"
    r"\bassert\b|\btest_[a-z0-9_]+|\b\d+\s*(?:ms|s\b|bytes|rows|items|lines)|"
    r"\b[A-Z][a-z0-9]+[A-Z]\w*", re.IGNORECASE)


@dataclass
class CriteriaVerdict:
    """Outcome of checking one task spec's declared acceptance."""
    status: str
    reason: str = ""
    missing: list[str] = field(default_factory=list)
    generic: list[str] = field(default_factory=list)
    drift: str = ""
    declared_stack: str = ""
    detected_stacks: list[str] = field(default_factory=list)


def _normalize_stack(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    return _ALIASES.get(s, s)


def _declared_stack(brief: dict[str, Any]) -> str:
    return _normalize_stack(brief.get("language") or brief.get("stack"))


def _declared_criteria(brief: dict[str, Any]) -> list[str]:
    crits = brief.get("acceptance_criteria")
    if crits is None:
        crits = brief.get("required_outputs")
    if isinstance(crits, str):
        crits = [crits]
    if not isinstance(crits, list):
        return []
    return [str(c).strip() for c in crits if str(c).strip()]


def _has_contract(brief: dict[str, Any]) -> bool:
    """True when the brief opts into the #313 contract by carrying any of the
    new keys. A brief that predates it declares nothing to check."""
    return any(k in brief for k in
               ("language", "stack", "acceptance_criteria", "required_outputs"))


def is_concrete(criterion: str) -> bool:
    """A criterion is concrete when it states an output a check can falsify.

    Generic one-word or bare-sentence claims ("works", "the code is good")
    are rejected; anything naming a command, file, symbol, exit code or
    returned value passes, as does any multi-word statement that is not a
    generic phrase.
    """
    text = str(criterion or "").strip()
    if not text:
        return False
    norm = text.lower().rstrip(".!; ")
    if norm in _GENERIC or _GENERIC_PHRASE.match(norm):
        return False
    if _CONCRETE_TOKEN.search(text):
        return True
    return len(norm.split()) >= 3


# ---------------------------------------------------------------------------
# File locations named by the spec
# ---------------------------------------------------------------------------

#: extensions that mark a bare (top-level) filename as a file location
_FILE_EXT = (r"py|pyi|md|rst|txt|json|ya?ml|toml|ini|cfg|sql|sh|bash|ts|tsx|"
             r"js|jsx|mjs|cjs|go|rs|java|rb|php|c|h|cpp|hpp|cs|html|css|csv")

#: a repo-relative path with at least one directory component: plain name
#: characters only, so globs (``src/**``), URLs (``https://…``) and absolute
#: paths do not match
_SLASH_PATH = re.compile(r"(?<![\w./-])((?:[\w.@+-]+/)+[\w.@+-]+)(?![\w/-])")

#: a bare filename carrying a known source/doc extension
_BARE_FILE = re.compile(rf"(?<![\w./-])([\w.@+-]+\.(?:{_FILE_EXT}))(?![\w-])",
                        re.IGNORECASE)


def file_locations(text: Any) -> list[str]:
    """The repo-relative file paths a piece of spec text names.

    The composition path uses this to ground a task's writable allowlist in
    the files its own objective/acceptance/run commands point at.
    Deliberately conservative: globs, URLs, absolute paths and bare words are
    not file locations, and anything that survives here is still checked
    against the repository's actual top-level layout by
    :func:`clams.planner.deliverable_scope.derive_writable_patterns`.
    """
    s = str(text or "")
    out: list[str] = []
    for m in _SLASH_PATH.finditer(s):
        tok = m.group(1).rstrip(".,;:!?")
        if tok and tok not in out:
            out.append(tok)
    for m in _BARE_FILE.finditer(s):
        tok = m.group(1).rstrip(".,;:!?")
        if tok and tok not in out:
            out.append(tok)
    return out


def detect_stacks(workspace: Optional[str]) -> set[str]:
    """The stacks the workspace's files actually evidence."""
    if not workspace:
        return set()
    ws = Path(str(workspace))
    if not ws.is_dir():
        return set()
    markers: set[str] = set()
    exts: set[str] = set()
    try:
        for p in ws.rglob("*"):
            if not p.is_file():
                continue
            if any(part in _EXCLUDED_DIRS for part in p.parts):
                continue
            markers.add(p.name)
            exts.add(p.suffix.lower())
    except OSError:  # pragma: no cover - racing removal must not wedge
        return set()
    found: set[str] = set()
    for stack, (marker_files, marker_exts) in _STACK_EVIDENCE.items():
        if (markers & marker_files) or (exts & marker_exts):
            found.add(stack)
    return found


def check_spec(brief: dict[str, Any],
               workspace: Optional[str] = None) -> CriteriaVerdict:
    """Check one task spec's declared language/stack and required outputs.

    Returns ``VALID`` for a brief that predates the contract (nothing is
    declared, so nothing can be checked) and for a well-formed concrete spec
    whose stack matches the workspace. ``REJECTED`` when the stack or the
    required outputs are missing or a criterion is generic; ``DRIFT`` when the
    declared stack conflicts with the codebase evidence.
    """
    working = dict(brief or {})
    if not _has_contract(working):
        return CriteriaVerdict(VALID)

    declared = _declared_stack(working)
    criteria = _declared_criteria(working)
    missing: list[str] = []
    if not declared:
        missing.append("language/stack")
    if not criteria:
        missing.append("required outputs (acceptance_criteria)")
    if missing:
        return CriteriaVerdict(
            REJECTED, reason="spec missing: " + ", ".join(missing),
            missing=missing, declared_stack=declared)

    generic = [c for c in criteria if not is_concrete(c)]
    if generic:
        return CriteriaVerdict(
            REJECTED,
            reason="generic acceptance criteria (no checkable output): "
                   + "; ".join(repr(g) for g in generic),
            generic=generic, declared_stack=declared)

    detected = detect_stacks(workspace)
    if declared and detected and declared not in detected:
        return CriteriaVerdict(
            DRIFT,
            reason=f"stack drift: declared {declared!r} but the codebase "
                   f"evidence is {', '.join(sorted(detected))}",
            drift=f"declared {declared}, codebase is "
                  f"{', '.join(sorted(detected))}",
            declared_stack=declared, detected_stacks=sorted(detected))

    return CriteriaVerdict(VALID, declared_stack=declared,
                           detected_stacks=sorted(detected))
