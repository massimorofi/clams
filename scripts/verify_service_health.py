#!/usr/bin/env python3
"""End-to-end proof that the compose liveness panel really probes all seven services.

Two modes:

1. Default (hermetic: no live stack, no docker, no sockets to Redis / Claudio /
   the internet):
   * builds a freshly migrated SQLite database in a tmp dir,
   * seeds a fresh planner heartbeat (``runtime_state``) and a fresh
     ``executors`` row,
   * stubs the four upstreams the probe module touches (redis bus ping, both
     ``ClaudioClient.health`` calls, the claudio-ui HTTP GET) as healthy, and
     points ``CLAMS_CLAUDIO_UI_URL`` at a stub value by monkeypatching
     ``os.environ``,
   * drives the app in-process with ``fastapi.testclient.TestClient``,
   * calls ``GET /api/v1/services`` and ``GET /api/v1/overview``,
   * prints one line per service plus the registry threshold,
   * exits non-zero if any of the 7 services is missing, reports a status other
     than ``up``, has an empty probe target, or if
     ``executor_offline_after_s != 90``.

2. Operator mode (``--base-url`` / ``--token``): runs the *same* assertions
   against a deployed API so a real stack can be re-checked with one command.

Determinism note: the runner container exports ``CLAMS_*`` variables that
pydantic-settings would otherwise pick up, so ``Settings`` is built with
``_env_file=None`` and every field the probes read (``db_path``, ``api_token``,
``redis_url``, ``claudio_planner_url``, ``claudio_executor_url``) plus the two
timing fields is passed explicitly. The timing fields are pinned to the values
*declared* in ``clams.config.Settings`` (not the ambient env), so the
``executor_offline_after_s == 90`` assertion measures the shipped default.

Usage:
    python3 scripts/verify_service_health.py
    python3 scripts/verify_service_health.py --base-url http://localhost:8200 \
        --token "$CLAMS_API_TOKEN"
    python3 scripts/verify_service_health.py --self-test
"""
from __future__ import annotations

import argparse
import contextlib
import io
import os
import sys
import tempfile
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

#: exactly the seven services the UI lists, in the order the endpoint returns
EXPECTED_NAMES = ["api", "planner", "executor-runner", "redis",
                  "claudio-planner", "claudio-executor", "claudio-ui"]

#: the shipped offline threshold (3 x executor_alive_interval_s = 3 x 30)
EXPECTED_OFFLINE_AFTER_S = 90

TOKEN = "verify-service-health-token"

# stub targets: unresolvable on purpose, so a leak would be visible as a
# connection error instead of silently probing a real container
STUB_REDIS_URL = "redis://redis.stub:6379/0"
STUB_PLANNER_URL = "http://claudio-planner.stub:1072"
STUB_EXECUTOR_URL = "http://claudio-executor.stub:1073"
STUB_UI_URL = "http://claudio-ui.stub:1075"


class Failure:
    """One or more assertion failures, collected so the run reports all at once."""

    def __init__(self, failures: list[str] | None = None) -> None:
        self.failures: list[str] = failures if failures is not None else []

    def add(self, message: str) -> None:
        self.failures.append(message)


# --------------------------------------------------------------------- checks
def check_payload(services: list[dict], offline_after_s, fail: Failure) -> None:
    """The shared assertions: identical in hermetic and --base-url mode."""
    rows = {str(s.get("name")): s for s in services}

    for name in EXPECTED_NAMES:
        if name not in rows:
            fail.add(f"{name}: MISSING from /api/v1/services")

    for name in sorted(set(rows) - set(EXPECTED_NAMES)):
        fail.add(f"{name}: unexpected service row")

    for name in EXPECTED_NAMES:
        row = rows.get(name)
        if row is None:
            print(f"{name:<18} status=MISSING")
            continue
        status = str(row.get("status") or "")
        probe = str(row.get("probe") or "").strip()
        detail = str(row.get("detail") or "")
        age = row.get("age_s")
        age_txt = "n/a" if age is None else f"{age}s"
        print(f"{name:<18} status={status:<12} age={age_txt:<8} "
              f"probe={probe or '<empty>'} detail={detail}")
        if status != "up":
            fail.add(f"{name}: status is {status!r}, expected 'up' ({detail})")
        if not probe:
            fail.add(f"{name}: empty probe target")

    print(f"{'threshold':<18} executor_offline_after_s={offline_after_s}")
    if offline_after_s != EXPECTED_OFFLINE_AFTER_S:
        fail.add(f"executor_offline_after_s is {offline_after_s!r}, "
                 f"expected {EXPECTED_OFFLINE_AFTER_S}")


def report(fail: Failure, ok_message: Optional[str] = None) -> int:
    if fail.failures:
        print(f"\nFAIL ({len(fail.failures)} problem(s)):")
        for line in fail.failures:
            print(f"  - {line}")
        return 1
    if ok_message is None:
        ok_message = (
            f"OK: all {len(EXPECTED_NAMES)} services report 'up' with a non-empty "
            f"probe target; executor_offline_after_s == {EXPECTED_OFFLINE_AFTER_S}."
        )
    print(f"\n{ok_message}")
    return 0


# ------------------------------------------------------------- hermetic mode
def build_settings(db_path: str):
    """Settings pinned to the *declared* defaults, immune to ambient CLAMS_*."""
    from clams.config import Settings

    declared = {name: field.default for name, field in Settings.model_fields.items()}
    kwargs = dict(
        _env_file=None,
        db_path=db_path,
        api_token=TOKEN,
        redis_url=STUB_REDIS_URL,
        claudio_planner_url=STUB_PLANNER_URL,
        claudio_executor_url=STUB_EXECUTOR_URL,
        claudio_planner_token="",
        claudio_executor_token="",
        executor_alive_interval_s=declared["executor_alive_interval_s"],
        planner_heartbeat_max_age_s=declared["planner_heartbeat_max_age_s"],
    )
    return Settings(**kwargs), declared


def run_hermetic() -> int:
    """Migrated tmp DB + stubbed upstreams + in-process TestClient."""
    from fastapi.testclient import TestClient

    from clams.api import create_app, service_probe
    from clams.db import connect, migrate, repo_executors, repo_runtime

    fail = Failure()
    calls = {"bus": 0, "claudio": 0, "http": 0}

    tmp = tempfile.TemporaryDirectory(prefix="clams-verify-")
    db_path = str(Path(tmp.name) / "verify.db")

    conn = connect(db_path)
    migrate(conn)
    repo_runtime.heartbeat(conn)
    repo_executors.upsert_alive(conn, "executor-1", "2.0.0", 1)
    conn.commit()

    settings, declared = build_settings(db_path)
    if 3 * int(declared["executor_alive_interval_s"]) != EXPECTED_OFFLINE_AFTER_S:
        fail.add("the shipped executor_alive_interval_s default no longer yields "
                 f"{EXPECTED_OFFLINE_AFTER_S}s offline after death")

    saved: dict[str, object] = {}

    def _patch(attr, value):
        saved[attr] = getattr(service_probe, attr)
        setattr(service_probe, attr, value)

    class StubBus:
        """Stands in for the redis bus: ping() is True, no socket is opened."""

        def __init__(self, url):
            self.url = url

        def ping(self):
            calls["bus"] += 1
            return True

    class StubClaudioClient:
        """Stands in for both Claudio agents: health() is True, no socket."""

        def __init__(self, base_url, auth_token="", **kwargs):
            self.base_url = base_url

        def health(self):
            calls["claudio"] += 1
            return True

    def stub_http_status(url, timeout):
        calls["http"] += 1
        return 200

    ui_url = STUB_UI_URL
    had_ui = service_probe.UI_URL_ENV in os.environ
    saved_ui = os.environ.get(service_probe.UI_URL_ENV)

    _patch("make_bus", StubBus)
    _patch("ClaudioClient", StubClaudioClient)
    _patch("_http_status", stub_http_status)
    os.environ[service_probe.UI_URL_ENV] = ui_url

    try:
        with TestClient(create_app(settings)) as client:
            client.headers["Authorization"] = f"Bearer {TOKEN}"

            r = client.get("/api/v1/services")
            if r.status_code != 200:
                fail.add(f"GET /api/v1/services -> HTTP {r.status_code}")
                services = []
            else:
                services = r.json().get("services", [])

            o = client.get("/api/v1/overview")
            if o.status_code != 200:
                fail.add(f"GET /api/v1/overview -> HTTP {o.status_code}")
                offline = None
            else:
                offline = o.json().get("executor_offline_after_s")

            print("mode: hermetic (tmp migrated DB, stubbed upstreams, "
                  "TestClient; zero sockets opened)")
            print(f"db:   {db_path}")
            print(f"ui:   {service_probe.UI_URL_ENV}={ui_url}")
            print(f"stubs: bus ping x{calls['bus']}, claudio health "
                  f"x{calls['claudio']}, ui http x{calls['http']}")
            print("")

            if calls != {"bus": 1, "claudio": 2, "http": 1}:
                fail.add(f"expected exactly 1 bus ping, 2 Claudio health calls "
                         f"and 1 UI http call, got {calls}")

            check_payload(services, offline, fail)
    finally:
        for attr, original in saved.items():
            setattr(service_probe, attr, original)
        if had_ui:
            os.environ[service_probe.UI_URL_ENV] = saved_ui
        else:
            os.environ.pop(service_probe.UI_URL_ENV, None)
        conn.close()
        tmp.cleanup()

    return report(fail)


# ---------------------------------------------------------------- live mode
def run_live(base_url: str, token: str) -> int:
    """The same assertions against a deployed API (operator mode)."""
    import httpx

    fail = Failure()
    base = base_url.rstrip("/")
    headers = {"Authorization": f"Bearer {token}"} if token else {}

    print(f"mode: live against {base}")
    print("")

    services: list[dict] = []
    offline = None
    try:
        with httpx.Client(timeout=15.0, headers=headers) as client:
            r = client.get(f"{base}/api/v1/services")
            if r.status_code != 200:
                fail.add(f"GET /api/v1/services -> HTTP {r.status_code}")
            else:
                services = r.json().get("services", [])

            o = client.get(f"{base}/api/v1/overview")
            if o.status_code != 200:
                fail.add(f"GET /api/v1/overview -> HTTP {o.status_code}")
            else:
                offline = o.json().get("executor_offline_after_s")
    except Exception as exc:  # noqa: BLE001
        fail.add(f"could not reach {base}: {type(exc).__name__}: {exc}")

    check_payload(services, offline, fail)
    return report(fail)


# --------------------------------------------------------------- self test
def self_test() -> int:
    """Prove the checker really fails a broken panel (guards the guard)."""
    good = [{"name": n, "status": "up", "probe": f"target-{n}", "age_s": None,
             "detail": ""} for n in EXPECTED_NAMES]

    cases = [
        ("happy path passes", good, 90, 0),
        ("missing service fails", [s for s in good if s["name"] != "redis"], 90, 1),
        ("non-up status fails",
         [{**s, "status": "stale"} if s["name"] == "planner" else s for s in good],
         90, 1),
        ("empty probe target fails",
         [{**s, "probe": "  "} if s["name"] == "claudio-ui" else s for s in good],
         90, 1),
        ("wrong threshold fails", good, 60, 1),
    ]

    fail = Failure()
    for label, services, threshold, expect_fail in cases:
        probe = Failure()
        with contextlib.redirect_stdout(io.StringIO()):
            check_payload(services, threshold, probe)
        got = 1 if probe.failures else 0
        print(f"self-test: {label:<26} -> "
              f"{'FAIL' if got else 'PASS'} (expected "
              f"{'FAIL' if expect_fail else 'PASS'})")
        if got != expect_fail:
            fail.add(f"self-test '{label}' detected={got}, expected={expect_fail}")
    print("")
    return report(fail, "OK: the checker rejects every broken panel it was given.")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-url", default=None,
                    help="run the same assertions against a deployed API "
                         "(e.g. http://localhost:8200) instead of the hermetic run")
    ap.add_argument("--token", default=os.environ.get("CLAMS_API_TOKEN", ""),
                    help="bearer token for --base-url (default: $CLAMS_API_TOKEN)")
    ap.add_argument("--self-test", action="store_true",
                    help="check the checker itself against synthetic bad payloads")
    args = ap.parse_args(argv)

    if args.self_test:
        return self_test()
    if args.base_url:
        return run_live(args.base_url, args.token)
    return run_hermetic()


if __name__ == "__main__":
    raise SystemExit(main())
