export interface Executor {
  executor_id: string;
  version: string | null;
  capacity: number | null;
  last_seen: string | null;
  /** Non-secret display label joined from config by the API. */
  agent_label?: string | null;
}

/** One allowlisted operator operation as advertised by GET /api/v1/ops. */
export interface OpsOperation {
  operation_id: string;
  argv_label: string;
  description: string;
  requires_target: boolean;
  allowed_targets: string[];
  timeout_seconds?: number;
  max_output_bytes?: number;
}

export interface OpsCatalog {
  operations: OpsOperation[];
  max_output_bytes?: number;
  timeout_seconds?: number;
}

/** Result of POST /api/v1/ops/run — output is bounded and secret-redacted. */
export interface OpsRunResult {
  operation_id: string;
  argv_label: string;
  exit_code: number | null;
  output: string;
  truncated: boolean;
  error: string | null;
}

/**
 * One alert row, exactly the columns `GET /api/v1/overview` returns from
 * `repo_alerts.list_open` (table `alerts`, migration 001):
 * `alert_id, probe, severity, message, status, created_at, cleared_at`.
 *
 * `probe` doubles as the alert **type** (watchdog probe name, e.g. `planner`,
 * `workflow`, `dead_letter`) and as the **affected entity** the operator has
 * to act on: the schema has no separate entity column, so the UI shows
 * `probe` for both and says so rather than inventing a field.
 *
 * There is deliberately NO acknowledgement field: `alerts` has no ack column
 * and the API exposes no acknowledge operation, so the UI cannot persist one.
 */
export interface Alert {
  alert_id: number | string;
  probe: string | null;
  severity: string;
  message: string;
  status: string;
  /** Server clock, UTC "YYYY-MM-DD HH:MM:SS". When the alert fired. */
  created_at: string | null;
  /** Server clock, UTC. Set when the alert auto-cleared; null while open. */
  cleared_at?: string | null;
}

/** One row of `GET /api/v1/outbox` — a preview, never the payload. */
export interface OutboxItem {
  outbox_id: number;
  kind: string;
  status: string;
  sender: string | null;
  recipient: string | null;
  attempts: number;
  /** Server clock, UTC. When the message was queued. */
  created_at: string | null;
  next_attempt_at?: string | null;
  /** Server clock, UTC. Stamped on delivery; null until sent. */
  sent_at?: string | null;
  is_pending?: boolean;
  is_inflight?: boolean;
  is_sent?: boolean;
  is_dead?: boolean;
  last_error?: string | null;
  error?: string | null;
  has_error?: boolean;
  preview: string;
  payload_chars?: number;
  payload_truncated?: boolean;
}

/** Envelope of `GET /api/v1/outbox`. */
export interface OutboxList {
  items: OutboxItem[];
  count: number;
  limit: number;
  max_limit: number;
  order: string;
  status_filter: string | null;
  totals: Record<string, number>;
}

/** `GET /api/v1/outbox/{id}` — one row plus the redacted full payload. */
export interface OutboxDetail extends OutboxItem {
  payload: unknown;
  payload_text: string;
  payload_valid?: boolean;
  redacted_values?: number;
}

export interface Overview {
  workflows: Record<string, number>;
  tasks: Record<string, number>;
  success_rate: number;
  executors: Executor[];
  alerts: Alert[];
  paused: boolean;
  paused_by: string | null;
  outbox: Record<string, number>;
  /**
   * Server-side answer to "how long until a registered executor counts as
   * gone" (3 x executor_alive_interval_s, 90s by default). Published on
   * /api/v1/overview so the SPA stops hardcoding its own 60s guess and the
   * online/expired verdict matches `clamsctl status`.
   */
  executor_offline_after_s?: number | null;
}

/** Liveness of one compose service, as measured by GET /api/v1/services. */
export type ServiceStatus = 'up' | 'stale' | 'down' | 'unconfigured';

export interface ServiceHealth {
  /** Compose service name, e.g. 'executor-runner'. */
  name: string;
  /** Measured status; never guessed client-side. */
  status: ServiceStatus;
  /** What was actually probed, e.g. 'redis PING redis://redis:6379'. */
  probe: string;
  /** Measured heartbeat age in seconds, when the probe is heartbeat-based. */
  age_s: number | null;
  /** Failure reason / extra context; empty string when the probe is clean. */
  detail?: string | null;
}

export interface ServicesResponse {
  /** Server clock (UTC ISO) the probes were taken at. */
  probed_at: string | null;
  services: ServiceHealth[];
}

export interface Workflow {
  workflow_id: string;
  project_id: number | string;
  source: string;
  gh_issue_number: number | null;
  goal: string;
  status: string;
  replans: number;
  /** Server clock, UTC "YYYY-MM-DD HH:MM:SS". When the workflow was created. */
  created_at: string | null;
  /**
   * Server clock, UTC. Last time ANY part of the row changed — it is a
   * last-updated marker only and must never be presented as a finish time.
   */
  updated_at: string | null;
  /** `owner/name` from `projects.repo`; null when the project row is gone. */
  repository?: string | null;
  /**
   * Derived by the API for terminal workflows only (latest task finish time,
   * falling back to `updated_at` by the server's own backfill rule). Null while
   * the workflow is not terminal — never invent one client-side.
   */
  finished_at?: string | null;
}

export interface TaskSummary {
  task_id: string;
  sequence_index: number;
  title: string;
  status: string;
  attempt: number;
  depends_on: number[];
  commit_sha: string | null;
  branch: string | null;
  gh_issue_number: number | null;
  /** Stamped on dispatched->running. Null = queued: it has not started. */
  started_at?: string | null;
  /** Stamped on a terminal transition. Null = still running / never finished. */
  finished_at?: string | null;
}

/** Optional preview of what a `recover` command would sweep, as reported by the
 * API. Every field is optional so the UI still compiles and renders against
 * older payloads that predate the recovery endpoint. */
export interface RecoveryPreview {
  /** open sub-issues no live task owns; recovery closes them as superseded */
  orphan_count?: number | null;
  /** open sub-issues whose task already succeeded; recovery closes them */
  stale_success_count?: number | null;
  /** tasks already `success` that recovery leaves untouched */
  preserved_success_count?: number | null;
  /** tasks the plan tail will be rebuilt from */
  replanned_count?: number | null;
  /** true when there is nothing for recovery to do */
  noop?: boolean | null;
}

/** One piece of fix evidence the gate refused, with the reason (clams.fixgate). */
export interface RejectedEvidence {
  kind: string;
  reference: string;
  reason: string;
}

/** Structured explanation of why a workflow could not be verified as fixed. */
export interface FailureReason {
  code: string;
  issue_ref?: string;
  missing?: string[];
  rejected?: RejectedEvidence[];
  /** Free-text explanation for non-gate codes (e.g. plan_validation_failed). */
  detail?: string;
}

export interface WorkflowDetail extends Workflow {
  tasks: TaskSummary[];
  /**
   * Present when `status === 'failed'` (the structured reason recorded by
   * the fix-verification gate: code, issue_ref, still-missing evidence
   * kinds, rejected evidence) and for `status === 'blocked'` when planning
   * failed (`plan_validation_failed`, with the validation error in `detail`).
   * The backend always populates both for a failure (fallback code
   * `failure_unspecified` when no reason was recorded) and omits them
   * otherwise.
   */
  failure_reason?: FailureReason | null;
  failure_message?: string | null;
  /**
   * Present when `status === 'blocked'`: where the run blocked (the blocking
   * task/step id, or `planning` when no plan could be produced) and why. The
   * backend always populates both keys for a blocked workflow (empty strings
   * when nothing was recorded) and omits the field for every other status.
   */
  block_reason?: { step_id: string; cause: string } | null;
  /**
   * The Planner's 'how to move forward' text recorded at the blocked
   * transition, served only when non-empty (the Planner may have been
   * unreachable when the block happened). A replan sends it back alongside
   * the replan message and clears it with the stale block reason.
   */
  planner_suggestion?: string | null;
  /** Server-side recovery preview; absent on older payloads. */
  recovery?: RecoveryPreview | null;
  /** Flat aliases of the preview counts, also optional. */
  orphan_subissue_count?: number | null;
  stale_success_subissue_count?: number | null;
  open_subissue_count?: number | null;
  replannable_task_count?: number | null;
}

export interface TaskBrief {
  objective: string | null;
  acceptance: string | null;
  run: string[] | null;
  writable: string[] | null;
  forbidden: string[] | null;
  repo: string | null;
  base_ref: string | null;
  max_turns: number | null;
  max_wall_s: number | null;
  answer?: string | null;
  session_ref?: string | null;
}

export type EvidenceCheck = Record<string, unknown>;

export interface Evidence {
  passed: boolean | null;
  reason: string | null;
  checks: EvidenceCheck[] | null;
}

export interface TaskResult {
  outcome: string | null;
  evidence: Evidence | null;
  commit_sha: string | null;
  branch: string | null;
  changed_files: string[] | null;
  log_tail: string | null;
  session_ref: string | null;
}

export interface TaskDetail extends TaskSummary {
  workflow_id?: string | null;
  brief: TaskBrief | null;
  result: TaskResult | null;
  lease_token?: string | null;
  lease_expires_at?: string | null;
  executor_id?: string | null;
  session_ref?: string | null;
  error_log?: string | null;
  /** Server-computed whole seconds between started_at and finished_at. */
  duration_s?: number | null;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface Question {
  question_id: number | string;
  task_id: string;
  workflow_id?: string | null;
  attempt: number;
  question: string;
  options: string | null;
  status: string;
  answer: string | null;
  /** When the question was created (server clock, UTC). */
  asked_at: string | null;
  answered_at?: string | null;
  expires_at: string | null;
}

export type CommandStatus = 'new' | 'applied' | 'rejected';

export interface Command {
  command_id: number | string;
  kind: string;
  target: string | null;
  payload: unknown;
  status: CommandStatus;
  result: unknown;
  created_at: string | null;
  applied_at: string | null;
}

export interface CommandRequest {
  kind: string;
  target?: string | null;
  payload?: unknown;
  issued_by: string;
}

export interface CommandAck {
  command_id: number | string;
  status: string;
}

export interface Project {
  project_id?: number | string;
  /** `owner/name`. Doubles as the repository key used by workflows. */
  repo?: string;
  /** Optional operator-supplied friendly name (config_patch payload). */
  display_name?: string | null;
  name?: string | null;
  gh_board_url?: string | null;
  gh_project_node_id?: string | null;
  status_field_id?: string | null;
  ready_option_id?: string | null;
  enabled?: boolean | number;
  created_at?: string | null;
  [key: string]: unknown;
}

export type TranscriptMessage = Record<string, unknown>;

export interface Transcript {
  messages: TranscriptMessage[];
}

export interface SettingSpec {
  type: 'int' | 'float' | 'str';
  min?: number;
  max?: number;
  label: string;
}

export interface ClamsConfig {
  editable: Record<string, SettingSpec>;
  effective: Record<string, number | string>;
  overrides: Record<string, number | string>;
  /** Public URL the SPA is served from ("" when unset). Not editable. */
  claudio_ui_url?: string;
  ui?: { claudio_ui_url?: string; outbox_max_rows?: number; outbox_preview_chars?: number };
}

export interface PromptInfo {
  name: string;
  label: string;
  description: string;
  placeholders: string[];
  default: string;
  override: string | null;
  effective: string;
}

export interface PromptsCatalog {
  prompts: PromptInfo[];
}

// ------------------------------------------------------- improvements queue
// The self-improvement loop: a terminated workflow is analysed into proposals
// (GET /api/improvements) that an operator accepts or refuses
// (POST /api/improvements/decisions). See docs/self-improvement.md.

/** Which codebase a proposal targets: Clams itself, or the Claudio agent. */
export type ImprovementTarget = 'clams' | 'claudio' | string;

/** What kind of change a proposal asks for. */
export type ImprovementKind = 'enhancement' | 'bugfix' | string;

/** Queue states: pending -> accepted -> filed; refused rows are deleted. */
export type ImprovementStatus = 'pending' | 'accepted' | 'filed' | 'refused' | string;

/** The two decisions the UI can send for a set of proposals. */
export type ImprovementDecision = 'accept' | 'refuse';

export interface ImprovementProposal {
  id: number;
  target: ImprovementTarget;
  kind: ImprovementKind;
  title: string;
  detail: string;
  /** The workflow/source that produced the postmortem this came from. */
  source: string;
  workflow_id: string | null;
  fingerprint?: string;
  evidence: unknown[];
  status: ImprovementStatus;
  created_at: string | null;
  decided_at?: string | null;
  issue_url?: string | null;
}

/**
 * One learning recorded by a Claudio agent and synced into the improvements
 * listing. It shares the listing with :class:`ImprovementProposal` but has a
 * different shape: ``text`` instead of ``title``/``detail``, no ``kind`` and
 * no ``target`` — the UI must discriminate on it, never assume proposal
 * fields are present (that crash blanked the whole page once).
 */
export interface ImprovementLearning {
  id: number;
  /** Which agent recorded it. */
  source: 'executor' | 'planner' | string;
  /** The learning id on the Claudio side (dedupe key). */
  external_id?: string | null;
  text: string;
  status: 'pending' | 'done' | string;
  created_at: string | null;
}

/** One entry of GET /api/improvements: a queued proposal or a learning. */
export type ImprovementItem = ImprovementProposal | ImprovementLearning;

/** One row of the compacted queue view returned by an analysis pass. */
export interface ImprovementAnalysisRow {
  id: number;
  title: string;
  source?: string;
  /** Lineage: ids folded into this successor (the server-rendered page
   *  badges these as "merged from N"). */
  source_ids?: number[];
  status?: string;
}

/**
 * Response of POST /api/improvements/analyze: one incremental compaction
 * pass. ``selected``/``proposals`` describe this run only — the rows
 * analyzed (added or changed since the previous pass) and the consolidations
 * applied; ``improvements`` is the full persisted compacted view. ``merges``
 * counts rows absorbed by related-group merges, ``duplicates`` rows absorbed
 * by exact-duplicate groups, ``skipped`` rows unchanged since last pass.
 */
/** One semantic (planner-driven) consolidation: the successor row that
 *  stands in for ``absorbed_ids``, with the full merge lineage. */
export interface ImprovementConsolidationGroup {
  successor_id: number;
  absorbed_ids: number[];
  source_ids: string[];
  title: string;
}

/** One conflict the planner flagged: proposals that cannot both be done.
 *  Never merged — reported for the operator to decide between them. */
export interface ImprovementConsolidationConflict {
  member_ids: number[];
  why: string;
}

/** The planner's one-line understanding of one proposal (phase 1 of the
 *  consolidation prompt: understand each item before relating them). */
export interface ImprovementConsolidationUnderstanding {
  id: number;
  asks: string;
}

/** The semantic consolidation stage of the analyze pass: the planner agent
 *  understood the survivors of the deterministic compaction and related them
 *  by meaning — similar groups merge, subsumption groups absorb into the
 *  named subsumer, conflicts are flagged for a human. */
export interface ImprovementConsolidation {
  scanned: number;
  candidates: number;
  absorbed: number;
  /** Applied groups whose relation was ``subsumption``. */
  subsumptions?: number;
  applied: ImprovementConsolidationGroup[];
  conflicts?: ImprovementConsolidationConflict[];
  understanding?: ImprovementConsolidationUnderstanding[];
  warnings: string[];
  error: string;
}

/** Response of GET /api/improvements/analysis-status: whether an analysis
 *  pass currently holds the queue lock (the UI locks editing while true). */
export interface ImprovementAnalysisStatus {
  running: boolean;
  started_at: string;
}

/** The deterministic queue-compaction stage: duplicate/related queued rows
 *  folded into successors with auditable lineage. */
export interface ImprovementQueueCompaction {
  compacted: number;
  absorbed: number;
  duplicates: number;
  merges: number;
  error: string;
}

export interface ImprovementAnalysis {
  improvements: ImprovementAnalysisRow[];
  proposals: ImprovementAnalysisRow[];
  selected: string[];
  scanned: number;
  skipped: number;
  duplicates: number;
  merges: number;
  warnings: string[];
  /** Queue-level stages (added with planner-driven consolidation); the
   *  server-rendered page and older payloads may omit them. */
  queue_compaction?: ImprovementQueueCompaction;
  consolidation?: ImprovementConsolidation;
}

/** Actions an operator can take on a pending learning. ``dismiss`` closes
 *  it out without creating a GitHub artifact (bulk Refuse). */
export type ImprovementAction = 'create_skill' | 'create_issue' | 'dismiss';

/** GitHub projects the action can target. */
export type ImprovementProject = 'Claudio' | 'Clams';

/** Response of POST /api/improvements/actions. */
export interface ImprovementActionResult {
  id: number;
  action: ImprovementAction;
  project: string;
  repo: string;
  status: string;
  result: Record<string, unknown>;
  event_id: number | string | null;
}

/** Response of POST /api/improvements/decisions. */
export interface ImprovementDecisionResult {
  decision: ImprovementDecision;
  requested: number;
  accepted: number;
  refused: number;
  changed: number;
  changed_ids: number[];
  not_found: number[];
  event_id: number | string | null;
}

// ------------------------------------------------------------- memory panel
// Durable project memory (`project_memories`) over /api/v1/memory/*.
// Spec: todo/memory_management_specs.md; the decay numbers come from the
// shared clams.memory.decay module, so the table can never drift from the
// CLI's `--list` preview.

/** One memory row with its decay-preview fields (GET /memory/list). */
export interface MemoryRow {
  id: number;
  project_key: string;
  kind: string;
  key: string;
  value: string;
  tokens: number;
  workflow_id: string | null;
  created_at: string | null;
  updated_at: string | null;
  confidence: number;
  last_decay?: string | null;
  /** Tombstone state: non-null released_at means released (soft-deleted). */
  released_at?: string | null;
  released_by?: string | null;
  release_reason?: string | null;
  pinned?: number | boolean;
  pinned_at?: string | null;
  pinned_by?: string | null;
  /** Present when include_decay_preview=true (the default). */
  decayed_confidence?: number;
  days_untouched?: number;
  periods_applied?: number;
  would_drop?: boolean;
}

/** Envelope of GET /memory/list. */
export interface MemoryListResponse {
  memories: MemoryRow[];
  count: number;
  project: string;
  kind: string | null;
  q: string | null;
  include_released: boolean;
  include_decay_preview: boolean;
  sort: string | null;
  limit: number;
  offset: number;
}

/** One project row of GET /memory/projects. */
export interface MemoryProjectStat {
  project_key: string;
  live: number;
  tombstoned: number;
  pinned: number;
  tokens: number;
  first_updated: string | null;
  last_updated: string | null;
}

export interface MemoryProjectsResponse {
  projects: MemoryProjectStat[];
  total: { live: number; tombstoned: number; pinned: number; tokens: number };
}

/** Global rollup of GET /memory/stats. */
export interface MemoryStatsResponse {
  totals: {
    rows: number;
    live: number;
    tombstoned: number;
    pinned: number;
    tokens: number;
    tokens_live: number;
    tokens_tombstoned: number;
    tokens_pinned: number;
    bytes: number;
  };
  by_project: MemoryProjectsResponse;
  by_kind: { kind: string; rows: number; live: number; tokens: number; bytes: number }[];
  space: {
    memory_bytes: number;
    value_bytes: number;
    row_overhead_bytes: number;
    rows: number;
    db_bytes: number | null;
    /** Fraction (0..1) of the DB the memory table occupies; null if unknown. */
    share: number | null;
    growth?: { week_start: string; week_end: string; count: number }[];
  };
  decay_rule: { factor: number; every_days: number; drop_below: number };
  mirror: { provider: string | null };
}

/** Body of POST /memory/release (dry_run defaults to true server-side). */
export interface MemoryReleaseRequest {
  ids: number[];
  reason?: string;
  dry_run?: boolean;
}

/** Response of POST /memory/release. */
export interface MemoryReleaseResponse {
  dry_run: boolean;
  count: number;
  released: number[];
  already: number[];
  not_found: number[];
  tokens?: number;
  audit_event_id?: number | string | null;
}

/** Per-op params of POST /memory/compact (rule defaults when omitted). */
export interface MemoryCompactParams {
  factor?: number;
  every_days?: number;
  drop_below?: number;
  older_than_days?: number;
}

/** Body of POST /memory/compact (dry_run defaults to true server-side). */
export interface MemoryCompactRequest {
  ops?: string[];
  dry_run?: boolean;
  project?: string | null;
  params?: MemoryCompactParams;
}

/** One compact entry as reported per op (id + human labels). */
export interface MemoryCompactEntry {
  id: number;
  kind?: string;
  key?: string;
  tokens?: number;
  confidence?: number;
  decayed_confidence?: number;
  dropped?: boolean;
  kept_id?: number;
  bytes?: number;
}

/** Response of POST /memory/compact, dry run or applied. */
export interface MemoryCompactResponse {
  dry_run: boolean;
  ops: string[];
  project: string | null;
  reports: Record<string, Record<string, unknown>>;
  /** Per-op affected ids; the Undo of an applied run restores these. */
  ids: Record<string, number[]>;
  freed: { tokens: number; bytes: number };
  audit_event_id: number | string | null;
}
