"""Landing: getting gate-passed workflow work onto the base branch safely.

Two complementary halves share this module.

The landing step: merge a workflow's branch onto the base branch (main).
A workflow that finished green is only *successful* once its work is on the
base branch. :func:`land` attempts the merge and classifies the outcome —

* clean merge -> ``landed``, with the merge commit recorded;
* conflicted merge -> the merge is aborted (the worktree is restored to the
  base tip, the branch ref left intact), the conflicting file paths are
  recorded, and the result is ``needs_landing``.

The status strings are the workflow landing states from
:data:`clams.contracts.WORKFLOW_LANDING_STATUSES`, so the step's result and
the persisted workflow status are one vocabulary, defined once. This step
never pushes: pushing stays the executor's business
(``clams.executor.worktree.merge_to_base``). ``land`` is a pure function of
(worktree, branch, base) over a checkout it is handed, which is what makes
it drivable from the completion path wherever a worktree is reachable — and
testable against temporary git repos.

The landing track: everything else here is pure git/JSON logic that a test
can drive against a throwaway repository in a temp directory — no remote,
no credentials, no network. The executor owns the git side (branch ancestry
before landing, #496; hotspot merge strategy, #504; the landed-on-main
completion criterion, #507; the runnable lockfile/script check, #509) and
the planner owns the database side (per-file contention across in-flight
workflows, #512); this module is the single home for the shared rules so
the two sides cannot drift.
"""
from __future__ import annotations

import fnmatch
import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

from .contracts import WORKFLOW_LANDED, WORKFLOW_NEEDS_LANDING

#: The two landing states, spelled here so callers of :func:`land` compare
#: against the same constants the status contract enforces.
LANDED = WORKFLOW_LANDED
NEEDS_LANDING = WORKFLOW_NEEDS_LANDING


class LandingError(Exception):
    """The landing attempt could not start: the path is not a git worktree,
    one of the refs does not resolve, or the base branch cannot be checked
    out. Distinct from a conflicted merge, which is a normal
    :class:`LandingResult`."""


@dataclass(frozen=True)
class LandingResult:
    """Outcome of one landing attempt.

    ``status``: :data:`LANDED` or :data:`NEEDS_LANDING`.
    ``merge_commit``: sha of the merge commit on the base branch (LANDED).
    ``conflicts``: paths left unmerged by the aborted merge (NEEDS_LANDING).
    ``detail``: git's own output, bounded, for the operator-facing record.
    """
    status: str
    merge_commit: str = ""
    conflicts: list[str] = field(default_factory=list)
    detail: str = ""


def _git(worktree, *args: str):
    return subprocess.run(["git", "-C", str(worktree), *args],
                          capture_output=True, text=True)


def _require_git(worktree) -> None:
    probe = _git(worktree, "rev-parse", "--git-dir")
    if probe.returncode != 0:
        raise LandingError(
            f"{worktree} is not a git worktree: {probe.stderr.strip()}")


def ref_sha(worktree, ref: str) -> str:
    """The sha ``ref`` resolves to in ``worktree``, or '' when it does not
    resolve."""
    r = _git(worktree, "rev-parse", "--verify", "--quiet", ref)
    return r.stdout.strip() if r.returncode == 0 else ""


def is_merged(worktree, branch: str, base: str = "main") -> bool:
    """True when ``branch`` is already an ancestor of ``base`` — i.e. the
    work has landed and a merge would be a no-op."""
    return _git(worktree, "merge-base", "--is-ancestor", branch,
                base).returncode == 0


def land(worktree, branch: str, base: str = "main") -> LandingResult:
    """Attempt to land ``branch`` onto ``base`` inside ``worktree``.

    Checks ``base`` out, merges ``branch`` into it with an explicit merge
    commit, and returns the classification. On conflict the merge is aborted
    before anything is recorded: the worktree returns to the base tip, the
    branch ref is untouched, and the conflicting paths come back in
    ``result.conflicts`` so the caller can persist them with the
    ``needs_landing`` status. Raises :class:`LandingError` when the attempt
    cannot start at all (not a repo, unresolvable ref, dirty checkout).
    """
    _require_git(worktree)
    for ref in (base, branch):
        if not ref_sha(worktree, ref):
            raise LandingError(f"ref does not resolve in {worktree}: {ref}")
    checkout = _git(worktree, "checkout", "--quiet", base)
    if checkout.returncode != 0:
        raise LandingError(
            f"cannot check out {base} in {worktree}: "
            f"{checkout.stderr.strip() or checkout.stdout.strip()}")
    merge = _git(worktree, "merge", "--no-ff", "-m",
                 f"Clams: land {branch} onto {base}", branch)
    if merge.returncode == 0:
        return LandingResult(status=LANDED,
                             merge_commit=_git(worktree, "rev-parse",
                                               "HEAD").stdout.strip(),
                             detail=(merge.stdout or "").strip()[:1500])
    # The merge did not conclude. Record what conflicted *before* aborting
    # (the unmerged index is the authoritative list), then restore the
    # worktree to the base tip so nothing half-merged is left behind.
    conflicts = [line for line in _git(
        worktree, "diff", "--name-only", "--diff-filter=U"
    ).stdout.splitlines() if line]
    _git(worktree, "merge", "--abort")  # best effort: no merge -> no-op
    return LandingResult(
        status=NEEDS_LANDING, conflicts=conflicts,
        detail=((merge.stdout or "") + (merge.stderr or "")).strip()[:1500])


#: plan_json marker for pre-planned merge-conflict-resolution workflows.
#: Lives here (not in the planner) because the postmortem snapshot must
#: recognise a merge-landing workflow without importing planner code.
RESOLUTION_KIND = "merge_conflict_resolution"


# ---------------------------------------------------------------------------
# git helpers (run against any repo directory; tests use temp-dir fixtures)
# ---------------------------------------------------------------------------

def _rev_parse(repo: Path, ref: str) -> Optional[str]:
    proc = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", ref],
        cwd=str(repo), capture_output=True, text=True)
    sha = proc.stdout.strip()
    return sha or None


def _is_ancestor(repo: Path, a: str, b: str) -> bool:
    """True when `a` is reachable from `b`. Exit 1 is a legitimate answer."""
    proc = subprocess.run(
        ["git", "merge-base", "--is-ancestor", a, b],
        cwd=str(repo), capture_output=True, text=True)
    return proc.returncode == 0


# ---------------------------------------------------------------------------
# #496 — branch ancestry before dispatching a 'land on main' task
# ---------------------------------------------------------------------------

BRANCH_READY = "ready"
BRANCH_ALREADY_LANDED = "already_landed"
BRANCH_STALE = "stale"
BRANCH_UNKNOWN = "unknown"


def base_tip(repo: Path, base_ref: str) -> Optional[str]:
    """The commit landing targets: the fetched remote-tracking tip when one
    exists (that is what ``merge_to_base`` merges into), else the local ref."""
    return (_rev_parse(repo, f"refs/remotes/origin/{base_ref}")
            or _rev_parse(repo, f"refs/heads/{base_ref}")
            or _rev_parse(repo, base_ref))


def branch_ancestry_status(repo: Path, branch: str,
                           base_ref: str = "main") -> str:
    """Classify `branch` against the current base tip before landing it.

    - ``already_landed``: the branch is an ancestor of the base tip — the
      work is on main already (an operator merged it, or a retry re-lands a
      branch whose previous attempt succeeded); landing it again is a no-op
      and dispatching an agent for it burns budget for nothing.
    - ``stale``: the branch does not contain the current base tip — the base
      moved after the branch was cut, so a landing merge is required (and
      may conflict); a resolution workflow seeded from an old tip is exactly
      this case and must be re-seeded, not dispatched blind.
    - ``ready``: the branch contains the base tip and is ahead of it — a
      clean fast-forward landing is possible.
    - ``unknown``: either ref cannot be resolved; callers must not block on
      an inconclusive check.
    """
    base = base_tip(repo, base_ref)
    head = (_rev_parse(repo, f"refs/heads/{branch}")
            or _rev_parse(repo, branch))
    if not base or not head:
        return BRANCH_UNKNOWN
    if head == base or _is_ancestor(repo, head, base):
        return BRANCH_ALREADY_LANDED
    if not _is_ancestor(repo, base, head):
        return BRANCH_STALE
    return BRANCH_READY


# ---------------------------------------------------------------------------
# #507 — 'landed on main' as the completion criterion
# ---------------------------------------------------------------------------

def produces_changes(tasks: Iterable[Any]) -> bool:
    """True when any task of a workflow delivered file changes.

    ``tasks`` are task rows / dicts; a task counts as producing changes
    when it carries a commit sha or a non-empty changed-files list. A
    workflow whose tasks all produced nothing (pure analysis, already-done
    pre-dispatch completions) has nothing to land, so the landed-on-main
    criterion is not imposed on it.
    """
    for t in tasks:
        get = t.get if isinstance(t, dict) else (
            lambda k, _t=t: _t[k] if k in _t.keys() else None
            if hasattr(_t, "keys") else getattr(_t, k, None))
        if get("commit_sha") or get("changed_files"):
            return True
    return False


def landed_on_main_criterion(integration_ref: str,
                             base_ref: str = "main") -> dict[str, Any]:
    """The completion criterion for a workflow that produced changes: the
    work is only done once it has *landed* — the integration ref is an
    ancestor of the base branch — not merely when the last task's gate
    passed on a side branch.
    """
    return {
        "acceptance": (
            f"The workflow is complete only when its work has landed: "
            f"`{integration_ref}` must be an ancestor of `{base_ref}` "
            f"(verified with git merge-base --is-ancestor), not merely "
            f"gate-passed on a side branch."),
        "run": [f"git merge-base --is-ancestor {integration_ref} {base_ref}"],
    }


def is_landed(repo: Path, integration_ref: str,
              base_ref: str = "main") -> bool:
    """Observed truth of the criterion above, checked in a real repo."""
    return branch_ancestry_status(repo, integration_ref, base_ref) == \
        BRANCH_ALREADY_LANDED


def clone_ancestry_status(settings, repo: str, branch: str,
                          base_ref: str = "main") -> str:
    """#638: :func:`branch_ancestry_status` against the shared base clone.

    The planner-side pre-check runs where no worktree exists: the executor's
    clone under ``work_root`` is the one place the integration ref is
    guaranteed to live (the landing follow-up's own objective says so).
    Best-effort by contract — a missing clone, missing git, or unresolvable
    ref yields ``BRANCH_UNKNOWN``, so an inconclusive check never blocks a
    landing: the caller emits the normal merge contract and the executor's
    pre-dispatch detector re-checks the same ancestry before dispatch.
    """
    from .executor.worktree import _slug
    try:
        d = Path(settings.work_root).expanduser() / _slug(repo) / "repo"
        if not (d / ".git").exists():
            return BRANCH_UNKNOWN
        return branch_ancestry_status(d, branch, base_ref)
    except Exception:  # noqa: BLE001 - best-effort, never block a landing
        return BRANCH_UNKNOWN


# ---------------------------------------------------------------------------
# #504 — deterministic merge strategy for hotspot files
# ---------------------------------------------------------------------------

#: Files that every workflow tends to touch (dependency manifests, lockfile
#: adjacencies) and therefore conflict constantly. Each gets a deterministic
#: three-way strategy instead of a hand-resolved hunk scramble.
HOTSPOT_FILES = ("package.json",)

_MISSING = object()


def is_hotspot(path: str) -> bool:
    return Path(str(path)).name in HOTSPOT_FILES


def _merge_three_way(base: dict, ours: dict, theirs: dict) -> dict:
    """Recursive three-way JSON object merge with a deterministic tie-break.

    Rule (the scalar tie-break policy, #508): a key both sides changed to
    different values is resolved in favour of OURS — the base branch —
    because main is the integration point and its value is the one already
    reviewed; the incoming side applies only where it is the sole changer.
    Dict-vs-dict recurses (so dependency maps union key-by-key under the
    same rule); a key one side deleted and the other left untouched stays
    deleted.
    """
    out: dict[str, Any] = {}
    for key in sorted(set(base) | set(ours) | set(theirs)):
        b = base.get(key, _MISSING)
        o = ours.get(key, _MISSING)
        t = theirs.get(key, _MISSING)
        if o is _MISSING and t is _MISSING:
            continue                      # both sides deleted it
        if o is _MISSING and b is not _MISSING and t == b:
            continue                      # only ours deleted it
        if t is _MISSING and b is not _MISSING and o == b:
            continue                      # only theirs deleted it
        if o is _MISSING or t is _MISSING:
            out[key] = o if t is _MISSING else t
            continue                      # one side added, other untouched
        if o == t:
            out[key] = o                  # both sides agree
            continue
        if o == b:
            out[key] = t                  # only theirs changed
            continue
        if t == b:
            out[key] = o                  # only ours changed
            continue
        if isinstance(o, dict) and isinstance(t, dict):
            out[key] = _merge_three_way(  # both changed: recurse
                b if isinstance(b, dict) else {}, o, t)
            continue
        out[key] = o                      # scalar conflict: base wins
    return out


def merge_hotspot_text(path: str, base_text: str, ours_text: str,
                       theirs_text: str) -> Optional[str]:
    """Deterministic merge result for a conflicted hotspot file, or None
    when no strategy applies (not a hotspot, or a side is unparseable —
    then the human/agent path stays in charge).

    Output is canonical JSON (sorted keys, two-space indent), so the same
    three inputs always produce byte-identical output regardless of which
    side produced the file or the order the branches were merged in.
    """
    if not is_hotspot(path):
        return None
    try:
        base = json.loads(base_text or "{}")
        ours = json.loads(ours_text)
        theirs = json.loads(theirs_text)
    except (TypeError, ValueError):
        return None
    if not (isinstance(base, dict) and isinstance(ours, dict)
            and isinstance(theirs, dict)):
        return None
    return json.dumps(_merge_three_way(base, ours, theirs),
                      indent=2, sort_keys=True) + "\n"


# ---------------------------------------------------------------------------
# #509 — runnable lockfile/script check when a conflict touches package.json
# ---------------------------------------------------------------------------

#: The agent-facing form of :func:`lockfile_script_check`, embedded into a
#: resolution brief's run gates when the conflict touches package.json.
#: Stdlib-only because the gate container runs the repo worktree, not the
#: installed clams package; a test pins that this command and the function
#: agree (both pass on a covered lockfile, both fail on a missing entry).
LOCKFILE_SCRIPT_CHECK_COMMAND = (
    "python -c \"import json;"
    "d=json.load(open('package.json'));"
    "l=json.load(open('package-lock.json'));"
    "deps={**d.get('dependencies',{}),**d.get('devDependencies',{})};"
    "missing=[k for k in deps if 'node_modules/'+k not in l.get('packages',{})];"
    "assert not missing, missing\"")

def lockfile_script_check(root: Path) -> list[str]:
    """Offline, deterministic proof that a resolved package.json is runnable.

    Returns a list of problems; empty means the manifest is consistent:
    package.json parses, every declared dependency is covered by
    package-lock.json (so an install would not silently resolve something
    new), and every script is a non-empty command string. No network, no
    npm — a conflict resolution must be checkable in a bare worktree.
    """
    root = Path(root)
    problems: list[str] = []
    pkg_path = root / "package.json"
    if not pkg_path.exists():
        return ["package.json is missing"]
    try:
        pkg = json.loads(pkg_path.read_text())
    except ValueError as exc:
        return [f"package.json does not parse: {exc}"]
    if not isinstance(pkg, dict):
        return ["package.json is not a JSON object"]

    scripts = pkg.get("scripts", {})
    if not isinstance(scripts, dict):
        problems.append("scripts is not an object")
    else:
        for name in sorted(scripts):
            cmd = scripts[name]
            if not isinstance(cmd, str) or not cmd.strip():
                problems.append(f"script {name!r} is not a runnable command")

    lock_path = root / "package-lock.json"
    if not lock_path.exists():
        problems.append("package-lock.json is missing")
        return problems
    try:
        lock = json.loads(lock_path.read_text())
    except ValueError as exc:
        problems.append(f"package-lock.json does not parse: {exc}")
        return problems
    if not isinstance(lock, dict):
        problems.append("package-lock.json is not a JSON object")
        return problems
    if "lockfileVersion" not in lock:
        problems.append("package-lock.json has no lockfileVersion")
    packages = lock.get("packages")
    if not isinstance(packages, dict):
        problems.append("package-lock.json has no packages map")
    else:
        deps: dict[str, Any] = {}
        deps.update(pkg.get("dependencies") or {})
        deps.update(pkg.get("devDependencies") or {})
        for name in sorted(deps):
            if f"node_modules/{name}" not in packages:
                problems.append(
                    f"package-lock.json does not cover dependency {name!r}")
    return problems


# ---------------------------------------------------------------------------
# #512 — per-file contention across in-flight workflows
# ---------------------------------------------------------------------------

def globs_overlap(a: str, b: str) -> bool:
    """Conservative overlap test between two writable globs: they overlap
    when either pattern matches the other's text (equal globs always do).
    Over-reporting is acceptable — this feeds a warning, never a block."""
    return a == b or fnmatch.fnmatch(b, a) or fnmatch.fnmatch(a, b)


def in_flight_glob_contention(conn, globs: list[str], *,
                              exclude_workflow: Optional[str] = None
                              ) -> dict[str, list[str]]:
    """Map each of the candidate task's writable globs to the *other*
    in-flight workflows (status 'running') whose live tasks declare globs
    that could touch the same files.
    """
    overlap: dict[str, list[str]] = {}
    rows = conn.execute(
        "SELECT t.workflow_id, t.brief_json FROM tasks t "
        "JOIN workflows w ON w.workflow_id = t.workflow_id "
        "WHERE w.status = 'running'").fetchall()
    for r in rows:
        other = str(r["workflow_id"])
        if other == exclude_workflow:
            continue
        try:
            theirs = json.loads(r["brief_json"] or "{}").get("writable", [])
        except (TypeError, ValueError):
            continue
        for g in globs:
            if any(globs_overlap(g, t) for t in theirs):
                hits = overlap.setdefault(g, [])
                if other not in hits:
                    hits.append(other)
    return overlap


def warn_planner_contention(conn, workflow_id: str,
                            globs: list[str]) -> dict[str, list[str]]:
    """Warn the planner before a task starts editing files another
    in-flight workflow is also editing. Warning only — never blocks the
    dispatch; the merge-time conflict path stays the real arbiter.
    """
    overlap = in_flight_glob_contention(conn, globs,
                                        exclude_workflow=workflow_id)
    if overlap:
        from .db import repo_events
        detail = "; ".join(f"{g} (live in {', '.join(wfs)})"
                           for g, wfs in sorted(overlap.items()))
        repo_events.append_event(
            conn, "workflow", workflow_id, "warn",
            f"file contention with in-flight workflows: {detail}")
    return overlap
