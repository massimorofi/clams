"""Behavioral gate for the collapsible per-project workflow lists.

Renders the real ``frontend/src/components/Workflows.tsx`` (``WorkflowsView``)
with React 19 + react-query inside jsdom — via the Node harness in
``tests/fixtures/workflows_collapse/`` — and asserts the collapse contract:

  * every project's workflow list is visible on first render;
  * each project header exposes a collapse toggle (``aria-expanded`` /
    ``aria-controls`` bound to that project's list);
  * toggling one project hides only that project's workflow list;
  * the other projects stay visible, and re-expanding restores the list
    without touching the projects that remain collapsed.

The harness prints one JSON line ``{"checks": [{"name", "ok", "detail"}]}``
and exits non-zero if any check fails. Requires ``node`` (and npm to install
the harness dependencies on first run).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
HARNESS_DIR = REPO_ROOT / "tests" / "fixtures" / "workflows_collapse"
HARNESS = HARNESS_DIR / "harness.mjs"

EXPECTED_CHECKS = {
    "collaps_all_projects_rendered",
    "collaps_initial_lists_visible",
    "collaps_header_exposes_toggle",
    "collaps_toggled_project_list_hidden",
    "collaps_other_projects_remain_visible",
    "collaps_two_projects_collapsed_third_visible",
    "collaps_reexpand_restores_list",
}


def _ensure_harness_deps() -> None:
    if (HARNESS_DIR / "node_modules").is_dir():
        return
    if shutil.which("npm") is None:
        pytest.fail("npm is required to install the workflow collapse harness deps")
    proc = subprocess.run(
        ["npm", "install", "--prefix", str(HARNESS_DIR), "--no-audit", "--no-fund"],
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert proc.returncode == 0, f"npm install failed:\n{proc.stdout}\n{proc.stderr}"


@pytest.fixture(scope="module")
def collapse_checks() -> dict[str, dict]:
    if shutil.which("node") is None:
        pytest.fail("node is required to render the workflow screen for collapse tests")
    assert HARNESS.is_file(), f"missing harness: {HARNESS}"
    _ensure_harness_deps()
    env = dict(os.environ)
    build_dir = HARNESS_DIR / ".build"
    if build_dir.exists() and not os.access(build_dir, os.W_OK):
        # A prior run as a different user left an unwritable .build behind;
        # build in a private temp dir instead of failing on permissions.
        env["WORKFLOWS_COLLAPSE_BUILD_DIR"] = tempfile.mkdtemp(
            prefix="workflows_collapse_build_"
        )
    proc = subprocess.run(
        ["node", str(HARNESS)],
        capture_output=True,
        text=True,
        timeout=300,
        cwd=HARNESS_DIR,
        env=env,
    )
    assert proc.returncode == 0, (
        f"collapse harness exited {proc.returncode}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    report = json.loads(proc.stdout.strip().splitlines()[-1])
    checks = {c["name"]: c for c in report["checks"]}
    missing = EXPECTED_CHECKS - checks.keys()
    assert not missing, f"harness did not run checks: {sorted(missing)}"
    return checks


def _assert_ok(checks: dict[str, dict], name: str) -> None:
    entry = checks[name]
    assert entry["ok"], f"{name}: {entry['detail']}"


def test_workflow_screen_renders_collapsible_projects_visible_by_default(
    collapse_checks: dict[str, dict],
) -> None:
    """Each project group renders with its workflow list initially visible."""
    _assert_ok(collapse_checks, "collaps_all_projects_rendered")
    _assert_ok(collapse_checks, "collaps_initial_lists_visible")


def test_project_header_exposes_collapse_toggle(collapse_checks: dict[str, dict]) -> None:
    """Every project header button toggles exactly its own list."""
    _assert_ok(collapse_checks, "collaps_header_exposes_toggle")


def test_collapsing_one_project_hides_only_that_projects_workflow_list(
    collapse_checks: dict[str, dict],
) -> None:
    """Toggling a project removes its list and flips its header to collapsed."""
    _assert_ok(collapse_checks, "collaps_toggled_project_list_hidden")


def test_other_projects_remain_visible_when_one_is_collapsed(
    collapse_checks: dict[str, dict],
) -> None:
    """Collapsing one project never hides the workflow lists of the others."""
    _assert_ok(collapse_checks, "collaps_other_projects_remain_visible")
    _assert_ok(collapse_checks, "collaps_two_projects_collapsed_third_visible")


def test_reexpanding_a_collapsed_project_restores_its_list(
    collapse_checks: dict[str, dict],
) -> None:
    """The toggle is reversible and leaves other collapsed projects alone."""
    _assert_ok(collapse_checks, "collaps_reexpand_restores_list")
