"""End-to-end tests for ``clams-admin`` driven as a **real subprocess**.

Every test here shells out to ``python -m clams_admin`` (``sys.executable``,
``PYTHONPATH=<repo>/src``) against a throwaway deployment root under
``tmp_path`` and passes ``--root`` explicitly, so nothing in the repository
worktree -- above all the tracked ``docker-compose.yml`` -- is touched.

The acceptance list these tests walk:

* a default run yields exactly one UI and exactly one Executor pair;
* a 3-executor config yields exactly three runner/agent pairs with unique
  host ports, distinct env/config files and correctly paired internal URLs;
* the UI stays singular and lists Planner plus every Executor, Planner default;
* tokens match across ``.env`` and the generated agent configs;
* invalid URLs, missing tokens, duplicate ports and invalid executor counts
  are rejected *before* any write;
* re-apply is idempotent;
* a manual Compose edit (and base drift) is refused;
* no secret literal appears in the generated ``docker-compose.yml`` or in
  ``preview`` / ``validate`` stdout.

Stdlib + PyYAML only; no ``clams_admin`` import, so the CLI surface is
exercised exactly as an operator would use it.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
TEMPLATE_PLANNER = REPO_ROOT / "config" / "agents" / "planner" / "config.yaml"
TEMPLATE_EXECUTOR = REPO_ROOT / "config" / "agents" / "executor" / "config.yaml"

# Distinctive literals: if one of these ever reaches stdout or the Compose
# file, the assertion failure names it unambiguously.
PLANNER_TOKEN = "e2e-planner-secret-9f3a1c"
EXECUTOR_TOKEN = "e2e-executor-secret-4b7d22"
API_TOKEN = "e2e-api-secret-77c0de"
ALL_SECRETS = (PLANNER_TOKEN, EXECUTOR_TOKEN, API_TOKEN)

#: Files ``apply`` is expected to produce for ``executor_count`` executors.
GENERATED = (
    ".env",
    ".env.claudio-planner",
    "docker-compose.yml",
    "config/agents/generated/planner/config.yaml",
)


# --------------------------------------------------------------------------
# subprocess plumbing
# --------------------------------------------------------------------------
def run_cli(*args: str, cwd: Path, stdin: str = "") -> subprocess.CompletedProcess:
    """Run ``python -m clams_admin <args>`` with ``PYTHONPATH`` pointed at src/."""
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(SRC_ROOT) + (os.pathsep + existing if existing else "")
    env.pop("CLAMS_ADMIN_ROOT", None)
    return subprocess.run(
        [sys.executable, "-m", "clams_admin", *args],
        cwd=str(cwd),
        env=env,
        input=stdin,
        capture_output=True,
        text=True,
    )


def deployment_document(executor_count: int = 1) -> dict:
    """A valid deployment document mirroring the tracked compose topology."""
    ports = [1073] + [1077 + i for i in range(max(0, executor_count - 1))]
    return {
        "schema_version": 1,
        "name": "clams",
        "api_port": 1075,
        "planner_port": 1072,
        "clams": {
            "redis_url": "redis://redis:6379/0",
            "api_host": "0.0.0.0",
            "api_port": 8200,
            "claudio_planner_url": "http://claudio-planner:8100",
            "claudio_executor_url": "http://claudio-executor:8100",
            "github_api_base": "https://api.github.com",
            "github_graphql_base": "https://api.github.com/graphql",
            "role": "planner",
            "api_token": API_TOKEN,
            "claudio_planner_token": PLANNER_TOKEN,
            "claudio_executor_token": EXECUTOR_TOKEN,
        },
        "planner": {
            "role": "planner",
            "approval_mode": "off",
            "auth_token": PLANNER_TOKEN,
        },
        "executor_defaults": {
            "approval_mode": "off",
            "executor_capacity": 1,
            "agent": {"role": "executor", "auth_token": EXECUTOR_TOKEN},
        },
        "executors": [
            {
                "executor_id": f"executor-{i}",
                "debug_port": ports[i - 1],
                "capacity": 1,
                "agent": {"role": "executor", "auth_token": EXECUTOR_TOKEN},
            }
            for i in range(1, executor_count + 1)
        ],
        "ui": {"port": 1076, "container_port": 8080, "image": "claudio/web:latest"},
        "admin": {
            "schema_version": 1,
            "name": "clams",
            "executor_count": executor_count,
            "env_file": ".env",
            "planner_env_file": ".env.claudio-planner",
            "executor_env_file": ".env.claudio-executor",
        },
    }


# --------------------------------------------------------------------------
# fixtures and small helpers
# --------------------------------------------------------------------------
@pytest.fixture
def deploy_root(tmp_path: Path) -> Path:
    """A deployment root with the tracked agent templates and a valid config."""
    (tmp_path / ".clams-admin").mkdir(parents=True)
    for role in ("planner", "executor"):
        dst = tmp_path / "config" / "agents" / role
        dst.mkdir(parents=True)
        src = TEMPLATE_PLANNER if role == "planner" else TEMPLATE_EXECUTOR
        (dst / "config.yaml").write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    write_config(tmp_path, deployment_document())
    return tmp_path


def write_config(root: Path, document: dict) -> Path:
    path = root / ".clams-admin" / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    return path


def read_config(root: Path) -> dict:
    return json.loads((root / ".clams-admin" / "config.json").read_text(encoding="utf-8"))


def apply_ok(root: Path, *extra: str) -> subprocess.CompletedProcess:
    proc = run_cli("apply", "--yes", *extra, "--root", str(root), cwd=root)
    assert proc.returncode == 0, f"apply failed: {proc.stdout}\n{proc.stderr}"
    return proc


def compose(root: Path) -> dict:
    return yaml.safe_load((root / "docker-compose.yml").read_text(encoding="utf-8"))


def services(root: Path) -> dict:
    return compose(root)["services"]


def env_map(path: Path) -> dict[str, str]:
    """Parse a generated ``KEY=value`` env file (comments ignored)."""
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        out[key.strip()] = value.strip()
    return out


def digests(root: Path, names: list[str]) -> dict[str, str]:
    return {
        name: hashlib.sha256((root / name).read_bytes()).hexdigest()
        for name in names
    }


def agent_service(index: int) -> str:
    return "claudio-executor" if index == 1 else f"claudio-executor-{index}"


def executor_env_file(index: int) -> str:
    # Mirrors render_env.executor_env_name: instance 1 keeps the unsuffixed
    # name that compose_gen's env_file_for references.
    return ".env.claudio-executor" if index <= 1 else f".env.claudio-executor-{index}"


def runner_service(index: int) -> str:
    return "executor-runner" if index == 1 else f"executor-runner-{index}"


def generated_files(root: Path, executor_count: int) -> list[str]:
    names = [
        ".env",
        ".env.claudio-planner",
        "docker-compose.yml",
        "config/agents/generated/planner/config.yaml",
    ]
    for i in range(1, executor_count + 1):
        names.append(executor_env_file(i))
        names.append(f"config/agents/generated/executor-{i}/config.yaml")
    return names


# --------------------------------------------------------------------------
# default run: one UI, exactly one Executor pair
# --------------------------------------------------------------------------
def test_default_run_writes_the_expected_file_set(deploy_root: Path) -> None:
    proc = apply_ok(deploy_root)
    for name in generated_files(deploy_root, 1):
        assert (deploy_root / name).is_file(), f"{name} was not written"
    assert (deploy_root / ".clams-admin" / "state.json").is_file()
    assert "wrote" in proc.stdout.lower()
    # apply never brings the stack up; it only prints the clamsctl commands.
    assert "clamsctl" in proc.stdout
    assert not any(line.strip().startswith("docker ") for line in proc.stdout.splitlines())


def test_default_run_yields_exactly_one_ui_and_one_executor_pair(deploy_root: Path) -> None:
    apply_ok(deploy_root)
    svcs = services(deploy_root)
    assert list(svcs).count("claudio-ui") == 1
    assert "claudio-executor" in svcs and "executor-runner" in svcs
    # no second pair is invented for a single-executor deployment
    assert not [name for name in svcs if name.startswith("claudio-executor-")]
    assert not [name for name in svcs if name.startswith("executor-runner-")]
    # ... and the runner talks to that one agent only
    assert (
        svcs["executor-runner"]["environment"]["CLAMS_CLAUDIO_EXECUTOR_URL"]
        == "http://claudio-executor:8100"
    )


# --------------------------------------------------------------------------
# three executors: three pairs, unique ports, distinct files, paired URLs
# --------------------------------------------------------------------------
@pytest.fixture
def three_executor_root(tmp_path: Path) -> Path:
    (tmp_path / ".clams-admin").mkdir(parents=True)
    for role in ("planner", "executor"):
        dst = tmp_path / "config" / "agents" / role
        dst.mkdir(parents=True)
        src = TEMPLATE_PLANNER if role == "planner" else TEMPLATE_EXECUTOR
        (dst / "config.yaml").write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    write_config(tmp_path, deployment_document(3))
    return tmp_path


def test_three_executors_yield_three_runner_agent_pairs(three_executor_root: Path) -> None:
    apply_ok(three_executor_root)
    svcs = services(three_executor_root)
    for index in (1, 2, 3):
        assert agent_service(index) in svcs, f"{agent_service(index)} missing"
        assert runner_service(index) in svcs, f"{runner_service(index)} missing"
    assert len(svcs) == 11  # redis, planner agent+runner pair x3, ui, planner, api


def test_three_executors_publish_unique_host_ports(three_executor_root: Path) -> None:
    apply_ok(three_executor_root)
    published: list[str] = []
    for name, svc in services(three_executor_root).items():
        for mapping in svc.get("ports") or []:
            published.append(f"{name}={mapping}")
    host_ports = [entry.split(":")[-2] for entry in published]
    assert len(host_ports) == 6, published
    assert len(set(host_ports)) == len(host_ports), f"duplicate host port: {published}"
    # the documented scheme: planner 1072, executor 1 1073, executors 2..N 1077+
    assert sorted(int(p) for p in host_ports) == [1072, 1073, 1075, 1076, 1077, 1078]


def test_three_executors_get_distinct_env_and_config_files(three_executor_root: Path) -> None:
    apply_ok(three_executor_root)
    env_texts, config_texts = {}, {}
    for index in (1, 2, 3):
        env_path = three_executor_root / executor_env_file(index)
        cfg_path = (
            three_executor_root / "config" / "agents" / "generated" / f"executor-{index}" / "config.yaml"
        )
        assert env_path.is_file(), f"{env_path} missing"
        assert cfg_path.is_file(), f"{cfg_path} missing"
        env_texts[env_path.name] = env_path.read_text(encoding="utf-8")
        config_texts[cfg_path.parent.name] = cfg_path.read_text(encoding="utf-8")
    assert len(set(env_texts.values())) == 3, "executor env files are not distinct"
    assert len(set(config_texts.values())) == 3, "executor configs are not distinct"
    # every runner mounts its own env file, and every agent its own config dir
    svcs = services(three_executor_root)
    runner_env_files = []
    config_mounts = []
    for index in (1, 2, 3):
        listed = svcs[runner_service(index)]["env_file"]
        assert isinstance(listed, list) and len(listed) == 2, listed
        runner_env_files.append(listed[1])
        mounts = [v for v in svcs[agent_service(index)]["volumes"] if "claudio-backend/config" in v]
        assert len(mounts) == 1, mounts
        if index >= 2:
            assert f"generated/executor-{index}" in mounts[0], mounts
        config_mounts.append(mounts[0])
    assert len(set(runner_env_files)) == 3, runner_env_files
    # instance 1 keeps the tracked config dir, 2..N get their own generated one
    assert len(set(config_mounts)) == 3, config_mounts


def test_each_runner_points_at_exactly_its_own_agent(three_executor_root: Path) -> None:
    apply_ok(three_executor_root)
    svcs = services(three_executor_root)
    for index in (1, 2, 3):
        env = svcs[runner_service(index)]["environment"]
        assert env["CLAMS_CLAUDIO_EXECUTOR_URL"] == f"http://{agent_service(index)}:8100"
        assert env["CLAMS_EXECUTOR_ID"] == f"executor-{index}"
    # no runner reaches another agent
    urls = [
        services(three_executor_root)[runner_service(i)]["environment"]["CLAMS_CLAUDIO_EXECUTOR_URL"]
        for i in (1, 2, 3)
    ]
    assert len(set(urls)) == 3, urls


# --------------------------------------------------------------------------
# the single UI and its backend registry
# --------------------------------------------------------------------------
def test_ui_stays_singular_and_lists_planner_plus_every_executor(
    three_executor_root: Path,
) -> None:
    apply_ok(three_executor_root)
    svcs = services(three_executor_root)
    ui_names = [name for name in svcs if name.startswith("claudio-ui")]
    assert ui_names == ["claudio-ui"], f"expected exactly one UI, got {ui_names}"

    ui = svcs["claudio-ui"]
    env = ui["environment"]
    assert env["CLAMS_UI_BACKEND_IDS"] == "planner,executor-1,executor-2,executor-3"
    assert env["CLAMS_UI_BACKEND_LABELS"] == "Planner,Executor 1,Executor 2,Executor 3"
    # Planner is the default, reached through the claudio-agent network alias
    assert env["CLAMS_UI_BACKEND_DEFAULT"] == "http://claudio-agent:8100"
    assert env["CLAMS_UI_BACKEND_PLANNER_URL"] == "http://claudio-agent:8100"
    assert ui["labels"]["clams.ui.backend.default"] == "claudio-agent"
    assert ui["labels"]["clams.ui.backend.count"] == "4"
    # every executor is listed with a label and its own in-network URL
    for index in (1, 2, 3):
        executor_id = f"executor-{index}"
        assert env[f"CLAMS_UI_BACKEND_{executor_id.upper().replace('-', '_')}_URL"] == (
            f"http://{agent_service(index)}:8100"
        )
        assert ui["labels"][f"clams.ui.backend.{executor_id}.label"] == f"Executor {index}"
    # the alias lives on the planner only, which is what makes Planner the default
    planner_nets = services(three_executor_root)["claudio-planner"]["networks"]
    assert planner_nets["ui-planner"]["aliases"] == ["claudio-agent"]
    for index in (1, 2, 3):
        assert "ui-planner" not in svcs[agent_service(index)]["networks"]


def test_ui_registry_is_generated_inside_markers(three_executor_root: Path) -> None:
    apply_ok(three_executor_root)
    text = (three_executor_root / "docker-compose.yml").read_text(encoding="utf-8")
    assert "BEGIN CLAMS-ADMIN GENERATED: UI backend registry" in text
    assert "END CLAMS-ADMIN GENERATED: UI backend registry" in text
    assert text.count("BEGIN CLAMS-ADMIN GENERATED: executor pair") == 2  # pairs 2 and 3


# --------------------------------------------------------------------------
# tokens line up across .env and the generated agent configs
# --------------------------------------------------------------------------
def test_tokens_match_across_env_files_and_agent_configs(three_executor_root: Path) -> None:
    apply_ok(three_executor_root)
    root_env = env_map(three_executor_root / ".env")
    assert root_env["CLAMS_CLAUDIO_PLANNER_TOKEN"] == PLANNER_TOKEN
    assert root_env["CLAMS_CLAUDIO_EXECUTOR_TOKEN"] == EXECUTOR_TOKEN
    assert root_env["CLAMS_API_TOKEN"] == API_TOKEN

    planner_env = env_map(three_executor_root / ".env.claudio-planner")
    assert planner_env["CLAUDIO__SERVER__AUTH_TOKEN"] == root_env["CLAMS_CLAUDIO_PLANNER_TOKEN"]
    planner_cfg = (
        three_executor_root / "config/agents/generated/planner/config.yaml"
    ).read_text(encoding="utf-8")
    assert f'auth_token: "{PLANNER_TOKEN}"' in planner_cfg

    for index in (1, 2, 3):
        executor_env = env_map(three_executor_root / executor_env_file(index))
        assert executor_env["CLAUDIO__SERVER__AUTH_TOKEN"] == root_env[
            "CLAMS_CLAUDIO_EXECUTOR_TOKEN"
        ], f"executor-{index} token mismatch"
        cfg = (
            three_executor_root
            / f"config/agents/generated/executor-{index}/config.yaml"
        ).read_text(encoding="utf-8")
        assert f'auth_token: "{EXECUTOR_TOKEN}"' in cfg, f"executor-{index} config token"


def test_secret_bearing_files_are_owner_only(three_executor_root: Path) -> None:
    apply_ok(three_executor_root)
    for name in generated_files(three_executor_root, 3):
        mode = (three_executor_root / name).stat().st_mode & 0o777
        if name.endswith(".env") or name.startswith(".env.") or "generated/" in name:
            assert mode == 0o600, f"{name} is 0o{mode:o}, expected 0o600"
        else:
            assert mode == 0o644, f"{name} is 0o{mode:o}, expected 0o644"


# --------------------------------------------------------------------------
# invalid input is rejected before anything is written
# --------------------------------------------------------------------------
DEPLOYMENT_ARTIFACTS = (
    ".env",
    ".env.claudio-planner",
    ".env.claudio-executor",
    "docker-compose.yml",
    "config/agents/generated/planner/config.yaml",
    ".clams-admin/state.json",
)


def _break_url(doc: dict) -> None:
    doc["clams"]["claudio_planner_url"] = "not a url"


def _break_redis_url(doc: dict) -> None:
    doc["clams"]["redis_url"] = "redisx://definitely-not-a-host"


def _drop_api_token(doc: dict) -> None:
    del doc["clams"]["api_token"]


def _drop_planner_token(doc: dict) -> None:
    del doc["clams"]["claudio_planner_token"]


def _token_mismatch(doc: dict) -> None:
    doc["planner"]["auth_token"] = "e2e-some-other-token"


def _duplicate_planner_port(doc: dict) -> None:
    doc["executors"][0]["debug_port"] = doc["planner_port"]


def _duplicate_executor_port(doc: dict) -> None:
    doc["admin"]["executor_count"] = 2
    doc["executors"].append(dict(doc["executors"][0], executor_id="executor-2"))


def _zero_executors(doc: dict) -> None:
    doc["admin"]["executor_count"] = 0


def _negative_executors(doc: dict) -> None:
    doc["admin"]["executor_count"] = -2


def _port_out_of_range(doc: dict) -> None:
    doc["clams"]["api_port"] = 70000


@pytest.mark.parametrize(
    "label, mutate, expected_fragment",
    [
        ("invalid-planner-url", _break_url, "not a valid URL"),
        ("invalid-redis-url", _break_redis_url, "redis_url"),
        ("missing-api-token", _drop_api_token, "CLAMS_API_TOKEN is required"),
        ("missing-planner-token", _drop_planner_token, "CLAMS_CLAUDIO_PLANNER_TOKEN"),
        ("token-mismatch", _token_mismatch, "does not match"),
        ("duplicate-planner-port", _duplicate_planner_port, "duplicates planner_port"),
        ("duplicate-executor-port", _duplicate_executor_port, "duplicates"),
        ("zero-executors", _zero_executors, "executor_count=0"),
        ("negative-executors", _negative_executors, "less than 1"),
        ("port-out-of-range", _port_out_of_range, "api_port"),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_invalid_config_is_rejected_before_any_write(
    tmp_path: Path, label: str, mutate, expected_fragment: str
) -> None:
    del label
    root = tmp_path
    (root / ".clams-admin").mkdir(parents=True)
    for role in ("planner", "executor"):
        dst = root / "config" / "agents" / role
        dst.mkdir(parents=True)
        src = TEMPLATE_PLANNER if role == "planner" else TEMPLATE_EXECUTOR
        (dst / "config.yaml").write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    document = deployment_document()
    mutate(document)
    write_config(root, document)

    for command in ("validate", "preview", "apply"):
        args = [command, "--root", str(root)] + (["--yes"] if command == "apply" else [])
        proc = run_cli(*args, cwd=root)
        assert proc.returncode != 0, f"{command} accepted an invalid config\n{proc.stdout}"
        assert expected_fragment in (proc.stderr + proc.stdout), proc.stderr
        for name in DEPLOYMENT_ARTIFACTS:
            assert not (root / name).exists(), f"{command} wrote {name} despite the errors"


def test_apply_without_yes_refuses_in_a_non_tty(deploy_root: Path) -> None:
    proc = run_cli("apply", "--root", str(deploy_root), cwd=deploy_root, stdin="")
    assert proc.returncode != 0
    assert "--yes" in proc.stderr
    for name in DEPLOYMENT_ARTIFACTS:
        assert not (deploy_root / name).exists()


# --------------------------------------------------------------------------
# re-apply is idempotent
# --------------------------------------------------------------------------
def test_reapply_is_idempotent(three_executor_root: Path) -> None:
    names = generated_files(three_executor_root, 3)
    apply_ok(three_executor_root)
    first = digests(three_executor_root, names)
    second_run = run_cli("apply", "--yes", "--root", str(three_executor_root),
                         cwd=three_executor_root)
    assert second_run.returncode == 0, second_run.stderr
    second = digests(three_executor_root, names)
    assert first == second, f"re-apply changed: {sorted(set(first) ^ set(second)) or [k for k in first if first[k] != second[k]]}"
    assert "replaced" in second_run.stdout


def test_reapply_leaves_no_unexpected_files(three_executor_root: Path) -> None:
    apply_ok(three_executor_root)
    before = {p for p in three_executor_root.rglob("*") if p.is_file()}
    run_cli("apply", "--yes", "--root", str(three_executor_root), cwd=three_executor_root)
    after = {p for p in three_executor_root.rglob("*") if p.is_file()}
    new = sorted(str(p.relative_to(three_executor_root)) for p in after - before)
    # only .bak copies of the previous generation may appear
    assert all(name.endswith(".bak") for name in new), new


# --------------------------------------------------------------------------
# manual Compose edits and base drift are refused
# --------------------------------------------------------------------------
def test_manual_compose_edit_is_refused_and_left_alone(deploy_root: Path) -> None:
    apply_ok(deploy_root)
    compose_path = deploy_root / "docker-compose.yml"
    edited = compose_path.read_text(encoding="utf-8").replace("name: clams", "name: clams  # hand edit", 1)
    compose_path.write_text(edited, encoding="utf-8")

    proc = run_cli("apply", "--yes", "--root", str(deploy_root), cwd=deploy_root)
    assert proc.returncode == 4, f"expected exit 4 (drift), got {proc.returncode}\n{proc.stderr}"
    assert "drift" in proc.stderr.lower()
    assert "--rebase-base" in proc.stderr
    # the refusal must not clobber the operator's edit
    assert compose_path.read_text(encoding="utf-8") == edited


def test_base_drift_is_refused_then_rebased(deploy_root: Path) -> None:
    apply_ok(deploy_root)
    base = deploy_root / ".clams-admin" / "base" / "docker-compose.yml"
    assert base.is_file(), "the preserved compose base was not written"
    base.write_text("services:\n  legacy:\n    image: somewhere\n", encoding="utf-8")

    proc = run_cli("apply", "--yes", "--root", str(deploy_root), cwd=deploy_root)
    assert proc.returncode == 4, f"expected exit 4 (base mismatch)\n{proc.stderr}"
    assert "base" in proc.stderr.lower()

    rebased = run_cli("apply", "--yes", "--rebase-base", "--root", str(deploy_root),
                      cwd=deploy_root)
    assert rebased.returncode == 0, rebased.stderr
    assert "legacy" not in (deploy_root / "docker-compose.yml").read_text(encoding="utf-8")


def test_reset_to_default_restores_the_single_executor_shape(deploy_root: Path) -> None:
    apply_ok(deploy_root)
    proc = run_cli("apply", "--yes", "--reset-to-default", "--root", str(deploy_root),
                   cwd=deploy_root)
    assert proc.returncode == 0, proc.stderr
    svcs = services(deploy_root)
    assert "claudio-ui" in svcs
    assert not [name for name in svcs if name.startswith("claudio-executor-")]


# --------------------------------------------------------------------------
# no secret literal ever reaches Compose or stdout
# --------------------------------------------------------------------------
def test_no_secret_literal_in_generated_compose(three_executor_root: Path) -> None:
    apply_ok(three_executor_root)
    text = (three_executor_root / "docker-compose.yml").read_text(encoding="utf-8")
    for secret in ALL_SECRETS:
        assert secret not in text, f"{secret!r} leaked into docker-compose.yml"
    # secrets are reached only through env_file indirection
    assert "env_file" in text


def test_no_secret_literal_in_preview_or_validate_stdout(deploy_root: Path) -> None:
    apply_ok(deploy_root)
    for command in ("preview", "validate"):
        proc = run_cli(command, "--root", str(deploy_root), cwd=deploy_root)
        assert proc.returncode == 0, proc.stderr
        for secret in ALL_SECRETS:
            assert secret not in proc.stdout, f"{command} printed {secret!r}"
            assert secret not in proc.stderr, f"{command} printed {secret!r} on stderr"
    preview = run_cli("preview", "--root", str(deploy_root), cwd=deploy_root)
    assert "****" in preview.stdout, "preview did not mask secret settings"
    assert "clams.api_token" in preview.stdout
