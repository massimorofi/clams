"""Docker reachability probe for the operator CLI runner.

The UI CLI runner (``clams.ops_runner``, reached via ``POST /api/v1/ops/run``)
dispatches allowlisted operator commands that need the Docker daemon. The
availability check on that path used to be the one inside ``clamsctl``:
``docker info`` — i.e. "the docker CLI binary exists and answers". Inside the
app container the CLI is not installed at all, so that probe answered *false*
even when the daemon was perfectly reachable through ``DOCKER_HOST`` or a
mounted socket, and every command came back "Docker is not running" while the
UI still showed the planner and executor containers healthy. The check
conflated "no CLI binary" with "no daemon".

This module probes the condition that actually matters — **is the daemon
reachable?** — in the order a containerised process can observe it:

1. ``DOCKER_HOST`` when set: ``unix://`` endpoints are probed by connecting to
   the socket, ``tcp://`` endpoints by opening the TCP port. The answer is
   definitive: a configured endpoint that refuses is a real failure.
2. Otherwise the default socket (:data:`DEFAULT_DOCKER_SOCKET`) when it
   exists: connecting to it is definitive.
3. Otherwise, if a ``docker`` binary is on ``PATH``, a ``docker info`` CLI
   ping: definitive when the CLI itself can reach the daemon.
4. Otherwise there is no evidence either way and the probe reports *available*:
   a missing CLI binary is not proof of a dead daemon, and the runner must
   not fabricate a Docker-down error it cannot substantiate.

Nothing is cached: every call re-probes, so a daemon that came back is seen as
back on the very next command. Standard library only.
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
from typing import Mapping, Optional

__all__ = [
    "CLI_PING_TIMEOUT_SECONDS",
    "CONNECT_TIMEOUT_SECONDS",
    "DEFAULT_DOCKER_SOCKET",
    "docker_available",
]

#: The stock daemon socket, used only when ``DOCKER_HOST`` is unset.
DEFAULT_DOCKER_SOCKET = "/var/run/docker.sock"

#: Per-endpoint connect budget. A dead socket refuses instantly; this only
#: bounds pathological cases (firewalled TCP endpoints).
CONNECT_TIMEOUT_SECONDS = 1.0

#: Budget for the ``docker info`` CLI ping fallback.
CLI_PING_TIMEOUT_SECONDS = 5.0


def _probe_unix(path: str, timeout: float) -> bool:
    """True iff something accepts a connection on the unix socket ``path``."""
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    except OSError:  # pragma: no cover - platforms without AF_UNIX
        return False
    sock.settimeout(timeout)
    try:
        sock.connect(path)
        return True
    except OSError:
        return False
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _probe_tcp(endpoint: str, timeout: float) -> bool:
    """True iff ``host:port`` (from a ``tcp://`` URL) accepts a connection."""
    host, _, port = endpoint.rpartition(":")
    if not host or not port:
        return False
    try:
        number = int(port)
    except ValueError:
        return False
    try:
        conn = socket.create_connection((host, number), timeout=timeout)
    except OSError:
        return False
    conn.close()
    return True


def _probe_endpoint(url: str, timeout: float) -> Optional[bool]:
    """Probe a ``DOCKER_HOST`` URL. ``None`` = scheme this probe cannot check."""
    if url.startswith("unix://"):
        path = url[len("unix://"):]
        return _probe_unix(path, timeout) if path else False
    if url.startswith("tcp://"):
        return _probe_tcp(url[len("tcp://"):], timeout)
    # ssh://, npipe://, http(s):// ...: only the docker CLI can speak these.
    return None


def _cli_ping(path: str, env: Mapping[str, str], timeout: float) -> bool:
    """``docker info`` exit status: the classic CLI ping."""
    try:
        proc = subprocess.run(
            [path, "info"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            env=dict(env),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def docker_available(environ: Optional[Mapping[str, str]] = None, *,
                     connect_timeout: float = CONNECT_TIMEOUT_SECONDS,
                     cli_timeout: float = CLI_PING_TIMEOUT_SECONDS) -> bool:
    """Return whether the Docker daemon is reachable from this process.

    Honors ``DOCKER_HOST`` first (``unix://`` and ``tcp://`` endpoints are
    probed directly), then the default socket path, then a ``docker`` binary
    on ``PATH``. With no probeable endpoint at all the answer is ``True``:
    absence of the CLI is not evidence of an absent daemon (the bug this
    probe replaces). Never caches — each call re-probes from scratch.
    """
    env = os.environ if environ is None else environ

    endpoint = (env.get("DOCKER_HOST") or "").strip()
    if endpoint:
        verdict = _probe_endpoint(endpoint, connect_timeout)
        if verdict is not None:
            return verdict
    elif os.path.exists(DEFAULT_DOCKER_SOCKET):
        return _probe_unix(DEFAULT_DOCKER_SOCKET, connect_timeout)

    binary = shutil.which("docker", path=env.get("PATH"))
    if binary is None:
        # No endpoint configured, no default socket, no CLI: no evidence.
        # Do not block dispatch on a condition we could not observe.
        return True
    return _cli_ping(binary, env, cli_timeout)
