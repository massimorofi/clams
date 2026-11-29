"""Read model for the admin TUI: the live configuration as a flat table.

Effective value layering (same precedence the planner/API use):

    code default  <  root .env  <  runtime_state.settings_overrides

Pure and import-cheap: it only reads files and consumes already-fetched API
payloads, so it is fully testable without a terminal or a running stack.
"""
from __future__ import annotations

from dataclasses import dataclass, field as dc_field
from pathlib import Path
from typing import Any, Optional

from clams.config import EDITABLE_SETTINGS, SETTINGS_GROUPS, Settings, is_secret_field

from ..envfile import EnvFile

__all__ = ["FieldRow", "StatusInfo", "ConfigModel", "build_model", "env_key"]

#: source labels shown in the table
SRC_DEFAULT = "default"
SRC_ENV = ".env"
SRC_OVERRIDE = "override"


def env_key(name: str) -> str:
    """Settings field -> its CLAMS_* env var name (pydantic env_prefix)."""
    return "CLAMS_" + name.upper()


def _field_types() -> dict[str, type]:
    out: dict[str, type] = {}
    for name, f in Settings.model_fields.items():
        ann = f.annotation
        out[name] = bool if ann is bool else (
            int if ann is int else float if ann is float else str)
    return out


def parse_env_value(raw: str, typ: type) -> Any:
    """Parse a .env string the way pydantic-settings would (close enough)."""
    if typ is bool:
        return raw.strip().lower() in ("1", "true", "yes", "on")
    if typ is int:
        return int(raw.strip())
    if typ is float:
        return float(raw.strip())
    return raw


def _display(name: str, value: Any, secret: bool) -> str:
    if secret:
        return "••••••" if value not in (None, "") else "(unset)"
    if value is None:
        return "(unset)"
    if isinstance(value, bool):
        return "True" if value else "False"
    return str(value)


@dataclass(frozen=True)
class FieldRow:
    name: str
    group: str
    label: str
    value: Any            # effective value, typed
    display: str          # renderable, secrets masked
    source: str           # default | .env | override
    editable: bool        # runtime-editable via settings_patch
    secret: bool
    env_key: str
    typ: type             # for the edit dialog's validation


@dataclass
class StatusInfo:
    api_ok: bool = False
    api_url: str = ""
    error: str = ""
    paused: bool = False
    executors_live: int = 0
    overrides: dict[str, Any] = dc_field(default_factory=dict)

    def summary(self) -> str:
        if not self.api_ok:
            why = f" ({self.error})" if self.error else ""
            return f"API unreachable{why} — showing .env + defaults"
        state = "PAUSED" if self.paused else "running"
        return (f"{self.api_url} · planner {state} · "
                f"{self.executors_live} executor(s) live · "
                f"{len(self.overrides)} override(s)")


@dataclass
class ConfigModel:
    rows: list[FieldRow]
    drift: list[str]
    status: StatusInfo
    groups: list[str]

    def rows_for(self, group: str) -> list[FieldRow]:
        return [r for r in self.rows if r.group == group]


def build_model(root: Path, *, api_config: Optional[dict] = None,
                api_overview: Optional[dict] = None, api_url: str = "",
                api_error: str = "") -> ConfigModel:
    """Assemble the table from code defaults + root .env + API payloads.

    ``api_config`` is the ``GET /api/v1/config`` body (has ``overrides``);
    ``api_overview`` is ``GET /api/v1/overview`` (has ``paused`` and
    ``executors``). Either may be None when the API is unreachable.
    """
    env = EnvFile.load(root / ".env") if (root / ".env").is_file() else EnvFile()
    overrides: dict[str, Any] = dict((api_config or {}).get("overrides") or {})
    types = _field_types()

    rows: list[FieldRow] = []
    for name in Settings.model_fields:
        typ = types[name]
        default = Settings.model_fields[name].default
        key = env_key(name)
        if name in overrides:
            value, source = overrides[name], SRC_OVERRIDE
        elif env.has(key):
            raw = env.get(key) or ""
            try:
                value = parse_env_value(raw, typ)
            except ValueError:
                value, source = raw, SRC_ENV      # keep raw; drift flags it
            else:
                source = SRC_ENV
        else:
            value, source = default, SRC_DEFAULT
        spec = EDITABLE_SETTINGS.get(name)
        rows.append(FieldRow(
            name=name,
            group=SETTINGS_GROUPS.get(name, "misc"),
            label=(spec or {}).get("label", name),
            value=value,
            display=_display(name, value, is_secret_field(name)),
            source=source,
            editable=name in EDITABLE_SETTINGS,
            secret=is_secret_field(name),
            env_key=key,
            typ=typ,
        ))

    groups = list(dict.fromkeys(r.group for r in rows))
    drift = _drift(env, overrides, types)
    status = StatusInfo(
        api_ok=api_config is not None,
        api_url=api_url,
        error=api_error,
        paused=bool((api_overview or {}).get("paused")),
        executors_live=len((api_overview or {}).get("executors") or []),
        overrides=overrides,
    )
    return ConfigModel(rows=rows, drift=drift, status=status, groups=groups)


def _drift(env: EnvFile, overrides: dict[str, Any],
           types: dict[str, type]) -> list[str]:
    """Human-readable list of things that disagree with the code."""
    out: list[str] = []
    known = {env_key(n) for n in Settings.model_fields}
    for key in env.keys():
        if key.startswith("CLAMS_") and key not in known:
            out.append(f"{key} in .env is not a Clams setting — ignored")
    for key in env.keys():
        field = _field_for_env_key(key)
        if field is None:
            continue
        raw = env.get(key) or ""
        try:
            parse_env_value(raw, types[field])
        except ValueError:
            out.append(f"{key}={raw!r} does not parse as a "
                       f"{types[field].__name__} — using raw value")
    for name in overrides:
        if name not in EDITABLE_SETTINGS:
            out.append(f"override {name!r} is not runtime-editable — "
                       "planner ignores it")
    return out


def _field_for_env_key(key: str) -> Optional[str]:
    if not key.startswith("CLAMS_"):
        return None
    lower = key[len("CLAMS_"):].lower()
    return lower if lower in Settings.model_fields else None
