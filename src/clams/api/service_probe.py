"""Live liveness probes for the seven compose services the UI lists.

Answers the one question the SPA cannot ask a container: *is it actually up?*
Only server-side primitives are reused -- the read-only DB helpers, the bus
factory and ``ClaudioClient`` -- so the API process stays the single point of
truth and no new dependency appears.

Contract (see ``probe_all``):
  * exactly the seven names the UI lists, in a stable order;
  * ``status`` is one of ``up`` | ``stale`` | ``down`` | ``unconfigured``;
  * ``probe`` is a non-empty, human-readable description of what was checked;
  * ``age_s`` is the measured heartbeat age in seconds where one exists,
    otherwise ``None``;
  * it never raises and never blocks: the four network probes run concurrently
    on a stdlib ``ThreadPoolExecutor`` with a hard per-probe budget, and every
    failure mode (refused, timeout, bad config, exception) collapses into a
    status row so ``GET /api/v1/services`` can always answer.

The claudio-ui target is read from the environment *here* on purpose: adding a
``Settings`` field would break ``tests/unit/test_env_parity.py`` against
``.env.example``, and neither file is in scope for this feature.
"""
from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Optional

import httpx

from ..bus import make_bus
from ..claudio_client import ClaudioClient
from ..db import repo_executors, repo_runtime
from ..db.conn import db_integrity_ok, iso_to_epoch

#: Env var the SPA's UI container publishes itself under (read live, not a
#: Settings field -- see the module docstring).
UI_URL_ENV = "CLAMS_CLAUDIO_UI_URL"
#: Server-side probe target override for claudio-ui. The browser-facing link
#: (served from ``settings.claudio_ui_url``) must be reachable from the
#: operator's machine, while this probe runs inside the api container and must
#: use the docker DNS name — one variable cannot serve both perspectives:
#: hardcoding the internal address into CLAMS_CLAUDIO_UI_URL breaks the link
#: for every browser. Falls back to UI_URL_ENV when unset.
UI_PROBE_URL_ENV = "CLAMS_CLAUDIO_UI_PROBE_URL"

#: Hard network budget for a single probe. The request timeout is kept under
#: the join timeout so a healthy-but-slow upstream reports its own result
#: rather than being cut off by the collector.
PROBE_TIMEOUT_S = 1.5
JOIN_TIMEOUT_S = 2.0

STATUS_UP = "up"
STATUS_STALE = "stale"
STATUS_DOWN = "down"
STATUS_UNCONFIGURED = "unconfigured"
STATUSES = (STATUS_UP, STATUS_STALE, STATUS_DOWN, STATUS_UNCONFIGURED)

#: The seven services the UI lists, in the order the endpoint returns them.
SERVICE_NAMES = ("api", "planner", "executor-runner", "redis",
                 "claudio-planner", "claudio-executor", "claudio-ui")

#: name -> (settings url attr, settings token attr, env var that feeds it)
CLAUDIO_TARGETS = {
    "claudio-planner": ("claudio_planner_url", "claudio_planner_token",
                        "CLAMS_CLAUDIO_PLANNER_URL"),
    "claudio-executor": ("claudio_executor_url", "claudio_executor_token",
                         "CLAMS_CLAUDIO_EXECUTOR_URL"),
}


# --------------------------------------------------------------------- rows
def _row(name: str, status: str, probe: str,
         age_s: Optional[float] = None, detail: str = "") -> dict:
    """One row of the payload; ``probe`` is guaranteed non-empty."""
    probe = (probe or "").strip() or name
    if status not in STATUSES:
        status = STATUS_DOWN
    return {"name": name, "status": status, "probe": probe,
            "age_s": age_s, "detail": detail or ""}


def _fmt_age(age: Optional[float]) -> str:
    return "never" if age is None else f"{age:.1f}s"


def _settings_url(settings, name: str) -> tuple[str, str, str]:
    attr_url, attr_tok, env = CLAUDIO_TARGETS[name]
    url = str(getattr(settings, attr_url, "") or "").strip()
    token = str(getattr(settings, attr_tok, "") or "")
    return url, token, env


def ui_target_url() -> str:
    """The claudio-ui base URL the server-side probe should hit.

    Prefers the internal probe override, falls back to the public URL
    ('' when neither env var is set)."""
    return (os.environ.get(UI_PROBE_URL_ENV)
            or os.environ.get(UI_URL_ENV) or "").strip()


def executor_offline_after_s(settings) -> int:
    """Offline threshold for the executor-runner: the exact rule
    ``clamsctl status`` prints (3 x the alive interval)."""
    return 3 * int(getattr(settings, "executor_alive_interval_s", 30) or 30)


def probe_target(name: str, settings) -> str:
    """Human-readable probe target for ``name`` (also used for fallback rows)."""
    if name == "api":
        return f"this process + PRAGMA quick_check on {settings.db_path}"
    if name == "planner":
        limit = int(getattr(settings, "planner_heartbeat_max_age_s", 60) or 60)
        return f"runtime_state heartbeat <= {limit}s"
    if name == "executor-runner":
        return f"newest executors heartbeat <= {executor_offline_after_s(settings)}s"
    if name == "redis":
        return f"redis PING {settings.redis_url}"
    if name in CLAUDIO_TARGETS:
        url, _, env = _settings_url(settings, name)
        return f"{url}/healthz" if url else f"Claudio GET {env}/healthz"
    if name == "claudio-ui":
        return ui_target_url() or f"HTTP GET ${UI_URL_ENV}"
    return name


# --------------------------------------------------------------- primitives
def _http_status(url: str, timeout: float) -> int:
    """Real HTTP GET for the claudio-ui probe (patched out in tests)."""
    return int(httpx.get(url, timeout=timeout, follow_redirects=False).status_code)


def _newest_executor_age_s(ro) -> tuple[Optional[float], int]:
    """(age of the freshest heartbeat, number of registered executors)."""
    newest: Optional[float] = None
    rows = [dict(r) for r in repo_executors.list_executors(ro)]
    for r in rows:
        ts = r.get("last_seen")
        if not ts:
            continue
        try:
            age = max(0.0, time.time() - iso_to_epoch(str(ts)))
        except Exception:  # noqa: BLE001 - unparseable stamp: skip the row
            continue
        if newest is None or age < newest:
            newest = age
    return newest, len(rows)


# ------------------------------------------------------------------ probes
def _probe_api(settings, ro) -> dict:
    """This process, plus the DB it can actually read."""
    probe = probe_target("api", settings)
    try:
        ok = bool(db_integrity_ok(ro))
    except Exception as exc:  # noqa: BLE001
        return _row("api", STATUS_DOWN, probe, None,
                    f"quick_check raised {type(exc).__name__}: {exc}")
    return _row("api", STATUS_UP if ok else STATUS_DOWN, probe, None,
                "this process is answering and sqlite quick_check passed"
                if ok else "sqlite quick_check reported corruption")


def _probe_planner(settings, ro) -> dict:
    limit = int(getattr(settings, "planner_heartbeat_max_age_s", 60) or 60)
    probe = probe_target("planner", settings)
    age = repo_runtime.heartbeat_age_s(ro)
    if age is None:
        return _row("planner", STATUS_DOWN, probe, None,
                    "no planner heartbeat in runtime_state")
    status = STATUS_UP if age <= limit else STATUS_STALE
    return _row("planner", status, probe, round(age, 1),
                f"heartbeat {_fmt_age(age)} old (stale above {limit}s)")


def _probe_executor_runner(settings, ro) -> dict:
    limit = executor_offline_after_s(settings)
    probe = probe_target("executor-runner", settings)
    age, count = _newest_executor_age_s(ro)
    if age is None:
        detail = ("no executors registered" if not count
                  else "no parseable executor heartbeat")
        return _row("executor-runner", STATUS_DOWN, probe, None, detail)
    status = STATUS_UP if age <= limit else STATUS_STALE
    return _row("executor-runner", status, probe, round(age, 1),
                f"{count} executor(s), newest beat {_fmt_age(age)} old "
                f"(offline above {limit}s)")


def _probe_redis(settings, ro) -> dict:
    probe = probe_target("redis", settings)
    bus = make_bus(settings.redis_url)
    try:
        ok = bool(bus.ping())
    finally:
        closer = getattr(bus, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception:  # noqa: BLE001 - cleanup must not change status
                pass
    return _row("redis", STATUS_UP if ok else STATUS_DOWN, probe, None,
                "PING replied" if ok else "PING returned false")


def _probe_claudio(settings, ro, name: str) -> dict:
    url, token, env = _settings_url(settings, name)
    if not url:
        return _row(name, STATUS_UNCONFIGURED, probe_target(name, settings), None,
                    f"{env} is empty")
    probe = probe_target(name, settings)
    healthy = bool(ClaudioClient(url, token).health())
    return _row(name, STATUS_UP if healthy else STATUS_DOWN, probe, None,
                "healthz 200" if healthy else "healthz did not report 200")


def _probe_claudio_planner(settings, ro) -> dict:
    return _probe_claudio(settings, ro, "claudio-planner")


def _probe_claudio_executor(settings, ro) -> dict:
    return _probe_claudio(settings, ro, "claudio-executor")


def _probe_claudio_ui(settings, ro) -> dict:
    url = ui_target_url()
    if not url:
        return _row("claudio-ui", STATUS_UNCONFIGURED,
                    probe_target("claudio-ui", settings), None,
                    f"{UI_URL_ENV} is unset, so the UI target is not configured")
    code = _http_status(url, PROBE_TIMEOUT_S)
    ok = 200 <= int(code) < 400
    return _row("claudio-ui", STATUS_UP if ok else STATUS_DOWN, url, None,
                f"HTTP {code}")


LOCAL_PROBES: dict[str, Callable] = {
    "api": _probe_api,
    "planner": _probe_planner,
    "executor-runner": _probe_executor_runner,
}

#: Everything that touches another container goes through the thread pool.
NETWORK_PROBES: dict[str, Callable] = {
    "redis": _probe_redis,
    "claudio-planner": _probe_claudio_planner,
    "claudio-executor": _probe_claudio_executor,
    "claudio-ui": _probe_claudio_ui,
}


def _safe(name: str, fn: Callable, settings, ro) -> dict:
    """One probe, guaranteed to return a row and never to raise."""
    try:
        row = fn(settings, ro)
        if not isinstance(row, dict):
            raise TypeError(f"{name} probe returned {type(row).__name__}")
        row.setdefault("name", name)
        row["name"] = name
        row["probe"] = (str(row.get("probe") or "").strip()) or name
        if row.get("status") not in STATUSES:
            row["status"] = STATUS_DOWN
        row.setdefault("age_s", None)
        row.setdefault("detail", "")
        return row
    except Exception as exc:  # noqa: BLE001 - an upstream can never break the API
        return _row(name, STATUS_DOWN, probe_target(name, settings), None,
                    f"probe failed: {type(exc).__name__}: {exc}")


def degraded_rows(settings) -> list[dict]:
    """All-seven fallback used when probing itself blows up."""
    return [_row(n, STATUS_DOWN, probe_target(n, settings), None,
                 "probe did not run") for n in SERVICE_NAMES]


def probe_all(settings, ro) -> list[dict]:
    """Probe every compose service; returns seven rows in ``SERVICE_NAMES`` order.

    The three in-process/DB probes run on the calling thread (the read-only
    sqlite connection is not shared with workers); the four network probes run
    concurrently and are joined with a hard ``JOIN_TIMEOUT_S`` budget so no
    upstream can hang or raise into the request.
    """
    out: dict[str, dict] = {
        name: _safe(name, fn, settings, ro) for name, fn in LOCAL_PROBES.items()
    }

    pool = ThreadPoolExecutor(max_workers=max(1, len(NETWORK_PROBES)),
                              thread_name_prefix="clams-probe")
    try:
        futures = {name: pool.submit(_safe, name, fn, settings, ro)
                   for name, fn in NETWORK_PROBES.items()}
        # one shared deadline, so four wedged upstreams cost 2s total and not
        # 2s each
        deadline = time.monotonic() + JOIN_TIMEOUT_S
        for name, fut in futures.items():
            try:
                out[name] = fut.result(timeout=max(0.0, deadline - time.monotonic()))
            except Exception as exc:  # noqa: BLE001 - includes TimeoutError
                out[name] = _row(name, STATUS_DOWN, probe_target(name, settings),
                                 None, f"probe exceeded {JOIN_TIMEOUT_S}s "
                                        f"({type(exc).__name__})")
    finally:
        # Never wait on a wedged upstream thread; the budget above already
        # decided the status.
        pool.shutdown(wait=False)

    return [out[n] for n in SERVICE_NAMES]
