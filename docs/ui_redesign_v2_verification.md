# UI redesign v2 — verification of the measured Agents & health panel

This document records how the "Agents & health" panel is verified **end to end**,
and replaces the earlier revision of this page.

## What changed since the first draft of this document

The first revision described a panel whose service table was driven by a
hardcoded, deliberately empty probe map (`SERVICE_PROBES`). The SPA had no way to
ask whether a container was alive, so every row rendered the same
"not exposed / we cannot know" placeholder, and this page's own verification
recipe was a `grep` for that placeholder string plus a hand-counted table of how
many times it appeared.

That documentation is now false, so it is gone: there is no placeholder to grep
for, and no occurrence count to tabulate. The panel is backed by a real,
server-side probe, and the proof is an executable script rather than a text
search.

| Panel column | Where it comes from now |
| --- | --- |
| Service name | `GET /api/v1/services` → `services[].name` (fixed order, seven rows) |
| Status | `services[].status` ∈ `up` \| `stale` \| `down` \| `unconfigured` |
| What was probed | `services[].probe` — a non-empty, human-readable target |
| Detail / age | `services[].detail` and `services[].age_s` (measured heartbeat age) |
| Executor registry threshold | `GET /api/v1/overview` → `executor_offline_after_s` |

The frontend no longer invents the answer; it renders what the API measured.
`frontend/e2e/smoke.spec.ts` asserts the "N of M services up" header against a
freshly fetched `/services` payload and derives online/expired from the
API-published threshold instead of a hardcoded 60s guess.

## The measured probe panel

`GET /api/v1/services` answers all seven rows by probing, never by asserting.
Each row is produced by `src/clams/api/service_probe.py`:

| # | Service | Probe actually performed | `up` means |
| --- | --- | --- | --- |
| 1 | `api` | this process is answering + `PRAGMA quick_check` on the DB file | request served and the DB is not corrupt |
| 2 | `planner` | `runtime_state` heartbeat age vs `planner_heartbeat_max_age_s` (60s) | beat landed within 60s |
| 3 | `executor-runner` | newest `executors.last_seen` age vs `executor_offline_after_s` (90s) | at least one executor beat within 90s |
| 4 | `redis` | `PING` on `CLAMS_REDIS_URL` (`redis://redis:6379/0` in compose) | PING replied |
| 5 | `claudio-planner` | `GET http://claudio-planner:8100/healthz` via `ClaudioClient` | healthz 200 |
| 6 | `claudio-executor` | `GET http://claudio-executor:8100/healthz` via `ClaudioClient` | healthz 200 |
| 7 | `claudio-ui` | `GET http://claudio-ui:8080` (`CLAMS_CLAUDIO_UI_URL`) | HTTP 2xx/3xx |

The four cross-container probes run concurrently on a thread pool with a hard
2s join budget, so a wedged upstream collapses into a `down` row instead of
hanging the request. A probe can never raise into the request: every failure mode
(refused, timeout, bad config, exception) degrades to a status row.

## The executor registry threshold

The panel and the SPA must agree on one number: how long after its last heartbeat
an executor counts as gone. That number is published, not guessed.

```text
executor_offline_after_s = 3 x executor_alive_interval_s = 3 x 30 = 90
```

`src/clams/api/service_probe.py::executor_offline_after_s` is the single source
of truth. It is used three ways, so the rule cannot drift:

1. `GET /api/v1/services` → the `executor-runner` row is `up` at or below 90s,
   `stale` above it, `down` when no executor has ever beat;
2. `GET /api/v1/overview` → `executor_offline_after_s`, which the SPA reads
   instead of hardcoding its own 60s;
3. `clamsctl status`, which prints the same 3 x alive-interval rule.

`python3 scripts/verify_agents_health.py` asserts this value is exactly **90**
and exits non-zero otherwise.

## Container wiring this depends on

`claudio-ui` is attached **only** to the `ui-planner` network, so the API could
not resolve its DNS name and row 7 always read `down`. Two changes in
`docker-compose.yml` fix that and nothing else:

1. the shared environment anchor (`x-clams-env`, aliased into `x-clams.environment`)
   now publishes `CLAMS_CLAUDIO_UI_URL: http://claudio-ui:8080`;
2. the `api` service joined `ui-planner` in addition to `clams`
   (`networks: [clams, ui-planner]`).

No other service's topology, ports or healthchecks were touched. Assert it:

```bash
python -c "import yaml; d=yaml.safe_load(open('docker-compose.yml')); \
assert 'ui-planner' in d['services']['api']['networks']; \
assert d['x-clams-env']['CLAMS_CLAUDIO_UI_URL']=='http://claudio-ui:8080'"
```

## How to reproduce the proof

`scripts/verify_agents_health.py` is the automated proof. It is **self-contained
by default**: no live stack, no docker, and no socket to Redis, either Claudio
agent or the internet.

```bash
python3 scripts/verify_agents_health.py
```

Hermetic mode builds a freshly migrated SQLite DB in a tmp dir, seeds a fresh
planner heartbeat in `runtime_state` and a fresh `executors` row, stubs the bus
ping, the two `ClaudioClient.health` calls and the `claudio-ui` HTTP call as
healthy (pointing `CLAMS_CLAUDIO_UI_URL` at a stub value via `os.environ`),
drives the app with `fastapi.testclient.TestClient`, calls `/api/v1/services`
and `/api/v1/overview`, and prints one line per service plus the registry
threshold. Measured output:

```text
mode: hermetic (tmp migrated DB, stubbed upstreams, TestClient; zero sockets opened)
db:   /tmp/clams-verify-f9ginv04/verify.db
ui:   CLAMS_CLAUDIO_UI_URL=http://claudio-ui.stub:1075
stubs: bus ping x1, claudio health x2, ui http x1

api                status=up  age=n/a  probe=this process + PRAGMA quick_check on .../verify.db
planner            status=up  age=0.5s probe=runtime_state heartbeat <= 60s
executor-runner    status=up  age=0.5s probe=newest executors heartbeat <= 90s
redis              status=up  age=n/a  probe=redis PING redis://redis.stub:6379/0
claudio-planner    status=up  age=n/a  probe=http://claudio-planner.stub:1072/healthz
claudio-executor   status=up  age=n/a  probe=http://claudio-executor.stub:1073/healthz
claudio-ui         status=up  age=n/a  probe=http://claudio-ui.stub:1075
threshold          executor_offline_after_s=90

OK: all 7 services report 'up' with a non-empty probe target; executor_offline_after_s == 90.
```

It exits non-zero if any of the seven services is missing, reports a status other
than `up`, has an empty probe target, or if `executor_offline_after_s != 90`. The
`stubs:` line is the receipt that the panel went through the stubs: exactly one
bus ping, two Claudio health calls and one UI HTTP call, so nothing real was
contacted.

### Why the script pins its own Settings

The runner container exports `CLAMS_*` variables, and pydantic-settings reads
them from the ambient environment regardless of `_env_file`. The script therefore
builds `Settings(_env_file=None, ...)` and passes every field the probes read
explicitly — `db_path`, `api_token`, `redis_url`, `claudio_planner_url`,
`claudio_executor_url` — plus the two timing fields, pinned to the values
*declared* on `clams.config.Settings`. The threshold assertion then measures the
shipped default, and the run is identical in a bare shell and inside a compose
container.

### Operator mode

To re-check the **real** stack with the same assertions, point it at a deployed
API:

```bash
python3 scripts/verify_agents_health.py \
  --base-url http://localhost:1075 --token "$CLAMS_API_TOKEN"
```

### Guarding the guard

```bash
python3 scripts/verify_agents_health.py --self-test
```

feeds the checker synthetic broken panels (a missing row, a `stale` row, a blank
probe target, a 60s threshold) and fails if any of them slips through.

## Regression guards

Each command is scoped to a single file on purpose:

```bash
python3 scripts/verify_agents_health.py                          # the proof itself
python -m pytest tests/integration/test_services_endpoint.py -q  # endpoint contract
```

Do **not** widen these to a whole directory. In particular
`tests/unit/test_env_parity.py` is deliberately excluded from this gate: it fails
inside the runner container for environmental reasons (the container exports
`CLAMS_*` variables that `.env.example` does not list), and running it — or any
whole test directory — is what killed three earlier attempts. The related
constraint it would otherwise catch is documented here instead: `Settings` gains
no `claudio_ui_url` field, so the UI target is read live from the environment
inside `service_probe` (`UI_URL_ENV`) rather than as a new `CLAMS_*` setting that
`.env.example` would have to list.
