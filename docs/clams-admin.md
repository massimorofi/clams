# clams-admin — generated deployment tooling

`clams-admin` is the stdlib-only administration CLI that turns one deployment
document into the files a Clams stack actually runs: the root `.env`, one env
file per Claudio agent, one generated agent `config.yaml` per role, and the
effective `docker-compose.yml`. It never runs `docker`.

Source: `src/clams_admin/` · Tests: `tests_admin/` (notably
`tests_admin/test_end_to_end.py`, which drives the real CLI as a subprocess).

## 0. Terminal UI — the usual way to inspect a running stack

`./clams-admin` with **no arguments** opens the Textual terminal UI over the
*live* configuration (code default < root `.env` < runtime overrides):
browse every setting with its source, edit and stage changes, then apply —
runtime-editable fields go through the audited `settings_patch` command
(API-first, direct-DB fallback), env-only fields are written into `.env` in
place with an offered `docker compose up -d`. Secrets are always masked and
dead `.env` keys are surfaced in a drift panel. Needs the `tui` extra
(`pip install -e '.[tui]'`). Spec and decisions: [§12](#12-tui-spec-and-decisions).

The generator subcommands below are for greenfield provisioning from a
deployment document; they do **not** inspect a running stack.

---

## 1. Entry points

| Entry point | Command | Notes |
| --- | --- | --- |
| Console script | `clams-admin …` | declared in `pyproject.toml` as `clams-admin = "clams_admin.cli:main"` |
| Module form | `python -m clams_admin …` | identical; used by the e2e tests |
| From a checkout | `PYTHONPATH=src python3 -m clams_admin …` | no install step required |

Subcommands (`SUBCOMMANDS` in `cli.py`):

```
clams-admin configure   # interactive wizard (or --non-interactive) to write the config
clams-admin validate    # check the config; writes nothing
clams-admin preview     # redacted settings + planned files + compose diff; writes nothing
clams-admin apply       # validate, then write everything atomically
```

Shared flags on every subcommand: `--config PATH`, `--root PATH`,
`--non-interactive`, `--yes` / `-y`. `--root` is what makes the tool usable
against any checkout: every relative output path is resolved against it.

Extra flags per subcommand (verified with `--help`):

| Subcommand | Extra flags |
| --- | --- |
| `configure` | `--set KEY=VALUE` (repeatable) |
| `validate` | `--strict` |
| `preview` | `--set`, `--template-root PATH` |
| `apply` | `--set`, `--template-root PATH`, `--dry-run`, `--reset-to-default`, `--rebase-base` |

Exit codes:

```
0 success            1 validation failed      2 config/usage error
3 confirmation needed 4 compose drift         6 `docker compose config` rejected the output
```

---

## 2. Configuration sources and precedence

`clams-admin` reads exactly one document per invocation
(`clams_admin.cli.resolve_target`):

1. `--config PATH` — the file's *shape* decides the flavour.
2. `<root>/.clams-admin/config.json` — the full **deployment document**
   (`clams_admin.model.Deployment`). Preferred; this is what `configure`
   writes and what `apply` renders from.
3. `<root>/config/admin.toml` — the older, smaller **settings** document
   (`db.path`, `redis.url`, `claudio.*`, `planner.*`, `api.*`, `admin.*`).

The deployment document is non-secret: secrets live only in the generated
`.env` files. Unset and explicitly-empty stay distinct (`null` vs `""`), and
unknown-but-supported keys survive a load/save round trip in `extra`.

---

## 3. The `configure` wizard

`clams-admin configure` runs a 7-step wizard (6 question sections + Review).
Without a TTY, pass `--non-interactive` (defaults + `--set` overrides) or the
run fails with a message pointing at `--set`.

| # | Section | Questions (dotted config paths) |
| --- | --- | --- |
| 1 | Deployment | `name`, `api_port`, `planner_port` |
| 2 | Clams | `clams.redis_url`, `clams.api_host`, `clams.api_port`, `clams.claudio_planner_url`, `clams.claudio_executor_url`, `clams.github_api_base`, `clams.github_graphql_base` |
| 3 | Planner | `planner.approval_mode`, `planner.llm_model`, `planner.llm_base_url`, `planner.llm_api_key` |
| 4 | Executors | `executor_count`, `executor_debug_port_base`, `executor_capacity`, `executor_approval_mode`, `executor_max_turns` |
| 5 | Claudio UI | `ui.port`, `ui.container_port`, `ui.image`, `ui.backend_url` |
| 6 | Advanced | `admin.log_level`, `admin.enabled_profiles`, `admin.executor_env_file`, `clams.data_dir`, `clams.retention_events_days` |
| 7 | Review | print the redacted summary, then apply or jump back to any section |

Secrets are never echoed back: they render as `****`. `ensure_tokens` fills any
missing agent/API token with a freshly generated secret before the review step,
and `sync_executors` grows or shrinks `executors[]` to match
`executor_count` (assigning the next free debug port per instance).

---

## 4. Generated files and their Git status

`clams-admin apply` writes the following under `--root`. For
`executor_count = N` the file count is `4 + 2N` plus `state.json` (7 for N=1,
11 for N=3):

| Path | Written when | Contents | Git status |
| --- | --- | --- | --- |
| `.env` | always | root `CLAMS_*` environment, **including** `CLAMS_API_TOKEN`, `CLAMS_CLAUDIO_PLANNER_TOKEN`, `CLAMS_CLAUDIO_EXECUTOR_TOKEN` | ignored (`.gitignore: .env`) |
| `.env.claudio-planner` | always | planner agent env (`CLAUDIO__SERVER__AUTH_TOKEN`, approval mode, allowed roots) | ignored (`.env.claudio-*`) |
| `.env.claudio-executor-<i>` | one per executor, `i = 1..N` | that executor's agent env | ignored (`.env.claudio-*`) |
| `config/agents/generated/planner/config.yaml` | always | full planner agent config, token inlined | ignored (`config/agents/generated/`) |
| `config/agents/generated/executor-<i>/config.yaml` | one per executor, `i = 1..N` | that executor's agent config | ignored (`config/agents/generated/`) |
| `docker-compose.yml` | always | the complete effective Compose | **tracked** — this is the reviewable output |
| `.clams-admin/state.json` | always | apply receipt: digests, base hashes, executor count, next commands | ignored (`.clams-admin/`) |
| `.clams-admin/base/docker-compose.yml` | on first apply | the pristine default Compose kept as the drift reference | ignored (`.clams-admin/`) |
| `<each replaced file>.bak` | only when a file already existed | previous generation, written by the atomic writer | see caveat below |

Every secret-bearing file is written with mode `0600`; `docker-compose.yml` and
`state.json` are `0644`. Verified in
`tests_admin/test_end_to_end.py::test_secret_bearing_files_are_owner_only`.

**Git-ignore caveat.** `.env.bak` is *not* matched by any ignore rule (the
pattern is the exact name `.env`), so a root-level `.env` backup can show up in
`git status`. `.env.claudio-*.bak` *is* covered by `.env.claudio-*`. Delete
`.env.bak` manually, or add `*.bak` to `.gitignore`, before committing.

`apply` also keeps a copy of the config it rendered
(`last_config_sha256` in `state.json`) so a later run can tell "config changed"
apart from "somebody edited the output".

---

## 5. Port allocation scheme

All agents listen on `8100` inside their own container; the UI on `8080`; the
Clams API on `8200`. Only host ports are allocated. Constants live in
`clams_admin/compose_gen.py`.

| Service | Host port | Source |
| --- | --- | --- |
| `clams` API (`api`) | `1075` | `Deployment.api_port` |
| `claudio-planner` | `1072` | `Deployment.planner_port` |
| `claudio-executor` (instance 1) | `1073` | `executors[0].debug_port`, else `FIRST_EXECUTOR_HOST_PORT` |
| `claudio-executor-<i>` (`i >= 2`) | `1077 + (i - 2)` | `executors[i-1].debug_port`, else `EXTRA_EXECUTOR_HOST_PORT_BASE + (i - 2)` |
| `claudio-ui` | `1076` | `ui.port` |

Consequences worth remembering:

* Instance 1 sits at `1073` and the extra instances start at `1077`, so a
  generated block never collides with `1072`/`1073`/`1075`/`1076`.
* Every published mapping is prefixed with the **exposure address**,
  `127.0.0.1` by default (`"127.0.0.1:1073:8100"`). Set
  `exposure_address: ""` to publish on every interface instead.
* `publish_agent_debug_ports: false` publishes **no** agent port at all —
  planner and executors stay reachable only from the `clams` network. The API
  and UI ports are always published.
* `validate` rejects a config where any two of API / UI / planner / executor
  debug ports collide, and any port outside `1..65535`, *before* a single file
  is written.

---

## 6. The single UI and its backend registry

There is **exactly one** `claudio-ui` service, whatever `executor_count` is.
`apply` never adds a second UI, and the e2e suite asserts it
(`test_ui_stays_singular_and_lists_planner_plus_every_executor`).

How the default backend is wired:

* a dedicated network `ui-planner: {}` connects the UI to the agents;
* `claudio-planner` joins it with the **network alias `claudio-agent`**;
* the stock `claudio/web` image's nginx proxies same-origin `/api` to
  `claudio-agent:8100`, so the UI's default backend is the **Planner**;
* `claudio-ui` `depends_on: claudio-planner: service_healthy`.

Inside the `claudio-ui` service, `apply` writes a generated registry wrapped in
`# BEGIN CLAMS-ADMIN GENERATED: UI backend registry` /
`# END …` markers. It lists the Planner plus every Executor with human labels,
Planner first:

```yaml
    labels:
      clams.ui.backend.count: "4"
      clams.ui.backend.default: claudio-agent
      clams.ui.backend.planner.label: Planner
      clams.ui.backend.planner.url: http://claudio-agent:8100
      clams.ui.backend.executor-1.label: Executor 1
      clams.ui.backend.executor-1.url: http://claudio-executor:8100
      # … executor-2, executor-3
    environment:
      CLAMS_UI_BACKEND_DEFAULT: http://claudio-agent:8100
      CLAMS_UI_BACKEND_IDS: planner,executor-1,executor-2,executor-3
      CLAMS_UI_BACKEND_LABELS: Planner,Executor 1,Executor 2,Executor 3
      CLAMS_UI_BACKEND_PLANNER_URL: http://claudio-agent:8100
      CLAMS_UI_BACKEND_EXECUTOR_1_URL: http://claudio-executor:8100
      # … per-backend _LABEL / _URL pairs for every executor
```

Each executor URL is the agent's **service name on the `clams` network**
(`http://claudio-executor-2:8100`), never `localhost` and never the published
host port.

### Limitation: the stock image does not read the registry

`claudio/web` has no notion of a multi-backend registry. It resolves exactly
one upstream — `claudio-agent:8100` — through nginx DNS. The labels and
`CLAMS_UI_BACKEND_*` variables above are therefore **descriptive metadata**:
they are correct, machine-readable and stable, but the stock image ignores them.
Setting `ui.backend_url` in the config does **not** move the alias; the
generated Compose keeps `ui-planner: { aliases: [claudio-agent] }` on
`claudio-planner` and keeps `CLAMS_UI_BACKEND_DEFAULT` pointed at it.

### Workarounds for selecting an Executor backend

Pick one; all three are manual, and `apply` will then report drift (section 8)
until you rebase:

1. **Move the alias.** Edit the generated `docker-compose.yml` so the chosen
   `claudio-executor-<i>` service carries
   `networks: { clams: {}, ui-planner: { aliases: [claudio-agent] } }` and the
   planner keeps only `clams`. Restart the UI and that runner's agent. This is
   the smallest change that actually redirects the stock UI.
2. **Sidecar proxy.** Run a tiny nginx on `ui-planner` under the
   `claudio-agent` alias and point its upstream at the executor you want.
   Keeps the generated file closer to what `clams-admin` wrote.
3. **Fork the web image.** Build a `claudio/web` variant that reads
   `CLAMS_UI_BACKEND_IDS` / `CLAMS_UI_BACKEND_*_URL` and renders a backend
   switcher. The registry is already shaped for this; nothing else in the
   generated Compose has to change.

Until one of those is in place, treat the registry as an inventory of the
deployment (useful for `docker inspect`, monitoring and hand-offs) rather than
as a switcher.

---

## 7. Security notes

**Masking.** Secrets are `SecretStr` in the model and are redacted on every
print path. `preview` and `validate` stdout contain `****` for
`clams.api_token`, `clams.claudio_*_token`, `planner.auth_token`,
`*.agent.auth_token` and `*.agent.llm_api_key` — never the value. The
`WritePlan` / `WriteReport` summaries carry paths, byte counts and sha256
prefixes only, and every summary string additionally passes through
`secrets.redact`. `adminconfig.save_deployment` writes the document with
`include_secrets=False`, so `.clams-admin/config.json` holds no secret either.
The e2e suite greps `preview`/`validate` stdout and the generated
`docker-compose.yml` for the literal token values.

**No secret literal in Compose.** `docker-compose.yml` reaches secrets only by
`env_file:` indirection. If you need a secret in a service, put it in the env
file, not in the compose document.

**File modes.** Every secret-bearing output is created with mode `0600`
(`writer.SECRET_FILE_MODE`): the temp file already has its final mode before
`os.replace`, so a secret is never briefly world-readable. Non-secret outputs
are `0644`.

**Atomic, checked, rollback-capable writes.** `apply` builds the whole plan
first, validates every target, then stages and replaces. If any replace fails,
everything already replaced is restored byte-for-byte and files that did not
exist are removed. The writer refuses to clobber an existing secret file unless
the caller opts in explicitly; `apply` opts in (having just diffed the plan and
shown it to you), which is why a re-apply reports `replaced` rather than
erroring.

**Backups, not deletion.** Every replaced file is copied to `<name>.bak` next
to it before being overwritten. `apply` never deletes a deployment file.

**No volume deletion.** `apply` writes Compose; it never runs
`docker compose down`, `docker volume rm`, or anything else that could drop
`clams-db`, `redis-data`, `claudio-sessions`, `claudio-planner-data`,
`claudio-executor-data` or `worktrees`. Named volumes hold the database,
sessions, transcripts and worktrees; removing them is an explicit operator
action (`./clamsctl down` requires `YES=1`).

**No implicit `docker build` or `docker start`.** `apply` never brings the
stack up and never builds an image. It prints the commands instead:

```
Next steps (clams-admin never runs docker to bring these up):
  ./clamsctl rebuild
  ./clamsctl status
```

The only `docker` interaction is an *optional* `docker compose config`
validation hook, which runs only when `docker` is installed and is skipped with
a note otherwise (`note: docker compose config: skipped (docker not available)`).

**Confirmation.** `apply` refuses to run without a TTY unless `--yes` is given,
and says so on stderr rather than guessing.

---

## 8. Base drift, manual edits and the reset workflow

`apply` keeps two references in `.clams-admin/`:

* `base/docker-compose.yml` — the pristine single-executor default, preserved
  **before the first transformation** on the first apply;
* `state.json` — `base_compose_sha256`, `last_generated_compose_sha256`,
  `last_config_sha256`, per-file digests, `executor_count`, `applied_at`.

Before writing, `apply` compares the filesystem against those hashes and
**stops with exit code 4** rather than silently overwriting:

| Situation | Message (stderr) | Recovery |
| --- | --- | --- |
| You hand-edited `docker-compose.yml` | `drift: docker-compose.yml was edited after the last apply (its hash differs from last_generated_compose_sha256)` + a unified diff | revert the edit, **or** `clams-admin apply --yes --rebase-base` to adopt it |
| The preserved base no longer matches `base_compose_sha256` | `base mismatch: the preserved default Compose differs from the hash recorded in state.json` | `clams-admin apply --yes --rebase-base` |
| You want the stock single-executor shape back | — | `clams-admin apply --yes --reset-to-default` |

* `--rebase-base` adopts the current on-disk Compose as the new base and then
  writes normally. Use it when the manual edit was intentional.
* `--reset-to-default` restores the default deployment document (one executor,
  default ports) and rewrites everything from it. Use it when the edit was a
  mistake.
* A plain re-apply with no changes is **idempotent**: every generated file is
  byte-identical to the previous run (only `.bak` copies are added). Asserted
  by `test_reapply_is_idempotent`.

Everything `clams-admin` adds on top of the single-executor default lives inside
`# BEGIN CLAMS-ADMIN GENERATED` / `# END CLAMS-ADMIN GENERATED` markers, so you
can see at a glance which lines are machine-owned before you edit them.

---

## 9. clamsctl compatibility

`./clamsctl` greps fixed service names (`planner executor-runner api redis
claudio-planner claudio-executor`). The generator keeps that contract:

* **instance 1 always uses the historical names** `claudio-executor` and
  `executor-runner`, and the historical volume `claudio-executor-data`;
* instances `2..N` are `claudio-executor-<i>` / `executor-runner-<i>` with
  their own `claudio-executor-<i>-data` volume;
* the compose project name stays `name: clams`, so `clamsctl` keeps finding the
  right project;
* the `x-clams: &clams` anchor, `pull_policy: never` on the locally built
  images and the `./config/clams-gitconfig` mount are preserved, so
  `clamsctl rebuild`'s pull step still skips the local images.

Consequences for multi-executor deployments: `clamsctl status` and
`clamsctl start` only ever talk to instance 1. Extra executors are managed with
plain `docker compose up -d executor-runner-2` (or by bringing the whole
project up). `clams-admin` prints the `clamsctl` commands it knows about and
does not attempt to be a supervisor.

The generated `docker-compose.yml` is a drop-in for the tracked one: same
service names, same volumes, same networks, plus the marker-wrapped extras.

---

## 10. Known limitations

* **The UI registry is metadata only** — see section 6.
* **Instance-1 executor env file naming.** `render_env` writes
  `.env.claudio-executor-1`, while the generated Compose references the
  historical `.env.claudio-executor` for instance 1 (instances `2..N` line up).
  Before `docker compose up`, either copy/symlink the file, or — for a
  single-executor deployment — set `admin.executor_env_file` to
  `.env.claudio-executor-1`, which makes both sides agree (verified). Do not
  set it for `N > 1`: instance `i` then renders as
  `.env.claudio-executor-1-<i>`. This is also why
  `tests_admin/test_end_to_end.py` asserts *distinctness* of the per-executor
  env files rather than that every `env_file:` reference resolves on disk.
* **`executor_count` wins over `executors[]`.** If `admin.executor_count` is
  larger than the `executors` list, the extra instances are synthesised with
  default ids and ports rather than rejected.
* **`.env.bak` is not git-ignored** — see the caveat in section 4.
* `apply` cannot delete an executor that disappeared from the config: its
  generated files and named volume stay on disk until you remove them.

---

## 11. Verifying

```bash
# the end-to-end suite (real CLI in a subprocess, tmp_path as --root)
PYTHONPATH=src python3 -m pytest tests_admin/test_end_to_end.py -p no:cacheprovider

# the whole admin suite
PYTHONPATH=src python3 -m pytest tests_admin -p no:cacheprovider
```

`tests_admin/test_end_to_end.py` covers, in order: the default run's file set
and its single UI + single Executor pair; the 3-executor topology's pairs,
unique ports, distinct env/config files and per-pair internal URLs; the UI
registry contents and marker placement; token agreement across `.env`,
per-agent env files and generated configs; rejection of bad URLs, missing
tokens, mismatched tokens, duplicate ports and bad executor counts *before any
write*; idempotent re-apply; refused manual Compose edit and base drift with
`--rebase-base` / `--reset-to-default`; and the absence of any secret literal
from the generated Compose and from `preview` / `validate` stdout.

Because every test passes `--root <tmp_path>`, the tracked
`docker-compose.yml` in the repository is never written to.

---

## 12. TUI spec and decisions

Status: approved & implemented (2026-11-29).

**Goal.** `./clams-admin` with no arguments opens a Textual TUI that shows the
complete current configuration with the source of every value, validates edits
with the same rules the planner enforces, and applies each change through the
correct path — live command for runtime-editable settings, `.env` + restart for
the rest — with confirmation and audit.

**Read model.** `effective = default ← .env ← settings_overrides`, matching the
API/planner:

| Layer | Source | Read via |
| --- | --- | --- |
| defaults | `Settings.model_fields` | `clams.config` |
| labels/bounds | `EDITABLE_SETTINGS` | `clams.config` |
| env values | root `.env` (comments preserved) | `clams_admin.envfile.EnvFile` |
| runtime overrides | `GET /api/v1/config` → `overrides` | httpx |
| liveness | `GET /api/v1/overview` | httpx |

**Screens.** Status bar (API url, running/paused, live executors, override count,
staged count) · left group list (`SETTINGS_GROUPS`, plus drift panel) · table
(Field | Value | Source | Edit | staged) · edit modal (validates; secrets never
prefilled) · diff modal (one confirmation) · restart offer after env writes.
Keys: enter edit, x unstage, a apply, d diff, r reload, q quit.

**Apply paths.** Runtime-editable: `coerce_setting` then a `settings_patch`
command (`issued_by="clams-admin-tui"`), API-first with direct
`repo_commands.insert_command` fallback on `CLAMS_ADMIN_DB_PATH`, then poll the
command to `applied`/`rejected`. Env-only: `EnvFile.set` in place, then offer
`docker compose up -d`. Drift: unknown `CLAMS_*` keys are listed.

**Safety.** The only DB write is a `commands` row (the planner stays the sole
state writer); reads are read-only; secrets are masked; every apply is confirmed
and auditable.

**Entry points and tests.** `./clams-admin` → TUI; with args → generator
subcommands unchanged. `python -m clams_admin.tui`. `textual` is the optional
`tui` extra. Tests: `tests/unit/test_tui_model.py`, `test_tui_apply.py`,
`test_tui_app.py`.

**Decisions.** Textual (optional `clams[tui]` extra); keep the generator for
greenfield; API-first apply with direct-DB fallback; env edits offer a
confirmed `docker compose up -d`.
