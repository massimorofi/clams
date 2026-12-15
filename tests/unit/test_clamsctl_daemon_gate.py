"""Regression: clamsctl's daemon gate resolves the endpoint from configuration.

The UI CLI Runner screen renders the output of ``clamsctl``; its ``need()``
gate emitted "[-] Docker daemon not running" from a bare ``docker info``,
which fails whenever the docker CLI binary is absent even though the daemon
is perfectly reachable through the configured ``DOCKER_HOST`` (or a mounted
socket). A reachable daemon was falsely reported as down.

The gate now resolves the daemon address from configuration: with the CLI
present the ``docker info`` ping runs (the CLI reads ``DOCKER_HOST``
itself); without it the ``clams.docker_avail`` probe honors ``DOCKER_HOST``
then the socket. A missing CLI is reported as "docker CLI required", never
as a dead daemon, and a probe that cannot run is no evidence, not a failure.
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CLAMSCTL = REPO / "clamsctl"
BASH = shutil.which("bash") or "/bin/bash"

DOWN = "[-] Docker daemon not running"
CLI_REQUIRED = "[-] docker CLI required"


def _bin_dir(tmp_path):
    """An otherwise-empty PATH: python3 (fallback probe) plus the two coreutils
    clamsctl's preamble needs; deliberately no docker."""
    d = tmp_path / "bin"
    d.mkdir()
    os.symlink(sys.executable, d / "python3")
    for tool in ("readlink", "dirname"):
        os.symlink(shutil.which(tool), d / tool)
    return d


def _write_fake_docker(bin_dir, body):
    path = bin_dir / "docker"
    path.write_text("#!/usr/bin/env python3\n" + body)
    path.chmod(0o755)
    return path


def _run(path_dir, docker_host=None, pythonpath=None):
    env = {"PATH": str(path_dir),
           "PYTHONPATH": str(REPO / "src") if pythonpath is None else pythonpath}
    if docker_host is not None:
        env["DOCKER_HOST"] = docker_host
    return subprocess.run(
        [BASH, str(CLAMSCTL), "status"],
        capture_output=True, text=True, env=env, timeout=60,
    )


@pytest.fixture()
def live_unix_socket(tmp_path):
    """A listening unix socket standing in for a reachable daemon endpoint."""
    path = tmp_path / "docker-sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(1)
    yield path
    server.close()


def test_reachable_docker_host_without_cli_is_not_reported_down(tmp_path,
                                                               live_unix_socket):
    """DOCKER_HOST reachable, no docker binary: never "daemon not running"."""
    proc = _run(_bin_dir(tmp_path), docker_host=f"unix://{live_unix_socket}")

    assert proc.returncode != 0
    assert DOWN not in proc.stderr
    assert CLI_REQUIRED in proc.stderr


def test_unreachable_docker_host_without_cli_is_reported_down(tmp_path):
    """A configured endpoint that refuses is a real, substantiated failure."""
    dead = tmp_path / "gone.sock"
    proc = _run(_bin_dir(tmp_path), docker_host=f"unix://{dead}")

    assert proc.returncode != 0
    assert DOWN in proc.stderr


def _bare_interpreter_imports_clams(bin_dir) -> bool:
    """Can an interpreter with an empty ``PYTHONPATH`` still import ``clams``?

    The unprobeable-environment case below assumes the fallback probe cannot
    import ``clams`` when ``PYTHONPATH`` is empty. That holds in a plain
    checkout, but not where clams is installed into site-packages (e.g. the
    evidence-gate container's editable install): there the probe runs and the
    premise is void, so the test must skip rather than fail on the host.
    """
    probe = subprocess.run(
        [sys.executable, "-c", "import clams"],
        capture_output=True, text=True,
        env={"PATH": str(bin_dir), "PYTHONPATH": ""}, timeout=60,
    )
    return probe.returncode == 0


def test_unprobeable_environment_is_not_reported_down(tmp_path):
    """No CLI and an unimportable probe: no evidence, so no fake Docker-down."""
    bin_dir = _bin_dir(tmp_path)
    if _bare_interpreter_imports_clams(bin_dir):
        pytest.skip("this interpreter imports clams even with PYTHONPATH empty "
                    "(site-packages install); the unimportable-probe premise "
                    "cannot hold here")

    proc = _run(bin_dir, docker_host="tcp://does-not-resolve.invalid:2375",
                pythonpath="")

    assert proc.returncode != 0
    assert DOWN not in proc.stderr
    assert CLI_REQUIRED in proc.stderr


def test_cli_ping_honors_the_configured_docker_host(tmp_path):
    """With the CLI present, the ping runs against DOCKER_HOST (not a fixed
    default): the fake docker only answers ``info`` when DOCKER_HOST matches,
    and the gate then proceeds past the daemon check."""
    bin_dir = _bin_dir(tmp_path)
    _write_fake_docker(bin_dir, (
        "import os, sys\n"
        "if sys.argv[1:2] == ['info']:\n"
        "    sys.exit(0 if os.environ.get('DOCKER_HOST') == 'tcp://daemon.test:2375'"
        " else 1)\n"
        "sys.exit(1)\n"
    ))

    proc = _run(bin_dir, docker_host="tcp://daemon.test:2375")

    assert proc.returncode != 0
    assert DOWN not in proc.stderr
    # past the daemon gate and the CLI presence check, stopped by compose
    assert "docker compose v2 required" in proc.stderr


def test_cli_ping_failure_is_reported_down(tmp_path):
    """The CLI answers but the daemon refuses: a real Docker-down."""
    bin_dir = _bin_dir(tmp_path)
    _write_fake_docker(bin_dir, (
        "import sys\n"
        "sys.exit(1)\n"
    ))

    proc = _run(bin_dir, docker_host="tcp://daemon.test:2375")

    assert proc.returncode != 0
    assert DOWN in proc.stderr
