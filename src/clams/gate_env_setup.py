"""One gate environment setup step: runner detection + dependency install.

#518. The epic's two environment fixes landed as separate modules — gate
command detection (which test runner does this repo use?) and dependency
install (install the manifests the branch added before running the gate) —
each with its own package-manager choice. When the two disagreed (a pnpm
runner detected but npm used to install a branch-added package.json) the
gate failed for *environment* reasons again: the exact failure mode this
epic exists to eliminate.

This module is the single setup pipeline: :func:`setup_gate_environment`
selects the package manager **once** (:func:`select_package_manager`, the
lockfile precedence shared by detection and install), detects the test
runner from the repo's own signals, and derives the install steps for
branch-added manifests from that same choice — so detection and install can
no longer disagree.

Runner detection order (first match wins, so mixed repos resolve
deterministically):

  1. ``go.mod``        -> ``go test ./...``
  2. ``Cargo.toml``    -> ``cargo test``
  3. pytest signals (pytest.ini, tox.ini, setup.cfg [tool:pytest],
     setup.py, pyproject.toml) -> ``pytest -q``
  4. ``package.json`` with a real test signal (a ``test`` script, or vitest
     as a dependency) -> ``<pm> test`` / ``<pm> exec vitest run``, where
     ``<pm>`` is chosen by the lockfile: pnpm-lock.yaml -> pnpm, yarn.lock
     -> yarn, package-lock.json / npm-shrinkwrap.json / none -> npm
  5. nothing detected -> npm fallback ``npx vitest run`` (``detected:
     False`` — an undetectable runner is an environment gap, registered as
     the ``gate_command_undetected`` mode in :mod:`clams.taxonomy`)

Install steps fire only for ``added``/``modified`` manifests (deletions and
renames install nothing), deduplicated per (directory, command), repo root
first then subdirectories lexicographically; within a directory: js ->
requirements -> pyproject -> go -> rust.

#530: the same pipeline exposes :func:`frontend_test_command` /
:func:`frontend_gate_commands` so the executor and the gate verify frontend
diffs with the repo's own vitest runner instead of leaving the new frontend
suite idle.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any, Callable, Optional

#: repo-relative top-level files whose presence (and, for package.json /
#: pyproject.toml, contents) carry runner signals.
SIGNAL_FILES = (
    "go.mod", "Cargo.toml", "pytest.ini", "tox.ini", "setup.cfg", "setup.py",
    "pyproject.toml", "package.json", "pnpm-lock.yaml", "pnpm-lock.yml",
    "yarn.lock", "package-lock.json", "npm-shrinkwrap.json",
)

#: the gate command used when the repo exposes no test-runner signal.
NPM_FALLBACK_COMMAND = "npx vitest run"

_JS_LOCKFILES = ("pnpm-lock.yaml", "pnpm-lock.yml", "yarn.lock",
                 "package-lock.json", "npm-shrinkwrap.json")


def read_repo_files(directory: Path | str) -> dict[str, str]:
    """Read the runner-signal files of a real repository directory.

    Missing or unreadable files are simply absent from the snapshot — not a
    signal. Only the top-level files in :data:`SIGNAL_FILES` are consulted.
    """
    directory = Path(directory)
    files: dict[str, str] = {}
    for name in SIGNAL_FILES:
        try:
            p = directory / name
            if p.is_file():
                files[name] = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
    return files


def select_package_manager(files: dict[str, str]) -> str:
    """The JS package manager implied by the lockfiles present (npm when
    none). THE single choice shared by detection and install (#518) — the
    runner detected and the manifest installed can no longer disagree."""
    if "pnpm-lock.yaml" in files or "pnpm-lock.yml" in files:
        return "pnpm"
    if "yarn.lock" in files:
        return "yarn"
    return "npm"


def _parse_package_json(raw: str) -> Optional[dict[str, Any]]:
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _pytest_signals(files: dict[str, str]) -> list[str]:
    signals: list[str] = []
    for name in ("pytest.ini", "tox.ini", "setup.py", "pyproject.toml"):
        if name in files:
            signals.append(name)
    cfg = files.get("setup.cfg")
    if cfg is not None and "[tool:pytest]" in cfg:
        signals.append("setup.cfg")
    return signals


def detect_test_runner(files: dict[str, str]) -> dict[str, Any]:
    """Build the gate command from the repository's detected test runner.

    Returns ``{runner, command, detected, signals}``. ``detected`` is False
    only for the npm fallback: no runner signal was present, which is an
    environment gap (taxonomy mode ``gate_command_undetected``), not a
    verdict on the work.
    """
    if "go.mod" in files:
        return {"runner": "go", "command": "go test ./...",
                "detected": True, "signals": ["go.mod"]}
    if "Cargo.toml" in files:
        return {"runner": "cargo", "command": "cargo test",
                "detected": True, "signals": ["Cargo.toml"]}
    signals = _pytest_signals(files)
    if signals:
        return {"runner": "pytest", "command": "pytest -q",
                "detected": True, "signals": signals}
    raw_pkg = files.get("package.json")
    if raw_pkg is not None:
        pkg = _parse_package_json(raw_pkg)
        if pkg is not None:
            pm = select_package_manager(files)
            lock_signals = [f for f in _JS_LOCKFILES if f in files]
            scripts = pkg.get("scripts") or {}
            test_script = scripts.get("test")
            if isinstance(test_script, str) and test_script.strip():
                return {"runner": pm, "command": f"{pm} test",
                        "detected": True,
                        "signals": ["package.json", *lock_signals]}
            deps = {}
            for section in ("dependencies", "devDependencies"):
                if isinstance(pkg.get(section), dict):
                    deps.update(pkg[section])
            if isinstance(deps.get("vitest"), str):
                return {"runner": pm, "command": f"{pm} exec vitest run",
                        "detected": True,
                        "signals": ["package.json", *lock_signals]}
            # package.json without a test script or test-framework dependency
            # is not a runner signal: fall through to the npm fallback.
    return {"runner": "npm-fallback", "command": NPM_FALLBACK_COMMAND,
            "detected": False, "signals": []}


def detect_test_runner_in(directory: Path | str) -> dict[str, Any]:
    """Detect the gate command directly from a repository directory."""
    return detect_test_runner(read_repo_files(directory))


def _norm_status(entry: Any) -> tuple[str, str]:
    """(path, status) from a changed-file entry: dict, (path, status) pair,
    or bare path (defaults to ``modified``)."""
    if isinstance(entry, dict):
        return str(entry.get("path") or ""), str(entry.get("status")
                                                   or "modified")
    if isinstance(entry, (tuple, list)) and len(entry) == 2:
        return str(entry[0]), str(entry[1])
    return str(entry), "modified"


def _manifest_dir(path: str) -> str:
    parent = str(Path(path).parent)
    return "." if parent == "." else parent


def install_steps(changed_files: list[Any],
                  repo_files: Optional[dict[str, str]] = None) -> list[dict[str, str]]:
    """Install steps for the manifests a branch added or modified.

    ``changed_files`` entries are paths (status defaults to ``modified``),
    ``(path, status)`` pairs, or ``{"path":..., "status":...}`` dicts; only
    ``added``/``modified`` statuses trigger an install. The JS package
    manager follows the lockfile present in the changed diff first, then the
    repo snapshot, defaulting to npm — the same precedence as runner
    detection, because both call :func:`select_package_manager` (#518).
    Steps are deduplicated per (dir, command) and emitted repo root first,
    then subdirectories lexicographically; within a directory js ->
    requirements -> pyproject -> go -> rust.
    """
    snapshot = dict(repo_files or {})
    diff_locks: dict[str, str] = {}
    for entry in changed_files or []:
        path, status = _norm_status(entry)
        if status not in ("added", "modified"):
            continue
        name = path.rsplit("/", 1)[-1]
        if name in _JS_LOCKFILES:
            diff_locks.setdefault(name, "")
    pm = select_package_manager({**diff_locks, **snapshot})

    steps: dict[tuple[str, str], dict[str, str]] = {}
    ranks: dict[tuple[str, str], int] = {}
    order: list[tuple[str, str]] = []
    for entry in changed_files or []:
        path, status = _norm_status(entry)
        if status not in ("added", "modified") or not path:
            continue
        name = path.rsplit("/", 1)[-1]
        directory = _manifest_dir(path)
        # (ecosystem, manifest, dir, command, within-dir rank): js ->
        # requirements -> pyproject -> go -> rust, per the install order
        step: Optional[tuple[str, str, str, str, int]] = None
        if name in ("package.json", "package-lock.json", "npm-shrinkwrap.json"):
            step = ("js", path, directory, f"{pm} install", 0)
        elif name in ("pnpm-lock.yaml", "pnpm-lock.yml"):
            step = ("js", path, directory, "pnpm install", 0)
        elif name == "yarn.lock":
            step = ("js", path, directory, "yarn install", 0)
        elif name.startswith("requirements") and name.endswith(".txt"):
            step = ("python", path, directory, f"pip install -r {name}", 1)
        elif name == "pyproject.toml":
            step = ("python", path, directory, "pip install -e .", 2)
        elif name == "go.mod":
            step = ("go", path, directory, "go mod download", 3)
        elif name == "Cargo.toml":
            step = ("rust", path, directory, "cargo fetch", 4)
        if step is None:
            continue
        key = (directory, step[3])
        if key not in steps:
            steps[key] = {"ecosystem": step[0], "manifest": step[1],
                          "dir": step[2], "command": step[3]}
            ranks[key] = step[4]
            order.append(key)
    return [steps[k] for k in sorted(
        order, key=lambda k: (k[0] != ".", k[0], ranks[k],
                              steps[k]["command"]))]


def setup_gate_environment(
        worktree: Path | str, changed_files: Optional[list[Any]] = None,
        execute: bool = False,
        run_cmd: Optional[Callable[[str, Path], int]] = None) -> dict[str, Any]:
    """The single gate environment setup step (#518).

    Detects the repo's test runner and derives the install steps for
    branch-added manifests from ONE package-manager choice, so detection and
    install agree by construction. With ``execute=True`` the install steps
    run (via ``run_cmd``, default a subprocess in the step's directory)
    before the gate command would; a failing install is recorded in
    ``install_failures`` and stops the setup — the gate would only fail for
    the same missing dependencies, and that failure is an environment gap
    (taxonomy mode ``dependency_install``), never a task failure.

    Returns ``{runner, command, detected, signals, install_steps,
    install_failures, commands_log}``.
    """
    worktree = Path(worktree)
    snapshot = read_repo_files(worktree)
    runner = detect_test_runner(snapshot)
    steps = install_steps(changed_files or [], snapshot)

    result: dict[str, Any] = {
        "runner": runner["runner"], "command": runner["command"],
        "detected": runner["detected"], "signals": runner["signals"],
        "install_steps": steps, "install_failures": [], "commands_log": [],
    }
    if not execute:
        result["commands_log"] = [{"phase": "install", "command": s["command"],
                                   "dir": s["dir"]} for s in steps]
        result["commands_log"].append({"phase": "gate",
                                       "command": runner["command"],
                                       "dir": "."})
        return result

    def _default_run(cmd: str, cwd: Path) -> int:
        import subprocess
        try:
            proc = subprocess.run(cmd, shell=True, cwd=str(cwd),
                                  capture_output=True, text=True, timeout=900)
            return proc.returncode
        except Exception:  # noqa: BLE001
            return 1

    runner_fn = run_cmd or _default_run
    for step in steps:
        cwd = worktree if step["dir"] == "." else worktree / step["dir"]
        result["commands_log"].append({"phase": "install",
                                       "command": step["command"],
                                       "dir": step["dir"]})
        rc = runner_fn(step["command"], cwd)
        if rc != 0:
            result["install_failures"].append(
                {"command": step["command"], "dir": step["dir"], "exit": rc})
            # a failed install stops the run before the gate command: the
            # gate would only fail for the same missing dependencies
            return result
    result["commands_log"].append({"phase": "gate",
                                   "command": runner["command"], "dir": "."})
    return result


# ---------------------------------------------------------------------------
# #530 — the frontend test runner in the executor and gate verification path
# ---------------------------------------------------------------------------

#: the frontend app lives in this repo-relative directory.
FRONTEND_DIR = "frontend"


def frontend_test_command(worktree: Path | str) -> str:
    """The command that runs the frontend suite, or '' when there is none.

    A repo with ``frontend/package.json`` gets ``<pm> run test`` when it
    declares a test script and ``<pm> exec vitest run`` when it only carries
    vitest as a dependency; ``<pm>`` follows the lockfile precedence shared
    with runner detection. Empty string when there is no frontend manifest,
    no test signal, or the package manager binary is not installed — the
    gate must not fail for a runner the environment never had (that would be
    an environment gap, not a task failure).
    """
    worktree = Path(worktree)
    fe = worktree / FRONTEND_DIR
    pkg_path = fe / "package.json"
    if not pkg_path.is_file():
        return ""
    try:
        pkg = _parse_package_json(pkg_path.read_text(encoding="utf-8",
                                                     errors="replace"))
    except OSError:
        return ""
    if not pkg:
        return ""
    snapshot = read_repo_files(fe)
    pm = select_package_manager(snapshot)
    scripts = pkg.get("scripts") or {}
    test_script = scripts.get("test")
    has_test = isinstance(test_script, str) and bool(test_script.strip())
    deps: dict[str, Any] = {}
    for section in ("dependencies", "devDependencies"):
        if isinstance(pkg.get(section), dict):
            deps.update(pkg[section])
    has_vitest = isinstance(deps.get("vitest"), str)
    if not has_test and not has_vitest:
        return ""
    if shutil.which(pm) is None:
        return ""
    if has_test:
        return f"cd {FRONTEND_DIR} && {pm} run test"
    return f"cd {FRONTEND_DIR} && {pm} exec vitest run"


def touches_frontend(changed_files: list[str]) -> bool:
    """True when any changed path lives under ``frontend/``."""
    return any(str(f).startswith(FRONTEND_DIR + "/") for f in changed_files or [])


def frontend_gate_commands(worktree: Path | str,
                           changed_files: list[str]) -> list[str]:
    """Gate commands the frontend diff requires (#530).

    Returns the frontend suite command when the task touched ``frontend/``
    and the repo has a runnable frontend test command; [] otherwise. The
    executor's verification and the gate both call this, so neither can
    silently skip the coverage the runner was added for.
    """
    if not touches_frontend(changed_files):
        return []
    cmd = frontend_test_command(worktree)
    return [cmd] if cmd else []
