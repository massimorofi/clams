import type {
  ClamsConfig,
  Command,
  CommandAck,
  CommandRequest,
  ImprovementDecision,
  ImprovementDecisionResult,
  ImprovementProposal,
  Overview,
  Project,
  PromptsCatalog,
  Question,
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
    }
    if (res.status === 401 || res.status === 403) {
      msg = 'Unauthorized — set the API bearer token in Settings.';
    }
    throw new ApiError(res.status, msg);
  }
  return data as T;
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
};
