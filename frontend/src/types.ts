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

export interface Alert {
  alert_id: number | string;
  probe: string | null;
  severity: string;
  message: string;
  status: string;
  created_at: string | null;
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

export interface WorkflowDetail extends Workflow {
  tasks: TaskSummary[];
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
