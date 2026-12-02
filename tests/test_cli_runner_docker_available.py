"""Regression: the CLI runner must dispatch whenever Docker is reachable.

Bug: every command from the UI CLI runner (``clams.ops_runner``, reached via
``POST /api/v1/ops/run``) returned "Docker is not running" because the
availability check on that path probed the wrong condition — the presence of
the ``docker`` CLI binary (absent in the app container) instead of the daemon
endpoint the container actually has (``DOCKER_HOST`` or a mounted socket).

These tests stub a *reachable* Docker at the environment level (fake docker
CLI ping, live unix/TCP sockets) and assert:

* with a successful availability probe, ``run_operation`` does NOT return the
  "Docker is not running" error and dispatches the allowlisted command;
* the probe honors ``DOCKER_HOST`` (``unix://`` and ``tcp://``) and the
  configured socket path, and a definitively unreachable endpoint still
  short-circuits without spawning anything;
* the probe never caches a stale failure — a recovered daemon is seen on the
  very next call.
"""
from __future__ import annotations

import os
import socket
from pathlib import Path

import pytest

from clams import docker_avail, ops_runner

DOCKER_DOWN = "Docker is not running"


# ------------------------------------------------------------- stub helpers
def _write_fake_bin(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text("#!/usr/bin/env python3\n" + body)
    path.chmod(0o755)
    return path


@pytest.fixture()
def bin_dir(tmp_path, monkeypatch):
    """An empty fake-bin directory first on PATH."""
    d = tmp_path / "bin"
    d.mkdir()
    monkeypatch.setenv("PATH", str(d) + os.pathsep + os.environ.get("PATH", ""))
    return d


@pytest.fixture()
def hermetic_env(monkeypatch, tmp_path):
    """No DOCKER_HOST, no default socket: the probe sees only what a test sets."""
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setattr(docker_avail, "DEFAULT_DOCKER_SOCKET",
                        str(tmp_path / "absent-daemon.sock"))


@pytest.fixture()
def fake_docker_cli(bin_dir):
    """A fake ``docker`` CLI whose ``info`` ping succeeds (SDK/CLI stub)."""
    _write_fake_bin(bin_dir, "docker",
                    "import sys\n"
                    "sys.exit(0 if sys.argv[1:2] == ['info'] else 1)\n")
    return bin_dir


@pytest.fixture()
def recording_clamsctl(tmp_path, bin_dir):
    """A fake ``clamsctl`` that records being dispatched; returns the marker."""
    marker = tmp_path / "dispatched.log"
    _write_fake_bin(bin_dir, "clamsctl",
                    "import pathlib, sys\n"
                    f"pathlib.Path({str(marker)!r}).write_text("
                    f"' '.join(sys.argv[1:]))\n"
                    "print('fake clamsctl dispatched')\n")
    return marker


@pytest.fixture()
def live_unix_socket(tmp_path):
    """A listening unix socket standing in for a mounted Docker socket."""
    path = tmp_path / "docker-sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(1)
    yield path
    server.close()


@pytest.fixture()
def live_tcp_endpoint():
    """A listening TCP endpoint standing in for tcp://DOCKER_HOST."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    yield server.getsockname()
    server.close()


@pytest.fixture()
def closed_tcp_port():
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    port = server.getsockname()[1]
    server.close()
    return port


# ------------------------- (1) available Docker -> the runner dispatches
def test_fake_docker_cli_ping_lets_the_runner_dispatch(hermetic_env,
                                                       fake_docker_cli,
                                                       recording_clamsctl):
    """Fake docker CLI ping succeeds -> no Docker-down error, command runs."""
    assert docker_avail.docker_available() is True

    result = ops_runner.run_operation("status")

    assert result["error"] != DOCKER_DOWN
    assert result["error"] is None
    assert result["exit_code"] == 0
    assert recording_clamsctl.exists(), "the command was never dispatched"
    assert recording_clamsctl.read_text() == "status"


def test_live_docker_host_unix_socket_lets_the_runner_dispatch(
        hermetic_env, bin_dir, live_unix_socket, recording_clamsctl,
        monkeypatch):
    """A reachable DOCKER_HOST (mounted socket) dispatches, no fake CLI needed."""
    monkeypatch.setenv("DOCKER_HOST", f"unix://{live_unix_socket}")

    assert docker_avail.docker_available() is True

    result = ops_runner.run_operation("monitor")

    assert result["error"] != DOCKER_DOWN
    assert result["error"] is None
    assert result["exit_code"] == 0
    assert recording_clamsctl.exists(), "the command was never dispatched"


def test_healthcheck_dispatches_when_docker_is_reachable(hermetic_env,
                                                         fake_docker_cli,
                                                         bin_dir,
                                                         recording_clamsctl):
    """Every allowlisted command proceeds, not just the clamsctl ones."""
    _write_fake_bin(bin_dir, "clams",
                    "import sys\nprint('healthcheck ok', sys.argv[1:])\n")
    result = ops_runner.run_operation("healthcheck", "planner")
    assert result["error"] != DOCKER_DOWN
    assert result["exit_code"] == 0


# ------------------------- (2) the probe honors DOCKER_HOST / socket config
def test_probe_honors_docker_host_tcp(live_tcp_endpoint, monkeypatch,
                                      hermetic_env):
    host, port = live_tcp_endpoint
    monkeypatch.setenv("DOCKER_HOST", f"tcp://{host}:{port}")
    assert docker_avail.docker_available() is True


def test_probe_reports_unreachable_docker_host_tcp(closed_tcp_port,
                                                  monkeypatch, hermetic_env):
    monkeypatch.setenv("DOCKER_HOST", f"tcp://127.0.0.1:{closed_tcp_port}")
    assert docker_avail.docker_available() is False


def test_probe_honors_configured_default_socket(live_unix_socket, monkeypatch,
                                                hermetic_env):
    """With DOCKER_HOST unset, the configured socket path is probed."""
    monkeypatch.setattr(docker_avail, "DEFAULT_DOCKER_SOCKET",
                        str(live_unix_socket))
    assert docker_avail.docker_available() is True


def test_docker_host_wins_over_the_default_socket(live_unix_socket, tmp_path,
                                                 monkeypatch, hermetic_env):
    """A live DOCKER_HOST is honored even if the default socket is stale."""
    stale = tmp_path / "stale.sock"
    dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    dead.bind(str(stale))
    dead.listen(1)
    dead.close()  # file remains, nothing accepts -> definitive failure
    monkeypatch.setattr(docker_avail, "DEFAULT_DOCKER_SOCKET", str(stale))
    monkeypatch.setenv("DOCKER_HOST", f"unix://{live_unix_socket}")
    assert docker_avail.docker_available() is True


def test_stale_default_socket_file_is_a_definitive_failure(tmp_path,
                                                          monkeypatch,
                                                          hermetic_env):
    stale = tmp_path / "stale.sock"
    dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    dead.bind(str(stale))
    dead.listen(1)
    dead.close()
    monkeypatch.setattr(docker_avail, "DEFAULT_DOCKER_SOCKET", str(stale))
    assert docker_avail.docker_available() is False


# ------------------------- (3) definitively down -> error, nothing spawned
def test_unreachable_docker_host_returns_the_error_without_dispatching(
        hermetic_env, bin_dir, recording_clamsctl, monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "unix://" + str(bin_dir / "nope.sock"))

    result = ops_runner.run_operation("status")

    assert result["error"] == DOCKER_DOWN
    assert result["exit_code"] is None
    assert result["output"] == ""
    assert set(result) == {"operation_id", "argv_label", "exit_code",
                           "output", "truncated", "error"}
    assert not recording_clamsctl.exists(), \
        "nothing may be dispatched when the probe says Docker is down"


def test_the_error_string_is_the_ui_contract():
    assert ops_runner.DOCKER_NOT_RUNNING == DOCKER_DOWN


# ------------------------- (4) no stale failure cache
def test_probe_does_not_cache_a_stale_failure(hermetic_env, bin_dir,
                                              live_unix_socket,
                                              recording_clamsctl,
                                              monkeypatch):
    bad = str(bin_dir / "gone.sock")
    monkeypatch.setenv("DOCKER_HOST", f"unix://{bad}")
    assert docker_avail.docker_available() is False
    assert ops_runner.run_operation("status")["error"] == DOCKER_DOWN

    # The daemon comes back on the configured endpoint: the very next call
    # must see it (a cached failure was one of the suspected root causes).
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(bad)
    server.listen(1)
    try:
        assert docker_avail.docker_available() is True
        result = ops_runner.run_operation("status")
        assert result["error"] != DOCKER_DOWN
        assert result["exit_code"] == 0
        assert recording_clamsctl.exists()
    finally:
        server.close()
