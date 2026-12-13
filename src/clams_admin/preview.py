"""Build the effective write plan and render it for humans (writes nothing).

``preview`` and ``apply`` share everything in this module: :func:`build_plan`
produces the single :class:`~clams_admin.writer.WritePlan` that contains every
file ``apply`` would create (env files, generated agent configs, the effective
``docker-compose.yml`` and the local state file), and the ``describe_*`` helpers
turn that plan into the printable summary.

Nothing here touches the workspace except by reading files that already exist.
Stdlib-only.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

from . import adminconfig, compose_gen, render_agent_config, render_env, state, writer
from .errors import AdminError
from .model import Deployment
from .secrets import MASK

__all__ = [
    "COMPOSE_RELPATH",
    "STATE_RELPATH",
    "SECRET_KEY_PATTERNS",
    "SOURCE_PREFIX",
    "DOCS_DIR",
    "README_NAME",
    "DOCS_REVERIFICATION_TITLE",
    "is_source_conflict",
    "is_docs_conflict",
    "detect_docs_reverification",
    "docs_reverification_step",
    "load_deployment_file",
    "build_plan",
    "redacted_summary",
    "render_summary_table",
    "planned_files",
    "compose_diff",
    "describe",
]

#: The effective compose document ``apply`` writes at the root.
COMPOSE_RELPATH = "docker-compose.yml"
#: The admin tool's own record of what it last applied.
STATE_RELPATH = ".clams-admin/state.json"

#: Any setting whose (dotted) name matches one of these is treated as a secret.
SECRET_KEY_PATTERNS = ("token", "api_key", "apikey", "secret", "password", "auth_key")


def _is_secret_key(key: str) -> bool:
    lowered = key.lower()
    return any(pattern in lowered for pattern in SECRET_KEY_PATTERNS)


def is_secret_name(key: str) -> bool:
    """Public helper: would ``key`` be masked in a summary?"""
    return _is_secret_key(key)


# --------------------------------------------------------------------------
# loading
# --------------------------------------------------------------------------
def load_deployment_file(path: Path | str) -> Deployment:
    """Load a deployment document from an explicit path (json/yaml/toml)."""
    from .serialization import load_document

    p = Path(path)
    if not p.is_file():
        raise AdminError(
            f"config file not found: {p}",
            file=str(p),
            corrective_action=(
                f"create it with `clams-admin configure --config {p} --non-interactive --yes`"
            ),
        )
    try:
        data = load_document(p)
    except Exception as exc:
        raise AdminError(
            f"could not parse config file: {p}",
            file=str(p),
            corrective_action=f"fix the syntax ({type(exc).__name__}: {exc})",
        ) from exc
    if not isinstance(data, dict):
        raise AdminError(
            f"{p} must contain an object at the top level",
            file=str(p),
            corrective_action=f"wrap the contents of {p} in {{...}}",
        )
    return Deployment.from_dict(data)


def default_config_path(root: Path | str) -> Path:
    """``<root>/.clams-admin/config.json``."""
    return adminconfig.config_path(root)


# --------------------------------------------------------------------------
# the plan
# --------------------------------------------------------------------------
_EXECUTOR_LABEL_RE = re.compile(r"^executor-(\d+) env$")


def state_document(
    deployment: Deployment,
    root: Path,
    items: Sequence[writer.WriteItem],
    *,
    now: Optional[str] = None,
    compose_text: str = "",
) -> str:
    """The JSON payload written to ``<root>/.clams-admin/state.json``.

    Beyond the per-file digests it records the three hashes
    :mod:`clams_admin.state` needs to detect drift on the next apply: the
    preserved base, the effective Compose this run generated, and the config
    that produced it.
    """
    root = Path(root)
    files: dict[str, Any] = {}
    for item in items:
        rel = _rel(item.path, root)
        files[rel] = {
            "sha256": hashlib.sha256(item.text.encode("utf-8")).hexdigest(),
            "bytes": len(item.text.encode("utf-8")),
            "secret": bool(item.secret),
        }
    base_text = state.read_base(root)
    return state.build_document(
        root=root,
        deployment=deployment,
        files=files,
        base_sha256="" if base_text is None else state.sha256_text(base_text),
        generated_sha256=state.sha256_text(compose_text) if compose_text else "",
        config_sha=state.config_sha256(deployment),
        executor_count=render_env.executor_count(deployment),
        now=now,
    )


def _rel(path: Path | str, root: Path) -> str:
    p = Path(path)
    try:
        return str(p.relative_to(root))
    except ValueError:
        return str(p)


def build_plan(
    deployment: Deployment,
    root: Path | str,
    *,
    template_root: Optional[Path | str] = None,
    now: Optional[str] = None,
) -> tuple[writer.WritePlan, render_env.TokenBundle]:
    """Every file ``apply`` would write, in one atomic plan.

    Order: root env, planner env, one env per executor, the generated agent
    configs, the effective compose document and finally the state file.
    """
    root = Path(root)
    env_plan, bundle = render_env.plan(deployment, root)
    agent_plan, _specs = render_agent_config.plan(
        deployment, root, tokens=bundle, template_root=template_root
    )

    items: list[writer.WriteItem] = []
    for item in env_plan.items:
        if _EXECUTOR_LABEL_RE.match(item.label or ""):
            # render_env already chose the file name (instance 1 keeps the
            # unsuffixed name that compose_gen's env_file_for references);
            # only rebase it onto the deployment root. Renaming here with a
            # different convention makes `docker compose config` reject the
            # generated Compose for a missing env file.
            item = writer.WriteItem(
                path=root / Path(item.path).name,
                text=item.text,
                secret=item.secret,
                label=item.label,
            )
        items.append(item)
    items.extend(agent_plan.items)

    # Always regenerated from the preserved default topology plus the current
    # config - never by editing whatever docker-compose.yml is on disk.
    compose_text = state.render_effective(deployment, state.read_base(root))
    items.append(
        writer.WriteItem(
            path=root / COMPOSE_RELPATH, text=compose_text, secret=False, label="compose"
        )
    )
    items.append(
        writer.WriteItem(
            path=root / STATE_RELPATH,
            text=state_document(deployment, root, items, now=now, compose_text=compose_text),
            secret=False,
            label="state",
        )
    )

    plan = writer.plan(root)
    plan.items = items
    return plan, bundle


def planned_files(plan: writer.WritePlan, root: Optional[Path | str] = None) -> list[str]:
    """Sorted, root-relative paths the plan would write."""
    base = Path(root) if root is not None else plan.root
    return sorted(_rel(item.path, base) for item in plan.items)


# --------------------------------------------------------------------------
# redacted summary
# --------------------------------------------------------------------------
def _stringify(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return ", ".join(str(v) for v in value) if value else "(empty)"
    if value is None:
        return "(unset)"
    if value == "":
        return "(empty)"
    return str(value)


def redacted_summary(deployment: Deployment) -> list[tuple[str, str, str]]:
    """``(section, setting, value)`` rows with every secret replaced by ``****``."""
    document = deployment.to_dict(include_secrets=True)
    rows: list[tuple[str, str, str]] = []

    def walk(prefix: str, node: Any) -> None:
        if isinstance(node, Mapping):
            for key, value in node.items():
                if key == "extra" and not value:
                    continue
                dotted = f"{prefix}.{key}" if prefix else str(key)
                if isinstance(value, Mapping):
                    walk(dotted, value)
                elif isinstance(value, list) and value and isinstance(value[0], Mapping):
                    for index, entry in enumerate(value, start=1):
                        walk(f"{dotted}[{index}]", entry)
                else:
                    name = str(key)
                    shown = MASK if _is_secret_key(name) else _stringify(value)
                    rows.append((prefix or "deployment", dotted, shown))

    walk("", {k: v for k, v in document.items() if k not in {"schema_version", "extra"}})
    return rows


def render_summary_table(rows: Sequence[tuple[str, str, str]]) -> str:
    """Fixed-width text table of the redacted settings."""
    if not rows:
        return "(no settings)"
    width_key = min(max(len(name) for _, name, _ in rows), 46)
    width_key = max(width_key, 12)
    lines = [f"  {'SETTING'.ljust(width_key)}  VALUE", f"  {'-' * width_key}  {'-' * 24}"]
    current = None
    for section, name, value in rows:
        if section != current:
            lines.append(f"  [{section}]")
            current = section
        lines.append(f"  {name.ljust(width_key)}  {value}")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# compose diff
# --------------------------------------------------------------------------
_SERVICE_RE = re.compile(r"^  ([A-Za-z0-9_.][A-Za-z0-9_.-]*):\s*(#.*)?$", re.M)
_PUBLISHED_RE = re.compile(r"""published:\s*"?(\d+)""", re.M)
_MAPPING_RE = re.compile(r"""[\w.\-]+:\d+(?::\d+)?""")


def _host_port(token: str) -> Optional[int]:
    """``127.0.0.1:1072:8100`` / ``1075:8200`` -> the published host port."""
    parts = token.split(":")
    if len(parts) not in (2, 3):
        return None
    if not parts[0].replace(".", "").isdigit():
        return None
    candidate = parts[1] if len(parts) == 3 else parts[0]
    return int(candidate) if candidate.isdigit() else None


def _ports_in(text: str) -> list[int]:
    ports: set[int] = set()
    for line in text.splitlines():
        for match in _PUBLISHED_RE.finditer(line):
            ports.add(int(match.group(1)))
        if "port" not in line.lower():
            continue
        for token in _MAPPING_RE.findall(line):
            host = _host_port(token)
            if host:
                ports.add(host)
    return sorted(ports)
def _services_in(text: str) -> list[str]:
    """Service names declared under the top level ``services:`` block."""
    lines = text.splitlines()
    try:
        start = next(i for i, line in enumerate(lines) if line.rstrip() == "services:")
    except StopIteration:
        return []
    names: list[str] = []
    for line in lines[start + 1:]:
        if line and not line.startswith((" ", "\t", "#")):
            break
        match = _SERVICE_RE.match(line)
        if match:
            names.append(match.group(1))
    return names



def _delta(before: Iterable[str], after: Iterable[str]) -> tuple[list[str], list[str]]:
    a, b = set(before), set(after)
    return sorted(b - a), sorted(a - b)


def compose_diff(existing_text: Optional[str], planned_text: str) -> list[str]:
    """Human readable service/port diff between the current and planned compose."""
    before_services = _services_in(existing_text) if existing_text else []
    after_services = _services_in(planned_text)
    before_ports = _ports_in(existing_text) if existing_text else []
    after_ports = _ports_in(planned_text)

    added_s, removed_s = _delta(before_services, after_services)
    added_p, removed_p = _delta(before_ports, after_ports)

    lines: list[str] = []
    if not existing_text:
        lines.append(f"  compose: no existing {COMPOSE_RELPATH}; a full one will be written")
    if not added_s and not removed_s:
        lines.append(f"  services: unchanged ({len(after_services)} total)")
    else:
        if added_s:
            lines.append("  services: + " + ", ".join(added_s))
        if removed_s:
            lines.append("  services: - " + ", ".join(removed_s))
    if not added_p and not removed_p:
        lines.append(f"  ports: unchanged ({', '.join(str(p) for p in after_ports) or 'none'})")
    else:
        if added_p:
            lines.append("  ports: + " + ", ".join(str(p) for p in added_p))
        if removed_p:
            lines.append("  ports: - " + ", ".join(str(p) for p in removed_p))
    return lines


# --------------------------------------------------------------------------
# source/docs co-conflict detection (landing conflict resolution)
# --------------------------------------------------------------------------
#: A landing conflict path counts as *source* when it lives under this prefix.
SOURCE_PREFIX = "src/"
#: Documentation lives in this directory ...
DOCS_DIR = "docs"
#: ... plus the top-level README.
README_NAME = "README.md"
#: Heading of the re-verification step surfaced in preview/wizard output.
DOCS_REVERIFICATION_TITLE = "Docs re-verification"


def _conflict_parts(path: Path | str) -> tuple[str, ...]:
    """Normalized path segments of one conflict entry (posix, no leading ``./``)."""
    text = str(path).replace("\\", "/").strip().lstrip("./")
    return tuple(part for part in text.split("/") if part)


def is_source_conflict(path: Path | str) -> bool:
    """True when ``path`` is a source file (lives under ``src/``)."""
    parts = _conflict_parts(path)
    return len(parts) > 1 and parts[0] == SOURCE_PREFIX.rstrip("/")


def is_docs_conflict(path: Path | str) -> bool:
    """True when ``path`` is documentation: ``README.md`` or a ``docs/*.md`` file."""
    parts = _conflict_parts(path)
    if parts == (README_NAME,):
        return True
    return len(parts) > 1 and parts[0] == DOCS_DIR and parts[-1].endswith(".md")


def detect_docs_reverification(conflicts: Iterable[Path | str]) -> list[str]:
    """Doc paths needing re-verification when a landing co-conflicts source and docs.

    A landing's *conflict set* mixes concerns when it contains at least one
    source file (under ``src/``) **and** at least one documentation file
    (``README.md`` or ``docs/*.md``): resolving the code conflicts silently
    invalidates the docs, so the conflicting docs are flagged for explicit
    re-verification against the resolved code. Source-only or docs-only
    conflict sets return an empty list — no step is emitted.
    """
    source_seen = False
    docs: list[str] = []
    for conflict in conflicts or ():
        if is_source_conflict(conflict):
            source_seen = True
        elif is_docs_conflict(conflict):
            text = str(conflict)
            if text not in docs:
                docs.append(text)
    if not source_seen or not docs:
        return []
    return sorted(set(docs))


def docs_reverification_step(conflicts: Iterable[Path | str] | None) -> Optional[list[str]]:
    """The printable ``Docs re-verification`` step, or ``None`` when not needed.

    Shared by :func:`describe` and the configure wizard so both surfaces emit
    the identical step for a landing whose conflict set co-conflicts source
    and documentation.
    """
    if conflicts is None:
        return None
    docs = detect_docs_reverification(conflicts)
    if not docs:
        return None
    lines = [
        DOCS_REVERIFICATION_TITLE,
        "  The landing's conflict set mixes source and documentation changes.",
        "  Re-verify these docs against the resolved code:",
    ]
    lines.extend(f"    - {doc}" for doc in docs)
    return lines


# --------------------------------------------------------------------------
# one-shot rendering (used by ``clams-admin preview``)
# --------------------------------------------------------------------------
def describe(
    deployment: Deployment,
    root: Path | str,
    plan: Optional[writer.WritePlan] = None,
    *,
    template_root: Optional[Path | str] = None,
    conflicts: Optional[Iterable[Path | str]] = None,
) -> str:
    """The full printable preview: summary table, file list, compose diff.

    ``conflicts`` optionally carries the landing's conflict set; when it
    co-conflicts source and documentation the preview appends an explicit
    ``Docs re-verification`` step listing the affected doc paths.
    """
    root = Path(root)
    if plan is None:
        plan, _bundle = build_plan(deployment, root, template_root=template_root)

    existing_compose = root / COMPOSE_RELPATH
    current = existing_compose.read_text(encoding="utf-8") if existing_compose.is_file() else None

    out: list[str] = []
    out.append("Effective settings (secrets redacted)")
    out.append(render_summary_table(redacted_summary(deployment)))
    out.append("")
    out.append("Files apply would write")
    for rel in planned_files(plan, root):
        marker = " [secret 0o600]" if any(
            _rel(i.path, root) == rel and i.secret for i in plan.items
        ) else ""
        out.append(f"  {rel}{marker}")
    out.append("")
    out.append("Compose service/port diff")
    out.extend(compose_diff(current, compose_gen.render(deployment)))
    step = docs_reverification_step(conflicts)
    if step:
        out.append("")
        out.extend(step)
    return "\n".join(out)


# --------------------------------------------------------------------------
# writing the config document itself (used by ``configure``)
# --------------------------------------------------------------------------
def save_deployment_file(path: Path | str, deployment: Deployment, *, backup: bool = True) -> Path:
    """Atomically write the deployment document (secrets included).

    The document is the admin tool's memory of the deployment; the tokens it
    generated have to survive a ``configure -> validate`` round trip, so they are
    serialised here (unlike :func:`clams_admin.adminconfig.save_deployment`,
    which deliberately drops them).
    """
    import os
    import shutil

    from .serialization import dump_document

    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    text = dump_document(p, deployment.to_dict(include_secrets=True))
    if backup and p.is_file():
        shutil.copy2(p, p.with_name(p.name + ".bak"))
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, p)
    return p


def apply_plan(
    plan: writer.WritePlan, *, overwrite: bool = True, dry_run: bool = False
) -> writer.WriteReport:
    """Run the plan through the atomic writer (which rolls back on partial failure)."""
    return writer.apply(plan, overwrite=overwrite, backup=True, dry_run=dry_run)
