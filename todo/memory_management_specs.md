# Memory management — spec

Operator-facing management of durable project memory (`project_memories`):
expose it over HTTP, give it a UI, make deletion recoverable (tombstones),
make decay a shared first-class module, and account for the space memory
occupies. Spec only — no implementation code in this document.

## Current state

| Area | Today | Where |
| --- | --- | --- |
| Storage | `project_memories` (migration 022): `id`, `project_key`, `kind`, `key`, `value`, `tokens`, `workflow_id`, `created_at`, `updated_at`, `UNIQUE(project_key, kind, key)`. `confidence REAL DEFAULT 1.0` and `last_decay TEXT` are added lazily on first CLI use (no migration). | `migrations/022_context_usage.sql`, `src/clams/cli/_cli.py::_ensure_memory_schema` |
| Decay rule | `periods = floor(days_untouched / 30)`; `confidence *= 0.9 ** periods`; drop when decayed `confidence < 0.2`. Decay clock advances by exactly the whole periods consumed, so a second prune the same day is a no-op. Constants `MEMORY_DECAY_FACTOR=0.9`, `MEMORY_DECAY_DAYS=30`, `MEMORY_DROP_BELOW=0.2`. | `src/clams/cli/_cli.py::_memory_decay` |
| CLI | `clams workflow memory <project> [--list|--prune] [--json] [--db PATH]`. `--list` is a read-only dry-run preview; `--prune` applies decay and **hard-deletes** rows below 0.2. No pin, no restore, no cross-project view. | `src/clams/cli/_cli.py::_workflow_memory`, `docs/workflow-memory.md` |
| learn()/recall() | `BuiltinContextProvider.learn(project_key, event, key=…)` upserts on `(project_key, kind, key)`; `recall(workflow_id, query, limit)` does a `LIKE` search over `key`/`value`, returns `[]` when `CLAMS_MEMORY_PROMOTE` is off. `recall()` does **not** filter by confidence and does not see decay. | `src/clams/context/providers/builtin.py` |
| Mirrors | `mem0` / `graphiti` providers (`CLAMS_CONTEXT_PROVIDER`) implement the same five methods (`append/recent/recall/learn/purge`) behind `ResilientProvider` (time-boxed, circuit-broken, fallback to the SQLite result). They mirror what SQLite holds; nothing mirrors deletions or decay back to them. | `src/clams/context/providers/{mem0,graphiti,base}.py` |
| HTTP today | **No memory endpoints.** Memory is only reachable through `GET /api/v1/workflows/{id}/context` (per-workflow view) or the CLI. No list/stats/detail/mutation surface exists. | `src/clams/api/app.py` |
| Space | Each row carries an approximate `tokens` count (`ContextEvent.approx_tokens`); `context_usage` rolls up per-workflow context cost. Nothing aggregates memory size per project, nothing reports the DB share, nothing bounds total memory growth. | `src/clams/context/events.py`, migration 022 |

## Goals

1. A read + mutate HTTP API under `/api/v1/memory/*` with bearer auth,
   read-only-connection reads (`ro_dep`) and writer connections for mutations.
2. Recoverable deletion: **release** = soft-delete (tombstone), with restore;
   hard delete only via explicit compact (`purge_tombstones`).
3. **Pinning**: pinned memories never decay and never drop.
4. Decay logic extracted into one shared module used by CLI, API and compact —
   single source of truth for the rule.
5. Space accounting: tokens, bytes and DB share per project and overall.
6. Compact operations (`decay_prune`, `dedupe`, `purge_tombstones`) that are
   **dry-run by default** and audited via `repo_events` with `scope="memory"`.
7. A Memory panel in the UI sidebar.
8. Provider mirrors stay consistent with tombstone/pin state (best-effort).

## Non-goals

- No new external memory provider; mem0/graphiti keep their current contract.
- No change to workflow-scoped context (`context_events`, `context_events_v2`,
  capsule, session reset) beyond reusing the shared decay module.
- No edit-in-place of memory `value` through the API (memory is promoted, not
  authored; edit would break the `(project_key, kind, key)` identity).
- No automatic background scheduler in P1/P2; compaction is operator-triggered.
- No migration backfill of `confidence`/`last_decay` beyond the existing
  idempotent `ALTER` pattern (a proper migration may replace it later).

## Backend design

### Shared decay module refactor

New module `src/clams/memory/decay.py` (package `src/clams/memory/`) owning:

- the constants (`MEMORY_DECAY_FACTOR`, `MEMORY_DECAY_DAYS`,
  `MEMORY_DROP_BELOW`) and the decay function (same math as today);
- `ensure_schema(conn)` — the idempotent column-adding currently inlined in
  `_cli.py::_ensure_memory_schema`, extended with the new columns below;
- `evaluate(rows, now)` → per-row `(decayed_confidence, periods, days,
  would_drop, is_pinned, is_tombstoned)` — pure, no writes;
- `apply_prune(conn, …)` — write path used by both `--prune` and the API's
  `decay_prune` compact op.

`_cli.py` imports from it and keeps identical CLI output/JSON shape (existing
tests in `tests/integration/test_context_api.py` must keep passing). The API
never re-implements decay; it calls the same module, so CLI `--list` and
`GET /api/v1/memory/list?preview_decay=true` can never drift — same guarantee
the context payload already gives CLI vs HTTP.

### Data-model additions (tombstone + pinned)

Added idempotently by `ensure_schema` (same ALTER-on-first-use pattern):

| Column | Type / default | Meaning |
| --- | --- | --- |
| `released_at` | `TEXT NULL` | tombstone clock; `NULL` = live. Non-null means released (soft-deleted). |
| `released_by` | `TEXT NULL` | actor (`api:<token-subject>`, `cli`, `compact:<op>`). |
| `release_reason` | `TEXT NULL` | free-text reason from the caller. |
| `pinned` | `INTEGER NOT NULL DEFAULT 0` | 1 = exempt from decay and from `decay_prune`. |
| `pinned_at` | `TEXT NULL` | when pinned. |
| `pinned_by` | `TEXT NULL` | actor. |

Semantics:

- `recall()` and default list views filter `released_at IS NULL`.
- Decay skips `pinned=1` rows and tombstoned rows; a pinned row's decay clock
  is not advanced while pinned (unpinning resumes from `last_decay`).
- Re-release of a tombstone and restore of a live row are idempotent no-ops
  (200 with `changed: false`).
- `learn()` upsert on a tombstoned `(project_key, kind, key)` **revives** it:
  clears `released_*`, refreshes `value`/`tokens`/`updated_at`, resets
  `confidence` to 1.0 (a fresh promotion is a fresh fact).

### Endpoints

All under `API_PREFIX`, bearer-token-gated like every `/api/v1/**` route;
reads use `ro_dep`, mutations use `writer_dep`. 404 unknown id, 409 conflicts
(e.g. pin a tombstone), 400 bad params.

| Endpoint | Purpose / params | Response highlights |
| --- | --- | --- |
| `GET /api/v1/memory/projects` | one row per `project_key`: count live, count tombstoned, count pinned, sum `tokens`, min/max `updated_at`. | `{"projects": [{"project_key", "live", "tombstoned", "pinned", "tokens", ...}], "total": {...}}` |
| `GET /api/v1/memory/list` | query: `project` (required or `*`), `kind`, `q` (LIKE on key/value), `include_released` (default false), `include_decay_preview` (default true), `limit` (default 100, max 500), `offset`. | rows with `id, kind, key, value, tokens, workflow_id, confidence, decayed_confidence, days_untouched, periods_applied, would_drop, pinned, released_at, created_at, updated_at` |
| `GET /api/v1/memory/stats` | global rollup: totals by state, tokens, bytes, DB share (see Space accounting), decay-rule echo, tombstone age histogram. | `{"totals", "by_project", "by_kind", "space", "decay_rule"}` |
| `GET /api/v1/memory/{id}` | single row + its decay evaluation + provenance (`workflow_id`, links). | full row, `404` unknown |
| `DELETE /api/v1/memory/{id}` | **hard delete** (the only immediate one). Body: `{"reason": "..."}`. Refuses pinned rows (409) unless `force=true`. | `{"deleted": true, "id", "tokens_freed"}` |
| `POST /api/v1/memory/release` | soft-delete one or many: `{"ids": [..], "reason": "..."}` (or `{"project": "...", "all_expired": true}` in P2). Sets `released_at/released_by/release_reason`. | `{"released": [ids], "already": [ids], "not_found": [ids]}` |
| `POST /api/v1/memory/compact` | run compact ops; **`dry_run` defaults to true** (see Compact operations). Body: `{"ops": ["decay_prune","dedupe","purge_tombstones"], "dry_run": true, "params": {...}}`. | per-op plan/summary + `audit_event_id` |
| `POST /api/v1/memory/{id}/pin` | set `pinned=1`, `pinned_at`, `pinned_by`. 409 if tombstoned. | `{"pinned": true, "id"}` |
| `POST /api/v1/memory/{id}/unpin` | clear pin fields; decay clock restarts from now. | `{"pinned": false, "id"}` |
| `POST /api/v1/memory/{id}/restore` | clear `released_*`, reset `confidence` to 1.0 and `last_decay` to now (a restored memory starts a fresh decay window). 409 if a live row with the same unique key exists (would collide). | `{"restored": true, "id"}` |

### Dry-run-first + audit events

Every mutating endpoint that can be previewed (release, compact) accepts
`dry_run` and **defaults it to true**; the caller must send
`"dry_run": false` to actually write. This mirrors the CLI's
`--list`/`--prune` split and makes the UI's preview→confirm flow the API's
happy path, not an afterthought.

Every **applied** mutation appends one audit row via
`repo_events.append_event(conn, "memory", <ref>, level, message, data)` —
i.e. the existing `events` table with `scope="memory"`:

| Action | ref | level | message | data |
| --- | --- | --- | --- | --- |
| release | `project_key` | info | `memory_released` | ids, count, reason, tokens_freed |
| restore | `project_key` | info | `memory_restored` | id |
| pin / unpin | `project_key` | info | `memory_pinned` / `memory_unpinned` | id, key |
| hard delete | `project_key` | warn | `memory_deleted` | id, key, tokens |
| compact (applied) | `project_key` or `global` | warn | `memory_compacted` | ops, per-op counts, freed tokens/bytes |

Dry runs append nothing. Audit rows are visible on the existing
`GET /api/v1/events` stream, so Activity picks them up for free.

### Space accounting

`GET /api/v1/memory/stats` (and a `space` block inside `projects`/`list`)
reports, per project and globally:

- **tokens** — sum of the `tokens` column (live / pinned / tombstoned split);
  tombstoned tokens are *retained*, not freed, until `purge_tombstones`.
- **bytes** — `length(value)` + row overhead approximation per row, summed.
- **DB share** — `SUM(LENGTH(value))` (and per-table row count) for
  `project_memories` against `PRAGMA page_count * PRAGMA page_size` for the
  whole DB, i.e. the percent of the database the memory table occupies.
  Reported as `{memory_bytes, db_bytes, share}`; `share` is `null` when the
  pragmas are unavailable (read-only edge cases).
- **growth** — `created_at` bucketed by week for the last 12 weeks (cheap
  `strftime` group-by), so the UI can show a sparkline without history tables.

No new tables; everything is derived at query time, same philosophy as the
`context_usage` rollup ("derived, never guessed").

### Compact operations

`POST /api/v1/memory/compact` takes an ordered list of ops, runs them in one
transaction per op, and returns a per-op report. `dry_run=true` (default)
computes and returns the report without writing; `dry_run=false` applies the
identical plan and appends the audit event. The plan must be deterministic:
dry-run then run with the same params yields the same ids.

| Op | What it does | Params (defaults) |
| --- | --- | --- |
| `decay_prune` | Apply the shared decay rule across scope (`project` or all): write back decayed confidence + advance clock for survivors; **release** (tombstone, not delete) rows below `drop_below`. Pinned rows skipped. This changes today's `--prune` hard-delete into a tombstone for API callers; the CLI keeps deleting until P2 flips it. | `factor`, `every_days`, `drop_below` (rule defaults) |
| `dedupe` | Find rows whose normalized `value` (whitespace/case-folded) collides within one `(project_key, kind)`; keep the newest by `updated_at`, release the rest with `release_reason="dedupe:<kept_id>"`. | `scope` |
| `purge_tombstones` | Hard-delete tombstones older than `older_than_days` (default 30). The only op that deletes rows; reports `rows_deleted`, `tokens_freed`, `bytes_freed`. | `older_than_days` |

**P3 — LLM consolidation**: a fourth op `consolidate` that asks the configured
Claudio model to merge near-duplicate/overlapping memories per project into
fewer, richer ones: propose `{merge: [ids] -> {kind, key, value}}` pairs,
apply as *new row + release sources* (so it stays reversible), and — because
LLM output is not trusted — `consolidate` is **never** applied implicitly:
dry-run returns proposals with a `proposal_id`; a second call with
`apply: <proposal_id>` commits. Proposals expire after 24h. Cost is reported
in the response (input/output tokens) and bounded by a per-run token cap.

### Provider mirror behaviour

SQLite stays the source of truth; mirrors are best-effort and never block an
operator action:

- **release / restore / delete / pin** — after the SQLite write commits, the
  API makes a time-boxed call on the configured provider (mem0/graphiti) to
  mirror it (`purge` for delete/release, `learn` for restore). Failures are
  swallowed by `ResilientProvider` and recorded in the audit event's `data`
  as `mirror: {"ok": false, "error": ...}` — the mutation itself still
  succeeds (200), matching how task flows already treat provider outages.
- **decay / compact** — not mirrored per row; providers re-`recall` from
  SQLite semantics on their next read, and `purge_tombstones` maps to the
  provider's `purge`.
- `GET /api/v1/memory/stats` includes a `mirror` block: provider name,
  circuit state, last mirror success/failure — so the UI can show "mem0:
  degraded" instead of silently diverging.
- With `CLAMS_CONTEXT_PROVIDER=off` or `claudio`, mirror blocks report
  `{"provider": null}` and nothing is attempted.

## UI design

New **Memory** panel in the sidebar (between Improvements and Activity),
route `#/memory`, component `frontend/src/components/Memory.tsx`, API calls
through `frontend/src/api.ts`. Read-mostly; every mutation goes through the
dry-run → confirm flow.

- **Stats strip** — top row of stat cards (same style as Overview): live
  memories, pinned, tombstones, total tokens, DB share %. Each card matches
  the `stats` payload field; DB share gets a subtle warning tone above a
  threshold (e.g. 5%).
- **Project chips** — horizontal chip row from `GET /api/v1/memory/projects`
  (`All` + one per project, count badge, tombstone count as a muted suffix).
  Selecting a chip scopes the table and every action.
- **Toolbar** — search box (debounced `q`), kind filter select, "show
  released" toggle, sort (confidence / updated / tokens), and buttons:
  **Pin**, **Release**, **Compact…** (enabled by row selection; Release/Pin
  act on selected ids).
- **Memory table** — one row per memory: kind badge, `key` (bold) + `value`
  (truncated, expandable), **confidence bar** (filled width = current
  confidence, colored by threshold) with a **decay ghost** — a translucent
  marker/segment showing where confidence will sit after the next decay
  period, and a strikethrough ghost row state for `would_drop` rows;
  tombstoned rows render dimmed with a "released <date>" tag and a Restore
  action; pin icon (filled when pinned, click toggles pin/unpin); tokens and
  days-untouched columns.
- **Compact modal** — op checkboxes (`decay_prune`, `dedupe`,
  `purge_tombstones`; `consolidate` in P3) with per-op params, a **Preview**
  button that calls `compact` with `dry_run=true` and renders the per-op plan
  (ids affected, tokens/bytes to free), then **Apply** which re-sends with
  `dry_run=false` and shows the audit-linked result. Apply is disabled until
  a preview exists for the current params.
- **Empty state** — when a project (or All) has no memories: illustration-free
  quiet panel explaining that memories appear when a finished workflow
  promotes durable facts (`CLAMS_MEMORY_PROMOTE`), with a link to
  docs/workflow-memory.md and a "Refresh" action. Distinct copy for
  "no project has memories yet" vs "this project's memories are all released"
  (the latter offers Restore-all preview).

SSE: the panel subscribes to the existing events stream and refreshes on
`scope="memory"` events, so a CLI-side prune updates the UI.

## Phasing

### P1 — read API + shared decay + UI read view

- `src/clams/memory/decay.py` refactor; CLI rewired, output unchanged.
- Schema additions (`released_*`, `pinned*`) landed but unused by writes.
- Read endpoints: `GET /api/v1/memory/projects`, `list`, `stats`, `{id}`.
- UI: panel, stats strip, project chips, table with confidence bars and decay
  ghosts, empty state (read-only; no mutation buttons yet).
- **Tests**: unit — decay module parity with old CLI math (incl. pin/tombstone
  skip); integration — the four GET endpoints against a migrated temp DB
  (TestClient, same harness as `test_context_api.py`); CLI regression tests
  green; UI: component tests for table rendering (ghost/drop states) and
  empty state.

### P2 — mutations + compact + audit + UI actions

- `release`, `restore`, `pin`, `unpin`, `DELETE`, `compact`
  (`decay_prune`, `dedupe`, `purge_tombstones`), dry-run-first, `repo_events`
  `scope=memory` audit rows; `recall()`/CLI `--prune` switch to tombstone
  semantics; provider mirror calls.
- UI: toolbar actions, compact modal with preview→apply, restore, pin toggle,
  SSE refresh.
- **Tests**: integration — every mutation incl. idempotency (double release,
  restore-collision 409), dry-run writes nothing and appends no event,
  applied run appends exactly one `scope=memory` event with expected
  message/data; compact determinism (dry-run plan == applied ids); mirror
  failure still 200 + `mirror.ok=false`; CLI `--prune` now tombstones and
  `--list` shows released; UI tests for modal preview/apply gating.

### P3 — consolidation + polish

- `consolidate` op (propose/apply two-step, token cap, expiry), space
  growth sparkline, tombstone age histogram, `all_expired` bulk release.
- **Tests**: consolidation proposal/apply/expiry/cap unit tests with a stubbed
  model; proposal replay rejected; stats growth buckets; UI test for
  sparkline + bulk release flow.

## Open questions

1. **Decay clock on restore** — should a restored memory restart at
   `confidence=1.0` (fresh slate, spec default) or resume at its last decayed
   value (punishes accidental releases less, but resurrects stale facts)?
2. **CLI `--prune` semantics flip** — is it acceptable for P2 to change
   `--prune` from hard-delete to tombstone (breaking for scripts that parse
   `dropped` as "gone"), or should the CLI keep deleting and only the API
   tombstone, with `purge_tombstones` as the reconciler?
3. **Pin authority** — is pinning operator-only (API token), or may a
   workflow's promotion path pin automatically (e.g. `kind=decision` pinned
   on learn)? Auto-pin risks pin-rot; manual-only risks decisions decaying.
4. **Tombstone retention** — 30 days default for `purge_tombstones`: right
   default, or should it track `CLAMS_CONTEXT_RETENTION_DAYS` so one setting
   governs all retention?
5. **Consolidation cost budget** — should P3 `consolidate` run under the
   existing per-workflow context budget machinery, or get its own
   `CLAMS_MEMORY_CONSOLIDATE_TOKEN_CAP` setting (new config surface vs.
   clearer accounting)?
