"""UI v2 ops runner: a fixed operator allowlist, executed without a shell.

Four properties are pinned here.

* **The argv is a literal.** Every allowlisted id resolves to a hard-coded
  argv list; the only variable part is a target copied verbatim from that
  entry's closed set (services for ``logs``, roles for ``healthcheck``).
* **Nothing free-form gets through.** An unknown id, command text, or a target
  containing a shell metacharacter, a path separator or a ``..`` escape is
  rejected before a process is spawned.
* **Execution is bounded.** ``run_operation`` launches with ``shell=False``,
  kills the child at the timeout, keeps at most ``MAX_OUTPUT_BYTES`` of merged
  output, redacts token-like strings, and always returns the documented six
  keys.
* **The module stays standalone.** ``ops_runner`` imports only the standard
  library, so the allowlist is testable (and reusable) without fastapi.
"""
from __future__ import annotations

import ast
import os
import sys
import time
from pathlib import Path

import pytest

from clams import ops_runner

MODULE_PATH = Path(ops_runner.__file__).resolve()
APP_PATH = MODULE_PATH.parent / "api" / "app.py"

#: The complete approved set: id -> hard-coded argv prefix.
EXPECTED_ARGV = {
    "status": ["clamsctl", "status"],
    "monitor": ["clamsctl", "monitor"],
    "logs": ["clamsctl", "logs"],
    "healthcheck": ["clams", "healthcheck"],
}

RESULT_KEYS = {"operation_id", "argv_label", "exit_code", "output",
               "truncated", "error"}

SECRET_VALUE = "SUP3Rs3cr3tTokenValue-9f8a7b6c"


def _write_fake(tmp_path, name, body):
    """Create an executable ``tmp_path/name`` running ``body`` (python)."""
    path = tmp_path / name
    path.write_text("#!/usr/bin/env python3\n" + body)
    path.chmod(0o755)
    return path


@pytest.fixture()
def fake_bin(tmp_path, monkeypatch):
    """Put a fake ``clamsctl``/``clams`` first on PATH; return the dir."""
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    return tmp_path


@pytest.fixture(autouse=True)
def _docker_gate_open(monkeypatch):
    """Keep the Docker availability gate open for this file.

    These tests pin the allowlist and the bounded execution, not the gate;
    the gate itself (probe -> dispatch vs "Docker is not running") is covered
    by tests/test_cli_runner_docker_available.py. Stubbing it here keeps the
    suite independent of whether the host running pytest has a docker binary
    or a daemon socket.
    """
    monkeypatch.setattr(ops_runner, "_probe_docker_available", lambda: True)


# ------------------------------------------------- (1) the allowlist is fixed
def test_allowlist_contains_exactly_the_four_approved_operations():
    assert set(ops_runner.ALLOWED_OPERATIONS) == set(EXPECTED_ARGV)


def test_every_allowlisted_id_resolves_to_a_fixed_argv_list():
    for op_id, expected in EXPECTED_ARGV.items():
        template = ops_runner.ALLOWED_OPERATIONS[op_id]
        if template.requires_target:
            assert list(template.argv) == expected
            for target in template.allowed_targets:
                resolved = ops_runner.resolve_operation(op_id, target)
                assert list(resolved.argv) == expected + [target]
                assert resolved.argv_label == " ".join(expected + [target])
        else:
            op = ops_runner.resolve_operation(op_id)
            assert list(op.argv) == expected
            assert op.argv_label == " ".join(expected)


def test_resolved_argv_is_a_list_of_plain_program_and_words():
    for op_id in EXPECTED_ARGV:
        op = ops_runner.ALLOWED_OPERATIONS[op_id]
        assert all(isinstance(part, str) and part for part in op.argv)
        assert op.argv[0] in (ops_runner.CLAMSCTL, ops_runner.CLAMS)
        for part in op.argv[1:]:
            assert not any(ch in part for ch in ";|&$`<>/\\'\"")


def test_logs_targets_are_the_closed_service_set():
    assert ops_runner.ALLOWED_OPERATIONS["logs"].allowed_targets \
        == ops_runner.LOG_SERVICES
    for service in ops_runner.LOG_SERVICES:
        assert list(ops_runner.resolve_operation("logs", service).argv) \
            == ["clamsctl", "logs", service]


def test_healthcheck_targets_are_the_closed_role_set():
    assert ops_runner.ALLOWED_OPERATIONS["healthcheck"].allowed_targets \
        == ops_runner.HEALTHCHECK_ROLES
    for role in ops_runner.HEALTHCHECK_ROLES:
        assert list(ops_runner.resolve_operation("healthcheck", role).argv) \
            == ["clams", "healthcheck", role]


def test_catalog_describes_the_allowlist():
    cat = ops_runner.catalog()
    assert {c["operation_id"] for c in cat} == set(EXPECTED_ARGV)
    for entry in cat:
        assert entry["max_output_bytes"] == ops_runner.MAX_OUTPUT_BYTES
        assert entry["argv_label"]
        assert bool(entry["allowed_targets"]) == entry["requires_target"]


@pytest.mark.parametrize("banned", ["down", "nuke", "exec", "restart", "stop",
                                    "start", "rebuild", "backup", "migrate"])
def test_destructive_and_container_operations_are_not_offered(banned):
    with pytest.raises(ops_runner.OperationNotAllowed):
        ops_runner.resolve_operation(banned)
    assert banned not in ops_runner.ALLOWED_OPERATIONS


def test_module_never_touches_the_docker_socket():
    source = MODULE_PATH.read_text()
    for forbidden in ("docker.sock", "/var/run/docker", "docker exec",
                      "docker compose down", "down -v"):
        assert forbidden not in source


# --------------------------------- (2) unknown ids and free-form text
@pytest.mark.parametrize("op_id", [
    "nope", "", "   ", "Status", "STATUS2", "clamsctl status", "logs api",
    "status; rm -rf /", "logs|whoami", "$(reboot)", "status && curl evil",
    "cat /etc/passwd", "../../bin/sh", "logs\nmonitor", None, 7, ["status"],
])
def test_unknown_or_free_form_operation_id_is_rejected(op_id):
    with pytest.raises(ops_runner.OperationNotAllowed):
        ops_runner.resolve_operation(op_id)


@pytest.mark.parametrize("target", [
    "api; rm -rf /", "api | whoami", "api$(id)", "..", "../etc/passwd",
    "etc/passwd", "/", "/bin/sh", "api`id`", "api && ls", "api > /tmp/x",
    "api\nmonitor", "api extra", "-if", "--help", "api*", "api$HOME",
    "C:\\windows", "api;echo", "$(curl evil)", "a|b", "a;b",
])
def test_target_with_metacharacters_path_or_dotdot_is_rejected(target):
    with pytest.raises(ops_runner.OperationNotAllowed):
        ops_runner.resolve_operation("logs", target)
    with pytest.raises(ops_runner.OperationNotAllowed):
        ops_runner.resolve_operation("healthcheck", target)


@pytest.mark.parametrize("bad", [";", "|", "$(", "..", "/"])
def test_each_documented_forbidden_target_token_is_rejected(bad):
    """The five tokens named in the acceptance criteria, on their own."""
    with pytest.raises(ops_runner.OperationNotAllowed):
        ops_runner.resolve_operation("logs", bad)
    with pytest.raises(ops_runner.OperationNotAllowed):
        ops_runner.resolve_operation("logs", "api" + bad + "x")


def test_target_outside_the_closed_set_is_rejected():
    with pytest.raises(ops_runner.OperationNotAllowed):
        ops_runner.resolve_operation("logs", "not-a-service")
    with pytest.raises(ops_runner.OperationNotAllowed):
        ops_runner.resolve_operation("healthcheck", "root")


def test_target_is_rejected_for_operations_that_take_none():
    for op_id in ("status", "monitor"):
        with pytest.raises(ops_runner.OperationNotAllowed):
            ops_runner.resolve_operation(op_id, "api")


def test_target_is_required_where_the_argv_needs_it():
    for op_id in ("logs", "healthcheck"):
        with pytest.raises(ops_runner.OperationNotAllowed):
            ops_runner.resolve_operation(op_id)


def test_overlong_target_is_rejected():
    with pytest.raises(ops_runner.OperationNotAllowed):
        ops_runner.resolve_operation("logs", "a" * (ops_runner.MAX_TARGET_LENGTH + 1))


def test_resolve_never_mutates_the_allowlist():
    before = {k: v.argv for k, v in ops_runner.ALLOWED_OPERATIONS.items()}
    ops_runner.resolve_operation("logs", "api")
    ops_runner.resolve_operation("healthcheck", "planner")
    assert {k: v.argv for k, v in ops_runner.ALLOWED_OPERATIONS.items()} == before


# ------------------------------------------------- (3) bounded execution
def test_documented_byte_limit_is_64_kib():
    assert ops_runner.MAX_OUTPUT_BYTES == 65536
    assert "65536" in MODULE_PATH.read_text()


def test_run_operation_returns_exactly_the_documented_keys(fake_bin):
    _write_fake(fake_bin, "clamsctl", "print('status: 3/7 healthy')\n")
    result = ops_runner.run_operation("status")
    assert set(result) == RESULT_KEYS
    assert result["operation_id"] == "status"
    assert result["argv_label"] == "clamsctl status"
    assert result["exit_code"] == 0
    assert result["output"].strip() == "status: 3/7 healthy"
    assert result["truncated"] is False
    assert result["error"] is None


def test_timeout_kills_the_whole_process_tree(fake_bin):
    # regression (#268): clamsctl is a shell script whose docker-compose
    # child (e.g. `logs -f`) inherits the stdout pipe. A timeout that killed
    # only the script left the child streaming, the drain thread blocked on
    # EOF, and the request hanging forever instead of returning at its budget
    _write_fake(fake_bin, "clamsctl", """
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
print("partial output", flush=True)
time.sleep(30)
""")
    t0 = time.time()
    result = ops_runner.run_operation("status", timeout=1.0)
    assert time.time() - t0 < 10, "run_operation hung past its timeout"
    assert result["error"] == "timed out after 1s"
    assert "partial output" in result["output"]


def test_run_operation_caps_output_at_the_documented_byte_limit(fake_bin):
    filler = ops_runner.MAX_OUTPUT_BYTES + 4096
    _write_fake(fake_bin, "clamsctl",
                f"import sys\nsys.stdout.write('z' * {filler})\n")
    result = ops_runner.run_operation("status")
    assert result["exit_code"] == 0
    assert result["truncated"] is True
    assert len(result["output"].encode("utf-8")) <= ops_runner.MAX_OUTPUT_BYTES
    assert len(result["output"]) >= ops_runner.MAX_OUTPUT_BYTES // 2


def test_run_operation_redacts_token_like_strings(fake_bin):
    body = (
        "print('CLAMS_API_TOKEN = %s')\n"
        "print('password: hunter2hunter2')\n"
        "print('Authorization: Bearer abcdef123456abcdef')\n"
        "print('key sk-liveABCDEFGHIJKLMNOP')\n"
        "print('x' * %d)\n" % (SECRET_VALUE, ops_runner.MAX_OUTPUT_BYTES * 2)
    )
    _write_fake(fake_bin, "clamsctl", body)
    result = ops_runner.run_operation("logs", "api")
    assert result["truncated"] is True
    assert len(result["output"].encode("utf-8")) <= ops_runner.MAX_OUTPUT_BYTES
    assert SECRET_VALUE not in result["output"]
    assert "hunter2hunter2" not in result["output"]
    assert "abcdef123456abcdef" not in result["output"]
    assert "sk-liveABCDEFGHIJKLMNOP" not in result["output"]
    assert ops_runner.REDACTED in result["output"]


def test_run_operation_merges_stderr_into_capped_output(fake_bin):
    _write_fake(fake_bin, "clams",
                "import sys\nprint('to-stdout')\nsys.stderr.write('to-stderr\\n')\n"
                "sys.exit(3)\n")
    result = ops_runner.run_operation("healthcheck", "planner")
    assert result["exit_code"] == 3
    assert "to-stdout" in result["output"]
    assert "to-stderr" in result["output"]


def test_run_operation_kills_a_runaway_at_the_timeout(fake_bin):
    _write_fake(fake_bin, "clamsctl", "import time\ntime.sleep(60)\n")
    started = time.monotonic()
    result = ops_runner.run_operation("monitor", timeout=0.5)
    elapsed = time.monotonic() - started
    assert elapsed < 10, "the child must be killed at the timeout"
    assert result["exit_code"] is None
    assert "timed out" in (result["error"] or "")
    assert result["operation_id"] == "monitor"


def test_run_operation_reports_a_missing_program_without_raising(monkeypatch):
    monkeypatch.setenv("PATH", str(Path(os.sep) / "nonexistent-bin"))
    result = ops_runner.run_operation("status")
    assert result["exit_code"] is None
    assert "not found" in (result["error"] or "")
    assert set(result) == RESULT_KEYS


def test_run_operation_rejects_before_spawning(fake_bin):
    _write_fake(fake_bin, "clamsctl", "raise SystemExit('SHOULD NOT RUN')\n")
    with pytest.raises(ops_runner.OperationNotAllowed):
        ops_runner.run_operation("nope")
    with pytest.raises(ops_runner.OperationNotAllowed):
        ops_runner.run_operation("logs", "api; rm -rf /")


def test_redact_secrets_is_total_and_never_raises():
    assert ops_runner.redact_secrets("") == ""
    assert ops_runner.redact_secrets("nothing to see") == "nothing to see"
    out = ops_runner.redact_secrets("token=" + SECRET_VALUE)
    assert SECRET_VALUE not in out and ops_runner.REDACTED in out


# --------------------------------------------------- (4) source hygiene
def test_ops_runner_contains_no_shell_true():
    source = MODULE_PATH.read_text()
    assert "shell=True" not in source
    assert source.count("shell=False") >= 1


def test_ops_runner_is_standard_library_only():
    """The allowlist must be importable without fastapi or any web stack.

    ``clams`` is the package itself (the lazily-imported Docker probe lives
    there); everything else must be stdlib.
    """
    tree = ast.parse(MODULE_PATH.read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imported.add(node.module.split(".")[0])
    non_stdlib = sorted(imported - set(sys.stdlib_module_names) - {"clams"})
    assert non_stdlib == [], f"ops_runner must not import {non_stdlib}"


def test_ops_runner_imports_without_fastapi():
    """A fresh interpreter with fastapi blocked can still import it."""
    import subprocess
    probe = (
        "import sys\n"
        "for name in list(sys.modules):\n"
        "    if name.split('.')[0] in ('fastapi', 'starlette', 'pydantic'):\n"
        "        del sys.modules[name]\n"
        "class Blocker:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name.split('.')[0] in ('fastapi', 'starlette', 'pydantic'):\n"
        "            raise ImportError(name + ' is blocked')\n"
        "        return None\n"
        "sys.meta_path.insert(0, Blocker())\n"
        f"sys.path.insert(0, {str(MODULE_PATH.parent)!r})\n"
        "import ops_runner\n"
        "print('OPS_OK', len(ops_runner.ALLOWED_OPERATIONS))\n"
    )
    out = subprocess.run([sys.executable, "-c", probe], capture_output=True,
                         text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "OPS_OK 4"


# ------------------------------------------------------ (5) API wiring
def test_app_exposes_the_ops_routes():
    source = APP_PATH.read_text()
    assert "ops/run" in source
    assert '@app.get(f"{API_PREFIX}/ops")' in source
    assert '@app.post(f"{API_PREFIX}/ops/run")' in source
    assert "ops_runner.run_operation" in source


class _Settings:
    """Minimal settings: the ops routes need a token and nothing else."""

    api_token = "test-token"
    db_path = ":memory:"
    spa_dir = "/nonexistent-spa-dir-for-tests"
    claudio_ui_url = ""


@pytest.fixture()
def client():
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from clams.api.app import create_app
    with TestClient(create_app(_Settings())) as c:
        yield c


AUTH = {"Authorization": "Bearer test-token"}


def test_get_ops_requires_authentication(client):
    assert client.get("/api/v1/ops").status_code == 401


def test_get_ops_lists_the_allowlist(client):
    res = client.get("/api/v1/ops", headers=AUTH)
    assert res.status_code == 200
    body = res.json()
    assert {o["operation_id"] for o in body["operations"]} == set(EXPECTED_ARGV)
    assert body["max_output_bytes"] == ops_runner.MAX_OUTPUT_BYTES


def test_post_ops_run_requires_authentication(client):
    res = client.post("/api/v1/ops/run", json={"operation_id": "status"})
    assert res.status_code == 401


def test_post_ops_run_rejects_ids_off_the_allowlist(client):
    for op_id in ("nope", "down", "nuke", "exec", "logs; rm -rf /"):
        res = client.post("/api/v1/ops/run", json={"operation_id": op_id},
                          headers=AUTH)
        assert res.status_code == 422, op_id
        assert "error" in res.json()


def test_post_ops_run_rejects_a_dirty_target(client):
    res = client.post("/api/v1/ops/run",
                      json={"operation_id": "logs", "target": "../etc/passwd"},
                      headers=AUTH)
    assert res.status_code == 422


def test_post_ops_run_returns_the_bounded_result(client, fake_bin):
    _write_fake(fake_bin, "clamsctl",
                f"print('token={SECRET_VALUE}')\nprint('ok')\n")
    res = client.post("/api/v1/ops/run",
                      json={"operation_id": "status"}, headers=AUTH)
    assert res.status_code == 200
    body = res.json()
    assert set(body) == RESULT_KEYS
    assert body["exit_code"] == 0
    assert SECRET_VALUE not in body["output"]
