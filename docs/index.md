# Clams documentation index

Every document that lives in `docs/` after the `doc/` → `docs/` merge.
One row per document: a relative link, a one-line description, and the code
package or migration it documents.

| Document | What it covers | Code package / migration |
|---|---|---|
| [quickstart.md](quickstart.md) | Install, `.env` configuration, addresses & ports, token setup including the UI token, and the first verified run. | `clamsctl` · `.env.example` / `.env.claudio.example` · `config/clams.yaml` |
| [clamsctl.md](clamsctl.md) | Every operator command with its parameters and environment variables, plus the in-container `clams` CLI and the control-command API. | `clamsctl` (repo root) · `src/clams/cli/` · `src/clams/api/` |
| [deployment.md](deployment.md) | Docker topology, services, volumes and healthchecks, scaling, the task and workflow state machines, worktree and merged task branch cleanup, leases/fencing/bounds, the watchdog and operational runbooks. | `docker-compose.yml` · `src/clams/planner/` · `src/clams/executor/` · `src/clams/api/` · `migrations/001_init.sql` … `migrations/008_apply_plan_command.sql` |
| [github.md](github.md) | GitHub token and credential scopes, Projects V2 board setup, intake gestures, label and projection rules, replan/sub-issue idempotency, and delivery: pushed task branches and merged task branch cleanup. | `src/clams/github/` (`client.py` · `intake.py` · `projection.py`) · `config/clams.yaml` |
| [system_architecture.md](system_architecture.md) | Current Compose topology, container roles, the executor layers, communication paths and persistent volumes. | `docker-compose.yml` |
| [workflow-recovery.md](workflow-recovery.md) | Recovering a blocked/failed workflow with one `recover` command: orphan and stale-success sweeps, replan from the last successful step, idempotency and audit trail. | `src/clams/planner/recovery.py` · `src/clams/cli/` |
| [clams-admin.md](clams-admin.md) | The `clams-admin` entry points: the terminal UI for the live configuration, and the greenfield generator (wizard, generated files, port allocation, base-drift recovery). | `src/clams_admin/` |
| [admin-tui-spec.md](admin-tui-spec.md) | Spec (approved & implemented) behind the admin TUI: live three-layer config read, validated edits, `settings_patch`/`.env` apply paths. | `src/clams_admin/tui/` · `src/clams/config.py` |
| [executors-topology.md](executors-topology.md) | Executor naming convention and concurrency: agents vs runners, the `<agent>.<runner>` numbering, runners sharing one agent. | `docker-compose.yml` · `src/clams/executor/` |
| [github-webhook-intake.md](github-webhook-intake.md) | The webhook intake half: `POST /webhooks/github` turns a delivery into one `github_events` ledger row plus one `github_event` command — never domain state, never the raw payload. | `src/clams/github/webhooks.py` · `src/clams/api/app.py` · `migrations/013_github_events.sql` |
| [github-feedback-route.md](github-feedback-route.md) | The webhook consumption half: how the planner turns `github_event` commands into feedback routing and PR correlation. | `src/clams/planner/commands.py` · `migrations/014_github_pr_links.sql` |
| [postmortem.md](postmortem.md) | The read-only `clams postmortem` evidence capture for terminal workflows: proposals for a human, never automatic action. | `src/clams/postmortem/` · `src/clams/cli/` |
| [replan-supersede.md](replan-supersede.md) | How a replan supersedes a failed task so it stops poisoning the workflow (claudio#58 regression). | `src/clams/planner/reconcile.py` · `src/clams/planner/plan.py` |
| [skill-lifecycle.md](skill-lifecycle.md) | The skill lifecycle ladder (propose → evaluate → … → rollback) and the `clams skills` CLI. | `src/clams/skills/` · `migrations/015_skill_lifecycle.sql` |
| [workflow-memory.md](workflow-memory.md) | Two-tier workflow context (append-only event log + rolling capsule), `per_task`/`per_workflow` session and workspace modes, budget accounting and promoted project memory. | `src/clams/context/` · `src/clams/api/context_api.py` · `migrations/020_workflow_context.sql` … `migrations/022_context_usage.sql` |
| [worker-progress-handoffs.md](worker-progress-handoffs.md) | Append-only worker progress and operator handoff tables: a running worker can be seen and can ask for help. | `migrations/012_worker_progress_handoffs.sql` · `src/clams/executor/` |
| [superagent_improvements_status.md](superagent_improvements_status.md) | Implementation status and issue bookkeeping for the SuperAgent-inspired improvements (#138/#153); machine-readable companion `.json`. | project bookkeeping |
| [ui_redesign_v2_verification.md](ui_redesign_v2_verification.md) | Verification record for UI redesign v2 task 7: Activity, Claudio frame, CLI runner, Agents pages. | `frontend/` |

## Notes

- `docs/index.md` (this file) is the catalogue; it documents no code itself.
- Schema is migrations `001_init.sql` … `019_outbox_routing.sql`; every
  migration in `migrations/` is applied at planner boot.
- Every path quoted in these documents exists in this tree. The `doc/` →
  `docs/` branch removed documents that described code absent from its own
  base; main later grew real implementations of those features and the
  documents came back with them — `postmortem.md`, `skill-lifecycle.md`,
  `github-webhook-intake.md`, `github-feedback-route.md` and
  `worker-progress-handoffs.md` are catalogued above and describe code that
  exists (`clams postmortem`, `clams skills`, migrations `012`–`015`).
  GitHub intake remains the poll-based loop in `src/clams/github/intake.py`;
  signed webhook deliveries reach the API (`POST /webhooks/github`,
  `src/clams/github/webhooks.py`), are authenticated and enqueued as ordinary
  commands, and correlate to tasks only through explicit `pr_links` rows
  (`src/clams/planner/github_feedback.py`) — they never decide a merge by
  themselves.
