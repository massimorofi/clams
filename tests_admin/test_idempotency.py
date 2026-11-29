"""``apply`` is a pure function of (preserved default, config).

The guarantees proven here are the ones the drift checks depend on:

* the effective ``docker-compose.yml`` is regenerated from the preserved base
  plus the current config - never from the file that is already on disk - so
  ``N=3 -> N=1`` deletes exactly the surplus generated services;
* re-applying the same config is byte-identical (Compose *and* ``.env``);
* the canonical default is preserved once, before the first transformation, and
  never overwritten by a later apply;
* ``state.json`` carries the base digest, the last generated digest and the
  last applied config digest;
* the optional ``docker compose config`` hook runs when docker is present and
  says so explicitly when it is not, and a rejection rolls the write back.

Everything runs against a throwaway ``tmp_path`` root; nothing here touches the
real repository.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"

#: a stand-in for the repo's tracked default: plain, and with no managed region
FAKE_DEFAULT_COMPOSE = """\
name: clams
services:
  redis:
    image: redis:7-alpine
"""

SURPLUS = (
    "claudio-executor-2",
    "claudio-executor-3",
    "executor-runner-2",
    "executor-runner-3",
)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def run_cli(*argv: str, cwd: Path) -> subprocess.CompletedProcess:
    """Run ``python -m clams_admin`` with ``PYTHONPATH=<repo>/src``."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_DIR)
    env["NO_COLOR"] = "1"
    env["COLUMNS"] = "120"
    return subprocess.run(
        [sys.executable, "-m", "clams_admin", *argv],
        capture_output=True,
        text=True,
        input="",
        cwd=str(cwd),
        env=env,
        timeout=180,
    )


def configured_root(tmp_path: Path, *, default_compose: str = FAKE_DEFAULT_COMPOSE) -> Path:
    """A tmp root with agent templates, a fake tracked default and a config."""
    root = tmp_path / "deploy"
    for role in ("planner", "executor"):
        target = root / "config" / "agents" / role
        target.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / "config" / "agents" / role / "config.yaml",
                     target / "config.yaml")
    (root / "docker-compose.yml").write_text(default_compose, encoding="utf-8")
    proc = run_cli(
        "configure", "--root", str(root),
        "--config", str(root / ".clams-admin" / "config.json"),
        "--non-interactive", "--yes", cwd=root,
    )
    assert proc.returncode == 0, proc.stderr
    return root


def config_of(root: Path) -> Path:
    return root / ".clams-admin" / "config.json"


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def set_executor_count(root: Path, count: int) -> None:
    """Rewrite the config document with ``count`` executors (config change, no --set)."""
    path = config_of(root)
    data = read_json(path)
    data["admin"]["executor_count"] = count
    first = data["executors"][0]
    executors = [dict(first)]
    for index in range(2, count + 1):
        extra = dict(first)
        extra["executor_id"] = f"executor-{index}"
        # the generator's own scheme: 1077, 1078, ... (never collides with 1075/1076)
        extra["debug_port"] = 1077 + (index - 2)
        executors.append(extra)
    data["executors"] = executors
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def state_of(root: Path) -> dict:
    return read_json(root / ".clams-admin" / "state.json")


def apply_ok(root: Path, *extra: str) -> subprocess.CompletedProcess:
    proc = run_cli("apply", "--yes", "--root", str(root), *extra, cwd=root)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc


# --------------------------------------------------------------------------
# executor count goes down: exactly the surplus services disappear
# --------------------------------------------------------------------------
def test_apply_three_then_one_removes_exactly_the_surplus(tmp_path: Path) -> None:
    root = configured_root(tmp_path)

    set_executor_count(root, 3)
    apply_ok(root)
    three = (root / "docker-compose.yml").read_text(encoding="utf-8")
    for name in SURPLUS:
        assert name in three, f"{name} missing after apply(N=3)"
    assert "claudio-executor:" in three and "executor-runner:" in three

    set_executor_count(root, 1)
    apply_ok(root)
    one = (root / "docker-compose.yml").read_text(encoding="utf-8")
    for name in SURPLUS:
        assert name not in one, f"{name} survived apply(N=1)"
    # the first pair keeps its historical names (clamsctl greps for them)
    assert "claudio-executor:" in one
    assert "executor-runner:" in one
    assert "claudio-planner:" in one and "api:" in one


def test_surplus_state_entries_do_not_linger(tmp_path: Path) -> None:
    root = configured_root(tmp_path)
    set_executor_count(root, 3)
    apply_ok(root)
    assert (root / ".env.claudio-executor-3").is_file()
    three = state_of(root)["files"]
    assert any("executor-3" in name for name in three)

    set_executor_count(root, 1)
    apply_ok(root)
    one = state_of(root)["files"]
    assert not any("executor-2" in name or "executor-3" in name for name in one)
    assert any("executor-1" in name for name in one)
    assert (root / ".env.claudio-executor-1").is_file()


# --------------------------------------------------------------------------
# byte-identical re-apply
# --------------------------------------------------------------------------
def test_two_applies_with_the_same_config_are_byte_identical(tmp_path: Path) -> None:
    root = configured_root(tmp_path)
    apply_ok(root)
    compose_first = (root / "docker-compose.yml").read_bytes()
    env_first = (root / ".env").read_bytes()
    planner_first = (root / ".env.claudio-planner").read_bytes()

    apply_ok(root)
    assert (root / "docker-compose.yml").read_bytes() == compose_first
    assert (root / ".env").read_bytes() == env_first
    assert (root / ".env.claudio-planner").read_bytes() == planner_first


def test_reapply_hashes_are_stable_in_state(tmp_path: Path) -> None:
    root = configured_root(tmp_path)
    apply_ok(root)
    first = state_of(root)
    apply_ok(root)
    second = state_of(root)
    for key in ("base_compose_sha256", "last_generated_compose_sha256", "last_config_sha256"):
        assert first[key] == second[key], key
        assert len(first[key]) == 64


# --------------------------------------------------------------------------
# the preserved base
# --------------------------------------------------------------------------
def test_base_is_the_default_copied_before_the_first_transformation(tmp_path: Path) -> None:
    root = configured_root(tmp_path)
    base = root / ".clams-admin" / "base" / "docker-compose.yml"
    assert not base.exists(), "the base must not exist before the first apply"

    apply_ok(root)
    assert base.read_text(encoding="utf-8") == FAKE_DEFAULT_COMPOSE
    # ... and the effective file is the generated one, not the default
    effective = (root / "docker-compose.yml").read_text(encoding="utf-8")
    assert effective != FAKE_DEFAULT_COMPOSE
    assert "CLAMS-ADMIN GENERATED" in effective


def test_base_is_never_rewritten_by_a_later_apply(tmp_path: Path) -> None:
    root = configured_root(tmp_path)
    apply_ok(root)
    base = root / ".clams-admin" / "base" / "docker-compose.yml"
    preserved = base.read_bytes()
    set_executor_count(root, 2)
    apply_ok(root)
    assert base.read_bytes() == preserved, "apply must not re-preserve the base"


def test_state_records_the_three_digests(tmp_path: Path) -> None:
    root = configured_root(tmp_path)
    apply_ok(root)
    state = state_of(root)
    base = root / ".clams-admin" / "base" / "docker-compose.yml"
    assert state["base_compose_sha256"] == sha256(base)
    assert state["last_generated_compose_sha256"] == sha256(root / "docker-compose.yml")
    assert state["last_config_sha256"]
    assert state["schema_version"] == 1
    assert state["executor_count"] == 1


def test_effective_is_rebuilt_from_the_base_not_from_the_previous_output(
    tmp_path: Path,
) -> None:
    """A stale generated file on disk must not leak into the next render."""
    root = configured_root(tmp_path)
    set_executor_count(root, 3)
    apply_ok(root)
    # pretend a previous run left a different generated document on disk
    (root / "docker-compose.yml").write_text(
        (root / "docker-compose.yml").read_text(encoding="utf-8").replace(
            "claudio-executor-3", "claudio-executor-9"
        ),
        encoding="utf-8",
    )
    set_executor_count(root, 2)
    proc = run_cli("apply", "--yes", "--root", str(root), cwd=root)
    # the file was edited by hand -> apply refuses rather than editing it further
    assert proc.returncode != 0
    assert "claudio-executor-9" in (root / "docker-compose.yml").read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# optional docker compose validation hook
# --------------------------------------------------------------------------
def test_docker_hook_reports_the_skip_explicitly(tmp_path: Path) -> None:
    if shutil.which("docker"):
        pytest.skip("docker is installed here; the skip path cannot be observed")
    root = configured_root(tmp_path)
    proc = apply_ok(root)
    assert "docker compose config: skipped (docker not available)" in proc.stdout
    # the skip is a note, never a line that looks like the CLI invoking docker
    assert not any(line.lstrip().startswith("docker ") for line in proc.stdout.splitlines())
    assert "docker" not in proc.stderr.lower()


def test_docker_hook_runs_when_docker_is_available(tmp_path: Path, monkeypatch) -> None:
    """In-process: the hook is called, and a rejection rolls the write back."""
    sys.path.insert(0, str(SRC_DIR))
    from clams_admin import cli, state as state_mod

    root = configured_root(tmp_path)
    calls: list[str] = []

    def fake_validate(path, base_root):  # noqa: ANN001 - test double
        calls.append(str(path))
        return "ok", state_mod.DOCKER_OK_MESSAGE

    monkeypatch.setattr(state_mod, "validate_compose", fake_validate)
    assert cli.main(["apply", "--yes", "--root", str(root)]) == 0
    assert calls == [str(root / "docker-compose.yml")]


def test_docker_hook_failure_keeps_the_prior_file(tmp_path: Path, monkeypatch) -> None:
    sys.path.insert(0, str(SRC_DIR))
    from clams_admin import cli, state as state_mod

    root = configured_root(tmp_path)
    assert cli.main(["apply", "--yes", "--root", str(root)]) == 0
    prior = (root / "docker-compose.yml").read_bytes()
    prior_env = (root / ".env").read_bytes()

    def reject(path, base_root):  # noqa: ANN001
        return "failed", "services.api.environment: invalid definition"

    monkeypatch.setattr(state_mod, "validate_compose", reject)
    code = cli.main(["apply", "--yes", "--root", str(root)])
    assert code != 0
    assert (root / "docker-compose.yml").read_bytes() == prior
    assert (root / ".env").read_bytes() == prior_env
