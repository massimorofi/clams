"""Fixed operator allowlist for the CLAMS UI ops panel.

Standard library only: this module must stay importable without fastapi,
pydantic or any HTTP framework, so the allowlist can be unit-tested (and reused
by the CLI) on its own.

Security contract
-----------------
1. **The command is never built from request text.** Every approved operation id
   maps to a hard-coded argv list. The only variable part is a *target* taken
   verbatim from a fixed, closed set (a service name for ``logs``, a role name
   for ``healthcheck``); it is validated by exact membership, so no free-form
   string can ever reach argv.
2. **Nothing reaches a shell.** Every process is launched with ``shell=False``
   (an explicit ``subprocess.Popen`` argument), so there is no shell to
   interpret metacharacters even if one slipped past validation.
3. **Targets are rejected before they are matched** if they contain shell
   metacharacters, path separators, parent-directory escapes, whitespace,
   quotes or globbing characters — see :data:`FORBIDDEN_TARGET_CHARS`.
4. **Output is bounded.** At most :data:`MAX_OUTPUT_BYTES` (65536 bytes, 64
   KiB) of combined stdout/stderr is kept; anything beyond is dropped and
   reported with ``truncated=True``. The child is killed after
   ``timeout`` (default :data:`DEFAULT_TIMEOUT_SECONDS`, 30 s).
5. **Secrets are redacted** from returned text: ``token`` / ``secret`` /
   ``password`` / ``api_key`` style pairs, ``Bearer`` values and well-known
   provider key prefixes.
6. **Destructive and container-escape operations are absent by construction**:
   no ``down``, no ``nuke``, no arbitrary ``exec``, and no way to name an
   executable or a script from the request. The api container mounts the
   docker socket so the fixed read-only compose commands can run (#268);
   the request text never reaches the socket directly — only the hard-coded
   argv lists below do.

The approved operations
-----------------------
===================  ==========================  ==============================
``operation_id``     argv                      target
===================  ==========================  ==============================
``status``           ``clamsctl status``         none accepted
``monitor``          ``clamsctl monitor``        none accepted
``logs``             ``clamsctl logs <service>`` one of :data:`LOG_SERVICES`
``healthcheck``      ``clams healthcheck <role>`` one of :data:`HEALTHCHECK_ROLES`
===================  ==========================  ==============================

Public API: :func:`resolve_operation`, :func:`run_operation`, :func:`catalog`,
:data:`ALLOWED_OPERATIONS`.

Availability gate
-----------------
Before dispatching, :func:`run_operation` runs a fresh Docker reachability
probe (:func:`clams.docker_avail.docker_available`, which honors
``DOCKER_HOST`` and the mounted daemon socket). A *definitively unreachable*
daemon short-circuits with ``error="Docker is not running"`` and no process
is started; anything else dispatches. The probe is never cached, so a daemon
that came back is seen on the next command. The old failure mode this
replaces: the gate lived in ``clamsctl`` as a bare ``docker info``, which
fails whenever the CLI binary is absent from the app container even though
the daemon is reachable — every command then returned "Docker is not
running" while the UI showed the planner/executor containers healthy.
"""
from __future__ import annotations

import os
import re
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Optional

__all__ = [
    "ALLOWED_OPERATIONS",
    "DEFAULT_TIMEOUT_SECONDS",
    "DOCKER_NOT_RUNNING",
    "HEALTHCHECK_ROLES",
    "LOG_SERVICES",
    "MAX_OUTPUT_BYTES",
    "MAX_TARGET_LENGTH",
    "MAX_TIMEOUT_SECONDS",
    "REDACTED",
    "Operation",
    "OperationNotAllowed",
    "catalog",
    "resolve_operation",
    "run_operation",
    "validate_target",
]

#: Error returned (without dispatching) when the Docker probe says the daemon
#: is definitively unreachable.
DOCKER_NOT_RUNNING = "Docker is not running"

# ----------------------------------------------------------------- limits
#: Hard cap on output bytes returned by :func:`run_operation`. Extra output is
#: dropped and the result is flagged ``truncated=True``.
MAX_OUTPUT_BYTES = 65536

#: Default wall-clock budget for one operation; the child is killed past it.
DEFAULT_TIMEOUT_SECONDS = 30.0

#: Upper bound a caller may request, so a request cannot ask for a runaway run.
MAX_TIMEOUT_SECONDS = 120.0

#: Longest accepted target (service / role names are all short).
MAX_TARGET_LENGTH = 64

#: Marker substituted for credential-looking values.
REDACTED = "***redacted***"

# ------------------------------------------------------- fixed target sets
#: Services whose logs may be read (compose service names).
LOG_SERVICES = (
    "api",
    "planner",
    "executor-runner",
    "redis",
    "claudio-planner",
    "claudio-executor",
    "claudio-ui",
)

#: Roles accepted by ``clams healthcheck`` (mirrors the ``clams`` CLI choices).
HEALTHCHECK_ROLES = ("planner", "executor", "api")

#: Program names used by the allowlist. The OS loader resolves them through
#: ``PATH`` (never a shell) and a request cannot influence them.
CLAMSCTL = "clamsctl"
CLAMS = "clams"


# ------------------------------------------------------- target validation
#: Characters that may never appear in a target or operation id: shell
#: metacharacters, quoting, command substitution, redirection, globbing, path
#: separators, parent-directory escapes and whitespace.
FORBIDDEN_TARGET_CHARS = frozenset(
    ";|&$`()<>{!#~*?[]\\/'\" ,\t\n\r%^=+@:"
)

#: Explicit sequences, listed so they are named in the error message even when
#: a single character above already rejects them.
FORBIDDEN_TARGET_SUBSTRINGS = ("..", "$(", "${", "||", "&&", "2>", "|&")

#: A safe target is one plain word: letter/digit first, then word chars,
#: dots and dashes (``executor-runner`` is legal, ``../etc`` is not).
_TARGET_SHAPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class OperationNotAllowed(ValueError):
    """Raised when an operation id or target is not on the allowlist.

    Subclasses :class:`ValueError` so an HTTP layer can map it to a 4xx. The
    message names the offending input but never builds a command line.
    """


@dataclass(frozen=True)
class Operation:
    """One approved operation, resolved to the exact argv to execute."""

    operation_id: str
    argv: tuple
    argv_label: str
    description: str
    requires_target: bool = False
    allowed_targets: tuple = ()

    def as_dict(self) -> dict:
        """Public description for ``GET /api/v1/ops`` (argv is a label only)."""
        return {
            "operation_id": self.operation_id,
            "argv_label": self.argv_label,
            "description": self.description,
            "requires_target": self.requires_target,
            "allowed_targets": list(self.allowed_targets),
            "timeout_seconds": DEFAULT_TIMEOUT_SECONDS,
            "max_output_bytes": MAX_OUTPUT_BYTES,
        }


def _entry(operation_id, argv, description, targets=()):
    """Declare one allowlist entry from literals."""
    return Operation(
        operation_id=operation_id,
        argv=tuple(argv),
        argv_label=" ".join(argv),
        description=description,
        requires_target=bool(targets),
        allowed_targets=tuple(targets),
    )


#: The complete allowlist: id -> Operation template. Built once at import time
#: from hard-coded literals; nothing at request time can add to or change it.
ALLOWED_OPERATIONS = {
    "status": _entry(
        "status", [CLAMSCTL, "status"],
        "Container status summary for the compose stack."),
    "monitor": _entry(
        "monitor", [CLAMSCTL, "monitor"],
        "Zero-LLM monitoring report: containers, recent errors, DLQ, planner."),
    "logs": _entry(
        "logs", [CLAMSCTL, "logs"],
        "Recent logs for one service (last 200 lines).", LOG_SERVICES),
    "healthcheck": _entry(
        "healthcheck", [CLAMS, "healthcheck"],
        "Health probe for one role: 0 = healthy.", HEALTHCHECK_ROLES),
}

#: Operations that are deliberately *not* offered. Named only so the refusal
#: message is explicit instead of looking like an oversight.
REFUSED_OPERATIONS = ("down", "nuke", "exec", "start", "stop", "restart",
                      "rebuild", "backup", "migrate", "pause", "resume")


def _reject(reason: str) -> OperationNotAllowed:
    return OperationNotAllowed(reason)


def validate_target(target) -> str:
    """Return ``target`` if it is a safe opaque name, else raise.

    Rejects non-strings, empty or oversized values, anything containing a
    character in :data:`FORBIDDEN_TARGET_CHARS` (``;``, ``|``, ``$``, backticks,
    parentheses, ``/``, quotes, whitespace ...), anything containing a sequence
    in :data:`FORBIDDEN_TARGET_SUBSTRINGS` (``..``, ``$( ``, ``&&`` ...), and
    anything that is not a single plain word.
    """
    if not isinstance(target, str):
        raise _reject(
            "target must be a string, got " + type(target).__name__)
    if not target:
        raise _reject("target must not be empty")
    if len(target) > MAX_TARGET_LENGTH:
        raise _reject("target is too long")
    for bad in FORBIDDEN_TARGET_SUBSTRINGS:
        if bad in target:
            raise _reject(f"target contains a forbidden sequence: {bad!r}")
    for ch in target:
        if ch in FORBIDDEN_TARGET_CHARS or ch.isspace() or ord(ch) < 32:
            raise _reject(f"target contains a forbidden character: {ch!r}")
    if not _TARGET_SHAPE_RE.match(target):
        raise _reject("target must be a single plain word")
    return target


def resolve_operation(op_id, target=None) -> Operation:
    """Resolve ``(op_id, target)`` to a fixed :class:`Operation`.

    Raises :class:`OperationNotAllowed` for an unknown id, free-form command
    text, a target where none is accepted, or a target outside the closed set.
    The returned ``argv`` is always the hard-coded argv of the allowlist entry
    (plus, for ``logs``/``healthcheck``, a target copied verbatim from that
    entry's closed set).
    """
    if not isinstance(op_id, str) or not op_id:
        raise _reject("operation_id must be a non-empty string")
    if len(op_id) > MAX_TARGET_LENGTH:
        raise _reject("operation_id is too long")
    if op_id in REFUSED_OPERATIONS:
        raise _reject(f"operation '{op_id}' is not permitted")
    for ch in op_id:
        if ch in FORBIDDEN_TARGET_CHARS or ch.isspace() or ord(ch) < 32:
            raise _reject(f"operation_id contains a forbidden character: {ch!r}")
    if not _TARGET_SHAPE_RE.match(op_id):
        raise _reject(f"unknown operation_id: {op_id!r}")

    op = ALLOWED_OPERATIONS.get(op_id)
    if op is None:
        raise _reject(f"unknown operation_id: {op_id!r}")

    if target is None or target == "":
        if op.requires_target:
            raise _reject(
                f"operation '{op_id}' requires a target from "
                f"{list(op.allowed_targets)}")
        return op

    validate_target(target)
    if not op.requires_target:
        raise _reject(f"operation '{op_id}' does not accept a target")
    if target not in op.allowed_targets:
        raise _reject(
            f"target '{target}' is not allowed for operation '{op_id}'; "
            f"choose from {list(op.allowed_targets)}")
    # argv is the hard-coded prefix + a member of the closed target set.
    argv = op.argv + (target,)
    return Operation(
        operation_id=op.operation_id,
        argv=argv,
        argv_label=" ".join(argv),
        description=op.description,
        requires_target=True,
        allowed_targets=op.allowed_targets,
    )


def catalog() -> list:
    """The allowlist as plain data, for ``GET /api/v1/ops``."""
    return [op.as_dict() for op in ALLOWED_OPERATIONS.values()]


# ------------------------------------------------------------- redaction
#: Lower-cased fragments that make a key name credential-bearing.
SECRET_KEY_WORDS = ("token", "secret", "passwd", "password", "pwd", "apikey",
                    "api_key", "api-key", "accesskey", "access_key",
                    "access-key", "clientsecret", "client_secret",
                    "client-secret", "authorization", "credential")

#: ``Bearer <credential>``. Both groups so the scheme word survives.
_BEARER_RE = re.compile(r"(?i)(\bbearer[ \t]+)([A-Za-z0-9._\-/+=]{6,256})")

#: Well-known provider key shapes. Every quantifier is bounded so a long run of
#: word characters cannot make the matcher backtrack.
_PROVIDER_KEY_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_\-]{8,64}|gh[pousr]_[A-Za-z0-9]{8,64}"
    r"|xox[baprs]-[A-Za-z0-9\-]{8,64}|AIza[0-9A-Za-z_\-]{20,64})")

_KEY_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz"
                       "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-")
_VALUE_STOP_CHARS = frozenset(" \t\r\n\"'")
_MAX_KEY_SCAN = 64
_MAX_VALUE_SCAN = 512
_MAX_SEPARATORS_PER_LINE = 64


def _is_secret_key(key: str) -> bool:
    lowered = key.lower()
    return any(word in lowered for word in SECRET_KEY_WORDS)


def _redact_key_value_pairs(line: str) -> str:
    """Mask ``key: value`` / ``key=value`` pairs whose key looks secret.

    Deliberately written with bounded scans instead of one nested-quantifier
    regex: a regex like ``[a-z0-9_-]*(?:token|...)`` backtracks once per key
    length at every position, which is quadratic and stalls on a 64 KiB line of
    word characters. This walk is linear and stops after a fixed number of
    separators per line.
    """
    if ":" not in line and "=" not in line:
        return line
    pieces = []
    cursor = 0
    index = 0
    seen = 0
    length = len(line)
    while index < length and seen <= _MAX_SEPARATORS_PER_LINE:
        if line[index] not in ":=":
            index += 1
            continue
        seen += 1
        # key: the word run before the separator, allowing spaces before it
        key_end = index
        while key_end > 0 and line[key_end - 1] in " \t" and index - key_end < 8:
            key_end -= 1
        start = key_end
        floor = max(0, key_end - _MAX_KEY_SCAN)
        while start > floor and line[start - 1] in _KEY_CHARS:
            start -= 1
        key = line[start:key_end]
        after = index + 1
        while after < length and line[after] in " \t":
            after += 1
        if after < length and line[after] in "\"'":
            after += 1
        end = after
        limit = min(length, after + _MAX_VALUE_SCAN)
        while end < limit and line[end] not in _VALUE_STOP_CHARS:
            end += 1
        if key and end > after and _is_secret_key(key):
            pieces.append(line[cursor:after])
            pieces.append(REDACTED)
            cursor = end
            index = end
        else:
            index = max(end, index + 1)
    pieces.append(line[cursor:])
    return "".join(pieces)


def redact_secrets(text: str) -> str:
    """Mask credential-looking values in ``text``. Never raises.

    Handles ``Bearer`` credentials, provider key shapes and ``key: value`` /
    ``key=value`` pairs whose key names a secret. Applied line by line so the
    work stays linear in the size of the captured output.
    """
    if not text:
        return text
    try:
        # Bearer first: otherwise the key/value rule stops at the whitespace
        # after "Bearer" and leaves the credential itself behind.
        out = _BEARER_RE.sub(lambda m: m.group(1) + REDACTED, text)
        out = _PROVIDER_KEY_RE.sub(REDACTED, out)
        if ":" in out or "=" in out:
            out = "\n".join(_redact_key_value_pairs(part)
                            for part in out.split("\n"))
        return out
    except Exception:  # noqa: BLE001 - redaction must never lose the output
        return REDACTED


# ------------------------------------------------------------- execution
def _probe_docker_available() -> bool:
    """Fresh Docker reachability probe; True unless the daemon is down.

    Imported lazily so this module stays importable standalone (see the
    module docstring). A probe that cannot even run must not block dispatch:
    the runner only refuses on a *substantiated* Docker-down answer.
    """
    try:
        from clams.docker_avail import docker_available
        return docker_available()
    except Exception:  # noqa: BLE001 - a broken probe must not eat the command
        return True


def _drain(stream, cap: int, sink: dict) -> None:
    """Read ``stream`` to EOF, keeping at most ``cap`` bytes in ``sink``."""
    total = 0
    kept = bytearray()
    try:
        while True:
            chunk = stream.read1(65536)
            if not chunk:
                break
            total += len(chunk)
            room = cap - len(kept)
            if room > 0:
                kept.extend(chunk[:room])
    except (OSError, ValueError):
        sink["io_error"] = True
    sink["buf"] = kept
    sink["total"] = total


def _kill_tree(proc) -> None:
    """SIGKILL the child's whole process group (falls back to the child).

    The child is started with ``start_new_session=True`` so it leads its own
    group; the group kill also reaps grandchildren (e.g. the ``docker compose
    logs -f`` spawned by ``clamsctl``) that inherit the stdout pipe and would
    otherwise keep the drain thread blocked on EOF past the timeout (#268).
    """
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:  # pragma: no cover - already gone
            pass


def run_operation(op_id, target=None, *, timeout: float = DEFAULT_TIMEOUT_SECONDS,
                  cwd: Optional[str] = None,
                  max_output_bytes: int = MAX_OUTPUT_BYTES) -> dict:
    """Run one allowlisted operation and return its bounded, redacted result.

    The argv comes from :func:`resolve_operation` and is executed with
    ``shell=False``; a failure to resolve raises :class:`OperationNotAllowed`
    before any process is started.

    Returns ``{operation_id, argv_label, exit_code, output, truncated, error}``:
    ``exit_code`` is ``None`` when the process could not be started or was
    killed on timeout; ``output`` is at most ``max_output_bytes`` bytes of
    secret-redacted text with stdout and stderr merged; ``truncated`` says
    whether output was dropped; ``error`` is ``None`` or a short reason.
    """
    op = resolve_operation(op_id, target)

    if not _probe_docker_available():
        # The daemon is definitively unreachable (DOCKER_HOST / socket probe
        # refused): report it directly instead of spawning a child that can
        # only fail the same way. A recovered daemon is seen on the next call
        # because the probe is never cached.
        return {
            "operation_id": op.operation_id,
            "argv_label": op.argv_label,
            "exit_code": None,
            "output": "",
            "truncated": False,
            "error": DOCKER_NOT_RUNNING,
        }

    try:
        budget = float(timeout)
    except (TypeError, ValueError):
        budget = DEFAULT_TIMEOUT_SECONDS
    budget = min(max(budget, 0.1), MAX_TIMEOUT_SECONDS)
    cap = int(max_output_bytes) if max_output_bytes else MAX_OUTPUT_BYTES
    cap = max(0, min(cap, MAX_OUTPUT_BYTES))

    result = {
        "operation_id": op.operation_id,
        "argv_label": op.argv_label,
        "exit_code": None,
        "output": "",
        "truncated": False,
        "error": None,
    }

    try:
        proc = subprocess.Popen(
            list(op.argv),
            shell=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            cwd=cwd or None,
            # own process group, so a timeout kill reaches the whole tree:
            # clamsctl is a shell script whose docker-compose child (e.g.
            # `logs -f`) inherits the stdout pipe — killing only the script
            # left the child streaming, the drain thread blocked on EOF, and
            # the request hanging past its timeout (#268)
            start_new_session=True,
        )
    except FileNotFoundError:
        result["error"] = f"program not found: {op.argv[0]}"
        return result
    except OSError as exc:
        result["error"] = f"could not start operation: {exc.strerror or exc}"
        return result

    sink: dict = {}
    reader = threading.Thread(target=_drain, args=(proc.stdout, cap, sink),
                              daemon=True)
    reader.start()
    try:
        reader.join(budget)
        if reader.is_alive():
            _kill_tree(proc)
            reader.join(2)
            result["error"] = f"timed out after {budget:g}s"
            sink = sink or {}
        else:
            result["exit_code"] = proc.wait(timeout=5)
            if sink.get("io_error"):  # pragma: no cover - defensive
                result["error"] = "failed reading process output"
    finally:
        if proc.poll() is None:  # pragma: no cover - defensive
            _kill_tree(proc)
            proc.wait(timeout=5)
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass

    kept = sink.get("buf") or bytearray()
    total = int(sink.get("total") or 0)
    result["truncated"] = total > cap
    result["output"] = redact_secrets(bytes(kept).decode("utf-8", "replace"))
    return result
