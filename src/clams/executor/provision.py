"""Toolchain preflight and dependency-cache warming (issues #315, #309).

Two environment problems the gate used to discover the hard way, by failing:

* **#315 — missing toolchain.** A brief's ``run:`` command needs a binary the
  gate image does not have. Discovered reactively (exit 127) the task still
  spends a full agent session before the gate can say so. The preflight runs
  *before* any check command: every tool the brief **declares** (``toolchain``)
  must be available or provisionable; a tool that is neither aborts the gate
  with an actionable prerequisite error, and because the failure carries the
  env-class error code (``gate:missing_tool``) the attempt ladder is never
  consumed — a retry of the identical command in the identical image fails
  identically, so repeating it is waste, not information.

* **#309 — cold dependency caches.** Every fresh worktree re-downloaded the
  repo's dependencies from scratch (``npm ci`` pulling the full registry on
  each attempt). Warming a shared per-project cache when the worktree is
  created turns the gate's install steps into cache hits. Warming is
  best-effort, idempotent (a marker keyed on the lockfile hash), and never
  dirties the worktree — an npm warm is skipped unless ``node_modules`` is
  gitignored, because untracked build output would fail the gate's own
  clean-tree check.

The provisioning primitives (``AUTO_INSTALL`` allowlist, ``apt_install``)
live here so both the reactive path in ``evidence.py`` and this proactive
preflight share one definition of "what the gate may install itself".
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
from pathlib import Path
from typing import Any, Callable, Optional

log = logging.getLogger("clams.provision")

#: Binaries the gate may install itself when a check needs one that is
#: absent (binary -> apt packages). The executor container runs as root with
#: network access by design: the operator's call is that isolation buys the
#: freedom to install whatever a repo needs (claudio-vscode #1 burned 18
#: gate attempts on `npm: not found` before the image shipped node).
#: Deliberately a small allowlist — names must be Debian's, and a wrong guess
#: must never install an unrelated binary that shadows the missing one.
AUTO_INSTALL = {
    "npm": ("nodejs", "npm"),
    "node": ("nodejs", "npm"),
    "rg": ("ripgrep",),
    "jq": ("jq",),
    "make": ("make",),
    "cmake": ("cmake",),
    "gcc": ("gcc",),
    "g++": ("g++",),
    "sqlite3": ("sqlite3",),
    "curl": ("curl",),
    "wget": ("wget",),
    "ffmpeg": ("ffmpeg",),
    "pandoc": ("pandoc",),
    "dot": ("graphviz",),
}


def apt_install(packages: tuple[str, ...]) -> bool:
    """Best-effort one-shot apt install for a missing tool.

    Timeouts stay well under the runner's 600s running lease: the heartbeat
    is stopped while the gate runs, so a slow mirror must fail back into the
    gate's own bookkeeping, not into a lease expiry that requeues the task
    under a still-running attempt.
    """
    try:
        r = subprocess.run(["apt-get", "update"], capture_output=True,
                           text=True, timeout=120)
        if r.returncode != 0:
            return False
        r = subprocess.run(
            ["apt-get", "install", "-y", "--no-install-recommends", *packages],
            capture_output=True, text=True, timeout=300)
        return r.returncode == 0
    except Exception:  # noqa: BLE001 - install is best-effort
        return False


# --------------------------------------------------------------------- #315
def declared_toolchain(brief: dict[str, Any]) -> list[str]:
    """The toolchain binaries a brief declares it needs (deduped, in order).

    ``brief["toolchain"]`` is the declaration surface; a brief without it
    declares nothing, and the preflight is a no-op — the reactive exit-127
    path in the gate stays the backstop for tools hidden inside scripts.
    """
    out: list[str] = []
    for t in (brief or {}).get("toolchain") or []:
        t = str(t).strip()
        if t and t not in out:
            out.append(t)
    return out


def preflight_toolchains(
        brief: dict[str, Any], *,
        which: Optional[Callable[[str], Any]] = None,
        install: Optional[Callable[[tuple[str, ...]], bool]] = None,
) -> dict[str, Any]:
    """Check (and provision) every declared toolchain binary before the gate
    spends anything on it.

    Returns ``{"ok", "declared", "missing", "provisioned", "root_cause"}``.
    A declared tool that is absent is provisioned through the same
    ``AUTO_INSTALL`` allowlist the reactive path uses; a tool that is absent
    *and* not provisionable is reported in ``missing`` with a root cause that
    names the tool and says how to get it — the caller aborts the gate run
    with it instead of executing a check that can only exit 127.
    """
    if which is None:
        import shutil
        which = shutil.which
    if install is None:
        install = apt_install
    declared = declared_toolchain(brief)
    missing: list[str] = []
    provisioned: list[str] = []
    for tool in declared:
        if which(tool):
            continue
        packages = AUTO_INSTALL.get(tool)
        if packages and install(packages) and which(tool):
            provisioned.append(tool)
            continue
        missing.append(tool)
    root_cause = ""
    if missing:
        tool = missing[0]
        packages = AUTO_INSTALL.get(tool)
        how = (f"install it in the gate image (apt-get install -y "
               f"{' '.join(packages)})" if packages else
               f"add {tool!r} to the gate image or declare an available "
               "toolchain")
        root_cause = (f"toolchain prerequisite '{tool}' is missing from the "
                      f"gate environment and could not be provisioned: {how}")
    return {"ok": not missing, "declared": declared, "missing": missing,
            "provisioned": provisioned, "root_cause": root_cause}


# --------------------------------------------------------------------- #309
#: kill switch for worktree-creation cache warming (operators on sealed
#: networks set this to 0; the gate's own installs are unaffected).
WARM_ENV = "CLAMS_DEP_CACHE_WARM"

#: override for the shared cache location (default: per-project, next to the
#: worktrees, so every attempt of a repo reuses it).
CACHE_DIR_ENV = "CLAMS_DEP_CACHE_DIR"

#: cap one warm command; warming runs inside worktree creation, and a wedged
#: download must fail back into best-effort logging, not a stuck runner.
WARM_TIMEOUT_S = 600


def dependency_cache_dir(worktree: Path) -> Path:
    """Shared cache dir for a worktree: per-project (the worktree's parent),
    so every attempt/worktree of the repo reuses it; overridable via
    ``CLAMS_DEP_CACHE_DIR``."""
    env = (os.environ.get(CACHE_DIR_ENV) or "").strip()
    if env:
        return Path(env)
    return Path(worktree).parent / ".dep-cache"


def _default_run(cmd: list[str], cwd: Path) -> bool:
    """Run one warm command; True on exit 0. Never raises."""
    try:
        r = subprocess.run(cmd, cwd=str(cwd), capture_output=True,
                           text=True, timeout=WARM_TIMEOUT_S)
        return r.returncode == 0
    except Exception:  # noqa: BLE001 - warming is best-effort
        return False


def _is_ignored(worktree: Path, rel: str) -> bool:
    """True when git ignores `rel` in this worktree (build output that will
    not dirty the tree). Unknown -> False: dirtying the tree would fail the
    gate's clean-tree check, which is worse than a cold cache."""
    try:
        r = subprocess.run(["git", "check-ignore", "-q", rel],
                           cwd=str(worktree))
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def _lock_hash(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    except OSError:
        return "unreadable"


def _warm_plans(worktree: Path, cache_dir: Path) -> list[dict[str, Any]]:
    """One plan per dependency manager the worktree declares."""
    worktree = Path(worktree)
    plans: list[dict[str, Any]] = []
    npm_lock = next((worktree / n for n in
                     ("package-lock.json", "npm-shrinkwrap.json")
                     if (worktree / n).is_file()), None)
    if npm_lock is not None:
        if _is_ignored(worktree, "node_modules"):
            plans.append({
                "manager": "npm",
                "lock": npm_lock,
                "cmd": ["npm", "ci", "--prefer-offline", "--no-audit",
                        "--no-fund", "--cache", str(cache_dir / "npm")],
            })
        else:
            plans.append({"manager": "npm", "lock": npm_lock, "cmd": None,
                          "skip": "node_modules is not gitignored; warming "
                                  "would dirty the worktree"})
    req = worktree / "requirements.txt"
    if req.is_file():
        # pip download fills the cache without touching the worktree at all
        plans.append({
            "manager": "pip", "lock": req,
            "cmd": ["python3", "-m", "pip", "download", "-q",
                    "-r", "requirements.txt", "-d", str(cache_dir / "pip")],
        })
    return plans


def warm_dependency_cache(
        worktree: Path, *,
        cache_dir: Optional[Path] = None,
        run_fn: Optional[Callable[[list[str], Path], bool]] = None,
) -> list[dict[str, Any]]:
    """Warm the shared dependency caches a fresh worktree's gates will need.

    Best-effort and idempotent: each manager's warm command runs at most
    once per (worktree, lockfile-hash) — the marker lives in the shared cache
    dir, never in the worktree, so it cannot dirty the tree the gate measures.
    Returns one entry per plan: ``{"manager", "ok", ...}`` with ``cmd`` for
    executed warms and ``skipped`` for no-ops. Never raises.
    """
    worktree = Path(worktree)
    if (os.environ.get(WARM_ENV) or "").strip() == "0":
        return []
    run_fn = run_fn or _default_run
    cache_dir = Path(cache_dir) if cache_dir else dependency_cache_dir(worktree)
    results: list[dict[str, Any]] = []
    for plan in _warm_plans(worktree, cache_dir):
        entry: dict[str, Any] = {"manager": plan["manager"]}
        if plan.get("cmd") is None:
            entry.update(ok=True, skipped=plan["skip"])
            results.append(entry)
            continue
        wt_key = hashlib.sha1(str(worktree.resolve()).encode()).hexdigest()[:16]
        marker = (cache_dir / "warmed" /
                  f"{plan['manager']}-{wt_key}-{_lock_hash(plan['lock'])}.json")
        if marker.exists():
            entry.update(ok=True, skipped="already warmed for this lockfile",
                         cmd=plan["cmd"])
            results.append(entry)
            continue
        ok = False
        try:
            ok = bool(run_fn(list(plan["cmd"]), worktree))
        except Exception as exc:  # noqa: BLE001 - best-effort
            log.warning("dep-cache warm (%s) failed in %s: %s",
                        plan["manager"], worktree, exc)
        entry.update(ok=ok, cmd=plan["cmd"])
        if ok:
            try:
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.write_text(json.dumps(
                    {"worktree": str(worktree), "cmd": plan["cmd"]}))
            except OSError:
                pass  # a warm that cannot record its marker just re-warms
        results.append(entry)
    return results
