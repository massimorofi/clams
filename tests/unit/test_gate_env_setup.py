"""#518: one gate environment setup step — detection and install agree.

The two halves (runner detection, dependency install) used to be separate
modules with separate package-manager choices; a pnpm runner detected with
an npm install failed the gate for environment reasons. The merged pipeline
in :mod:`clams.gate_env_setup` selects the package manager once, so the
detected runner and the install command can no longer disagree.
"""
from __future__ import annotations

from clams import gate_env_setup as ges


def _snapshot(tmp_path, **files):
    for name, content in files.items():
        (tmp_path / name).write_text(content)
    return ges.read_repo_files(tmp_path)


def test_gate_env_setup_pnpm_detection_and_install_agree(tmp_path):
    files = _snapshot(tmp_path, **{
        "pnpm-lock.yaml": "lockfileVersion: 9\n",
        "package.json": '{"scripts": {"test": "vitest run"}}'})
    det = ges.detect_test_runner(files)
    assert det["runner"] == "pnpm" and det["command"] == "pnpm test"
    assert det["detected"] and "pnpm-lock.yaml" in det["signals"]
    steps = ges.install_steps([{"path": "package.json", "status": "added"}],
                              files)
    # THE consistency property (#518): the install uses the SAME manager the
    # detection chose — no pnpm-detected/npm-installed split.
    assert [s["command"] for s in steps] == ["pnpm install"]


def test_gate_env_setup_pytest_detection(tmp_path):
    files = _snapshot(tmp_path, **{"pyproject.toml": "[tool.pytest.ini_options]\n"})
    det = ges.detect_test_runner(files)
    assert det["runner"] == "pytest" and det["command"] == "pytest -q"
    assert det["detected"]


def test_gate_env_setup_go_and_cargo_precedence(tmp_path):
    files = _snapshot(tmp_path, **{"go.mod": "module x\n",
                                   "Cargo.toml": "[package]\n"})
    assert ges.detect_test_runner(files)["runner"] == "go"


def test_gate_env_setup_fallback_is_undetected_env_gap(tmp_path):
    det = ges.detect_test_runner({})
    assert det["runner"] == "npm-fallback"
    assert det["command"] == ges.NPM_FALLBACK_COMMAND
    assert det["detected"] is False


def test_gate_env_setup_install_steps_order_dedupe_and_deletions(tmp_path):
    changed = [("package.json", "added"), ("package.json", "modified"),
               ("sub/pyproject.toml", "added"), ("go.mod", "deleted"),
               ("sub/requirements-dev.txt", "added")]
    steps = ges.install_steps(changed, {})
    keys = [(s["dir"], s["command"]) for s in steps]
    # deduped per (dir, command); deletions install nothing; root first,
    # then subdirs lexicographically; js before python within a dir
    assert keys == [(".", "npm install"),
                    ("sub", "pip install -r requirements-dev.txt"),
                    ("sub", "pip install -e .")]


def test_gate_env_setup_failed_install_stops_before_gate(tmp_path):
    _snapshot(tmp_path, **{"package.json": '{"scripts": {"test": "t"}}'})
    result = ges.setup_gate_environment(
        tmp_path, changed_files=[("package.json", "added")],
        execute=True, run_cmd=lambda cmd, cwd: 1)
    assert result["install_failures"], result
    phases = [e["phase"] for e in result["commands_log"]]
    assert "gate" not in phases  # gate command never reached


def test_gate_env_setup_success_logs_install_then_gate(tmp_path):
    _snapshot(tmp_path, **{"package.json": '{"scripts": {"test": "t"}}'})
    result = ges.setup_gate_environment(
        tmp_path, changed_files=[("package.json", "added")],
        execute=True, run_cmd=lambda cmd, cwd: 0)
    assert result["install_failures"] == []
    assert [e["phase"] for e in result["commands_log"]] == ["install", "gate"]
    assert result["commands_log"][1]["command"] == "npm test"
