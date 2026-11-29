# Clams documentation index

Every document that lives in `docs/` after the `doc/` → `docs/` merge and the
pruning of superseded notes. One row per document: a relative link, a one-line
description, and the code package or migration it documents.

Operator-facing runbooks come first, then the GitHub integration, then the
subsystems that were merged in from their own feature docs.

| Document | What it covers | Code package / migration |
|---|---|---|
| [quickstart.md](quickstart.md) | Install, `.env` configuration, addresses & ports, token setup including the UI token, and the first verified run. | `clamsctl` · `.env.example` / `.env.claudio.example` · `config/clams.yaml` |
| [clamsctl.md](clamsctl.md) | Every operator command with its parameters and environment variables, plus the in-container `clams` CLI and the control-command API. | `clamsctl` (repo root) · `src/clams/cli.py` · `src/clams/api/` |
| [deployment.md](deployment.md) | Docker topology, services, volumes and healthchecks, scaling, the task and workflow state machines, leases/fencing/bounds, the watchdog and operational runbooks. | `docker-compose.yml` · `src/clams/planner/` · `src/clams/executor/` · `src/clams/api/` · `migrations/001_init.sql`, `migrations/011_task_attempts.sql` |
| [github.md](github.md) | GitHub token and credential scopes, Projects V2 board setup, intake gestures, label and projection rules, and the PR/CI feedback loop. | `src/clams/github/` (`client.py` · `intake.py` · `projection.py`) · `config/clams.yaml` |
| [github-webhook-intake.md](github-webhook-intake.md) | The `POST /webhooks/github` security contract: ordered signature, size, parse and allowlist checks, what is ledgered, secret handling and configuration. | `src/clams/github/webhooks.py` · `src/clams/api/` · `migrations/013_github_events.sql` |
| [github-feedback-route.md](github-feedback-route.md) | The consumption half of a webhook delivery: explicit `pr_links` correlation, the five correlate verdicts, classification and routing to handoff, follow-up task, workflow timeline or audit-only. | `src/clams/planner/github_feedback.py` · `migrations/014_github_pr_links.sql` |
| [worker-progress-handoffs.md](worker-progress-handoffs.md) | Append-only worker progress and operator handoffs: lease fencing, strictly increasing `seq`, bounded free text, the forward-only disposition ladder and the read-only operator API. | `migrations/012_worker_progress_handoffs.sql` · `src/clams/db/repo_progress.py`, `src/clams/db/repo_handoffs.py` · `src/clams/planner/commands.py` · `src/clams/api/` |
| [postmortem.md](postmortem.md) | The read-only, stdlib-only post-mortem job for terminal workflows: deterministic selection, bounded evidence snapshot, the versioned report contract and strict validation. | `src/clams/postmortem/` (`select.py` · `snapshot.py` · `report.py` · `validate.py`) · CLI `clams postmortem` |
| [skill-lifecycle.md](skill-lifecycle.md) | The auditable skill ladder (`proposed → draft → evaluated → approved → active → retired`) keyed to content hashes, deny-by-default manifest rejections, actor capabilities, rollback and dispatch attribution. | `src/clams/skills/` (`manifest.py` · `lifecycle.py` · `evaluate.py` · `store.py`) · `migrations/015_skill_lifecycle.sql` · CLI `clams skills` |

## Notes

- `docs/index.md` (this file) is the catalogue; it documents no code itself.
- Paths in the last column are written as text, not links: several documents
  describe migrations (`011`–`015`) and packages (`src/clams/postmortem/`,
  `src/clams/skills/`, `src/clams/github/webhooks.py`,
  `src/clams/planner/github_feedback.py`) that are not present in this tree —
  only migrations `001`–`008` are — so linking them here would dangle.
- All links in this file are relative to `docs/`; the README reaches every
  document above from its Documentation table.
