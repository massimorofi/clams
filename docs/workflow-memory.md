# Workflow memory

Clams keeps the context of a running workflow in two tiers, plus a promoted
project-level memory. This page documents the context endpoints, the `clams`
(`clamsctl`) subcommands that read them, the `CLAMS_*` settings that govern the
behaviour, and the `per_task` / `per_workflow` session rollback.

| Tier | Where | What it is |
| --- | --- | --- |
| tier 1 | `context_events` (migration 017), `context_events_v2` (builtin provider) | append-only log of everything worth remembering about a workflow |
| tier 2 | `workflows.session_ref` / `session_gen` / `checkpoint_sha` / `context_summary` / `context_tokens` | the rolling cache the planner ships to the next task |
| rollup | `context_usage` (migration 018) | per-workflow budget accounting written by the planner |
| memory | `project_memories` (migration 018) | durable facts promoted out of a finished workflow, keyed by project |

## The two event logs

`context_events` came first and speaks the *runtime* vocabulary — `turn`, `tool`,
`summary`, `compact`, `recall`, `memory`, `error` — with token accounting in the
`tokens` / `wire_bytes` columns and free-form extras in `meta_json`.

`context_events_v2` (owned by `clams.context.providers.builtin`) speaks the
*durable context* vocabulary — `objective`, `decision`, `change`, `failure`,
`convention`, `question`, `answer`, `checkpoint`, `plan` — with `title` / `body`
and `payload_json`. It is created idempotently on first use, so a database that
has never run the context path simply has no such table yet.

`GET /api/v1/workflows/{id}/context` reads **both** and returns them merged,
oldest first, each event tagged with the table it came from in `source`. Only
`context_events_v2` rows feed the rendered capsule: the capsule's sections are
written in the durable vocabulary and a legacy `turn` row has no section to
belong to.

## HTTP API

### `GET /api/v1/workflows/{id}/context`

Read-only. Query params: `render` (default `true`; `false` returns
`"capsule": null`), `limit` (max events per table, default 200).

```json
{
  "workflow_id": "wf-1",
  "status": "running",
  "session": {
    "session_mode": "per_task",
    "session_ref": "clams:wf-1:planner:g1",
    "session_gen": 1,
    "checkpoint_sha": "abc123",
    "context_tokens": 812,
    "rolled_overs": 1,
    "scopes": [{"scope": "planner", "session_ref": "...", "session_gen": 1,
                "reason": "api_reset", "rolled_overs": 1}]
  },
  "context_events": [
    {"id": 1, "seq": 1, "kind": "turn", "task_id": "t1", "tokens": 900,
     "wire_bytes": 3600, "meta": {"input_tokens": 900, "output_tokens": 120,
     "cached_tokens": 600, "cold_start": true}, "source": "context_events"}
  ],
  "context_usage": {
    "per_task": {"t1": {"events": 1, "input_tokens": 900, "output_tokens": 120,
                        "cached_tokens": 600, "touches": 1, "cold_starts": 1,
                        "session_reuse_rate": 0.0}},
    "per_workflow": {"events": 4, "input_tokens": 2100, "output_tokens": 340,
                     "cached_tokens": 1200, "touches": 3, "cold_starts": 2,
                     "session_reuse_rate": 0.3333},
    "cold_start_count": 2,
    "session_reuse_rate": 0.3333,
    "event_counts": {"context_events": 3, "context_events_v2": 1, "total": 4},
    "session_mode": "per_task",
    "session_gen": 1,
    "context_tokens": 812,
    "persisted": {"workflow_id": "wf-1", "input_tokens": 2100, "...": "..."}
  },
  "capsule": {"text": "...", "tokens": 412, "budget_tokens": 24000,
              "truncated": false, "dropped_entries": 0,
              "sections": [{"name": "workflow", "lines": ["..."]}],
              "event_count": 1, "skipped_events": 0}
}
```

404 when the workflow does not exist.


### `POST /api/v1/workflows/{id}/context/reset`

Invalidates the workflow's Claudio session: `session_gen` goes up by exactly 1
per targeted scope and a fresh `session_ref` is allocated. Optional JSON body:

```json
{"reason": "operator reset", "scope": "planner", "all_scopes": false}
```

* no body / `scope` omitted → the workflow-level (`planner`) session, i.e. the
  one mirrored onto `workflows.session_ref` / `session_gen`;
* `scope: "task:<task_id>"` → one per-task session;
* `all_scopes: true` → every scope the workflow has allocated.

Response:

```json
{"workflow_id": "wf-1", "reset": true, "reason": "operator reset",
 "scopes": [{"workflow_id": "wf-1", "scope": "planner",
             "session_ref": "clams:wf-1:planner:g2", "session_gen": 2,
             "reason": "operator reset", "rolled_overs": 2}],
 "session_gen_before": 1, "session_gen_after": 2,
 "session_ref": "clams:wf-1:planner:g2",
 "context_events_before": {"context_events": 3, "context_events_v2": 1, "total": 4},
 "context_events_after":  {"context_events": 3, "context_events_v2": 1, "total": 4},
 "context_events_unchanged": true, "reset_at": "2026-11-30 01:44:07"}
```

**The reset never touches the event log.** No `context_events` or
`context_events_v2` row is inserted, updated or deleted; the response carries
the before/after counts so a caller can assert it. This is deliberate and it is
the one difference from the planner's own rollover:
`ContextService.invalidate_session` appends a `kind=checkpoint` event because a
planner-driven rebuild needs a replay anchor, whereas an operator reset is a
control-plane action that must not add an anchor nobody asked for. The reset
reason is recorded on `context_sessions.reason` instead.

## `clams` / `clamsctl` subcommands

```
clams workflow context <workflow_id> [--render] [--json] [--limit N] [--db PATH]
clams workflow memory  <project>     [--list|--prune] [--json] [--db PATH]
```

`clamsctl` is the docker wrapper; inside the container these are the `clams`
subcommands (`clamsctl exec planner clams workflow context wf-1 --json`).

Both subcommands are implemented in the `clams.cli` **package** under
`src/clams/cli/` (`_cli.py` holds the parser and the command bodies;
`src/clams/cli/__init__.py` re-exports `main`, which is what the `clams` console
script points at). The package takes precedence over the older single-module
`src/clams/cli.py`, so all CLI changes for this feature are authored under
`src/clams/cli/`.

### `workflow context`

Prints the session, event counts, the per-workflow token rollup and one line
per task. `--render` additionally prints the capsule text. `--json` emits the
**same payload as `GET /api/v1/workflows/{id}/context`** — both call
`clams.api.context_api.context_payload`, so the two cannot drift; the capsule is
always included in the JSON, exactly as the endpoint includes it.

### `workflow memory`

Operates on `project_memories` for one project key (e.g. `owner/repo`).

Confidence decay rule (both flags use it):

```
periods = floor(days_untouched / 30)
confidence *= 0.9 ** periods          # 0.9 per whole 30 days untouched
drop the memory when the decayed confidence < 0.2
```

* `--list` (the default) is read-only and reports, per memory, the current
  confidence, the decayed confidence, days untouched, the number of 30-day
  periods applied and whether it would be dropped.
* `--prune` applies the rule: survivors get the decayed confidence written back,
  rows below `0.2` are deleted, and the decay clock is advanced by exactly the
  whole periods consumed — so running `--prune` twice on the same day is a
  no-op and a memory is never decayed for the same window twice.

`project_memories` ships from migration 018 without a confidence column, so
`workflow memory` adds `confidence REAL NOT NULL DEFAULT 1.0` and
`last_decay TEXT` idempotently on first use (the same pattern
`clams.context.sessions` uses for `context_sessions`). "Untouched since" is
`last_decay` when set, otherwise `updated_at`.


## Token rollup definitions

Every number in `context_usage` is derived from the stored events by
`clams.api.context_api`, never guessed:

| Field | Derivation |
| --- | --- |
| `input_tokens` | `meta.input_tokens` when present, else the row's `tokens` column (the context that reached the model is input) |
| `output_tokens` | `meta.output_tokens`, else `0` |
| `cached_tokens` | `meta.cached_tokens`, else `0` |
| `touches` | events with `kind = "turn"`, or any event whose `meta` carries a `cold_start` key |
| `cold_starts` | touches with a truthy `meta.cold_start` |
| `session_reuse_rate` | `(touches - cold_starts) / touches`, rounded to 4 dp; `0.0` when nothing is instrumented |

`per_task` is keyed by `task_id` and covers only task-scoped events.
`per_workflow` covers **all** events of the workflow, including the
workflow-scoped ones (`objective`, `plan`, `checkpoint`) that have no `task_id` —
which is why the two buckets legitimately differ. `cold_start_count` and the
top-level `session_reuse_rate` mirror `per_workflow`.

`context_usage.persisted` is the planner-written `context_usage` row
(`compactions`, `peak_wire_bytes`, ...) when one exists, so the operator can
compare the live rollup against the last persisted one.

## Settings

Every field maps to `CLAMS_<FIELD_UPPER>` (see `src/clams/config.py`).

| Setting | Default | Effect |
| --- | --- | --- |
| `CLAMS_WORKFLOW_SESSION_MODE` | `per_task` | `per_task` or `per_workflow`; the rollback switch below |
| `CLAMS_CONTEXT_PROVIDER` | `claudio` | `claudio` \| `mem0` \| `graphiti` \| `off` |
| `CLAMS_CONTEXT_BUDGET_TOKENS` | `24000` | capsule budget (`capsule.budget_tokens`) |
| `CLAMS_CONTEXT_MAX_WIRE_BYTES` | `262144` | never ship serialized context bigger than this |
| `CLAMS_CONTEXT_RETENTION_DAYS` | `30` | age past which the retention sweep may purge events |
| `CLAMS_SESSION_SOFT_MSGS` | `60` | soft session limit that triggers compaction |
| `CLAMS_SESSION_SOFT_TOKENS` | `40000` | soft token limit that triggers compaction |
| `CLAMS_SESSION_MAX_TOKENS` | `120000` | hard ceiling: above it the session is rebuilt from the checkpoint |
| `CLAMS_RETRY_KEEP_DIRTY` | `true` | on retry, reuse the dirty worktree + session instead of starting clean |
| `CLAMS_WORKSPACE_LOCK_TIMEOUT_S` | `120` | how long a task waits for its workflow's workspace lock |
| `CLAMS_MEMORY_PROMOTE` | `true` | promote durable facts from a finished workflow into `project_memories` |
| `CLAMS_MEM0_URL` / `CLAMS_GRAPHITI_URL` | `""` | external memory providers (`""` = disabled) |
| `CLAMS_DB_PATH` | — | the SQLite database the CLI and API read |
| `CLAMS_API_TOKEN` | — | bearer token required by every `/api/v1/**` route |

## The `per_task` / `per_workflow` rollback

`workflow_session_mode` decides how many sessions a workflow owns:

* **`per_task`** (the default): one Claudio session per task, scoped
  `task:<task_id>`. Every task starts a cold session, so `cold_start_count`
  tracks the task count and `session_reuse_rate` stays near `0`.
* **`per_workflow`**: one session per workflow, reused by every task of that
  workflow. Cold starts drop to one per workflow and `session_reuse_rate` rises
  — that reuse is the whole point, and it is what the rollup above measures.

`per_workflow` has a storage precondition, enforced by `Settings.boot_guard()`:
one session means one workspace, so if more than one executor slot can run the
same workflow (`CLAMS_EXECUTOR_CAPACITY > 1`) then `CLAMS_WORK_ROOT` and
`CLAMS_CLAUDIO_WORKSPACE_ROOT` must name the same volume
(`shared_storage()`). Otherwise the second slot would get a different, empty
checkout for the same session, so Clams **refuses to boot** rather than corrupt
the workflow.

Rolling back is therefore a one-line change, and it is the recovery path when
`per_workflow` cannot be satisfied on the current storage:

```
CLAMS_WORKFLOW_SESSION_MODE=per_task   # then restart the planner/executor
```

`per_task` needs no shared storage, so the rollback always boots. It is not
destructive: `context_events` / `context_events_v2` are append-only and survive
untouched, and the tier-2 cache is rebuilt from them by the next planner cycle.
The per-workflow scopes already recorded in `context_sessions` are left in place
as history — they simply stop being allocated from. A workflow row may also pin
its own mode in `workflows.session_mode` (`NULL` = inherit
`CLAMS_WORKFLOW_SESSION_MODE`); that override is what the endpoint reports as
`session.session_mode`.

After a rollback, use `POST /api/v1/workflows/{id}/context/reset` (or the CLI's
read-only `workflow context` view) to move a workflow off a session that went
bad — the reset changes only session bookkeeping, never the event log.

## Tests

`tests/integration/test_context_api.py` covers the endpoint pair and the CLI
against an in-process `TestClient` and a migrated temp database — no live
service, no network.
