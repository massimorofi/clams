"""Git worktree management for the executor-runner (§7).

Layout: ``<work_root>/<project_slug>/repo`` holds the base clone; each attempt
gets ``<work_root>/<project_slug>/<task_id>-a<attempt>`` on branch
``clams/<task_id>-a<attempt>``. Tokens are scrubbed from remotes after clone;
pushing uses a credential helper from the environment.
"""
from __future__ import annotations

import logging
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import Any, Optional

from ..context.workspace import WORKSPACE_PREFIX
from .provision import warm_dependency_cache
from .scope import is_writable

log = logging.getLogger("clams.worktree")


class GitError(Exception):
    pass


# ---------------------------------------------------------------- gate dirt
# Issue #405: the gate's dirty-worktree check (the evidence gate's
# ``clean_tree`` check) failed checkouts whose only dirt was bytecode the
# gate's *own verification re-runs* regenerate — ``__pycache__/`` dirs and
# ``*.pyc`` files written *after* the agent committed (``python3 -m
# py_compile``, pytest importing modules, any test run). That dirt is the
# gate measuring itself, not the work, so it must not fail the verdict.
#
# Two halves, both needed:
#  * ``status_porcelain`` enumerates untracked paths individually
#    (``--untracked-files=all``). Default porcelain collapses a fully
#    untracked directory to a single ``?? pkg/`` entry, which both hides
#    real dirt (a new source file inside ``pkg/`` is invisible behind the
#    dir) and misclassifies it (a dir holding only bytecode is one opaque
#    entry). With every untracked file on its own line, each path is judged
#    on its own name.
#  * untracked bytecode artifacts — a path with a ``__pycache__`` segment
#    or a ``*.pyc`` file — are dropped by ``filter_regenerated_dirt``.
#    Tracked statuses (`` M``, staged, renames, conflicts...) always pass
#    through: the ignore covers regeneration, not edits.
#
# Issue #501: the filter is applied by the gate's ``clean_tree`` check
# (``clams.executor.evidence``), NOT by ``status_porcelain`` — the shared
# accessor keeps raw semantics so no other consumer silently loses
# regenerated-dirt information it never asked to ignore.

_REGENERATED_ARTIFACT_DIRS = frozenset({"__pycache__"})
_REGENERATED_ARTIFACT_SUFFIXES = (".pyc",)


def _unquote_porcelain_path(path: str) -> str:
    """Undo git's C-style quoting of porcelain paths (``"a\\tb"`` -> ``"a\tb"``).

    git quotes paths containing unusual bytes or quotes; the artifact test
    needs the real path, and a quoted ``__pycache__`` entry must still match.
    """
    if len(path) >= 2 and path.startswith('"') and path.endswith('"'):
        return path[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return path


def is_regenerated_artifact(path: str) -> bool:
    """True when an untracked porcelain path is a bytecode cache the gate
    regenerates itself (a ``__pycache__/`` entry or a ``*.pyc`` file).

    A trailing ``/`` marks a collapsed untracked *directory*: git never
    lists its contents, so the suffix test must not fire on the dir's name
    — ``snap.pyc/`` may hide real files and stays dirty.
    ``status_porcelain`` enumerates with ``-uall`` so collapsed entries do
    not arise there; the guard keeps the classifier honest for any caller
    that passes default porcelain through.
    """
    raw = _unquote_porcelain_path(path)
    parts = PurePosixPath(raw.rstrip("/")).parts
    if not parts:
        return False
    if any(p in _REGENERATED_ARTIFACT_DIRS for p in parts):
        return True
    if raw.endswith("/"):
        return False
    return parts[-1].endswith(_REGENERATED_ARTIFACT_SUFFIXES)


def filter_regenerated_dirt(porcelain: str) -> str:
    """Drop untracked bytecode-cache entries from ``git status --porcelain``.

    Porcelain v1 lines are ``XY<space><path>``; only ``??`` (untracked)
    lines are candidates for removal — every tracked status passes through
    untouched.
    """
    kept = []
    for line in porcelain.splitlines():
        if line.startswith("?? ") and is_regenerated_artifact(line[3:]):
            continue
        kept.append(line)
    return "\n".join(kept)


# ------------------------------------------------------- changed-since scope
# Issue #421: the changed-since rule — "which files changed since this
# attempt's baseline?" — cordoned off a task's own legitimate test-file
# updates. The #405 fix above made the dirt path ignore bytecode the gate
# regenerates itself, but every *real* change was still judged the same way,
# so a task editing a test file inside the writable scope its brief declares
# (e.g. realigning a test with current behavior) was flagged like an
# out-of-scope edit. The rule must be scope-aware: a change inside the task's
# declared writable globs is an *expected* change — test files included —
# and only changes outside that scope are violations. The glob semantics are
# the scope gate's (:func:`clams.executor.scope.is_writable`), so this path
# and the evidence gate's ``scope`` check can never disagree about what
# "writable" means.

def porcelain_paths(porcelain: str) -> list[str]:
    """Changed paths from ``git status --porcelain`` output, one per entry.

    Renames (``R  old -> new``) report the *new* path — that is the file as
    it stands now. git's C-style quoting is undone so callers see real
    paths; blank lines are ignored. Bytecode filtering is not this
    function's job: the gate's ``clean_tree`` check applies
    :func:`filter_regenerated_dirt` itself (#501); feed this function raw
    :meth:`WorktreeManager.status_porcelain` output to enumerate every
    changed path.
    """
    out: list[str] = []
    for line in porcelain.splitlines():
        if not line.strip():
            continue
        # porcelain v1: XY<space>path; a rename is "old -> new"
        path = line[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        out.append(_unquote_porcelain_path(path))
    return out


def classify_changes_vs_scope(changed: list[str], writable: list[str],
                              forbidden: list[str]) -> dict[str, list[str]]:
    """Split changed paths into expected changes and violations.

    A path inside the task's declared writable scope (and outside its
    specific forbidden patterns) is an *expected* change — the task is
    allowed to touch it, its own test files included. Everything else is a
    violation. Order is preserved within each bucket.
    """
    expected: list[str] = []
    violations: list[str] = []
    for path in changed:
        if is_writable(path, writable, forbidden):
            expected.append(path)
        else:
            violations.append(path)
    return {"expected": expected, "violations": violations}


def _slug(repo: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "-", repo)


def trust_env(base: Optional[dict[str, str]] = None) -> dict[str, str]:
    """Env that disables git's ownership check for /work trees.

    The runner (root) operates on trees chowned to the agent uid, and the
    evidence gate runs brief `run:` commands (which may themselves call
    git) there too — git's safety check would refuse both. /work is
    Clams-owned storage, so trust it wholesale.
    """
    import os
    env = {**(base if base is not None else os.environ),
           "GIT_CONFIG_COUNT": "1",
           "GIT_CONFIG_KEY_0": "safe.directory",
           "GIT_CONFIG_VALUE_0": "*"}
    return env


def _cmd_label(args: list[str]) -> str:
    """Short ``git <subcommand> <arg>`` label for error messages.

    Skips git's global ``-c key=value`` config pairs: the integration merges
    run as ``git -c user.name=clams-integrator -c user.email=... merge ...``,
    and the old first-three-args spelling made every one of them read
    ``git -c user.name=clams-integrator...`` — which command failed was
    invisible in the alert.
    """
    out = [args[0]]
    i = 1
    while i + 1 < len(args) and args[i] == "-c":
        i += 2
    out.extend(args[i:i + 2])
    return " ".join(out)


def _run(args: list[str], cwd: Optional[Path] = None,
         timeout: Optional[int] = None) -> str:
    proc = subprocess.run(args, cwd=str(cwd) if cwd else None,
                          capture_output=True, text=True, timeout=timeout,
                          env=trust_env())
    if proc.returncode != 0:
        # git merge reports conflicts on *stdout* ("CONFLICT (content):
        # Merge conflict in <file>") and leaves stderr empty — an
        # stderr-only message made the integration alert read
        # "failed 1: " with no reason at all. Include both streams.
        detail = " | ".join(p for p in (proc.stderr.strip(),
                                        proc.stdout.strip()) if p)
        raise GitError(f"{_cmd_label(args)} failed {proc.returncode}: "
                       f"{detail[:600]}")
    return proc.stdout


def empty_diff_summary() -> dict[str, Any]:
    """The zero-change diff summary — the shape every consumer can index
    without None checks (also the fallback when git cannot be read)."""
    return {"changed_files": [], "added": [], "modified": [], "deleted": [],
            "file_count": 0}


class WorktreeManager:
    def __init__(self, work_root: str | Path,
                 remote_url_template: str = "https://github.com/{repo}.git",
                 git_env: Optional[dict[str, str]] = None,
                 chown_uid: Optional[int] = None,
                 chown_gid: Optional[int] = None):
        self.work_root = Path(work_root)
        self.remote_url_template = remote_url_template
        self.git_env = git_env or {}
        # The runner provisions worktrees as root but the Claudio-E agent runs
        # as an unprivileged uid (1000 in the published image); without the
        # handoff the agent cannot edit or commit (issue #130 live finding).
        self.chown_uid = chown_uid
        self.chown_gid = chown_gid

    def _chown(self, path: Path) -> None:
        if self.chown_uid is None:
            return
        import os
        try:
            for root, dirs, files in os.walk(path):
                for name in dirs + files:
                    try:
                        os.lchown(os.path.join(root, name),
                                  self.chown_uid, self.chown_gid or -1)
                    except (PermissionError, OSError):
                        pass
            os.lchown(str(path), self.chown_uid, self.chown_gid or -1)
        except (PermissionError, OSError) as exc:
            log.warning("worktree chown to %s failed for %s: %s",
                        self.chown_uid, path, exc)

    # ------------------------------------------------------------- base clone
    def repo_dir(self, repo: str) -> Path:
        return self.work_root / _slug(repo) / "repo"

    def ensure_clone(self, repo: str, base_ref: str = "main") -> Path:
        d = self.repo_dir(repo)
        if not (d / ".git").exists():
            d.parent.mkdir(parents=True, exist_ok=True)
            url = self.remote_url_template.format(repo=repo)
            _run(["git", "clone", "--branch", base_ref, url, str(d)])
        # scrub any token from the remote URL (idempotent, always clean)
        self._scrub_remote(d)
        self._chown(d.parent)
        return d

    def _scrub_remote(self, d: Path) -> None:
        try:
            url = _run(["git", "remote", "get-url", "origin"], cwd=d).strip()
        except GitError:
            return
        clean = re.sub(r"https://[^@]+@", "https://", url)
        if clean != url:
            _run(["git", "remote", "set-url", "origin", clean], cwd=d)

    def fetch(self, repo: str) -> None:
        """Fetch refs and fast-forward the clone's checked-out base branch.

        ``fetch`` never updates a checked-out branch, and the clone's checkout
        is exactly the base branch (``main``) — so the local tip froze at clone
        time and every worktree cut from ``main`` inherited a stale base. Live
        finding: the env-parity fix on main could never reach a retried task
        (#209/#191/#206 all blocked with the fix already merged). Fast-forward
        the checked-out branch onto its remote tip when the remote is a strict
        descendant; a dirty or diverged checkout is left alone (best-effort:
        seeding then proceeds from whatever local ref exists).
        """
        clone = self.repo_dir(repo)
        try:
            _run(["git", "fetch", "--all", "--prune"], cwd=clone)
        except GitError as exc:
            log.warning("fetch failed for %s: %s", repo, exc)
            return
        # An agent that ran `git merge` inside the clone itself and abandoned
        # it leaves MERGE_HEAD + a conflicted index, which makes the ff-only
        # below refuse — silently re-freezing the local base tip at the
        # stale-seed bug fix 1 was meant to kill (live finding: #191
        # resolution agents poisoned the clone twice). The clone checkout is
        # scratch state (the real refs live on origin), so abort the
        # abandoned merge and let the fast-forward proceed.
        try:
            mp = _run(["git", "rev-parse", "--git-path", "MERGE_HEAD"],
                      cwd=clone).strip()
            mpp = Path(mp) if Path(mp).is_absolute() else clone / mp
            if mp and mpp.exists():
                log.warning("clone %s: aborting abandoned in-progress merge",
                            repo)
                _run(["git", "merge", "--abort"], cwd=clone)
        except GitError:
            pass
        head = ""
        try:
            head = _run(["git", "symbolic-ref", "--short", "HEAD"],
                        cwd=clone).strip()
            local = self._ref_sha(clone, f"refs/heads/{head}")
            remote = self._ref_sha(clone, f"refs/remotes/origin/{head}")
            if remote and remote != local and (
                    local is None
                    or self._is_ancestor(clone, local, remote)):
                _run(["git", "merge", "--ff-only", f"origin/{head}"], cwd=clone)
                log.info("clone %s: fast-forwarded %s to the remote tip",
                         repo, head)
        except GitError as exc:
            # detached HEAD (symbolic-ref fails) or a dirty/diverged checkout
            # (merge --ff-only refuses): leave the local ref as it is
            log.warning("fast-forward of %s (%s) failed: %s",
                        head or "HEAD", repo, exc)

    def resolve_seed(self, repo: str, base_ref: str) -> str:
        """The commit a new worktree must branch from: the *current* HEAD of
        ``base_ref``, not whatever the clone's local ref happens to hold.

        ``fetch`` fast-forwards only the clone's checked-out branch, and only
        while its working tree lets it — a dirty checkout whose incoming
        commits touch the same files, or a base branch the clone does not
        have checked out, leaves the local ref behind the remote tip. A
        worktree cut from that stale ref silently starts from an old commit:
        files already merged to the branch are missing for the agent and its
        gate, and every successor inherits the gap. When the fetched remote
        tip is a strict descendant of the local ref, seed from the remote
        tip; a diverged or local-only ref is left alone (retry seeds,
        integration refs, and the diverged-clone contract all rely on the
        local tip winning). Anything that is not a plain branch name (a SHA,
        a tag, a task branch) falls back to its own resolution, and an
        unresolvable ref is returned verbatim so ``worktree add`` reports it.
        """
        clone = self.repo_dir(repo)
        local = self._ref_sha(clone, f"refs/heads/{base_ref}")
        remote = self._ref_sha(clone, f"refs/remotes/origin/{base_ref}")
        if remote and remote != local and (
                local is None or self._is_ancestor(clone, local, remote)):
            return remote
        return local or self._ref_sha(clone, base_ref) or base_ref

    # --------------------------------------------------------------- worktree
    @staticmethod
    def workflow_name(workflow_id: str) -> str:
        """The per_workflow workspace/branch stem: ``wf-<workflow_id>``.

        One workflow owns one directory and one branch for its whole life, so
        every task of the workflow lands in the tree its session is already
        bound to. Mirrors ``clams.context.workspace.WORKSPACE_PREFIX``.
        """
        return f"{WORKSPACE_PREFIX}{workflow_id}"

    def worktree_path(self, repo: str, task_id: str, attempt: int,
                      name: Optional[str] = None) -> Path:
        """``<work_root>/<repo>/<name or task_id-a{attempt}>``.

        ``name`` is the per_workflow override (``wf-<workflow_id>``); left unset
        it keeps the historical per-task layout.
        """
        return self.work_root / _slug(repo) / (name or f"{task_id}-a{attempt}")

    def branch_name(self, task_id: str, attempt: int,
                    name: Optional[str] = None) -> str:
        return f"clams/{name or f'{task_id}-a{attempt}'}"

    def _prune_worktrees(self, clone: Path) -> None:
        """Deregister worktrees whose directory is gone.

        ``reap_old_failures`` rmtree's attempt dirs directly, which leaves a
        ghost registration in the clone: git then reports the attempt branch
        as still checked out, ``branch -D`` refuses it, and the next
        ``worktree add -b`` on that branch dies with "already exists"
        (live finding: cadfa395 T2 retries, claudio#58 replan exhaustion).
        """
        try:
            _run(["git", "worktree", "prune"], cwd=clone)
        except GitError:
            pass

    def add(self, repo: str, task_id: str, attempt: int,
            base_ref: str, name: Optional[str] = None,
            reuse: bool = False) -> tuple[Path, str]:
        """Create (or re-open) a worktree.

        ``reuse`` is the per_workflow behaviour: the workflow's tree already
        exists from an earlier task, and tearing it down would throw away the
        commits the shared session just made. When the tree is present it is
        returned untouched; only a first-time workspace is branched off
        ``base_ref`` (which is the workflow checkpoint when one is known).

        A new tree is branched from the *resolved* seed — the current HEAD of
        ``base_ref`` (see :meth:`resolve_seed`) — never from a clone-local ref
        that has fallen behind the branch tip.
        """
        clone = self.ensure_clone(repo, base_ref)
        path = self.worktree_path(repo, task_id, attempt, name=name)
        branch = self.branch_name(task_id, attempt, name=name)
        if (path / ".git").exists():
            if reuse:
                self._scrub_remote(path)
                self._chown(clone)
                self._chown(path)
                return path, branch
            self.remove(repo, task_id, attempt, name=name)
        # Refresh refs before seeding a *new* tree so the task starts from the
        # current remote tip, not the clone-time snapshot (see fetch()). Only
        # on the create path: a re-opened per_workflow tree keeps its own
        # history and must not pay the round-trip. Best-effort — a failed
        # fetch (offline, credentials) logs and seeds from the local refs.
        self.fetch(repo)
        # a stale branch from a previous crashed/reaped attempt? reset it.
        # prune first: branch -D refuses a branch still registered as checked
        # out in a worktree dir that no longer exists.
        self._prune_worktrees(clone)
        try:
            _run(["git", "branch", "-D", branch], cwd=clone)
        except GitError:
            pass
        # Branch from the resolved seed: the current HEAD of base_ref. The
        # clone's local ref can lag the branch tip (dirty checkout blocks the
        # fast-forward, or base_ref is not the checked-out branch), and a tree
        # cut from that stale ref hides commits already on the branch from
        # the agent, its gate, and every successor.
        seed = self.resolve_seed(repo, base_ref)
        _run(["git", "worktree", "add", str(path), "-b", branch, seed],
             cwd=clone)
        self._scrub_remote(path)
        # the agent commits into the shared object store and the worktree's
        # gitdir under the clone — both must be writable by its uid
        self._chown(clone)
        self._chown(path)
        # Warm the shared dependency caches for the new tree (issue #309) so
        # the gate's install steps hit a warm cache instead of re-downloading
        # the world on every attempt. Best-effort: a failed or slow warm is
        # logged, never fatal, and it never dirties the worktree. Only the
        # create path pays it — a reused per_workflow tree was warmed when it
        # was first cut.
        try:
            for w in warm_dependency_cache(path):
                if w.get("skipped"):
                    log.debug("dep-cache warm %s skipped in %s: %s",
                              w["manager"], path, w["skipped"])
                elif not w.get("ok"):
                    log.warning("dep-cache warm %s failed in %s",
                                w["manager"], path)
        except Exception as exc:  # noqa: BLE001 - warming is best-effort
            log.warning("dep-cache warm errored in %s: %s", path, exc)
        return path, branch

    def remove(self, repo: str, task_id: str, attempt: int,
               name: Optional[str] = None) -> None:
        path = self.worktree_path(repo, task_id, attempt, name=name)
        clone = self.repo_dir(repo)
        if path.exists():
            try:
                _run(["git", "worktree", "remove", "--force", str(path)],
                     cwd=clone)
            except GitError:
                shutil.rmtree(path, ignore_errors=True)
                try:
                    _run(["git", "worktree", "prune"], cwd=clone)
                except GitError:
                    pass

    def reap_old_failures(self, max_age_hours: int) -> int:
        """Remove failed worktrees older than max_age_hours (runner-side reaper)."""
        n = 0
        cutoff = time.time() - max_age_hours * 3600
        if not self.work_root.exists():
            return 0
        from .carryover import CARRYOVER_DIRNAME
        for proj in self.work_root.iterdir():
            if not proj.is_dir():
                continue
            if proj.name == CARRYOVER_DIRNAME:
                # cancellation-carryover patch store (executor.carryover),
                # not a project dir: its files are consumed by successors,
                # never aged out here
                continue
            removed = False
            for wt in proj.iterdir():
                if wt.name == "repo" or not wt.is_dir():
                    continue
                try:
                    if wt.stat().st_mtime < cutoff:
                        shutil.rmtree(wt, ignore_errors=True)
                        removed = True
                        n += 1
                except OSError:
                    pass
            # deregister the dirs we just deleted, or their branches stay
            # "checked out" in the clone and poison the next worktree add
            clone = proj / "repo"
            if removed and (clone / ".git").exists():
                self._prune_worktrees(clone)
        return n

    # ---------------------------------------------------------------- queries
    def ref_exists(self, repo: str, ref: str) -> bool:
        """True when the base clone has `ref` (branch/tag). Used to seed a
        retry from the previous attempt's branch instead of base_ref."""
        d = self.repo_dir(repo)
        if not (d / ".git").exists():
            return False
        try:
            _run(["git", "rev-parse", "--verify", "--quiet", ref], cwd=d)
            return True
        except GitError:
            return False

    def head_commit(self, path: Path) -> str:
        return _run(["git", "rev-parse", "HEAD"], cwd=path).strip()

    def changed_files(self, path: Path, base_ref: str) -> list[str]:
        try:
            base = _run(["git", "merge-base", "HEAD", base_ref],
                        cwd=path).strip()
        except GitError:
            base = base_ref
        out = _run(["git", "diff", "--name-only", f"{base}...HEAD"], cwd=path)
        return [l for l in out.splitlines() if l.strip()]

    def diff_summary(self, path: Path, base_ref: str) -> dict[str, Any]:
        """Per-task diff summary: the files the commits changed, classified
        added / modified / deleted.

        ``changed_files`` is the flat path list the scope check needs; this
        is the *what happened to each path* view for the task record. A
        non-empty commit records its changed paths under the bucket matching
        git's status (``A`` added, ``D`` deleted, ``M``/``T`` modified); an
        empty commit (``git commit --allow-empty``) changes nothing, so every
        list is empty — the emptiness is the evidence, not a gap. A rename
        accounts for both sides (old path deleted, new path added); a copy
        adds only the destination (the source survives).
        """
        try:
            base = _run(["git", "merge-base", "HEAD", base_ref],
                        cwd=path).strip()
        except GitError:
            base = base_ref
        out = _run(["git", "diff", "--name-status", f"{base}...HEAD"],
                   cwd=path)
        summary = empty_diff_summary()
        for line in out.splitlines():
            if not line.strip():
                continue
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            status, src = parts[0][:1], parts[1]
            if status == "A":
                summary["added"].append(src)
            elif status == "D":
                summary["deleted"].append(src)
            elif status == "R" and len(parts) > 2:
                # rename: the old path is gone, the new one appears
                summary["deleted"].append(src)
                summary["added"].append(parts[2])
            elif status == "C" and len(parts) > 2:
                # copy: only the destination is new, the source survives
                summary["added"].append(parts[-1])
            else:  # M, T and anything unexpected: changed in place
                summary["modified"].append(src)
        summary["changed_files"] = (summary["added"] + summary["modified"]
                                    + summary["deleted"])
        summary["file_count"] = len(summary["changed_files"])
        return summary

    def commits_ahead(self, path: Path, base_ref: str) -> int:
        try:
            base = _run(["git", "merge-base", "HEAD", base_ref],
                        cwd=path).strip()
        except GitError:
            base = base_ref
        out = _run(["git", "rev-list", "--count", f"{base}..HEAD"], cwd=path)
        return int(out.strip() or 0)

    def _is_ancestor_of_head(self, path: Path, ref: str) -> bool:
        """True when ``ref`` resolves in ``path`` and is reachable from its HEAD.

        ``merge-base --is-ancestor`` exits 1 (and 128 on an unresolvable ref),
        so a bad ref answers "no" here rather than raising — a baseline probe
        must never break the measurement it guards.
        """
        proc = subprocess.run(
            ["git", "merge-base", "--is-ancestor", ref, "HEAD"],
            cwd=str(path), capture_output=True, text=True, env=trust_env())
        return proc.returncode == 0

    def changed_since(self, path: Path, ref: str,
                      checkpoint_sha: Optional[str] = None) -> list[str]:
        """Every file changed since the baseline: committed on the branch
        *and* still-uncommitted working-tree dirt (regenerated bytecode
        excluded, #405), deduplicated in first-seen order.

        This is the changed-since measurement the #421 rule judges. A retry
        caught mid-edit has changes that are not yet commits; the rule must
        see them and classify them by the task's declared scope
        (:func:`classify_changes_vs_scope`) instead of cordoning legitimate
        in-scope work — the task's own test-file updates included — off as
        violations.

        ``checkpoint_sha`` is the workflow checkpoint the rule measures from
        when one is known, mirroring the evidence gate's baseline discipline
        (``checkpoint_sha or base_ref``, executor/evidence.py): the checkpoint
        sits *ahead* of the workflow base ref once earlier tasks of the
        workflow have landed, so their commits are **baseline, not changes**.
        Measuring from a stale base ref instead charged a task its
        predecessors' files — out-of-scope "violations" no edit of the task's
        own can remove. A checkpoint that does not resolve to an ancestor of
        HEAD (unknown sha, unrelated branch) is ignored and ``ref`` is used:
        the fallback can only ever be the pre-checkpoint behaviour, never a
        narrower or broken measurement.
        """
        baseline = ref
        if checkpoint_sha and self._is_ancestor_of_head(path, checkpoint_sha):
            baseline = checkpoint_sha
        committed = self.changed_files(path, baseline)
        # #501 made status_porcelain raw for every consumer; the #405
        # exclusion its docstring promises is applied here instead: this
        # measurement is a consumer that *asked* to ignore regenerated
        # bytecode — the dirt the gate's own re-runs write after the agent
        # committed is not a change at all, in scope or not (#421).
        dirt = porcelain_paths(
            filter_regenerated_dirt(self.status_porcelain(path)))
        return list(dict.fromkeys(committed + dirt))

    def status_porcelain(self, path: Path) -> str:
        """Working-tree dirt as raw ``git status --porcelain`` output.

        Raw semantics (#501): nothing is filtered here. Untracked paths are
        enumerated individually (``--untracked-files=all``) so a collapsed
        ``?? pkg/`` entry neither hides a real new source file nor
        misclassifies a dir that holds only bytecode — every untracked file
        is judged on its own path. The #405 regenerated-bytecode filter
        (:func:`filter_regenerated_dirt`) is NOT applied: it belongs to the
        gate's ``clean_tree`` check, which is the only consumer allowed to
        ignore dirt its own verification re-runs created. Every other
        consumer sees the true tree state.
        """
        return _run(["git", "status", "--porcelain", "--untracked-files=all"],
                    cwd=path)

    def push(self, path: Path, branch: str) -> None:
        _run(["git", "push", "-u", "origin", branch], cwd=path)

    # ------------------------------------------------ workflow integration ref
    # The container gitconfig supplies a credential helper but no committer
    # identity, so any merge we make has to carry one explicitly.
    INTEGRATION_IDENTITY = ("clams-integrator", "clams@invalid")

    def integration_branch(self, workflow_id: str) -> str:
        # the planner uses the same helper (contracts.integration_branch) when
        # it asks for the merge, so the two sides cannot drift
        from ..contracts import integration_branch
        return integration_branch(workflow_id)

    def _ref_sha(self, clone: Path, ref: str) -> Optional[str]:
        try:
            sha = _run(["git", "rev-parse", "--verify", "--quiet", ref],
                       cwd=clone).strip()
        except GitError:
            return None
        return sha or None

    def _is_ancestor(self, clone: Path, a: str, b: str) -> bool:
        """True when `a` is reachable from `b`. Exit 1 is a legitimate answer
        here, not an error, so this cannot go through ``_run``."""
        proc = subprocess.run(["git", "merge-base", "--is-ancestor", a, b],
                              cwd=str(clone), capture_output=True, text=True,
                              env=trust_env())
        return proc.returncode == 0

    def integrate(self, repo: str, workflow_id: str, worktree: Path,
                  task_branch: str) -> str:
        """Advance the workflow's integration ref to include `task_branch`, so
        the next task's *first* attempt seeds from it instead of from the
        workflow base ref.

        Pure ref plumbing in the common case: with a single executor slot a
        task branch is a descendant of the tip, so this is one compare-and-swap
        ``update-ref`` and no working tree is touched. Only a genuine
        non-fast-forward (a retry branch predating a tip advance, or a future
        capacity>1) needs a real merge, and that runs in the still-alive task
        worktree rather than a dedicated integration worktree — a per-workflow
        checkout would have no lifecycle owner, since ``reap_old_failures``
        only removes task dirs and the runner never learns "workflow done".

        The ref is local to the clone and never pushed: lose the volume and
        seeding falls back to base_ref, which is exactly the old behaviour.

        Raises on conflict or a lost race; callers must treat that as
        non-fatal (a task that passed the gate stays passed). To start a
        workflow's integration over, delete ``refs/heads/clams/wf/<workflow_id>``.
        """
        clone = self.repo_dir(repo)
        if not (clone / ".git").exists():
            raise GitError(f"no clone for {repo}")
        integ = self.integration_branch(workflow_id)
        task_sha = self._ref_sha(clone, f"refs/heads/{task_branch}")
        if task_sha is None:
            raise GitError(f"task branch {task_branch} not found in clone")
        tip = self._ref_sha(clone, f"refs/heads/{integ}")
        if tip is None:
            # CAS against the empty old value means "create only if absent", so
            # two racers cannot both win; the loser gets a non-zero exit.
            _run(["git", "update-ref", f"refs/heads/{integ}", task_sha, ""],
                 cwd=clone)
            return task_sha
        if tip == task_sha:
            return tip
        if self._is_ancestor(clone, tip, task_sha):
            _run(["git", "update-ref", f"refs/heads/{integ}", task_sha, tip],
                 cwd=clone)
            return task_sha
        # non-ff: merge the tip into the task branch (its tree is clean — the
        # gate just checked it) and advance the ref onto the merge commit.
        name, email = self.INTEGRATION_IDENTITY
        try:
            _run(["git", "-c", f"user.name={name}", "-c", f"user.email={email}",
                  "merge", "--no-edit", integ], cwd=worktree)
        except GitError:
            try:
                _run(["git", "merge", "--abort"], cwd=worktree)
            except GitError:
                pass
            raise
        merged = self.head_commit(worktree)
        _run(["git", "update-ref", f"refs/heads/{integ}", merged, tip],
             cwd=clone)
        return merged

    # ------------------------------------------- pre-landing conflict check
    def _merge_tree_check(self, clone: Path, ours: str,
                          theirs: str) -> tuple[list[str], str]:
        """Dry-run the merge of `theirs` onto `ours` with ``git merge-tree``.

        merge-tree merges entirely in the object store: no worktree is
        created, no branch moves, nothing is pushed — which is what makes it
        usable as a check *before* landing. Exit 0 means the merge would be
        clean; exit 1 means it would conflict and the ``--name-only`` output
        lists the conflicted paths followed by git's own ``CONFLICT (...)``
        lines. Anything else — a missing ref, or a git too old for
        ``--write-tree`` — returns "no conflicts" so callers fall back to
        attempting the real merge: the check is an early warning, never a
        new hard dependency.
        """
        if not (self._ref_sha(clone, ours) and self._ref_sha(clone, theirs)):
            return [], ""
        proc = subprocess.run(
            ["git", "merge-tree", "--write-tree", "--name-only", ours, theirs],
            cwd=str(clone), capture_output=True, text=True, env=trust_env())
        if proc.returncode == 1:
            files: list[str] = []
            for line in proc.stdout.splitlines()[1:]:  # line 0: tree oid
                if not line.strip():
                    break  # the conflicted-path list ends at the first blank
                files.append(line.strip())
            # exit 1 with no parsable paths is inconclusive, not a conflict:
            # let the real merge be the judge.
            return (files, proc.stdout) if files else ([], "")
        if proc.returncode != 0:
            log.warning("merge-tree dry run in %s (%s vs %s) inconclusive "
                        "(exit %d): %s", clone, ours, theirs,
                        proc.returncode,
                        (proc.stderr or proc.stdout).strip()[:200])
        return [], ""

    def pre_land_conflicts(self, repo: str, integration_ref: str,
                           base_ref: str) -> list[str]:
        """Paths on which landing `integration_ref` onto the current
        `base_ref` tip would conflict, checked against the clone's refs as
        they are now (callers that want the live tip fetch first —
        ``merge_to_base`` does).

        Empty means "would merge cleanly" *or* "could not tell"; callers
        treat empty as proceed, exactly the pre-check behaviour.
        """
        clone = self.repo_dir(repo)
        if not (clone / ".git").exists():
            return []
        start = base_ref
        if self._ref_sha(clone, f"refs/remotes/origin/{base_ref}"):
            start = f"origin/{base_ref}"
        files, _raw = self._merge_tree_check(clone, start, integration_ref)
        return files

    # ------------------------------------------- hotspot auto-resolution
    #: Named git merge driver that marks a conflicted path as a hotspot file:
    #: ``.gitattributes`` maps e.g. ``package.json merge=clams-json`` and the
    #: driver itself is ``hotspot_merge.py``, committed at the repo root.
    HOTSPOT_MERGE_DRIVER = "clams-json"
    HOTSPOT_DRIVER_SCRIPT = "hotspot_merge.py"

    def _merge_driver_attr(self, cwd: Path, path: str) -> Optional[str]:
        """The merge-driver name ``.gitattributes`` assigns to ``path``.

        ``git check-attr merge`` answers ``<path>: merge: <value>``; an
        unset/unspecified attribute (or a valueless ``set``/``true``) names
        no driver and yields None. Classification goes through the very
        attribute the driver is registered by, so the two can never disagree.
        """
        try:
            out = _run(["git", "check-attr", "merge", "--", path], cwd=cwd)
        except GitError:
            return None
        _, _, value = out.partition(": merge:")
        value = value.strip()
        if value in ("", "unspecified", "unset", "set", "true", "false"):
            return None
        return value

    def _split_hotspot_conflicts(self, cwd: Path,
                                 files: list[str]) -> tuple[list[str], list[str]]:
        """Classify conflicted paths into ``(hotspot, manual)`` by their
        merge-driver attribute. Only the Clams hotspot driver counts: a path
        mapped to some other driver is not this mechanism's to resolve."""
        hotspot: list[str] = []
        manual: list[str] = []
        for f in files:
            if self._merge_driver_attr(cwd, f) == self.HOTSPOT_MERGE_DRIVER:
                hotspot.append(f)
            else:
                manual.append(f)
        return hotspot, manual

    def _unmerged_paths(self, cwd: Path) -> list[str]:
        """Paths still in a conflicted (unmerged) index state in ``cwd``."""
        out = _run(["git", "diff", "--name-only", "--diff-filter=U"], cwd=cwd)
        return [line.strip() for line in out.splitlines() if line.strip()]

    def _index_stage(self, cwd: Path, stage: int, path: str) -> Optional[str]:
        """Content of index stage ``stage`` (1 base, 2 ours, 3 theirs) of a
        conflicted path; None when that stage does not exist — add/add has no
        base stage, delete/modify carries only two stages."""
        try:
            return _run(["git", "show", f":{stage}:{path}"], cwd=cwd)
        except GitError:
            return None

    def _run_hotspot_driver(self, driver: Path, base: str, ours: str,
                            theirs: str) -> Optional[str]:
        """Invoke the hotspot merge driver CLI (``driver <A> <O> <B>``, git's
        merge-driver contract: the merged result is written back to ``A``).

        None on any failure — the driver exits non-zero on input it cannot
        parse, and a failed driver must never produce a resolution.
        """
        with tempfile.TemporaryDirectory(prefix="clams-hotspot-") as td:
            a = Path(td) / "ours"
            o = Path(td) / "base"
            b = Path(td) / "theirs"
            a.write_text(ours, encoding="utf-8")
            o.write_text(base, encoding="utf-8")
            b.write_text(theirs, encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(driver), str(a), str(o), str(b)],
                capture_output=True, text=True, env=trust_env())
            if proc.returncode != 0:
                log.warning("hotspot merge driver refused %s (exit %d): %s",
                            driver, proc.returncode,
                            (proc.stderr or proc.stdout).strip()[:200])
                return None
            return a.read_text(encoding="utf-8")

    def _autoresolve_hotspot_conflicts(self, cwd: Path) -> list[dict]:
        """Resolve the hotspot-file conflicts of a mid-merge checkout with the
        deterministic driver: feed it the three index stages, stage the
        merged content, and return one record per resolved file —
        ``{"file", "strategy", "content"}``.

        Everything it cannot resolve is left exactly as git left it —
        unmerged, for the manual path: a non-hotspot conflict, a hotspot file
        the driver refuses (bad JSON, a delete/modify with only two stages),
        or a checkout without the driver script. Nothing is silently dropped:
        the driver either produces the full merged document or the file stays
        conflicted.
        """
        records: list[dict] = []
        unmerged = self._unmerged_paths(cwd)
        if not unmerged:
            return records
        hotspot, _manual = self._split_hotspot_conflicts(cwd, unmerged)
        if not hotspot:
            return records
        driver = cwd / self.HOTSPOT_DRIVER_SCRIPT
        if not driver.is_file():
            log.warning("hotspot conflicts %s but %s is not in the merge "
                        "checkout %s: leaving them for manual resolution",
                        ", ".join(hotspot), self.HOTSPOT_DRIVER_SCRIPT, cwd)
            return records
        for path in hotspot:
            ours = self._index_stage(cwd, 2, path)
            theirs = self._index_stage(cwd, 3, path)
            if ours is None or theirs is None:
                log.warning("hotspot file %s is not a content conflict on "
                            "both sides (deleted on one?): leaving it for "
                            "manual resolution", path)
                continue
            base = self._index_stage(cwd, 1, path)
            if base is None:
                base = "{}\n"  # add/add: no ancestor — union both sides
            resolved = self._run_hotspot_driver(driver, base, ours, theirs)
            if resolved is None:
                continue
            (cwd / path).write_text(resolved, encoding="utf-8")
            _run(["git", "add", "--", path], cwd=cwd)
            records.append({"file": path,
                            "strategy": self.HOTSPOT_MERGE_DRIVER,
                            "content": resolved})
            log.info("landing merge in %s: auto-resolved %s via the %s "
                     "hotspot merge driver", cwd, path,
                     self.HOTSPOT_MERGE_DRIVER)
        return records

    def merge_to_base(self, repo: str, integration_ref: str,
                      base_ref: str,
                      auto_resolved: Optional[list[dict]] = None) -> str:
        """Merge `integration_ref` into `base_ref` and push it. Returns the sha
        that was pushed.

        Unlike ``integrate`` this needs a real checkout, so it uses a temporary
        worktree created and removed inside the call — it has an owner, so the
        lifecycle objection to a *standing* integration worktree does not apply.

        Two things that bite: the clone's own checkout already holds `base_ref`,
        so the temp worktree must be `--detach`ed (git refuses to check out a
        branch twice); and it must start from `origin/<base_ref>`, not the local
        branch, because a checked-out local branch is never fast-forwarded by
        ``fetch`` and would silently merge into a stale tip.

        Before anything is checked out, a ``git merge-tree`` dry run against
        the freshly fetched base tip detects a conflicted landing early: the
        GitError it raises carries git's own CONFLICT lines, so the planner's
        conflict path (``_conflict_files`` → question / agent resolution)
        flags it without a real merge ever being attempted.

        A conflicted landing is not automatically a manual one though: when
        the conflicts include hotspot files (paths the ``.gitattributes``
        merge attribute maps to the Clams hotspot driver), the early refusal
        is skipped and the real merge runs — on conflict,
        :meth:`_autoresolve_hotspot_conflicts` feeds the driver the actual
        conflict stages, stages its deterministic result, and the merge is
        concluded and pushed when nothing is left unmerged. Conflicts the
        driver cannot take (non-hotspot files, unparseable hotspot content)
        still abort and raise exactly as before, so the manual path is
        unchanged for them. When ``auto_resolved`` is given, one record per
        driver-resolved file (``file``/``strategy``/``content``) is appended
        to it — the landing result the runner reports back to the planner.

        Raises GitError on a conflict or a rejected push (a protected base
        branch, for instance). Nothing changes in that case: the merge is
        aborted and nothing is pushed.
        """
        clone = self.ensure_clone(repo, base_ref)
        self.fetch(repo)
        # merge into the current remote tip, not a possibly-stale local branch
        start = base_ref
        if self._ref_sha(clone, f"refs/remotes/origin/{base_ref}"):
            start = f"origin/{base_ref}"
        files, raw = self._merge_tree_check(clone, start, integration_ref)
        if files:
            hotspot, _manual = self._split_hotspot_conflicts(clone, files)
            if not hotspot:
                raise GitError(
                    f"git merge-tree pre-land check: merging {integration_ref} "
                    f"into {base_ref} would conflict; nothing was merged or "
                    f"pushed\n{raw.strip()[:500]}")
            # at least one conflicted path is a hotspot file the deterministic
            # driver can resolve: attempt the real merge and let the driver
            # work on the actual conflict stages. Whatever it cannot resolve
            # still aborts and raises below, exactly as before.
            log.info("pre-land check: merging %s into %s conflicts on hotspot "
                     "file(s) %s; attempting deterministic auto-resolution",
                     integration_ref, base_ref, ", ".join(hotspot))
        path = self.work_root / _slug(repo) / "integrate-base"
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
            try:
                _run(["git", "worktree", "prune"], cwd=clone)
            except GitError:
                pass
        try:
            _run(["git", "worktree", "add", "--detach", str(path), start],
                 cwd=clone)
            name, email = self.INTEGRATION_IDENTITY
            try:
                _run(["git", "-c", f"user.name={name}",
                      "-c", f"user.email={email}",
                      "merge", "--no-edit", integration_ref], cwd=path)
            except GitError as merge_exc:
                records = self._autoresolve_hotspot_conflicts(path)
                if auto_resolved is not None:
                    auto_resolved.extend(records)
                if self._unmerged_paths(path):
                    # a conflict the hotspot driver could not (or must not)
                    # resolve: the manual path, unchanged — abort and let the
                    # original merge error carry git's CONFLICT lines.
                    try:
                        _run(["git", "merge", "--abort"], cwd=path)
                    except GitError:
                        pass
                    raise merge_exc
                # every conflict was a hotspot file the driver resolved and
                # staged: conclude the merge with the integration identity.
                _run(["git", "-c", f"user.name={name}",
                      "-c", f"user.email={email}",
                      "commit", "--no-edit"], cwd=path)
            sha = self.head_commit(path)
            _run(["git", "push", "origin", f"HEAD:refs/heads/{base_ref}"],
                 cwd=path)
            return sha
        finally:
            try:
                _run(["git", "worktree", "remove", "--force", str(path)],
                     cwd=clone)
            except GitError:
                shutil.rmtree(path, ignore_errors=True)
                try:
                    _run(["git", "worktree", "prune"], cwd=clone)
                except GitError:
                    pass

    # Matches the task attempt branches the executor pushes
    # (clams/<task_id>-a<attempt>). Deliberately does not match the
    # clams/wf/<workflow_id> integration refs — those are local to the
    # clone and never pushed, but the guard makes doubly sure.
    TASK_BRANCH_RE = re.compile(r"^clams/.+-a\d+$")

    def cleanup_merged_branches(self, repo: str, merged_sha: str) -> list[str]:
        """Delete origin task branches fully merged into ``merged_sha``.

        Call after a successful ``merge_to_base``: the workflow's task
        branches have then served their purpose — their commits live on the
        base branch forever and the attempt history keeps branch names and
        shas for post-mortems — so the refs on origin are pure litter
        (the #139-#144 situation: merged branches nobody deletes).

        Safety: only refs matching the task-branch pattern whose tip is an
        ancestor of ``merged_sha`` are deleted. An unmerged branch is
        stranded work (a failed or conflicted integration) and is left for
        a human. A failed delete is logged and skipped, never raised:
        cleanup is best-effort. Returns the branch names deleted.
        """
        clone = self.repo_dir(repo)
        if not (clone / ".git").exists():
            raise GitError(f"no clone for {repo}")
        refs = _run(["git", "for-each-ref", "--format=%(refname)",
                     "refs/remotes/origin/clams/"], cwd=clone).split()
        deleted: list[str] = []
        for ref in refs:
            branch = ref[len("refs/remotes/origin/"):]
            if not self.TASK_BRANCH_RE.match(branch):
                continue
            if not self._is_ancestor(clone, ref, merged_sha):
                log.info("keeping unmerged branch %s (not an ancestor of %s)",
                         branch, merged_sha[:10])
                continue
            try:
                _run(["git", "push", "origin", "--delete", branch], cwd=clone)
            except GitError as exc:
                log.warning("could not delete %s on origin: %s", branch, exc)
                continue
            deleted.append(branch)
        return deleted
