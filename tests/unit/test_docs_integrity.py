"""Documentation integrity guards for the Clams v2 tree.

Stdlib-only on purpose: no ``clams`` imports, no third-party packages and no
network access, so these checks run anywhere as a plain pytest file.

One test per rule:

1. ``test_no_docs_directory``               - a top-level ``docs/`` directory must
   not come back after the ``docs`` -> ``doc`` merge.
2. ``test_no_docs_dir_md_references``       - no tracked text file points at a
   ``docs/<name>.md`` path for a document that now lives in ``doc/``.
3. ``test_relative_markdown_links_resolve`` - every relative ``[text](target)``
   link in ``README.md`` / ``doc/index.md`` / ``doc/*.md`` resolves to a file
   that exists in the tree.
4. ``test_backticked_repo_paths_exist``     - every backticked repo path in
   ``README.md`` / ``doc/*.md`` exists in the tree or is gitignored runtime
   state.
5. ``test_every_doc_is_indexed``            - every ``doc/*.md`` file is linked
   from ``doc/index.md``.
6. ``test_documentation_corpus_is_discovered`` - guard so 1-5 cannot pass
   vacuously on an empty tree.

Scope notes (deliberate, so the checks stay free of false positives):

* Rule 2 assembles the removed directory name by concatenation, so this module
  never contains the literal it searches for; it also skips itself.
* Rule 4 only inspects path-like code spans: lowercase ``[a-z0-9_.-]`` segments
  joined by ``/`` (at least one slash) whose first segment names a top-level
  entry of this repo. That keeps shell snippets (``./clamsctl``), runtime paths
  configured in ``.env`` (``./data``, ``./work``), placeholders
  (``backups/clams-*.db``), env-var shorthands (``CLAMS_WORKTREE_UID/GID``) and
  ambiguous bare file names (``config.yaml``, unique only inside
  ``config/agents/<agent>/``) out of scope.
* Fenced code blocks are ignored for rules 3 and 4 - they are examples, not
  documentation references.
* Rule 4 also skips paths that git ignores: generated agent configs under
  ``config/agents/generated/`` and user-local settings such as
  ``config/admin.toml`` exist in a deployment, not in the tree, so citing
  them is documentation, not a dangling reference.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
README = ROOT / "README.md"
DOCS_DIR = ROOT / "doc"
INDEX = DOCS_DIR / "index.md"

# Directory merged into doc/ that must stay gone. Concatenated so this module
# does not contain the literal string rule 2 looks for.
REMOVED_DIR = "doc" + "s"

# Never scanned: VCS metadata, build/venv caches and runtime data directories.
_SKIP_DIRS = {
    ".git",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    "__pycache__",
    "build",
    "dist",
    "htmlcov",
    "node_modules",
    "venv",
    "worktrees",
}

MAX_TEXT_BYTES = 5 * 1024 * 1024
_FENCE = re.compile(r"^\s*(```|~~~)")
_MD_LINK = re.compile(r"!?\[[^\]]*\]\(\s*<?([^)>\s]+)>?")
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*:")
_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_PATHISH = re.compile(r"[a-z0-9_.\-]+(?:/[a-z0-9_.\-]+)+/?")


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _rel(path: Path) -> str:
    """Path relative to the repo root (stable assertion messages)."""
    try:
        return path.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return path.as_posix()


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _doc_markdown_files() -> list[Path]:
    """Every markdown file that lives directly in doc/."""
    return sorted(p for p in DOCS_DIR.glob("*.md") if p.is_file())


def _markdown_files() -> list[Path]:
    """README.md, doc/index.md and every other doc/**/*.md, de-duplicated."""
    seen: list[Path] = []
    for f in [README, INDEX] + sorted(DOCS_DIR.rglob("*.md")):
        if f.is_file() and f not in seen:
            seen.append(f)
    return seen


def _top_level_names() -> set[str]:
    """Names of the entries at the root of the working tree."""
    return {p.name for p in ROOT.iterdir() if not p.name.startswith(".")}


def _prose_lines(text: str) -> list[tuple[int, str]]:
    """Lines outside fenced code blocks, as (1-based lineno, text)."""
    out: list[tuple[int, str]] = []
    fence: str | None = None
    for lineno, line in enumerate(text.splitlines(), 1):
        match = _FENCE.match(line)
        if fence is None:
            if match:
                fence = match.group(1)
                continue
            out.append((lineno, line))
        elif match and match.group(1) == fence:
            fence = None
    return out


def _relative_link_targets(path: Path) -> list[tuple[int, str, str]]:
    """(lineno, raw target, cleaned path) for relative links inside one file."""
    found: list[tuple[int, str, str]] = []
    for lineno, line in _prose_lines(_read(path)):
        for match in _MD_LINK.finditer(line):
            raw = match.group(1)
            if raw.startswith("#") or _SCHEME.match(raw):
                continue  # same-file anchor or absolute URL / mailto
            target = raw.split("#", 1)[0].split("?", 1)[0].replace("%20", " ")
            if target:
                found.append((lineno, raw, target))
    return found


def _backticked_paths(path: Path) -> list[tuple[int, str]]:
    """(lineno, token) for path-like inline code spans inside one file."""
    top = _top_level_names()
    found: list[tuple[int, str]] = []
    for lineno, line in _prose_lines(_read(path)):
        for match in _INLINE_CODE.finditer(line):
            token = match.group(1).strip().rstrip("/")
            if not _PATHISH.fullmatch(token):
                continue
            if token.startswith(("./", "../", "/")):
                continue  # shell / runtime-relative, not a repo path
            if token.split("/", 1)[0] not in top:
                continue  # not anchored at a real top-level entry
            found.append((lineno, token))
    return found


def _git_ignored(tokens: set[str]) -> set[str]:
    """The subset of repo-relative paths that .gitignore excludes.

    Probes each token both bare and with a trailing slash, because a
    directory pattern (``some/dir/``) only matches the slashed form when
    the path does not exist on disk.
    """
    if not tokens:
        return set()
    probes = sorted(tokens | {t + "/" for t in tokens})
    try:
        proc = subprocess.run(
            ["git", "check-ignore", "--stdin", "-z"],
            cwd=str(ROOT),
            input="\0".join(probes).encode("utf-8"),
            capture_output=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):  # pragma: no cover - no git
        return set()
    if proc.returncode not in (0, 1):  # 0 = some match, 1 = none match
        return set()
    matched = {
        p.rstrip("/")
        for p in proc.stdout.decode("utf-8", "surrogateescape").split("\0")
        if p
    }
    return tokens & matched


def _tracked_text_files() -> list[Path]:
    """Every tracked (or, without git, every non-ignored) text file."""
    paths: list[Path] = []
    try:
        proc = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=str(ROOT),
            capture_output=True,
            timeout=60,
        )
        names = [
            n for n in proc.stdout.decode("utf-8", "surrogateescape").split("\0") if n
        ]
        if proc.returncode == 0 and names:
            paths = [ROOT / n for n in names]
    except (OSError, subprocess.SubprocessError):  # pragma: no cover - no git
        paths = []

    if not paths:  # fallback: walk the tree, skipping caches / runtime dirs
        for dirpath, dirnames, filenames in os.walk(ROOT):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
            for name in filenames:
                paths.append(Path(dirpath) / name)

    out: list[Path] = []
    here = Path(__file__).resolve()
    for p in paths:
        try:
            rp = p.resolve()
            if not rp.is_file() or rp == here:
                continue  # this module quotes the pattern it looks for
            parts = rp.relative_to(ROOT).parts
            if any(part in _SKIP_DIRS for part in parts):
                continue
            if rp.stat().st_size > MAX_TEXT_BYTES:
                continue
            body = rp.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError, ValueError):
            continue  # binary, unreadable or outside the repo
        if "\0" not in body:
            out.append(rp)
    return sorted(out)


# --------------------------------------------------------------------------- #
# tests
# --------------------------------------------------------------------------- #
def test_no_docs_directory() -> None:
    """The merged-away documentation directory must not exist anywhere."""
    offenders: list[str] = []
    if (ROOT / REMOVED_DIR).exists():
        offenders.append(_rel(ROOT / REMOVED_DIR))
    if (DOCS_DIR / REMOVED_DIR).is_dir():
        offenders.append(_rel(DOCS_DIR / REMOVED_DIR))
    for path in _tracked_text_files():
        parts = path.relative_to(ROOT).parts
        if len(parts) > 1 and parts[0] == REMOVED_DIR:
            offenders.append(path.relative_to(ROOT).as_posix())
    assert not offenders, (
        f"a {REMOVED_DIR}/ directory has reappeared; documentation lives in "
        f"doc/: {sorted(set(offenders))}"
    )


def test_no_docs_dir_md_references() -> None:
    """No tracked text file may reference a moved document under the old dir."""
    names = tuple(sorted(p.name for p in _doc_markdown_files()))
    moved_ref = re.compile(
        r"(?<![\w./-])" + REMOVED_DIR + r"/(?:" +
        "|".join(re.escape(n) for n in names) + r")\b")
    hits: list[str] = []
    for path in _tracked_text_files():
        body = path.read_text(encoding="utf-8", errors="replace")
        for match in moved_ref.finditer(body):
            lineno = body.count("\n", 0, match.start()) + 1
            hits.append(
                f"{path.relative_to(ROOT).as_posix()}:{lineno}: {match.group(0)}"
            )
    assert not hits, (
        f"references to moved documentation under the removed {REMOVED_DIR}/ "
        "directory:\n" + "\n".join(hits)
    )


def test_relative_markdown_links_resolve() -> None:
    """Every relative markdown link points at a file that exists."""
    files = _markdown_files()
    assert files, "no markdown files discovered to check"
    broken: list[str] = []
    for path in files:
        for lineno, raw, target in _relative_link_targets(path):
            resolved = (path.parent / target).resolve()
            if not resolved.exists():
                broken.append(f"{_rel(path)}:{lineno}: ({raw}) -> {resolved}")
    assert not broken, "broken relative markdown links:\n" + "\n".join(broken)


def test_backticked_repo_paths_exist() -> None:
    """Every backticked repo path in the docs points at something real.

    Gitignored paths (runtime state such as generated agent configs or
    user-local settings files) are exempt: they exist in a deployment,
    not in the tree.
    """
    files = _markdown_files()
    assert files, "no markdown files discovered to check"
    per_file = {path: _backticked_paths(path) for path in files}
    ignored = _git_ignored({t for hits in per_file.values() for _, t in hits})
    missing: list[str] = []
    for path, hits in per_file.items():
        for lineno, token in hits:
            if token in ignored:
                continue
            if not (ROOT / token).exists():
                missing.append(f"{_rel(path)}:{lineno}: `{token}`")
    assert not missing, (
        "backticked paths that do not exist in the tree:\n" + "\n".join(missing)
    )


def test_every_doc_is_indexed() -> None:
    """doc/index.md links to every markdown file that lives in doc/."""
    assert INDEX.is_file(), f"{_rel(INDEX)} is missing"
    indexed = {target for _, _, target in _relative_link_targets(INDEX)}
    unlisted = sorted(
        p.name
        for p in _doc_markdown_files()
        if p.name != INDEX.name and p.name not in indexed
    )
    assert not unlisted, (
        f"doc/*.md files absent from {_rel(INDEX)}: " + ", ".join(unlisted)
    )


def test_documentation_corpus_is_discovered() -> None:
    """Guard so the checks above can never pass vacuously."""
    assert README.is_file(), f"{_rel(README)} is missing"
    assert INDEX.is_file(), f"{_rel(INDEX)} is missing"
    assert len(_doc_markdown_files()) >= 2, "doc/ looks unexpectedly empty"
    assert _tracked_text_files(), "no tracked text files discovered"
    assert _top_level_names(), "repo root looks empty"
