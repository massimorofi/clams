"""The admin tool's own memory of a root: ``<root>/.clams-admin/state.json``.

Three questions have exactly one answer, and this module is the only place that
knows it:

1. *What was the canonical default Compose?*  A byte-for-byte copy is preserved
   at ``<root>/.clams-admin/base/docker-compose.yml`` **before the first
   transformation**, and only when it is not already there. Nothing but
   ``--rebase-base`` ever rewrites it, so it survives every apply and every
   ``git pull`` that upgrades the tracked default.
2. *What did we generate last?*  ``last_generated_compose_sha256`` is the digest
   of the effective ``docker-compose.yml`` the previous apply wrote.
3. *Which config produced it?*  ``last_config_sha256`` is the digest of the
   deployment document that was applied.

Those three digests are what make ``apply`` safe:

* the effective Compose is **always regenerated from the preserved base plus the
  current config** (:func:`render_effective`), never by editing the previously
  generated file, so lowering the executor count removes exactly the surplus
  generated services and re-applying the same config is byte-identical;
* if the file on disk is neither what we generated nor the default we preserved,
  :func:`check_drift` stops the apply *before a single byte is written*, prints
  a unified diff and the recovery options (:func:`reset_to_default`,
  :func:`rebase_base`).

Stdlib-only, like the rest of :mod:`clams_admin`.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from . import compose_gen
from .errors import AdminError

__all__ = [
    "STATE_DIRNAME",
    "STATE_FILENAME",
    "STATE_RELPATH",
    "BASE_DIRNAME",
    "BASE_COMPOSE_RELPATH",
    "COMPOSE_RELPATH",
    "SCHEMA_VERSION",
    "DOCKER_SKIP_MESSAGE",
    "DOCKER_OK_MESSAGE",
    "EXIT_DRIFT",
    "EXIT_COMPOSE_INVALID",
    "AdminState",
    "StateDriftError",
    "BaseMismatchError",
    "EffectiveDriftError",
    "ComposeValidationError",
    "sha256_text",
    "sha256_file",
    "state_dir",
    "state_path",
    "base_dir",
    "base_compose_path",
    "base_sha256",
    "compose_path",
    "load",
    "save",
    "config_sha256",
    "canonical_default_text",
    "preserve_base",
    "read_base",
    "render_effective",
    "looks_generated",
    "unified_diff",
    "recovery_options",
    "check_drift",
    "reset_to_default",
    "rebase_base",
    "docker_available",
    "validate_compose",
    "build_document",
    "stamp",
]

# --------------------------------------------------------------------------
# paths
# --------------------------------------------------------------------------
STATE_DIRNAME = ".clams-admin"
STATE_FILENAME = "state.json"
BASE_DIRNAME = "base"
BASE_FILENAME = "docker-compose.yml"

#: ``<root>/.clams-admin/state.json``
STATE_RELPATH = f"{STATE_DIRNAME}/{STATE_FILENAME}"
#: ``<root>/.clams-admin/base/docker-compose.yml`` - the preserved default
BASE_COMPOSE_RELPATH = f"{STATE_DIRNAME}/{BASE_DIRNAME}/{BASE_FILENAME}"
#: ``<root>/docker-compose.yml`` - the effective Compose ``apply`` writes
COMPOSE_RELPATH = "docker-compose.yml"

SCHEMA_VERSION = 1

EXIT_DRIFT = 4
EXIT_COMPOSE_INVALID = 6

#: printed verbatim (as a ``note:`` line) when the ``docker`` binary is absent
DOCKER_SKIP_MESSAGE = "docker compose config: skipped (docker not available)"
DOCKER_OK_MESSAGE = "docker compose config: ok"


def stamp() -> str:
    """UTC timestamp used in the state document (second resolution)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------
# digests
# --------------------------------------------------------------------------
def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: Path | str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# --------------------------------------------------------------------------
# the document
# --------------------------------------------------------------------------
@dataclass
class AdminState:
    """What ``apply`` last did, and the digests that make the next apply safe."""

    schema_version: int = SCHEMA_VERSION
    applied_at: str = ""
    root: str = ""
    deployment: str = "clams"
    executor_count: int = 1
    #: sha256 of ``<root>/.clams-admin/base/docker-compose.yml``
    base_compose_sha256: str = ""
    #: sha256 of the effective Compose written by the last apply
    last_generated_compose_sha256: str = ""
    #: sha256 of the deployment document the last apply used
    last_config_sha256: str = ""
    #: ``relpath -> {sha256, bytes, secret}`` for every file the last apply wrote
    files: dict[str, Any] = field(default_factory=dict)
    next_commands: list[str] = field(
        default_factory=lambda: ["./clamsctl rebuild", "./clamsctl status"]
    )
    extra: dict[str, Any] = field(default_factory=dict)

    # -- paths ---------------------------------------------------------------
    @classmethod
    def paths(cls, root: Path | str) -> dict[str, Path]:
        root = Path(root)
        return {
            "state": state_path(root),
            "base": base_compose_path(root),
            "compose": compose_path(root),
        }

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        extra = data.pop("extra", {}) or {}
        data.update(extra)
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "AdminState":
        known = {f for f in cls.__dataclass_fields__ if f != "extra"}  # type: ignore[attr-defined]
        kwargs = {key: value for key, value in data.items() if key in known}
        extra = {key: value for key, value in data.items() if key not in known}
        kwargs["extra"] = extra
        return cls(**kwargs)


def state_dir(root: Path | str) -> Path:
    return Path(root) / STATE_DIRNAME


def state_path(root: Path | str) -> Path:
    return state_dir(root) / STATE_FILENAME


def base_dir(root: Path | str) -> Path:
    return state_dir(root) / BASE_DIRNAME


def base_compose_path(root: Path | str) -> Path:
    return base_dir(root) / BASE_FILENAME


def compose_path(root: Path | str) -> Path:
    return Path(root) / COMPOSE_RELPATH


# --------------------------------------------------------------------------
# load / save
# --------------------------------------------------------------------------
def load(root: Path | str) -> Optional[AdminState]:
    """Read ``state.json`` (``None`` when absent or unreadable)."""
    path = state_path(root)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return AdminState.from_dict(data)


def save(root: Path | str, state: AdminState) -> Path:
    """Atomically write ``state.json`` (temp file + ``os.replace``)."""
    path = state_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(state.to_dict(), indent=2, sort_keys=False, ensure_ascii=False) + "\n"
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    return path


def build_document(
    *,
    root: Path | str,
    deployment: Any,
    files: Mapping[str, Mapping[str, Any]],
    base_sha256: str,
    generated_sha256: str,
    config_sha: str,
    executor_count: int,
    now: Optional[str] = None,
) -> str:
    """The JSON payload of ``state.json`` (sorted keys off, stable formatting)."""
    document = {
        "schema_version": SCHEMA_VERSION,
        "applied_at": now or stamp(),
        "deployment": getattr(getattr(deployment, "admin", None), "name", None)
        or getattr(deployment, "name", None)
        or "clams",
        "executor_count": int(executor_count),
        "root": str(Path(root)),
        "base_compose_sha256": base_sha256,
        "last_generated_compose_sha256": generated_sha256,
        "last_config_sha256": config_sha,
        "files": dict(files),
        "next_commands": ["./clamsctl rebuild", "./clamsctl status"],
    }
    return json.dumps(document, indent=2, sort_keys=False, ensure_ascii=False) + "\n"


def config_sha256(deployment: Any) -> str:
    """Digest of the deployment document that produced this apply.

    Canonical JSON of the *full* document (secrets included, as a digest only):
    the same config always hashes to the same value, any change to any setting
    changes it.
    """
    if hasattr(deployment, "to_dict"):
        data = deployment.to_dict(include_secrets=True)
    else:
        data = dict(deployment or {})
    canonical = json.dumps(data, sort_keys=True, ensure_ascii=False, default=str)
    return sha256_text(canonical)


# --------------------------------------------------------------------------
# the preserved base
# --------------------------------------------------------------------------
def canonical_default_text(root: Path | str, deployment: Any = None) -> str:
    """The canonical default Compose for ``root``.

    The tracked ``<root>/docker-compose.yml`` when it exists; otherwise the
    built-in single-executor default topology (the shape the tracked file has).
    """
    path = compose_path(root)
    if path.is_file():
        return path.read_text(encoding="utf-8")
    return compose_gen.render(deployment if deployment is not None else compose_gen.default_config())


def preserve_base(
    root: Path | str,
    *,
    text: Optional[str] = None,
    deployment: Any = None,
) -> tuple[Path, bool]:
    """Copy the canonical default to ``.clams-admin/base/docker-compose.yml``.

    **Only if absent** - the preserved base is created once, before the first
    transformation, and never silently overwritten. Returns ``(path, created)``.
    """
    path = base_compose_path(root)
    if path.is_file():
        return path, False
    body = text if text is not None else canonical_default_text(root, deployment)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(body, encoding="utf-8")
    os.replace(tmp, path)
    return path, True


def read_base(root: Path | str) -> Optional[str]:
    """The preserved base text, or ``None`` when nothing has been preserved."""
    path = base_compose_path(root)
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8")


def base_sha256(root: Path | str) -> str:
    text = read_base(root)
    return "" if text is None else sha256_text(text)


# --------------------------------------------------------------------------
# regeneration
# --------------------------------------------------------------------------
def render_effective(deployment: Any, base_text: Optional[str] = None) -> str:
    """The effective Compose: the preserved default topology + the current config.

    The whole document is rendered from the canonical default topology (what the
    preserved base *is*) with the config applied on top. Crucially, neither the
    file currently on disk nor the generated content of the base is an input:
    splicing into a previously generated document is exactly what would leave
    ``claudio-executor-2`` behind after ``N=3 -> N=1``. Regenerating from
    scratch is what makes both guarantees hold:

    * lowering the executor count removes exactly the surplus generated
      services, because nothing of the previous output survives; and
    * re-applying the same config is byte-identical, because the render is a
      pure function of topology + config - no clock, no randomness, no reads.

    ``base_text`` is accepted so callers pass the base explicitly (and so a base
    that was mistakenly preserved from a generated file is visible here); it is
    never spliced. Drift against it is :func:`check_drift`'s job.
    """
    del base_text  # deliberately unused: the effective file is never spliced
    return compose_gen.render(deployment)


# --------------------------------------------------------------------------
# drift
# --------------------------------------------------------------------------
class StateDriftError(AdminError):
    """The Compose on disk is not what this tool wrote. Nothing was changed.

    Carries the unified diff an operator needs and the recovery options.
    """

    exit_code = EXIT_DRIFT

    def __init__(
        self,
        message: str,
        *,
        file: Optional[str] = None,
        diff: str = "",
        recovery: Sequence[str] = (),
        corrective_action: Optional[str] = None,
        details: Optional[list[str]] = None,
    ) -> None:
        super().__init__(
            message,
            file=file,
            corrective_action=corrective_action,
            details=list(details or []),
        )
        self.diff = diff
        self.recovery = list(recovery)

    def as_lines(self) -> list[str]:
        lines = super().as_lines()
        if self.diff:
            lines.append("  diff (expected -> on disk):")
            lines.extend(f"  {line}" for line in self.diff.rstrip("\n").splitlines())
        if self.recovery:
            lines.append("  recovery options:")
            lines.extend(f"    - {option}" for option in self.recovery)
        return lines


class BaseMismatchError(StateDriftError):
    """The tracked default Compose differs from the preserved base (upgrade)."""


class EffectiveDriftError(StateDriftError):
    """The effective Compose was edited by hand after the last apply."""


class ComposeValidationError(AdminError):
    """``docker compose config`` rejected the generated Compose."""

    exit_code = EXIT_COMPOSE_INVALID


def looks_generated(text: str) -> bool:
    """Does ``text`` carry the managed-region markers this tool always emits?"""
    return (
        compose_gen.MARKER_BEGIN in text
        and compose_gen.MARKER_END in text
    )


def unified_diff(expected: str, actual: str, *, expected_label: str, actual_label: str) -> str:
    """A unified diff, or ``""`` when the two texts are identical."""
    if expected == actual:
        return ""
    return "\n".join(
        difflib.unified_diff(
            expected.splitlines(),
            actual.splitlines(),
            fromfile=expected_label,
            tofile=actual_label,
            lineterm="",
            n=3,
        )
    )


def recovery_options(root: Path | str) -> list[str]:
    """The three ways out of a drift stop, in the order an operator wants them."""
    root = Path(root)
    return [
        f"accept the file on disk as the new default: "
        f"clams-admin apply --rebase-base --yes --root {root}",
        f"restore the preserved default Compose (overwrites {COMPOSE_RELPATH}): "
        f"clams-admin apply --reset-to-default --yes --root {root}",
        f"or fix the file yourself (git checkout -- {COMPOSE_RELPATH}) and re-run "
        f"clams-admin apply --yes --root {root}",
    ]


def check_drift(root: Path | str, state: Optional[AdminState], deployment: Any) -> None:
    """Stop (raise) when the Compose on disk is not what we generated.

    Called *before* any write, so a stop leaves every file untouched:

    * the preserved base on disk no longer matches ``base_compose_sha256``;
    * the effective Compose differs from ``last_generated_compose_sha256`` and
      is not a generated document -> the tracked default was replaced (upgrade);
    * the effective Compose differs from ``last_generated_compose_sha256`` and
      carries our markers -> it was edited by hand.
    """
    if state is None or not state.last_generated_compose_sha256:
        return
    root = Path(root)
    base_text = read_base(root)

    if base_text is not None and state.base_compose_sha256:
        disk_base = sha256_text(base_text)
        if disk_base != state.base_compose_sha256:
            raise BaseMismatchError(
                "base mismatch: the preserved default Compose differs from the "
                "hash recorded in state.json",
                file=str(base_compose_path(root)),
                diff=unified_diff(
                    "", base_text,
                    expected_label="state.json base_compose_sha256",
                    actual_label=BASE_COMPOSE_RELPATH,
                ),
                recovery=recovery_options(root),
                corrective_action="run `clams-admin apply --rebase-base` to adopt it, "
                                  "or `--reset-to-default` to go back",
            )

    path = compose_path(root)
    if not path.is_file():
        return
    disk_text = path.read_text(encoding="utf-8")
    if sha256_text(disk_text) == state.last_generated_compose_sha256:
        return

    if not looks_generated(disk_text):
        raise BaseMismatchError(
            "base mismatch: the tracked default Compose on disk differs from the "
            "preserved base (the default was changed or upgraded after it was preserved)",
            file=str(path),
            diff=unified_diff(
                base_text or "", disk_text,
                expected_label=BASE_COMPOSE_RELPATH,
                actual_label=f"{COMPOSE_RELPATH} (on disk)",
            ),
            recovery=recovery_options(root),
            corrective_action="run `clams-admin apply --rebase-base` to adopt the new "
                              "default, or `--reset-to-default` to restore the preserved one",
        )

    intended = render_effective(deployment, base_text)
    raise EffectiveDriftError(
        "drift: docker-compose.yml was edited after the last apply "
        "(its hash differs from last_generated_compose_sha256)",
        file=str(path),
        diff=unified_diff(
            intended, disk_text,
            expected_label="regenerated from base + config",
            actual_label=f"{COMPOSE_RELPATH} (on disk)",
        ),
        recovery=recovery_options(root),
        corrective_action="revert the manual edit, or adopt it with "
                          "`clams-admin apply --rebase-base --yes`",
    )


# --------------------------------------------------------------------------
# recovery actions
# --------------------------------------------------------------------------
def reset_to_default(root: Path | str, state: Optional[AdminState] = None) -> str:
    """Overwrite the effective Compose with the preserved default text.

    Returns the restored text. ``last_generated_compose_sha256`` is re-pointed at
    the default so the next apply sees an untouched file instead of new drift.
    """
    root = Path(root)
    text = read_base(root)
    if text is None:
        text = canonical_default_text(root)
        preserve_base(root, text=text)
    path = compose_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)

    state = state or load(root) or AdminState()
    state.base_compose_sha256 = sha256_text(text)
    state.last_generated_compose_sha256 = sha256_text(text)
    state.applied_at = stamp()
    state.root = str(root)
    state.extra["reset_at"] = state.applied_at
    save(root, state)
    return text


def rebase_base(root: Path | str, state: Optional[AdminState] = None) -> str:
    """Adopt the Compose currently on disk as the new preserved base.

    This is the deliberate "the default was upgraded, accept it" action: it is the
    only thing allowed to replace ``.clams-admin/base/docker-compose.yml``.
    """
    root = Path(root)
    path = compose_path(root)
    text = path.read_text(encoding="utf-8") if path.is_file() else canonical_default_text(root)
    base = base_compose_path(root)
    base.parent.mkdir(parents=True, exist_ok=True)
    tmp = base.with_suffix(base.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, base)

    state = state or load(root) or AdminState()
    state.base_compose_sha256 = sha256_text(text)
    state.last_generated_compose_sha256 = sha256_text(text)
    state.applied_at = stamp()
    state.root = str(root)
    state.extra["rebased_at"] = state.applied_at
    save(root, state)
    return text


# --------------------------------------------------------------------------
# optional docker compose validation hook
# --------------------------------------------------------------------------
def docker_available() -> bool:
    return shutil.which("docker") is not None


def validate_compose(path: Path | str, root: Path | str) -> tuple[str, str]:
    """Run ``docker compose config -q`` over ``path``.

    Returns ``(status, detail)`` with ``status`` in ``{"skipped", "ok", "failed"}``.
    Without the docker binary the hook is *skipped*, never faked: the caller
    prints :data:`DOCKER_SKIP_MESSAGE` verbatim so the operator knows the check
    did not run.
    """
    binary = shutil.which("docker")
    if not binary:
        return "skipped", DOCKER_SKIP_MESSAGE
    path, root = Path(path), Path(root)
    argv = [binary, "compose", "-p", "clams", "-f", str(path), "config", "-q"]
    try:
        proc = subprocess.run(
            argv, cwd=str(root), capture_output=True, text=True, timeout=120
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return "failed", f"docker compose config: could not run ({exc})"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        return "failed", detail or f"docker compose config exited {proc.returncode}"
    return "ok", DOCKER_OK_MESSAGE
