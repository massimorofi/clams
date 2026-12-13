# Post-mortem job (`clams postmortem`)

Read-only, stdlib-only evidence capture for **terminal** workflows (`done`,
`failed`, `cancelled`). It never writes to a domain table and never applies a
recommendation: every recommendation is a proposal for a human. The report is a
JSON artifact under `reports/`, not a workflow/task row and not something the
API or SPA renders.

## Package layout — `src/clams/postmortem/`

| module | responsibility |
|--------|----------------|
| `select.py` | Deterministic, bounded selection of terminal workflows by `status` / `since` / `limit`. Ordering is a total order (`updated_at DESC, created_at DESC, workflow_id ASC`), so two runs over unchanged data return the same list. `limit` defaults to 25 and is capped at 200. |
| `snapshot.py` | Read-only evidence snapshot built from `workflows`, `tasks`, `task_attempts` and `events`. Every record is addressable by a stable ref (`workflow:<id>`, `task:<id>`, `attempt:<task>:<n>`, `event:<id>`). Only `SELECT`s are issued. |
| `report.py` | The versioned report contract (`REPORT_SCHEMA_VERSION`), deterministic findings, per-criterion acceptance evidence and per-workflow failure summaries. Recommendations are always proposals. |
| `validate.py` | Strict validation. Rejects an unknown schema version, a finding without evidence refs, a dangling ref, a non-proposal recommendation, and an over-budget payload. |
| `__init__.py` | `run_postmortem(conn, ...)` = select → snapshot → report → validate, plus `report_filename()`. |

## Bounded everything

`SnapshotBudget` caps workflows, tasks per workflow, attempts per task, events
per workflow, chars per field and total payload chars; `MAX_REPORT_BYTES` caps
the serialised report. When a bound is hit the snapshot is **truncated and
marked** (`[TRUNCATED]` in `truncations[]`, plus an `evidence_truncated`
finding) — it never fails silently and never pretends to be complete.

## CLI

```
clams postmortem [--status done|failed|cancelled]... [--since 'YYYY-MM-DD HH:MM:SS']
                 [--limit N] [--out reports] [--out-file PATH] [--db PATH]
                 [--max-report-bytes N] [--print]
```

Writes `reports/postmortem_<ids>_<utc>.json` (`<ids>` is the first three
workflow ids, with `_plusN` when more were selected). Exit codes: `0` written,
`2` missing/unopenable database or bad arguments, `3` validation failure
(nothing is written in that case). The subcommand deliberately does not need
`pydantic-settings`, so it runs in a minimal environment; `--db` falls back to
`CLAMS_DB_PATH`.

## Report shape (schema_version 1.3.0)

```json
{
  "schema_version": "1.3.0",
  "report_type": "postmortem",
  "generated_at": "2026-11-26T12:00:00Z",
  "selection": {"statuses": ["done","failed","cancelled"], "since": null,
                 "limit": 25, "matched": 5, "selected": 5,
                 "page_truncated": false},
  "workflow_ids": ["wf-aaaa", "..."],
  "workflows": [ {"workflow_id": "wf-aaaa", "status": "done", "...": "..."} ],
  "tasks": [
    {"task_id": "t1", "workflow_id": "wf-aaaa", "title": "...",
     "status": "success",
     "acceptance_evidence": [
       {"criterion": "...", "outcome": "pass|fail|no evidence",
        "evidence": [{"check": "...", "cmd": "...", "detail": "...", "ok": true}],
        "evidence_refs": ["task:t1"]}]}
  ],
  "failure_summaries": [
    {"workflow_id": "wf-aaaa", "workflow_status": "done",
     "failed_attempts": 2, "by_class": {"gate": 1, "engine": 1},
     "dominant_class": "engine", "retried_tasks": 1,
     "recovered_tasks": 1, "terminal_failed_tasks": 0,
     "cancelled_attempts": 0, "truncated": false}
  ],
  "findings": [ {"finding_id": "F001", "type": "workflow_failed",
                 "severity": "error", "workflow_id": "wf-bbbb",
                 "summary": "...", "evidence_refs": ["workflow:wf-bbbb"]} ],
  "recommendations": [ {"recommendation_id": "R001", "status": "proposal",
                        "auto_applied": false,
                        "requires_human_approval": true, "...": "..."} ],
  "recommendations_are_proposals": true,
  "truncated": false,
  "truncations": [],
  "evidence": {"workflow:wf-bbbb": {"kind": "workflow", "...": "..."}},
  "evidence_refs": ["workflow:wf-bbbb"]
}
```

The current finding types are `workflow_failed`, `workflow_cancelled`,
`task_failed`, `task_cancelled`, `repeated_attempts`, `gate_rejected`,
`infra_failure`, `attempt_failure`, `workflow_failure_summary`,
`excessive_replans`, `no_attempt_history` and `evidence_truncated`. A failed
attempt outside the gate/infra classes produces `attempt_failure` with bounded
error excerpts, and any workflow with failure evidence gets a consolidated
`workflow_failure_summary` plus a top-level `failure_summaries` entry — so a
workflow that ended `done` still records the failures it burned through.

## Where the results live

- The report JSON is written to `reports/` (or `--out` / `--out-file`).
- The underlying evidence is in the Clams SQLite DB (`workflows`, `tasks`,
  `task_attempts`, `events`) and is read through a connection that only issues
  `SELECT`s (read-only WAL when possible).
- The **Self-improvement** UI does not browse these JSON files. It shows the
  improvement proposals produced when the self-improvement loop analyses a
  terminal workflow (see [self-improvement.md](self-improvement.md)); those
  proposals are stored in `improvement_proposals`. The raw postmortem remains a
  CLI/report artifact.

## Tests

`tests/unit/test_postmortem.py` (synchronous, stdlib-only, temp SQLite + temp
reports dir) covers: deterministic and reproducible mixed success/failure
selection across two runs; every finding citing existing evidence; an
auto-applied recommendation being impossible (built *and* validated);
over-limit snapshots truncated with a marker; validation rejections; the CLI
writing a valid report and exiting non-zero on validation failure.

```
PYTHONPATH=src python3 -m pytest tests/unit/test_postmortem.py -o addopts=''
```
