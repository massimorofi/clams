# Clams documentation index

Every document that lives in `doc/`.
One row per document: a relative link, a one-line description, and the code
package or migration it documents.

| Document | What it covers | Code package / migration |
|---|---|---|
| [quickstart.md](quickstart.md) | Install, `.env` configuration, addresses & ports, token setup including the UI token, and the first verified run. | `clamsctl` · `.env.example` / `.env.claudio.example` · `config/clams.yaml` |
| [environment-variables.md](environment-variables.md) | Complete `CLAMS_*` reference: how and where to set each variable, layer precedence (`.env` vs process env vs compose vs runtime overrides), the runtime-editable settings, and worked examples. | `src/clams/config.py` · `.env.example` · `scripts/gen_env_example.py` |
| [clamsctl.md](clamsctl.md) | Every operator command with its parameters and environment variables, plus the in-container `clams` CLI and the control-command API. | `clamsctl` (repo root) · `src/clams/cli/` · `src/clams/api/` |
| [deployment.md](deployment.md) | Healthchecks, scaling, the task and workflow state machines, worktree and merged task branch cleanup, leases/fencing/bounds, the watchdog and operational runbooks. Topology is owned by [system_architecture.md](system_architecture.md). | `src/clams/planner/` · `src/clams/executor/` · `src/clams/api/` · `migrations/001_init.sql` … `migrations/029_improvement_content_hash.sql` |
| [github.md](github.md) | GitHub token and credential scopes, Projects V2 board setup, intake gestures, label and projection rules, replan/sub-issue idempotency, and delivery: pushed task branches and merged task branch cleanup. | `src/clams/github/` (`client.py` · `intake.py` · `projection.py`) · `config/clams.yaml` |
| [system_architecture.md](system_architecture.md) | Current Compose topology, container roles, the executor layers, communication paths and persistent volumes. | `docker-compose.yml` |
| [workflow-recovery.md](workflow-recovery.md) | Recovering a blocked/failed workflow with one `recover` command: orphan and stale-success sweeps, replan from the last successful step, idempotency and audit trail. | `src/clams/planner/recovery.py` · `src/clams/cli/` |
| [clams-admin.md](clams-admin.md) | The `clams-admin` entry points: the terminal UI for the live configuration, its spec and decisions, and the greenfield generator (wizard, generated files, port allocation, base-drift recovery). | `src/clams_admin/` · `src/clams_admin/tui/` · `src/clams/config.py` |
| [executors-topology.md](executors-topology.md) | Executor naming convention and concurrency: agents vs runners, the `<agent>.<runner>` numbering, runners sharing one agent. | `docker-compose.yml` · `src/clams/executor/` |
| [github-webhook-intake.md](github-webhook-intake.md) | The webhook intake half: `POST /webhooks/github` turns a delivery into one `github_events` ledger row plus one `github_event` command — never domain state, never the raw payload. | `src/clams/github/webhooks.py` · `src/clams/api/app.py` · `migrations/013_github_events.sql` |
| [github-feedback-route.md](github-feedback-route.md) | The webhook consumption half: how the planner turns `github_event` commands into feedback routing and PR correlation. | `src/clams/planner/commands.py` · `migrations/014_github_pr_links.sql` |
| [postmortem.md](postmortem.md) | The read-only `clams postmortem` JSON evidence report for terminal workflows: selection, bounded snapshot, current `1.3.0` report shape, findings, per-criterion evidence, failure summaries, and proposal-only recommendations. Reports live under `reports/`; the SPA does not render them. | `src/clams/postmortem/` · `src/clams/cli/` |
| [replan-supersede.md](replan-supersede.md) | How a replan supersedes a failed task so it stops poisoning the workflow (claudio#58 regression). | `src/clams/planner/reconcile.py` · `src/clams/planner/plan.py` |
| [skill-lifecycle.md](skill-lifecycle.md) | The skill lifecycle ladder (propose → evaluate → … → rollback) and the `clams skills` CLI. | `src/clams/skills/` · `migrations/015_skill_lifecycle.sql` |
| [workflow-memory.md](workflow-memory.md) | Two-tier workflow context (append-only event log + rolling capsule), `per_task`/`per_workflow` session and workspace modes, budget accounting and promoted project memory. | `src/clams/context/` · `src/clams/api/context_api.py` · `migrations/020_workflow_context.sql` · `migrations/021_context_events.sql` · `migrations/022_context_usage.sql` |
| [worker-progress-handoffs.md](worker-progress-handoffs.md) | Append-only worker progress and operator handoff tables: a running worker can be seen and can ask for help. | `migrations/012_worker_progress_handoffs.sql` · `src/clams/executor/` |
| [self-improvement.md](self-improvement.md) | How a terminated workflow becomes an improvement proposal, how to review it in the web UI, and how an accepted proposal becomes a GitHub backlog issue. Off by default (`CLAMS_IMPROVEMENTS_ANALYSIS_ENABLED`). | `src/clams/improvements/` · `src/clams/api/improvements_api.py` · `migrations/024_improvement_proposals.sql` · `migrations/025_commands_file_improvements_kind.sql` · `migrations/026_learnings_external_id.sql` · `migrations/027_improvement_lineage.sql` · `migrations/029_improvement_content_hash.sql` |
| [issue-201-root-cause.md](issue-201-root-cause.md) | Why a workflow could close an issue without proof the defect stopped reproducing, and the fix-verification gate that now stands in the way: evidence kinds, failure codes, and how the reason reaches the API and UI. | `src/clams/fixgate.py` · `src/clams/planner/review.py` · `migrations/028_workflow_failure_reason.sql` |
| [claudio-telegram.md](claudio-telegram.md) | The Claudio Telegram channel: how Clams integrates with the claudio-gateway service, its `CLAMS_CLAUDIO_TELEGRAM_*` configuration (credentials, targets, monitoring, question-answering), access policy, and the executor question/answer flow through the command intake. | `src/clams/channels/` · `src/clams/cli/_cli.py` · `scripts/test_claudio_telegram.sh` |
| [telegram.md](telegram.md) | User-facing Telegram guide: enabling the claudio-gateway service with the `TELEGRAM_*` variables, the fast in-chat slash commands and what each one runs, and answering a pending executor question from the chat. | `docker-compose.yml` · `.env.example` · `src/clams/channels/` |
| [child-issue-coverage-map.md](child-issue-coverage-map.md) | The goal epic's child-issue coverage map: one row per child issue naming the test node id that exercises it (or an explicit not-planned note), pinned by `tests/unit/test_child_issue_coverage.py`. | `tests/unit/test_child_issue_coverage.py` · `doc/child-issue-coverage-map.md` |

## Archive

Point-in-time records kept for history, not current references:

- [ui_redesign_v2_verification.md](archive/ui_redesign_v2_verification.md) —
  verification record for UI redesign v2 task 7.

## Notes

- `doc/index.md` (this file) is the catalogue; it documents no code itself.
- Schema is migrations `001_init.sql` … `029_improvement_content_hash.sql`; every
  migration in `migrations/` is applied at planner boot.
- GitHub intake remains the poll-based loop in `src/clams/github/intake.py`;
  signed webhook deliveries reach the API (`POST /webhooks/github`,
  `src/clams/github/webhooks.py`), are authenticated and enqueued as ordinary
  commands, and correlate to tasks only through explicit `pr_links` rows
  (`src/clams/planner/github_feedback.py`) — they never decide a merge by
  themselves.
