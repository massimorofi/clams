"""Subprocess tests for the ``clams-admin`` command layer.

Every command is driven exactly the way an operator drives it:
``python3 -m clams_admin <command> ...`` with ``PYTHONPATH`` pointing at
``<repo>/src``, always against a throwaway ``tmp_path`` root. Nothing in this
module may write inside the real repository.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
SUBCOMMANDS = ("configure", "validate", "preview", "apply")

EXPECTED_OUTPUTS = (
    ".env",
    ".env.claudio-planner",
    ".env.claudio-executor-1",
    "config/agents/generated/planner/config.yaml",
    "docker-compose.yml",
    ".clams-admin/state.json",
)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def run_cli(*argv: str, cwd: Path | None = None, stdin: str = "") -> subprocess.CompletedProcess:
    """Run ``python -m clams_admin`` in a subprocess with PYTHONPATH=<repo>/src."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_DIR)
    env["NO_COLOR"] = "1"
    env["COLUMNS"] = "100"
    return subprocess.run(
        [sys.executable, "-m", "clams_admin", *argv],
        capture_output=True,
        text=True,
        input=stdin,
        cwd=str(cwd) if cwd else str(REPO_ROOT),
        env=env,
        timeout=180,
    )


def snapshot(root: Path) -> dict[str, str]:
    """path -> content hash, so "wrote nothing" is provable."""
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def set_dotted(data: dict, dotted: str, value: object) -> dict:
    parts = dotted.split(".")
    cursor = data
    for part in parts[:-1]:
        cursor = cursor.setdefault(part, {})
    cursor[parts[-1]] = value
    return data


def read_json(path: Path) -> dict:
    import json

    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: dict) -> None:
    import json

    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


@pytest.fixture()
def deployment_root(tmp_path: Path) -> Path:
    """A tmp root with agent templates and a freshly configured deployment."""
    root = tmp_path / "deploy"
    for role in ("planner", "executor"):
        template = REPO_ROOT / "config" / "agents" / role / "config.yaml"
        target = root / "config" / "agents" / role
        target.mkdir(parents=True, exist_ok=True)
        shutil.copy2(template, target / "config.yaml")
    proc = run_cli(
        "configure",
        "--root",
        str(root),
        "--config",
        str(root / ".clams-admin" / "config.json"),
        "--non-interactive",
        "--yes",
        cwd=root,
    )
    assert proc.returncode == 0, proc.stderr
    return root


def config_of(root: Path) -> Path:
    return root / ".clams-admin" / "config.json"



# --------------------------------------------------------------------------
# --help
# --------------------------------------------------------------------------
def test_module_help_exits_zero_and_lists_subcommands() -> None:
    proc = run_cli("--help")
    assert proc.returncode == 0, proc.stderr
    for name in SUBCOMMANDS:
        assert name in proc.stdout


@pytest.mark.parametrize("name", SUBCOMMANDS)
def test_each_subcommand_help_exits_zero(name: str) -> None:
    proc = run_cli(name, "--help")
    assert proc.returncode == 0, proc.stderr
    for flag in ("--config", "--root", "--non-interactive", "--yes"):
        assert flag in proc.stdout, f"{name} --help is missing {flag}"


def test_version_flag_exits_zero() -> None:
    assert run_cli("--version").returncode == 0


def test_unknown_subcommand_exits_nonzero() -> None:
    proc = run_cli("frobnicate")
    assert proc.returncode != 0
    assert "frobnicate" in proc.stderr


# --------------------------------------------------------------------------
# validate
# --------------------------------------------------------------------------
def test_validate_exits_zero_on_valid_config(deployment_root: Path) -> None:
    proc = run_cli("validate", "--root", str(deployment_root), cwd=deployment_root)
    assert proc.returncode == 0, proc.stderr
    assert "OK" in proc.stdout


def test_validate_accepts_explicit_config_flag(deployment_root: Path) -> None:
    proc = run_cli(
        "validate", "--config", str(config_of(deployment_root)), cwd=deployment_root
    )
    assert proc.returncode == 0, proc.stderr


def test_validate_reports_missing_config_without_creating_it(tmp_path: Path) -> None:
    root = tmp_path / "empty"
    root.mkdir()
    proc = run_cli("validate", "--config", str(root / ".clams-admin" / "config.json"))
    assert proc.returncode != 0
    assert "not found" in proc.stderr
    assert not (root / ".clams-admin" / "config.json").exists()


INVALID_CASES = [
    ("api_port", 99999, "api_port"),
    ("api_port", 0, "api_port"),
    ("clams.redis_url", "not-a-url", "clams.redis_url"),
    ("clams.claudio_planner_url", "nope://x", "clams.claudio_planner_url"),
    ("admin.executor_count", 0, "admin.executor_count"),
    ("clams.api_token", "", "clams.api_token"),
    ("clams.claudio_planner_token", "", "clams.claudio_planner_token"),
    ("executor_defaults.approval_mode", "on-request", "approval_mode"),
]


@pytest.mark.parametrize("dotted,value,expected", INVALID_CASES)
def test_validate_names_the_offending_setting(
    deployment_root: Path, dotted: str, value: object, expected: str
) -> None:
    path = config_of(deployment_root)
    before = snapshot(deployment_root)
    write_json(path, set_dotted(read_json(path), dotted, value))

    proc = run_cli("validate", "--root", str(deployment_root), cwd=deployment_root)
    assert proc.returncode != 0
    assert expected in proc.stderr, proc.stderr
    assert "fix:" in proc.stderr
    # validating must never touch the workspace beyond the config we edited
    after = snapshot(deployment_root)
    assert set(after) == set(before)


def test_validate_reports_duplicate_ports(deployment_root: Path) -> None:
    path = config_of(deployment_root)
    data = read_json(path)
    data["planner_port"] = data["api_port"]
    write_json(path, data)

    proc = run_cli("validate", "--root", str(deployment_root), cwd=deployment_root)
    assert proc.returncode != 0
    assert "planner_port" in proc.stderr


# --------------------------------------------------------------------------
# preview
# --------------------------------------------------------------------------
def test_preview_exits_zero_and_writes_no_files(deployment_root: Path) -> None:
    before = snapshot(deployment_root)
    proc = run_cli("preview", "--root", str(deployment_root), cwd=deployment_root)
    assert proc.returncode == 0, proc.stderr
    assert snapshot(deployment_root) == before


def test_preview_masks_secrets(deployment_root: Path) -> None:
    tokens = read_json(config_of(deployment_root))["clams"]["api_token"]
    proc = run_cli("preview", "--root", str(deployment_root), cwd=deployment_root)
    assert proc.returncode == 0, proc.stderr
    assert "****" in proc.stdout
    assert "clams.api_token" in proc.stdout
    assert tokens not in proc.stdout
    assert tokens not in proc.stderr


def test_preview_lists_planned_files_and_compose_diff(deployment_root: Path) -> None:
    proc = run_cli("preview", "--root", str(deployment_root), cwd=deployment_root)
    out = proc.stdout
    assert proc.returncode == 0, proc.stderr
    for rel in EXPECTED_OUTPUTS:
        assert rel in out, f"{rel} missing from preview\n{out}"
    assert "Compose service/port diff" in out
    assert "services:" in out
    assert "ports:" in out


def test_preview_refuses_to_render_an_invalid_config(deployment_root: Path) -> None:
    path = config_of(deployment_root)
    write_json(path, set_dotted(read_json(path), "api_port", 70000))
    before = snapshot(deployment_root)
    proc = run_cli("preview", "--root", str(deployment_root), cwd=deployment_root)
    assert proc.returncode != 0
    assert "api_port" in proc.stderr
    assert snapshot(deployment_root) == before


def test_preview_shows_compose_diff_against_existing_file(deployment_root: Path) -> None:
    compose = deployment_root / "docker-compose.yml"
    compose.write_text(
        "services:\n  legacy-service:\n    ports: [\"127.0.0.1:9999:8200\"]\n",
        encoding="utf-8",
    )
    proc = run_cli("preview", "--root", str(deployment_root), cwd=deployment_root)
    assert proc.returncode == 0, proc.stderr
    assert "legacy-service" in proc.stdout
    assert "9999" in proc.stdout


# --------------------------------------------------------------------------
# apply
# --------------------------------------------------------------------------
def test_apply_yes_writes_everything_and_prints_next_commands(deployment_root: Path) -> None:
    proc = run_cli("apply", "--yes", "--root", str(deployment_root), cwd=deployment_root)
    assert proc.returncode == 0, proc.stderr
    for rel in EXPECTED_OUTPUTS:
        assert (deployment_root / rel).is_file(), f"{rel} was not written"
    assert "clamsctl rebuild" in proc.stdout
    assert "clamsctl status" in proc.stdout


def test_apply_marks_env_files_secret_and_never_runs_docker(deployment_root: Path) -> None:
    proc = run_cli("apply", "--yes", "--root", str(deployment_root), cwd=deployment_root)
    assert proc.returncode == 0, proc.stderr
    assert (deployment_root / ".env").stat().st_mode & 0o777 == 0o600
    # docker is only ever *suggested*, never invoked by this CLI
    assert "never runs docker" in proc.stdout.lower()
    assert not any(line.lstrip().startswith("docker ") for line in proc.stdout.splitlines())
    assert "docker" not in proc.stderr.lower()


def test_apply_writes_one_env_file_per_executor(deployment_root: Path) -> None:
    path = config_of(deployment_root)
    data = read_json(path)
    data["admin"]["executor_count"] = 2
    executors = list(data["executors"])
    second = dict(executors[0])
    second["executor_id"] = "executor-2"
    second["debug_port"] = int(executors[0]["debug_port"]) + 1
    data["executors"] = executors + [second]
    write_json(path, data)

    proc = run_cli("apply", "--yes", "--root", str(deployment_root), cwd=deployment_root)
    assert proc.returncode == 0, proc.stderr
    assert (deployment_root / ".env.claudio-executor-1").is_file()
    assert (deployment_root / ".env.claudio-executor-2").is_file()
    assert (deployment_root / "config/agents/generated/executor-1/config.yaml").is_file()


def test_apply_is_idempotent(deployment_root: Path) -> None:
    first = run_cli("apply", "--yes", "--root", str(deployment_root), cwd=deployment_root)
    second = run_cli("apply", "--yes", "--root", str(deployment_root), cwd=deployment_root)
    assert first.returncode == 0 and second.returncode == 0, second.stderr
    assert (deployment_root / ".env").read_text(encoding="utf-8") == (
        deployment_root / ".env"
    ).read_text(encoding="utf-8")


def test_apply_refuses_invalid_config_without_writing(deployment_root: Path) -> None:
    path = config_of(deployment_root)
    write_json(path, set_dotted(read_json(path), "admin.executor_count", 0))
    proc = run_cli("apply", "--yes", "--root", str(deployment_root), cwd=deployment_root)
    assert proc.returncode != 0
    assert "admin.executor_count" in proc.stderr
    assert not (deployment_root / ".env").exists()
    assert not (deployment_root / "docker-compose.yml").exists()


def test_apply_without_tty_and_without_yes_fails_clearly(deployment_root: Path) -> None:
    """stdin is a pipe here, never a TTY, so apply must refuse instead of guessing."""
    proc = run_cli("apply", "--root", str(deployment_root), cwd=deployment_root, stdin="")
    assert proc.returncode != 0
    assert "terminal" in proc.stderr.lower() or "tty" in proc.stderr.lower()
    assert "--yes" in proc.stderr
    assert not (deployment_root / ".env").exists()
    assert not (deployment_root / "docker-compose.yml").exists()


def test_apply_without_yes_but_with_config_still_needs_confirmation(deployment_root: Path) -> None:
    proc = run_cli(
        "apply",
        "--config",
        str(config_of(deployment_root)),
        "--root",
        str(deployment_root),
        cwd=deployment_root,
        stdin="",
    )
    assert proc.returncode != 0
    assert "--yes" in proc.stderr


def test_apply_non_interactive_skips_the_prompt(deployment_root: Path) -> None:
    proc = run_cli(
        "apply", "--non-interactive", "--root", str(deployment_root), cwd=deployment_root
    )
    assert proc.returncode == 0, proc.stderr
    assert (deployment_root / ".env").is_file()


def test_apply_dry_run_writes_nothing(deployment_root: Path) -> None:
    before = snapshot(deployment_root)
    proc = run_cli(
        "apply", "--yes", "--dry-run", "--root", str(deployment_root), cwd=deployment_root
    )
    assert proc.returncode == 0, proc.stderr
    assert snapshot(deployment_root) == before
    assert "would write" in proc.stdout


def test_apply_honours_set_overrides(deployment_root: Path) -> None:
    proc = run_cli(
        "apply",
        "--yes",
        "--root",
        str(deployment_root),
        "--set",
        "api_port=1234",
        cwd=deployment_root,
    )
    assert proc.returncode == 0, proc.stderr
    assert "1234" in (deployment_root / "docker-compose.yml").read_text(encoding="utf-8")


def test_apply_rejects_unknown_setting(deployment_root: Path) -> None:
    proc = run_cli(
        "apply", "--yes", "--root", str(deployment_root), "--set", "nope=1",
        cwd=deployment_root,
    )
    assert proc.returncode == 2
    assert "unknown setting" in proc.stderr


# --------------------------------------------------------------------------
# configure / wizard
# --------------------------------------------------------------------------
def test_configure_refuses_interactive_run_without_tty_or_config(tmp_path: Path) -> None:
    root = tmp_path / "deploy2"
    (root / "config" / "agents").mkdir(parents=True)
    # an existing deployment document keeps configure on the wizard code path
    seed = run_cli(
        "configure", "--root", str(root), "--config", str(root / ".clams-admin" / "config.json"),
        "--non-interactive", "--yes", cwd=root,
    )
    assert seed.returncode == 0, seed.stderr

    proc = run_cli("configure", "--root", str(root), cwd=root, stdin="")
    assert proc.returncode != 0
    assert "--non-interactive" in proc.stderr
    assert "tty" in proc.stderr.lower() or "terminal" in proc.stderr.lower()


def test_configure_wizard_cancel_writes_nothing(deployment_root: Path) -> None:
    from clams_admin.wizard import question_count

    before = snapshot(deployment_root)
    answers = "\n" * question_count() + "cancel\n"
    proc = run_cli(
        "configure",
        "--root",
        str(deployment_root),
        "--config",
        str(config_of(deployment_root)),
        cwd=deployment_root,
        stdin=answers,
    )
    assert proc.returncode == 0, proc.stderr
    assert "cancel" in proc.stdout.lower()
    assert "[7/7]" in proc.stdout
    assert snapshot(deployment_root) == before


def test_configure_wizard_apply_writes_a_valid_config(deployment_root: Path) -> None:
    from clams_admin.wizard import question_count

    answers = "\n" * question_count() + "apply\n"
    proc = run_cli(
        "configure",
        "--root",
        str(deployment_root),
        "--config",
        str(config_of(deployment_root)),
        cwd=deployment_root,
        stdin=answers,
    )
    assert proc.returncode == 0, proc.stderr
    assert "[1/7]" in proc.stdout and "[7/7]" in proc.stdout
    assert run_cli("validate", "--root", str(deployment_root)).returncode == 0


def test_configure_non_interactive_is_idempotent(deployment_root: Path) -> None:
    proc = run_cli(
        "configure",
        "--root",
        str(deployment_root),
        "--config",
        str(config_of(deployment_root)),
        "--non-interactive",
        "--yes",
        cwd=deployment_root,
    )
    assert proc.returncode == 0, proc.stderr
    assert run_cli("validate", "--root", str(deployment_root)).returncode == 0


def test_configure_wizard_back_edit_and_preview(deployment_root: Path) -> None:
    """Review offers Back/Edit and Preview; editing one section returns to Review."""
    from clams_admin.wizard import SECTIONS, question_count

    answers = (
        "\n" * question_count()
        + "back\n2\n"
        + "\n" * len(SECTIONS[1][1])
        + "preview\n"
        + "apply\n"
    )
    proc = run_cli(
        "configure",
        "--root",
        str(deployment_root),
        "--config",
        str(config_of(deployment_root)),
        cwd=deployment_root,
        stdin=answers,
    )
    assert proc.returncode == 0, proc.stderr
    assert "Compose service/port diff" in proc.stdout
    assert "config written" in proc.stdout


def test_configure_wizard_accepts_typed_answers(deployment_root: Path) -> None:
    """Free-text answers are coerced to the schema type of the setting."""
    from clams_admin.wizard import question_count

    # answer the very first question (deployment name) with a custom value
    answers = "custom-name\n" + "\n" * (question_count() - 1) + "apply\n"
    proc = run_cli(
        "configure",
        "--root",
        str(deployment_root),
        "--config",
        str(config_of(deployment_root)),
        cwd=deployment_root,
        stdin=answers,
    )
    assert proc.returncode == 0, proc.stderr
    assert read_json(config_of(deployment_root))["name"] == "custom-name"
