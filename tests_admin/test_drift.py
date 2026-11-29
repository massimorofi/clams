"""Drift: ``apply`` refuses to overwrite a Compose it did not write.

Two independent stops, both taken *before* a single byte is written, both
printing a unified diff and the recovery options:

* **effective drift** - ``docker-compose.yml`` was edited by hand after the last
  apply, so its digest no longer matches ``last_generated_compose_sha256``;
* **base mismatch** - the tracked default is no longer the default that was
  preserved at ``.clams-admin/base/docker-compose.yml`` (an upgrade, or the base
  copy itself was touched).

And the two ways out: ``--reset-to-default`` (confirmation required) restores
the preserved default, ``--rebase-base`` adopts what is on disk.

Everything runs against a throwaway ``tmp_path`` root with a fake tracked
default file inside it; nothing here touches the real repository.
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

FAKE_DEFAULT_COMPOSE = """\
name: clams
services:
  redis:
    image: redis:7-alpine
"""

#: what an "upgraded" canonical default looks like: plain, no managed region
UPGRADED_DEFAULT_COMPOSE = """\
name: clams
services:
  redis:
    image: redis:8-alpine
  postgres:
    image: postgres:17
"""

MANUAL_EDIT = "\n# hand written by an operator, must survive\n"


# --------------------------------------------------------------------------
# helpers (same shape as test_idempotency.py; kept local on purpose)
# --------------------------------------------------------------------------
def run_cli(*argv: str, cwd: Path) -> subprocess.CompletedProcess:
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


def configured_root(tmp_path: Path) -> Path:
    root = tmp_path / "deploy"
    for role in ("planner", "executor"):
        target = root / "config" / "agents" / role
        target.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / "config" / "agents" / role / "config.yaml",
                     target / "config.yaml")
    (root / "docker-compose.yml").write_text(FAKE_DEFAULT_COMPOSE, encoding="utf-8")
    proc = run_cli(
        "configure", "--root", str(root),
        "--config", str(root / ".clams-admin" / "config.json"),
        "--non-interactive", "--yes", cwd=root,
    )
    assert proc.returncode == 0, proc.stderr
    return root


def apply_ok(root: Path, *extra: str) -> subprocess.CompletedProcess:
    proc = run_cli("apply", "--yes", "--root", str(root), *extra, cwd=root)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc


def snapshot(root: Path) -> dict[str, str]:
    """path -> content hash: proves "left every file untouched" is provable."""
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def out(proc: subprocess.CompletedProcess) -> str:
    return proc.stdout + proc.stderr


def config_text(root: Path) -> str:
    return (root / ".clams-admin" / "config.json").read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# effective drift (hand edit of the generated file)
# --------------------------------------------------------------------------
def test_manual_edit_stops_apply_with_a_diff(tmp_path: Path) -> None:
    root = configured_root(tmp_path)
    apply_ok(root)
    compose = root / "docker-compose.yml"
    compose.write_text(compose.read_text(encoding="utf-8") + MANUAL_EDIT, encoding="utf-8")

    proc = run_cli("apply", "--yes", "--root", str(root), cwd=root)
    assert proc.returncode != 0, "apply must refuse to overwrite a hand-edited Compose"
    text = out(proc)
    assert "diff" in text.lower()
    assert "---" in text and "+++" in text, "expected a unified diff header"
    assert "operator, must survive" in text, "the diff must show the manual edit"


def test_manual_edit_survives_the_refused_apply(tmp_path: Path) -> None:
    root = configured_root(tmp_path)
    apply_ok(root)
    compose = root / "docker-compose.yml"
    compose.write_text(compose.read_text(encoding="utf-8") + MANUAL_EDIT, encoding="utf-8")
    before = snapshot(root)

    proc = run_cli("apply", "--yes", "--root", str(root), cwd=root)
    assert proc.returncode != 0
    assert MANUAL_EDIT in compose.read_text(encoding="utf-8")
    assert snapshot(root) == before, "a drift stop must leave every file untouched"


def test_drift_stop_names_both_recovery_actions(tmp_path: Path) -> None:
    root = configured_root(tmp_path)
    apply_ok(root)
    compose = root / "docker-compose.yml"
    compose.write_text(compose.read_text(encoding="utf-8") + MANUAL_EDIT, encoding="utf-8")

    proc = run_cli("apply", "--yes", "--root", str(root), cwd=root)
    text = out(proc)
    assert proc.returncode != 0
    assert "--reset-to-default" in text
    assert "--rebase-base" in text
    assert "recovery" in text.lower()


def test_untouched_file_after_a_drift_stop_can_be_applied_again(tmp_path: Path) -> None:
    """Reverting the edit unblocks apply; nothing else had to change."""
    root = configured_root(tmp_path)
    apply_ok(root)
    compose = root / "docker-compose.yml"
    good = compose.read_bytes()
    compose.write_bytes(good + MANUAL_EDIT.encode("utf-8"))
    assert run_cli("apply", "--yes", "--root", str(root), cwd=root).returncode != 0
    compose.write_bytes(good)
    assert run_cli("apply", "--yes", "--root", str(root), cwd=root).returncode == 0
    assert compose.read_bytes() == good


# --------------------------------------------------------------------------
# base mismatch (the tracked default changed after the base was preserved)
# --------------------------------------------------------------------------
def test_changed_default_stops_apply_with_base_mismatch(tmp_path: Path) -> None:
    root = configured_root(tmp_path)
    apply_ok(root)
    # the operator upgrades the tracked default; the preserved base is older
    (root / "docker-compose.yml").write_text(UPGRADED_DEFAULT_COMPOSE, encoding="utf-8")
    before = snapshot(root)

    proc = run_cli("apply", "--yes", "--root", str(root), cwd=root)
    assert proc.returncode != 0
    text = out(proc).lower()
    assert "base mismatch" in text
    assert "diff" in text
    assert (root / "docker-compose.yml").read_text(encoding="utf-8") == UPGRADED_DEFAULT_COMPOSE
    assert snapshot(root) == before, "a base-mismatch stop must leave every file untouched"


def test_tampered_preserved_base_stops_apply(tmp_path: Path) -> None:
    root = configured_root(tmp_path)
    apply_ok(root)
    base = root / ".clams-admin" / "base" / "docker-compose.yml"
    base.write_text(base.read_text(encoding="utf-8") + "# tampered\n", encoding="utf-8")
    before = snapshot(root)

    proc = run_cli("apply", "--yes", "--root", str(root), cwd=root)
    assert proc.returncode != 0
    assert "base mismatch" in out(proc).lower()
    assert snapshot(root) == before, "only the operator's own edit may have changed"


def test_first_apply_never_reports_drift(tmp_path: Path) -> None:
    """No state yet -> nothing to compare against, so apply just runs."""
    root = configured_root(tmp_path)
    assert not (root / ".clams-admin" / "state.json").exists()
    assert run_cli("apply", "--yes", "--root", str(root), cwd=root).returncode == 0


def test_drift_stop_with_set_overrides_writes_no_config_either(tmp_path: Path) -> None:
    """``--set`` is applied in memory; the drift stop must not persist it."""
    root = configured_root(tmp_path)
    apply_ok(root)
    compose = root / "docker-compose.yml"
    compose.write_text(compose.read_text(encoding="utf-8") + MANUAL_EDIT, encoding="utf-8")
    before = snapshot(root)

    proc = run_cli(
        "apply", "--yes", "--root", str(root), "--set", "clams.api_port=8211", cwd=root
    )
    assert proc.returncode != 0
    assert snapshot(root) == before
    assert "8211" not in config_text(root)


# --------------------------------------------------------------------------
# --reset-to-default
# --------------------------------------------------------------------------
def test_reset_to_default_requires_confirmation(tmp_path: Path) -> None:
    root = configured_root(tmp_path)
    apply_ok(root)
    compose = root / "docker-compose.yml"
    edited = compose.read_text(encoding="utf-8") + MANUAL_EDIT
    compose.write_text(edited, encoding="utf-8")

    proc = run_cli("apply", "--reset-to-default", "--root", str(root), cwd=root)
    assert proc.returncode == 3, out(proc)
    assert "confirm" in out(proc).lower()
    assert compose.read_text(encoding="utf-8") == edited, "unconfirmed reset writes nothing"


def test_reset_to_default_restores_the_default_compose_text(tmp_path: Path) -> None:
    root = configured_root(tmp_path)
    apply_ok(root)
    compose = root / "docker-compose.yml"
    compose.write_text(compose.read_text(encoding="utf-8") + MANUAL_EDIT, encoding="utf-8")

    proc = run_cli("apply", "--reset-to-default", "--yes", "--root", str(root), cwd=root)
    assert proc.returncode == 0, out(proc)
    assert compose.read_text(encoding="utf-8") == FAKE_DEFAULT_COMPOSE
    assert "reset to default" in proc.stdout.lower()


def test_reset_to_default_unblocks_the_next_apply(tmp_path: Path) -> None:
    root = configured_root(tmp_path)
    apply_ok(root)
    compose = root / "docker-compose.yml"
    compose.write_text(FAKE_DEFAULT_COMPOSE, encoding="utf-8")
    assert run_cli("apply", "--yes", "--root", str(root), cwd=root).returncode != 0
    assert run_cli(
        "apply", "--reset-to-default", "--yes", "--root", str(root), cwd=root
    ).returncode == 0
    assert run_cli("apply", "--yes", "--root", str(root), cwd=root).returncode == 0
    assert "CLAMS-ADMIN GENERATED" in compose.read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# --rebase-base
# --------------------------------------------------------------------------
def test_rebase_base_adopts_the_upgraded_default(tmp_path: Path) -> None:
    root = configured_root(tmp_path)
    apply_ok(root)
    (root / "docker-compose.yml").write_text(UPGRADED_DEFAULT_COMPOSE, encoding="utf-8")
    assert run_cli("apply", "--yes", "--root", str(root), cwd=root).returncode != 0

    proc = run_cli("apply", "--rebase-base", "--yes", "--root", str(root), cwd=root)
    assert proc.returncode == 0, out(proc)
    base = root / ".clams-admin" / "base" / "docker-compose.yml"
    assert base.read_text(encoding="utf-8") == UPGRADED_DEFAULT_COMPOSE

    assert run_cli("apply", "--yes", "--root", str(root), cwd=root).returncode == 0
    assert base.read_text(encoding="utf-8") == UPGRADED_DEFAULT_COMPOSE, "base stays put"


def test_rebase_base_requires_confirmation_too(tmp_path: Path) -> None:
    root = configured_root(tmp_path)
    apply_ok(root)
    proc = run_cli("apply", "--rebase-base", "--root", str(root), cwd=root)
    assert proc.returncode == 3, out(proc)


def test_reset_and_rebase_are_mutually_exclusive(tmp_path: Path) -> None:
    root = configured_root(tmp_path)
    apply_ok(root)
    proc = run_cli(
        "apply", "--reset-to-default", "--rebase-base", "--yes", "--root", str(root), cwd=root
    )
    assert proc.returncode != 0
    assert "mutually exclusive" in out(proc)
