import type {
  ClamsConfig,
  Command,
  CommandAck,
  CommandRequest,
  ImprovementAction,
  ImprovementAnalysis,
  ImprovementAnalysisStatus,
  ImprovementActionResult,
  ImprovementDecision,
  ImprovementDecisionResult,
  ImprovementProject,
  ImprovementProposal,
  MemoryCompactRequest,
  MemoryCompactResponse,
  MemoryListResponse,
  MemoryProjectsResponse,
  MemoryReleaseRequest,
  MemoryReleaseResponse,
  MemoryRow,
  MemoryStatsResponse,
  OpsCatalog,
  OpsRunResult,
  OutboxDetail,
  OutboxList,
  Overview,
  Project,
  PromptsCatalog,
  Question,
  ServicesResponse,
  TaskDetail,
  Transcript,
  Workflow,
  WorkflowDetail,
} from './types';

export const TOKEN_KEY = 'clams_api_token';

export function getToken(): string {
  try {
    return localStorage.getItem(TOKEN_KEY) ?? '';
  } catch {
    return '';
  }
}

export function setToken(token: string): void {
  try {
    if (token) localStorage.setItem(TOKEN_KEY, token);
    else localStorage.removeItem(TOKEN_KEY);
  } catch {
    /* storage unavailable */
  }
}

export class ApiError extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

async function send<T>(fullPath: string, init?: RequestInit): Promise<T> {
  const headers = new Headers(init?.headers ?? {});
  const token = getToken();
  if (token) headers.set('Authorization', `Bearer ${token}`);
  if (init?.body !== undefined && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }

  let res: Response;
  try {
    res = await fetch(fullPath, { ...init, headers });
  } catch {
    throw new ApiError(0, 'Network error — is the Clams API reachable?');
  }

  const text = await res.text();
  let data: unknown = null;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = text;
    }
  }

  if (!res.ok) {
    let msg = res.statusText || `HTTP ${res.status}`;
    if (typeof data === 'string' && data) msg = data;
    else if (data && typeof data === 'object') {
      const d = data as Record<string, unknown>;
      if (typeof d.detail === 'string') msg = d.detail;
      else if (typeof d.message === 'string') msg = d.message;
      else if (typeof d.error === 'string') msg = d.error;
    }
    if (res.status === 401 || res.status === 403) {
      msg = 'Unauthorized — set the API bearer token in Settings.';
    }
    throw new ApiError(res.status, msg);
  }
  return data as T;
}

/* ------------------------------------------------------- server clock helpers
 * Every timestamp the API returns is written by SQLite `CURRENT_TIMESTAMP` /
 * `utcnow_s()`, i.e. UTC formatted as "YYYY-MM-DD HH:MM:SS" with NO offset
 * marker. `new Date(str)` would read that as *local* time and shift every
 * clock on the page, so server stamps are parsed as UTC explicitly here and
 * always labelled as such where they are shown.
 */

/** Epoch milliseconds for a server timestamp read as UTC, or null if unusable. */
export function parseServerTime(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const s = String(iso).trim();
  // "YYYY-MM-DD HH:MM:SS" (SQLite/utcnow_s) -> force the UTC interpretation.
  const m = /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?/.exec(s);
  if (m) {
    const explicitUtc = /[zZ]|[+-]\d{2}:?\d{2}$/.test(s);
    const [, y, mo, d, h, mi, sec] = m;
    if (explicitUtc) {
      const t = Date.parse(s);
      return Number.isNaN(t) ? null : t;
    }
    return Date.UTC(+y, +mo - 1, +d, +h, +mi, sec ? +sec : 0);
  }
  const t = Date.parse(s);
  return Number.isNaN(t) ? null : t;
}

/** "2026-11-29 14:03:22 UTC" — the raw server clock, unconverted, clearly tagged. */
export function fmtServerUtc(iso: string | null | undefined): string {
  const ms = parseServerTime(iso);
  if (ms === null) return iso ? String(iso) : '—';
  const d = new Date(ms);
  const p = (n: number) => String(n).padStart(2, '0');
  return (
    `${d.getUTCFullYear()}-${p(d.getUTCMonth() + 1)}-${p(d.getUTCDate())} ` +
    `${p(d.getUTCHours())}:${p(d.getUTCMinutes())}:${p(d.getUTCSeconds())} UTC`
  );
}

/** Relative age ("3m ago") computed against the UTC-interpreted stamp. */
export function serverAge(iso: string | null | undefined): string {
  const ms = parseServerTime(iso);
  if (ms === null) return '—';
  const s = Math.max(0, Math.round((Date.now() - ms) / 1000));
  if (s < 60) return `${s}s ago`;
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
}

/** True when the stamp is recent enough to count as live activity. */
export function withinSeconds(iso: string | null | undefined, seconds: number): boolean {
  const ms = parseServerTime(iso);
  return ms !== null && Date.now() - ms < seconds * 1000;
}

/** Calls under the versioned prefix (``/api/v1/...``). */
async function request<T>(path: string, init?: RequestInit): Promise<T> {
  return send<T>(`/api/v1${path}`, init);
}

/** Calls on an absolute path: the improvements queue lives at ``/api/...``. */
async function requestAbsolute<T>(path: string, init?: RequestInit): Promise<T> {
  return send<T>(path, init);
}

export const api = {
  overview: () => request<Overview>('/overview'),

  /**
   * Measured liveness of every compose service the UI lists. The API probes
   * each container server-side (heartbeat age, redis PING, Claudio /healthz,
   * plain HTTP GET), so the panel reports a measurement instead of a guess.
   */
  services: () => request<ServicesResponse>('/services'),

  workflows: (status?: string) =>
    request<Workflow[]>(`/workflows${status ? `?status=${encodeURIComponent(status)}` : ''}`),

  workflow: (id: string) => request<WorkflowDetail>(`/workflows/${encodeURIComponent(id)}`),

  task: (id: string) => request<TaskDetail>(`/tasks/${encodeURIComponent(id)}`),

  transcript: (id: string) =>
    request<Transcript>(`/tasks/${encodeURIComponent(id)}/transcript`),

  questions: (status = 'open') =>
    request<Question[]>(`/questions?status=${encodeURIComponent(status)}`),

  config: () => request<ClamsConfig>('/config'),

  prompts: () => request<PromptsCatalog>('/prompts'),

  projects: async (): Promise<Project[]> => {
    const raw = await request<unknown>('/projects');
    if (Array.isArray(raw)) return raw as Project[];
    if (raw && typeof raw === 'object' && Array.isArray((raw as { projects?: unknown }).projects)) {
      return (raw as { projects: Project[] }).projects;
    }
    return [];
  },

  command: (id: string | number) => request<Command>(`/commands/${encodeURIComponent(String(id))}`),

  sendCommand: (body: CommandRequest) =>
    request<CommandAck>('/commands', { method: 'POST', body: JSON.stringify(body) }),

  /* ------------------------------------------------------- UI v2: outbox
   * Both endpoints are read-only. The list is newest-first and the server
   * clamps `limit` to its own MAX_LIST_ROWS (20), so the panel never asks
   * for more than the backend is willing to return.
   */
  outbox: (limit = 20, status?: string) =>
    request<OutboxList>(
      `/outbox?limit=${encodeURIComponent(String(limit))}` +
        (status ? `&status=${encodeURIComponent(status)}` : ''),
    ),

  outboxItem: (id: number | string) =>
    request<OutboxDetail>(`/outbox/${encodeURIComponent(String(id))}`),

  /* --------------------------------------------------------- UI v2: ops
   * `/ops` is the allowlist catalog; `/ops/run` executes one entry. The
   * request body is always `{operation_id, target}` where `target` is a
   * member of that operation's closed `allowed_targets` set — the UI never
   * composes a command, argv or path.
   */
  ops: () => request<OpsCatalog>('/ops'),

  runOperation: (operationId: string, target?: string | null) =>
    request<OpsRunResult>('/ops/run', {
      method: 'POST',
      body: JSON.stringify({ operation_id: operationId, target: target || null }),
    }),

  // ------------------------------------------------- improvements (self-improvement)
  // These two routes are registered on the app at /api/improvements (not under
  // the /api/v1 prefix), so they go through requestAbsolute.

  /** The proposal queue; ``status`` defaults to the actionable ``pending`` rows. */
  improvements: (status = 'pending') =>
    requestAbsolute<ImprovementProposal[]>(
      `/api/improvements?status=${encodeURIComponent(status)}`,
    ),

  /** Accept or refuse the given proposal ids (POST /api/improvements/decisions). */
  improvementDecisions: (ids: number[], decision: ImprovementDecision) =>
    requestAbsolute<ImprovementDecisionResult>('/api/improvements/decisions', {
      method: 'POST',
      body: JSON.stringify({ ids, decision }),
    }),

  /**
   * Action one synced learning: create the skill or the issue in the target
   * project, then the server marks it done (POST /api/improvements/actions).
   */
  improvementAction: (
    id: number,
    action: ImprovementAction,
    project?: ImprovementProject,
  ) =>
    requestAbsolute<ImprovementActionResult>('/api/improvements/actions', {
      method: 'POST',
      body: JSON.stringify({ id, action, project }),
    }),

  /**
   * Run one incremental analysis pass over the queue (POST
   * /api/improvements/analyze): consolidates exact duplicates and related
   * improvements into successors. The Analysis button the server-rendered
   * page exposes; GET runs the same pass, the button posts an empty body.
   */
  improvementAnalyze: () =>
    requestAbsolute<ImprovementAnalysis>('/api/improvements/analyze', {
      method: 'POST',
      body: JSON.stringify({}),
    }),

  /**
   * Whether an analysis pass currently holds the queue lock (GET
   * /api/improvements/analysis-status). The server refuses decisions and
   * actions with 409 while it runs; the UI polls this so the edit lock
   * survives a page reload mid-analysis.
   */
  improvementAnalysisStatus: () =>
    requestAbsolute<ImprovementAnalysisStatus>(
      '/api/improvements/analysis-status',
    ),

  // ------------------------------------------------------- memory management
  // /api/v1/memory/* (spec: todo/memory_management_specs.md). Reads are plain
  // GETs; release/compact are dry-run-first — the UI previews (dry_run=true)
  // and only sends dry_run=false to write. Pin/unpin/restore are per-id.

  /** One row per project: live/tombstoned/pinned counts, tokens, span. */
  memoryProjects: () => request<MemoryProjectsResponse>('/memory/projects'),

  /** Global rollup: totals, space accounting (DB share), decay rule, mirror. */
  memoryStats: () => request<MemoryStatsResponse>('/memory/stats'),

  /** Filtered + sorted memory list (decay preview included by default). */
  memoryList: (params: {
    project?: string;
    kind?: string;
    q?: string;
    include_released?: boolean;
    sort?: 'confidence' | 'size' | 'age';
    limit?: number;
    offset?: number;
  } = {}) => {
    const qs = new URLSearchParams();
    qs.set('project', params.project ?? '*');
    if (params.kind) qs.set('kind', params.kind);
    if (params.q) qs.set('q', params.q);
    if (params.include_released) qs.set('include_released', 'true');
    if (params.sort) qs.set('sort', params.sort);
    if (params.limit !== undefined) qs.set('limit', String(params.limit));
    if (params.offset !== undefined) qs.set('offset', String(params.offset));
    return request<MemoryListResponse>(`/memory/list?${qs.toString()}`);
  },

  /** One memory row + its decay evaluation. */
  memoryGet: (id: number) => request<MemoryRow>(`/memory/${encodeURIComponent(String(id))}`),

  /** Soft-delete (tombstone) ids; dry_run defaults to true server-side. */
  memoryRelease: (body: MemoryReleaseRequest) =>
    request<MemoryReleaseResponse>('/memory/release', {
      method: 'POST',
      body: JSON.stringify({ dry_run: true, ...body }),
    }),

  /** Compact ops (decay_prune / dedupe / purge_tombstones); dry-run by default. */
  memoryCompact: (body: MemoryCompactRequest) =>
    request<MemoryCompactResponse>('/memory/compact', {
      method: 'POST',
      body: JSON.stringify({ dry_run: true, ...body }),
    }),

  memoryPin: (id: number) =>
    request<{ id: number; pinned: boolean; changed: boolean }>(
      `/memory/${encodeURIComponent(String(id))}/pin`,
      { method: 'POST' },
    ),

  memoryUnpin: (id: number) =>
    request<{ id: number; pinned: boolean; changed: boolean }>(
      `/memory/${encodeURIComponent(String(id))}/unpin`,
      { method: 'POST' },
    ),

  /** Restore a released memory (fresh decay window). */
  memoryRestore: (id: number) =>
    request<{ id: number; restored: boolean; changed: boolean }>(
      `/memory/${encodeURIComponent(String(id))}/restore`,
      { method: 'POST' },
    ),
};
