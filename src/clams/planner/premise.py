"""Pre-dispatch premise validation (#311).

A planned task is a claim about the codebase: "fix ``dispatch_ready`` in
``src/pkg/core.py``", "update the consumers of ``TaskRunner``". When the
referenced file or symbol does not exist, the task is unexecutable as
written — the executor burns an attempt rediscovering what the planner
invented. This module resolves every file, symbol and consumer reference a
task's objective/acceptance makes against the current codebase and returns
one of three verdicts:

* ``valid``    — every reference resolves; dispatch unchanged.
* ``reframed`` — a reference is fixable (the file exists under a different
  path, the symbol name is a near-miss typo); the corrected reference is
  substituted into the brief before dispatch.
* ``dropped``  — a reference is a false premise (no such file, no such
  symbol, no close match); the task must not reach an executor.

Deliberately conservative: references in a creation context ("create
``new_mod.py``") are not premises, external/stdlib dotted symbols are not
resolvable here so they are skipped, glob scopes are not paths, and a
missing or empty workspace validates nothing. A false drop costs more than
a missed one.
"""
from __future__ import annotations

import difflib
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("clams.premise")

VALID = "valid"
REFRAMED = "reframed"
DROPPED = "dropped"

#: directories never scanned for references
_EXCLUDED_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__",
                  ".pytest_cache", ".mypy_cache", ".ruff_cache", "dist",
                  "build", "target", ".tox"}

#: extensions scanned as source text
_SOURCE_SUFFIXES = {".py", ".pyi", ".js", ".ts", ".tsx", ".jsx", ".go",
                    ".rs", ".java", ".rb", ".php", ".c", ".h", ".cpp",
                    ".md", ".sql", ".yaml", ".yml", ".json", ".toml",
                    ".sh", ".css", ".html"}

_MAX_FILE_BYTES = 2_000_000
_MAX_CORPUS_BYTES = 64_000_000

_EXT = "|".join(s.lstrip(".") for s in sorted(_SOURCE_SUFFIXES))
_FILE_TOKEN = re.compile(
    r"(?<![\w/.-])((?:[\w.-]+/)*[\w.-]+\.(?:" + _EXT + r"))(?![\w-])(?::\d+)?")
_CODE_TOKEN = re.compile(r"`([A-Za-z_][\w.]*(?:\(\))?)`")
_DOTTED_CALL = re.compile(r"\b([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+)\(\)")
_CONSUMER = re.compile(
    r"\b(?:consumers?|callers?|users?|importers?)\s+(?:of|to)\s+"
    r"`?([A-Za-z_][\w.]*)`?")
_CREATION = re.compile(
    r"\b(creat\w*|new\b|add\w*|writ\w*|scaffold\w*|introduc\w*|generat\w*"
    r"|bootstrat\w*)\b")
_CAMEL = re.compile(r"[A-Z][a-z]+[A-Z]")
_DEFINED = re.compile(r"^[ \t]*(?:def|class)[ \t]+(\w+)", re.MULTILINE)
_GLOB_CHARS = set("*?[]{}")


@dataclass
class PremiseVerdict:
    """Outcome of validating one task brief's premises."""
    status: str
    reason: str = ""
    brief: dict[str, Any] = field(default_factory=dict)
    fixes: list[tuple[str, str]] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)


def _workspace_root(workspace: Optional[str]) -> Optional[Path]:
    if not workspace:
        return None
    ws = Path(str(workspace))
    if not ws.is_dir():
        return None
    return ws


def _iter_files(ws: Path) -> list[Path]:
    out: list[Path] = []
    for p in sorted(ws.rglob("*")):
        if not p.is_file():
            continue
        if any(part in _EXCLUDED_DIRS for part in p.parts):
            continue
        try:
            if p.stat().st_size > _MAX_FILE_BYTES:
                continue
        except OSError:  # pragma: no cover - racing file removal
            continue
        if p.suffix.lower() in _SOURCE_SUFFIXES or p.suffix == "":
            out.append(p)
    return out


def _scan(ws: Path) -> tuple[str, set[str], list[Path]]:
    """One pass over the workspace: corpus text, defined names, file list."""
    files = _iter_files(ws)
    chunks: list[str] = []
    total = 0
    for p in files:
        try:
            text = p.read_text(errors="ignore")
        except OSError:  # pragma: no cover - unreadable file must not wedge
            continue
        chunks.append(text)
        total += len(text)
        if total > _MAX_CORPUS_BYTES:
            break
    corpus = "\n".join(chunks)
    defined = set(_DEFINED.findall(corpus))
    return corpus, defined, files


def _code_like(token: str) -> bool:
    """A backticked token is a symbol premise only if it looks code-like."""
    if "/" in token:
        return False
    name = token[:-2] if token.endswith("()") else token
    ext = name.rsplit(".", 1)[-1] if "." in name else ""
    if ext and ext in {s.lstrip(".") for s in _SOURCE_SUFFIXES}:
        return False
    if not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", name):
        return False
    return ("_" in name or "." in name or token.endswith("()")
            or bool(_CAMEL.search(name)))


def _creation_context(text: str, start: int, end: int) -> bool:
    """True when the sentence around the reference announces new work —
    a file/symbol a task creates is not a premise that it already exists."""
    window = text[max(0, start - 80):end + 40].lower()
    return bool(_CREATION.search(window))


def _resolve_file(ws: Path, token: str,
                  files: list[Path]) -> tuple[str, Optional[str]]:
    """('ok'|'fix'|'missing', corrected relative path or None)."""
    rel = token.strip()
    if rel.startswith("./"):
        rel = rel[2:]
    if any(c in rel for c in _GLOB_CHARS):
        return "ok", None
    if (ws / rel).exists():
        return "ok", None
    base = Path(rel).name
    matches = [p for p in files if p.name == base]
    if len(matches) == 1:
        return "fix", str(matches[0].relative_to(ws))
    if len(matches) > 1:
        scored = sorted(
            ((difflib.SequenceMatcher(None, rel,
                                      str(m.relative_to(ws))).ratio(), m)
             for m in matches), key=lambda t: -t[0])
        if scored and scored[0][0] >= 0.6:
            return "fix", str(scored[0][1].relative_to(ws))
        return "missing", None
    return "missing", None


def _resolve_symbol(name: str, corpus: str, defined: set[str],
                    files: list[Path]) -> tuple[str, Optional[str]]:
    """('ok'|'skip'|'fix'|'missing', corrected name or None)."""
    last = name.split(".")[-1]
    if "." in name:
        root = name.split(".")[0]
        # a dotted reference is only ours to check when the module prefix is
        # local; stdlib/third-party APIs (json.loads, sqlite3.connect) are
        # invisible to a workspace scan and must never be premises.
        if not any(p.stem == root for p in files):
            return "skip", None
    if re.search(rf"\b{re.escape(last)}\b", corpus):
        return "ok", None
    close = difflib.get_close_matches(last, sorted(defined), n=1, cutoff=0.75)
    if close:
        return "fix", close[0]
    lowered = {d.lower(): d for d in defined}
    if last.lower() in lowered:
        return "fix", lowered[last.lower()]
    return "missing", None


def check_brief(brief: dict[str, Any],
                workspace: Optional[str]) -> PremiseVerdict:
    """Validate one task brief's premises against ``workspace``.

    Returns a verdict; on ``REFRAMED`` the corrected brief is in
    ``verdict.brief`` (the input is never mutated). With no usable
    workspace the verdict is always VALID — there is nothing to resolve
    against, and dispatch must not stall on an uncloned repo.
    """
    working = dict(brief or {})
    ws = _workspace_root(workspace)
    if ws is None:
        return PremiseVerdict(VALID, brief=working)
    text = "\n".join([str(working.get("objective") or ""),
                      str(working.get("acceptance") or "")])
    corpus, defined, files = _scan(ws)
    if not corpus.strip():
        return PremiseVerdict(VALID, brief=working)

    fixes: list[tuple[str, str]] = []
    missing: list[str] = []
    seen: set[tuple[str, str]] = set()

    def note_fix(kind: str, old: str, new: str) -> None:
        if (kind, old) in seen:
            return
        seen.add((kind, old))
        if new != old:
            fixes.append((old, new))

    def note_missing(kind: str, old: str) -> None:
        if (kind, old) in seen:
            return
        seen.add((kind, old))
        missing.append(f"{kind} '{old}' not found in the codebase")

    # --- file references in the task text --------------------------------
    for m in _FILE_TOKEN.finditer(text):
        tok = m.group(1)
        if _creation_context(text, m.start(1), m.end(1)):
            continue
        status, repl = _resolve_file(ws, tok, files)
        if status == "fix" and repl:
            note_fix("file", tok, repl)
        elif status == "missing":
            note_missing("file", tok)

    # --- symbol references: backticked code tokens and dotted calls ------
    tokens = [m.group(1) for m in _CODE_TOKEN.finditer(text)]
    tokens += [m.group(1) for m in _DOTTED_CALL.finditer(text)]
    for tok in tokens:
        if not _code_like(tok):
            continue
        name = tok[:-2] if tok.endswith("()") else tok
        if _creation_context(text, text.find(tok), text.find(tok) + len(tok)):
            continue
        status, repl = _resolve_symbol(name, corpus, defined, files)
        if status == "fix" and repl:
            if "." in name:
                repl_full = ".".join(name.split(".")[:-1] + [repl])
            else:
                repl_full = repl
            note_fix("symbol", name, repl_full)
        elif status == "missing":
            note_missing("symbol", name)

    # --- consumer references: "consumers of X" presupposes X exists ------
    for m in _CONSUMER.finditer(text):
        tok = m.group(1)
        if _FILE_TOKEN.fullmatch(tok):
            status, repl = _resolve_file(ws, tok, files)
            kind = "file"
        elif _code_like(tok):
            status, repl = _resolve_symbol(tok, corpus, defined, files)
            kind = "symbol"
        else:
            continue
        if status == "fix" and repl:
            note_fix(kind, tok, repl)
        elif status == "missing":
            note_missing(f"{kind} consumer", tok)

    if missing:
        reason = ("false premise: " + "; ".join(missing))[:400]
        return PremiseVerdict(DROPPED, reason=reason, brief=working,
                              fixes=fixes, missing=missing)
    if fixes:
        for old, new in fixes:
            for key in ("objective", "acceptance"):
                if key in working:
                    working[key] = str(working[key]).replace(old, new)
        return PremiseVerdict(REFRAMED, brief=working, fixes=fixes)
    return PremiseVerdict(VALID, brief=working)
