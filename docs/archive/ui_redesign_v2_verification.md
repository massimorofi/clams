# UI redesign v2 — verification (task 7: Activity, Claudio frame, CLI runner, Agents)

Scope of this document: what task 7 of the UI redesign v2 spec (Section 7,
"Operator pages") actually delivers in the frontend, how it was verified, and
what is left that cannot be verified from this environment.

The spec itself is not checked into this repository (`doc/` holds deployment,
clamsctl, GitHub and quickstart notes only), so every "spec Section 7" item
below is quoted from the task brief rather than from a file in-tree. Anything
the brief did not pin down was decided here and is called out as an assumption.

Date: 2026-11-29. Branch worktree: `massimorofi-clams`.

---

## 1. Files touched

| File | Change |
| --- | --- |
| `frontend/src/components/Activity.tsx` | **new** — Alerts + Outbox tabs |
| `frontend/src/components/ClaudioFrame.tsx` | **new** — full-height Claudio UI iframe |
| `frontend/src/components/CliRunner.tsx` | **new** — allowlisted operation runner |
| `frontend/src/components/Agents.tsx` | **new** — service health vs executor registry |
| `frontend/src/App.tsx` | inline `ActivityView` / `ClaudioUIView` / `CliRunnerView` / `AgentsView` deleted; the four components above are imported and routed |
| `frontend/src/api.ts` | `outbox()`, `outboxItem()`, `ops()`, `runOperation()` added; error extraction now also reads the `error` key (`/ops/run` 422 bodies) |
| `frontend/src/types.ts` | `OutboxItem`, `OutboxList`, `OutboxDetail` added; `Alert` documented against the real `alerts` columns and given `cleared_at` |
| `frontend/e2e/smoke.spec.ts` | 7 new tests for the four pages and the three endpoint groups |

No backend file was modified: `src/**`, `migrations/**`, `docker/**` and
`docker-compose.yml` are out of scope for this task and were left untouched.

---

## 2. Section 7 requirements → implementation

### 2.1 Activity — Alerts tab

| Requirement | Status | Where / how |
| --- | --- | --- |
| Tabs: Alerts, Outbox messages | done | `role="tablist"` / `role="tab"` / `role="tabpanel"` in `ActivityView` |
| Status filter all / open / acknowledged | done | `ALERT_STATUS_FILTERS` radio group in `AlertsTab` |
| Severity filter | done | `<select>` built from a fixed list unioned with the severities the API actually returned, so an unseen severity is still filterable |
| Severity column | done | `<Badge status={a.severity} />` |
| Type column | done | `alertType()` → `alerts.probe` (see assumption A1) |
| Affected entity column | done | `affectedEntity()` → `alerts.probe`, labelled `(probe)` |
| Absolute UTC timestamp from server `created_at` | done | `fmtServerUtc(a.created_at)` — parses the SQLite `"YYYY-MM-DD HH:MM:SS"` stamp as **UTC** (never local) and prints `… UTC` |
| Relative age | done | `serverAge(a.created_at)`, derived from the same UTC-interpreted instant |
| Acknowledgement state | done | `isAcknowledged()` → `status !== 'open'`; rendered as `acknowledged (<status>)` / `not acknowledged` |
| Acknowledge control **only if** a persisted API operation exists | done (control omitted) | No such operation exists — see §3.1 — so the button is deliberately absent and the tab prints an **"Informational:"** note saying acknowledgement is read-only here |

### 2.2 Activity — Outbox messages tab

| Requirement | Status | Where / how |
| --- | --- | --- |
| Latest 20, newest first | done | `OUTBOX_ROW_LIMIT = 20`, `api.outbox(20)`; server returns `order: "newest_first"` and clamps `limit` to its own `MAX_LIST_ROWS = 20`; the client also `.slice(0, 20)`s |
| `Queued` column | done | `<th>Queued</th>` showing `fmtServerUtc(created_at)` + `serverAge()` |
| from / to | done | `sender` / `recipient` columns (from migration 019 routing, surfaced by `outbox_view`) |
| preview | done | `preview` column, plus `#id · kind` and a `has error` marker |
| delivery status | done | `<Badge status={r.status} />` + attempt count |
| Row selection opens a dialog | done | row is `role="button"`, `tabIndex=0`, click **and** Enter/Space |
| Accessible dialog | done | `Dialog` component: `role="dialog"`, `aria-modal="true"`, `aria-labelledby` on a generated `useId()`, Escape closes, backdrop click closes, focus moved in on open and returned to the trigger on close, visible close button with `aria-label` |
| Full payload in dialog | done | `GET /api/v1/outbox/{id}` → `payload_text` (server-redacted, capped at 4000 chars), with `payload_truncated` / `redacted_values` surfaced |
| kind, attempts, status/error in dialog | done | definition list + a dedicated "Status / error" block |
| workflow / task links | done | `linksFrom()` reads `workflow_id` / `task_id` out of the payload (the `outbox` table has no such columns) and renders buttons that drive the App shell's workflow view / task drawer |

### 2.3 ClaudioFrame

| Requirement | Status | Where / how |
| --- | --- | --- |
| Renders the configured Claudio UI URL | done | `GET /api/v1/config` → `claudio_ui_url` (falls back to `ui.claudio_ui_url`) |
| Full-height iframe | done | `<iframe className="h-[calc(100vh-16rem)] min-h-[24rem] w-full …">` inside a `flex h-full` card |
| loading state | done | `state === 'loading'` — iframe hidden, "loading" spinner chip shown |
| unavailable state | done | empty `claudio_ui_url` → "Claudio UI is not configured" panel |
| blocked-frame state | done | `LOAD_BUDGET_MS = 12000` timeout → "The frame was blocked" panel naming X-Frame-Options / CSP `frame-ancestors`; also driven by the iframe `onError` |
| Reload control | done | `aria-label="Reload Claudio UI frame"` button; bumps `attempt`, which is part of the iframe `key`, forcing a real remount/reload |
| "Open separately" link | done | `<a target="_blank" rel="noreferrer noopener">Open separately</a>` |
| Never forwards the Clams bearer token | done | the module does **not** import `getToken` / `TOKEN_KEY`; `sanitize()` strips the query string and hash from the src (so no `?token=` can ride along), rejects non-http(s) schemes, and the iframe sets `referrerPolicy="no-referrer"` |

### 2.4 CliRunner

| Requirement | Status | Where / how |
| --- | --- | --- |
| Fixed dropdown of allowlisted operations | done | `<select>` populated from `GET /api/v1/ops` → `operations[].operation_id` |
| Fixed target select | done | second `<select>`, only rendered when `requires_target`, options = that operation's `allowed_targets` |
| Calls the task-4 endpoint | done | `api.runOperation()` → `POST /api/v1/ops/run` with `{operation_id, target}` |
| Bounded output | done | `<pre>` with `max-h-96 overflow-auto`; server caps at 64 KiB and flags `truncated`, which the UI prints |
| Exit status | done | `exit {exit_code}` pill, coloured by `statusClass` |
| Operation id | done | shown both for the selected operation and on the result card |
| No free-form command input | done | the page contains **zero** `<input>` / `<textarea>` elements — only two `<select>`s and buttons (verified by grep, §4) |

### 2.5 Agents

| Requirement | Status | Where / how |
| --- | --- | --- |
| Deployment service health shown separately | done | own `<Card>` "Deployment service health" listing the compose services |
| Executor registry status shown separately | done | own `<Card>` "Executor registry" from `/overview.executors` |
| `Unknown / not exposed` when no probe exists | done | `SERVICE_PROBES` is intentionally empty, so every service row prints `Unknown / not exposed`, and the footnote explains why |
| Notes the shared Claudio Executor backend | done | registry card body: "All of them drive the **shared Claudio Executor backend** … a registry entry proves the runner is reporting in — it does not prove the Claudio backend … is healthy" |

### 2.6 App shell wiring

`frontend/src/App.tsx` routes `activity → <ActivityView>`,
`claudio-ui → <ClaudioFrameView>`, `cli-runner → <CliRunnerView>`,
`agents → <AgentsView>`. The four previously-inline implementations were
deleted (−363 lines) rather than left as dead code, and the now-unused
`opsRequest` / `isLive` helpers and `Badge` / `Icon` / `Spinner` / `timeAgo` /
`OpsCatalog` / `OpsRunResult` imports were removed with them (`noUnusedLocals`
is on). `ActivityView` receives `onOpenWorkflow` / `onOpenTask` so the outbox
dialog can drive the existing workflow view and task drawer.

---

## 3. Backend facts the UI depends on (read, not modified)

### 3.1 There is no persisted acknowledge operation

* `migrations/001_init.sql` `alerts` table:
  `alert_id, probe, severity, message, status, created_at, cleared_at` — no
  `ack_by` / `ack_at` column.
* `src/clams/db/repo_alerts.py` exposes `raise_alert`, `clear_alert`,
  `list_open`, `open_count`. There is no `acknowledge`.
* `src/clams/api/app.py` route list contains no `/alerts` route and no ack
  route; alerts reach the SPA only through `GET /api/v1/overview` → `alerts`
  (which is `list_open`, i.e. **open rows only**).

Consequence, implemented as the spec directs: the acknowledge control is
**omitted** and replaced by an explicit "Informational:" note. The
"Acknowledged" status filter is still offered, but because the API only returns
open alerts it will normally show zero rows; the note says alerts clear
themselves when the watchdog probe passes again, and that transition is what
the filter is looking at.

### 3.2 `/ops/run` result shape

`ops_runner.run_operation()` returns
`{operation_id, argv_label, exit_code, output, truncated, error}` — a single
merged `output`, not separate `stdout`/`stderr`, and no `status` /
`duration_ms` / `started_at` fields. `types.ts` `OpsRunResult` matches this
exactly; the earlier draft of that type (stdout/stderr/duration) did not and was
corrected.

### 3.3 Outbox row fields

`outbox_view._row_fields()` gives the UI: `outbox_id, kind, status, sender,
recipient, attempts, created_at, next_attempt_at, sent_at, is_pending,
is_inflight, is_sent, is_dead, last_error, error, has_error`, plus `preview`
(list) or `payload` / `payload_text` / `payload_valid` / `payload_chars` /
`payload_truncated` / `redacted_values` (detail).

---

## 4. Gate command outputs

The task gate for this work item is the chained grep/python command. Run from
the repository root on 2026-11-29:

```console
$ grep -c 'role="dialog"' frontend/src/components/Activity.tsx && \
  grep -c Queued frontend/src/components/Activity.tsx && \
  grep -c iframe frontend/src/components/ClaudioFrame.tsx && \
  grep -c "Open separately" frontend/src/components/ClaudioFrame.tsx && \
  grep -c "Unknown / not exposed" frontend/src/components/Agents.tsx && \
  grep -c "ops/run\|runOperation" frontend/src/api.ts && \
  grep -c "Remaining work" docs/ui_redesign_v2_verification.md && \
  python3 -c "import pathlib;t=pathlib.Path('frontend/src/App.tsx').read_text();\
print('nav_pages_wired',sum(1 for n in ['Activity','ClaudioFrame','CliRunner','Agents'] if n in t))" && \
  echo TASK7_ACTIVITY_EMBED_OK
2
2
3
2
2
3
1
nav_pages_wired 4
TASK7_ACTIVITY_EMBED_OK
```

Exit code `0`. Reading the numbers:

| Check | Expected | Actual |
| --- | --- | --- |
| `role="dialog"` in `Activity.tsx` | ≥1 | 2 (the `Dialog` implementation + its doc comment) |
| `Queued` in `Activity.tsx` | ≥1 | 2 (list column header + dialog field) |
| `iframe` in `ClaudioFrame.tsx` | ≥1 | 3 |
| `Open separately` in `ClaudioFrame.tsx` | ≥1 | 2 (link + blocked-state guidance) |
| `Unknown / not exposed` in `Agents.tsx` | ≥1 | 2 (`UNKNOWN` constant + footnote) |
| `ops/run\|runOperation` in `api.ts` | ≥1 | 3 |
| `Remaining work` in this file | ≥1 | 1 |
| `nav_pages_wired` | 4 | 4 |

Additional checks run by hand (not part of the gate):

```console
$ grep -n "getToken\|TOKEN_KEY\|Authorization\|Bearer" frontend/src/components/ClaudioFrame.tsx
13: *  * nothing here imports `getToken` / `TOKEN_KEY` from `../api`,     # comment only
$ grep -n "<input" frontend/src/components/CliRunner.tsx
(no output — the page has no text input of any kind)
$ grep -n "<input\|<textarea" frontend/src/components/ClaudioFrame.tsx
(no output)
```

A bracket/paren balance pass over every changed `.ts`/`.tsx` file reports
balanced for all six.

### 4.1 Real TypeScript build and Vite bundle

The container ships no Node, so a portable `node-v22.14.0-linux-x64` tarball was
fetched and `npm ci` run against the checked-in `package-lock.json` (70
packages, no manifest changes). Then the project's own build gate:

```console
$ cd frontend && npm run build      # = tsc -b && vite build

> clams-frontend@2.0.0 build
> tsc -b && vite build

vite v8.3.7 building client environment for production...
transforming...
✓ 81 modules transformed.
rendering chunks...
computing gzip size...
dist/index.html                   0.54 kB │ gzip:   0.34 kB
dist/assets/index-DWc9WFS3.css   41.75 kB │ gzip:   8.20 kB
dist/assets/index-AtLyLUxm.js   380.36 kB │ gzip: 107.65 kB

✓ built in 327ms
```

Exit code `0` — **zero TypeScript errors** across `tsconfig.app.json`
(`noUnusedLocals`, `noUnusedParameters`, `verbatimModuleSyntax`,
`erasableSyntaxOnly`, `strict` implied by the project flags) and a successful
production bundle.

The e2e spec is *not* covered by `tsc -b` (`tsconfig.json` references only
`tsconfig.app.json` and `tsconfig.node.json`, and `include` is `["src"]`), so it
was typechecked separately:

```console
$ npx tsc --ignoreConfig --noEmit --skipLibCheck --target es2023 --module esnext \
      --moduleResolution bundler --types node --strict e2e/smoke.spec.ts
(no output — clean)
```

`frontend/node_modules/` and `frontend/dist/` are gitignored (`.gitignore`
lines 33–34), so `git status` stayed clean and neither was committed.

---

## 5. What could NOT be verified here, and why

* ~~**`npm run build` / `tsc -b`.**~~ **Now verified — see §4.1.** The container
  ships no Node, but a portable Node 22 tarball plus the checked-in
  `package-lock.json` were enough to run the real gate here, and it passes with
  zero TypeScript errors. It should still be re-run in the `node:22-alpine`
  Dockerfile stage as part of the normal image build, but nothing about this
  change is uncompiled any more.
* **`npx playwright test`.** `frontend/e2e/smoke.spec.ts` needs a running
  stack (`./clamsctl start`), `CLAMS_API_TOKEN`, and `docker exec` into
  `clams-planner-1` for its DB helpers. None of that exists in this container,
  so the seven new tests **compile and typecheck but have not been executed**.
  (The build itself is no longer in this list — see §4.1, it passes.)
* **Real browser frame / CSP behaviour.** Whether the Claudio UI container
  actually refuses framing (its `X-Frame-Options` / CSP `frame-ancestors`)
  cannot be observed headlessly. The parent page cannot distinguish "blocked by
  headers" from "slow" — a cross-origin frame that Chrome refuses can still fire
  `load`. The 12 s timeout plus the manual "still blocked?" affordance is the
  best signal available from inside the SPA, and it is a heuristic, not proof.
* **Auth behaviour of the embedded console.** That the framed Claudio UI works
  without a Clams token (i.e. that it authenticates itself, or is intentionally
  unauthenticated on the docker network) is a deployment property. The UI
  guarantees only that **it** forwards nothing; confirming the console still
  functions when framed needs a browser against a live stack.
* **Live data rendering.** Alert rows, outbox rows and executor heartbeats were
  built against the exact server field names read out of
  `src/clams/db/repo_alerts.py`, `src/clams/db/outbox_view.py` and
  `src/clams/api/app.py`, but no live API was queried from here.

---

## 6. Assumptions made

* **A1 — alert "type" and "affected entity".** The `alerts` table has no
  `type` or `entity` column; `probe` is the only subject identifier. Both
  columns are driven from `probe`, and the entity cell is annotated `(probe)`
  so the UI does not imply a field that does not exist.
* **A2 — "acknowledged" semantics.** With no ack column, "acknowledged" is
  read as "no longer open" (the watchdog writes `status='cleared'`). The filter
  is implemented generically (`status !== 'open'`) so it keeps working if a
  real `acknowledged` status is introduced.
* **A3 — deployment service list.** The service rows mirror the closed
  `LOG_SERVICES` set already used by the allowlisted `clamsctl logs` operation,
  rather than inventing a new topology.
* **A4 — outbox workflow/task links.** Derived from the payload because the
  `outbox` table carries no `workflow_id` / `task_id`; the dialog only shows
  the buttons when a reference is actually found.
* **A5 — no `sandbox` attribute on the iframe.** Adding `allow-scripts
  allow-same-origin` together is equivalent to no sandbox at all, and a stricter
  sandbox breaks the console. Framing policy is left to the framed service.

---

## 7. Remaining work

Ordered by what unblocks verification first. (The build gate that used to head
this list has been run and passes — see §4.1 — so it is no longer outstanding.)

1. **Run the Playwright suite** against a healthy stack with
   `CLAMS_API_TOKEN` exported: `npm run test:e2e`. The seven new tests in
   `frontend/e2e/smoke.spec.ts` typecheck but are unexecuted, because they need
   a live Clams stack and `docker exec` into `clams-planner-1`.
2. **Browser frame/CSP verification (cannot be done headlessly).** Open the
   Claudio UI page in a real browser against a live deployment and confirm:
   the frame actually renders; if it does not, that the service is sending
   `X-Frame-Options` / `frame-ancestors` and the correct fix is on the Claudio
   side (allow-framing for the Clams origin) rather than in this SPA; that the
   12 s blocked-state is not tripped by a merely slow console; and that
   `Reload` and `Open separately` behave as expected.
3. **Auth verification of the embedded console.** Confirm in a browser that the
   framed Claudio UI is usable without any Clams credential, and that no Clams
   token appears in the frame's requests (DevTools → Network).
4. **A persisted acknowledge operation, if acknowledgement is really wanted.**
   Needs a migration (ack columns), a `repo_alerts.acknowledge`, a
   `POST /api/v1/alerts/{id}/ack` route, and then swapping the "Informational"
   note in `Activity.tsx` for a real control. Out of scope for a frontend task
   and deliberately not faked here.
5. **A per-service liveness probe.** Until the backend exposes one, the
   deployment panel stays at `Unknown / not exposed`. Filling `SERVICE_PROBES`
   in `Agents.tsx` is the only frontend change required when it exists.
6. **Outbox pagination.** The server hard-caps the list at 20 rows; if operators
   need to page past that, the API needs an `after_id` cursor (ordering by
   `outbox_id DESC` already supports it).
7. **Alert history.** `list_open` means acknowledged/cleared alerts disappear
   from the SPA. A `GET /api/v1/alerts?status=all` route would make the
   "Acknowledged" filter meaningful instead of mostly-empty.
