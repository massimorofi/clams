# Clams documentation index

Every document that lives in `docs/` after the `doc/` → `docs/` merge and the
pruning of superseded notes. One row per document: a relative link, a one-line
description, and the code package or migration it documents.

| Document | What it covers | Code package / migration |
|---|---|---|
| [quickstart.md](quickstart.md) | Install, `.env` configuration, addresses & ports, token setup including the UI token, and the first verified run. | `clamsctl` · `.env.example` / `.env.claudio.example` · `config/clams.yaml` |
| [clamsctl.md](clamsctl.md) | Every operator command with its parameters and environment variables, plus the in-container `clams` CLI and the control-command API. | `clamsctl` (repo root) · `src/clams/cli.py` · `src/clams/api/` |
| [deployment.md](deployment.md) | Docker topology, services, volumes and healthchecks, scaling, the task and workflow state machines, worktree and merged task branch cleanup, leases/fencing/bounds, the watchdog and operational runbooks. | `docker-compose.yml` · `src/clams/planner/` · `src/clams/executor/` · `src/clams/api/` · `migrations/001_init.sql` … `migrations/008_apply_plan_command.sql` |
| [github.md](github.md) | GitHub token and credential scopes, Projects V2 board setup, intake gestures, label and projection rules, and delivery: pushed task branches and merged task branch cleanup. | `src/clams/github/` (`client.py` · `intake.py` · `projection.py`) · `config/clams.yaml` |

## Notes

- `docs/index.md` (this file) is the catalogue; it documents no code itself.
- Schema is migrations `001_init.sql` … `008_apply_plan_command.sql`; every
  migration in `migrations/` is applied at planner boot.
- Every path quoted in these documents exists in this tree. Documents that
  described code which is **not** in this tree were removed rather than left to
  rot: `postmortem.md`, `skill-lifecycle.md`, `github-webhook-intake.md`,
  `github-feedback-route.md` and `worker-progress-handoffs.md`. There is no
  `clams postmortem` / `clams skills` subcommand, no webhook intake endpoint, no
  `pr_links` correlation table and no worker progress / handoff tables here —
  intake is the poll-based loop in `src/clams/github/intake.py`, and the
  executor's only inbound channel is the `clams:events` stream.
