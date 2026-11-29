import { useEffect, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { api, getToken, setToken } from './api';
import { useCommand } from './commands';
import { useEventStream } from './useSse';
import { OverviewView } from './components/Overview';
import { WorkflowsView } from './components/Workflows';
import { WorkflowDetailView } from './components/WorkflowDetail';
import { QuestionsView } from './components/Questions';
import { ConfigView } from './components/Config';
import { TaskDrawer } from './components/TaskDrawer';
import { AdhocModal } from './components/AdhocModal';
import { Header } from './components/Header';
import { NAV_ITEMS, Sidebar, type ViewId } from './components/Sidebar';
import {
  Badge,
  Card,
  Empty,
  ErrorNote,
  Icon,
  Loading,
  SectionTitle,
  Spinner,
  fmtDateTime,
  statusClass,
  timeAgo,
} from './components/ui';
import type { OpsCatalog, OpsRunResult, Project } from './types';

const THEME_KEY = 'clams_theme';
const RAIL_KEY = 'clams_rail_collapsed';
const VIEW_KEY = 'clams_view';

function readStored(key: string): string | null {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function writeStored(key: string, value: string): void {
  try {
    localStorage.setItem(key, value);
  } catch {
    /* storage unavailable */
  }
}

function initialTheme(): 'light' | 'dark' {
  const stored = readStored(THEME_KEY);
  if (stored === 'light' || stored === 'dark') return stored;
  return window.matchMedia?.('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
}

function initialView(): ViewId {
  const stored = readStored(VIEW_KEY) as ViewId | null;
  return stored && NAV_ITEMS.some((n) => n.id === stored) ? stored : 'overview';
}

/**
 * The ops endpoints (/ops, /ops/run) are not part of the typed `api` helper, so
 * they get a minimal authenticated fetch here. Bodies are the allowlisted
 * operation id plus an optional target from that operation's closed set — the
 * UI never sends a command, argv or path.
 */
async function opsRequest<T>(path: string, init?: RequestInit): Promise<T> {
  const headers = new Headers(init?.headers ?? {});
  const token = getToken();
  if (token) headers.set('Authorization', `Bearer ${token}`);
  if (init?.body !== undefined && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }
  let res: Response;
  try {
    res = await fetch(`/api/v1${path}`, { ...init, headers });
  } catch {
    throw new Error('Network error — is the Clams API reachable?');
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
    const d = (data ?? {}) as Record<string, unknown>;
    const msg =
      (typeof d.error === 'string' && d.error) ||
      (typeof d.detail === 'string' && d.detail) ||
      res.statusText ||
      `HTTP ${res.status}`;
    throw new Error(msg);
  }
  return data as T;
}

function isLive(iso: string | null | undefined, withinS = 60): boolean {
  if (!iso) return false;
  const t = Date.parse(iso);
  return !Number.isNaN(t) && Date.now() - t < withinS * 1000;
}

/* ------------------------------------------------------------- Projects */
function ProjectsView() {
  const { data, error, isLoading } = useQuery({
    queryKey: ['projects'],
    queryFn: api.projects,
    refetchInterval: 60000,
  });

  if (isLoading) return <Loading label="Loading projects…" />;
  if (error) return <ErrorNote error={error} />;

  const projects = (data ?? []) as Project[];
  return (
    <Card>
      <SectionTitle right={<span className="text-xs text-slate-400">{projects.length} total</span>}>
        Projects
      </SectionTitle>
      {projects.length === 0 ? (
        <Empty>No projects registered yet.</Empty>
      ) : (
        <table className="w-full text-left text-sm">
          <thead>
            <tr className="border-b border-slate-200 text-xs uppercase tracking-wide text-slate-400 dark:border-slate-800">
              <th className="px-4 py-2 font-medium">Repository</th>
              <th className="px-4 py-2 font-medium">ID</th>
              <th className="px-4 py-2 font-medium">GitHub project</th>
              <th className="px-4 py-2 font-medium">Enabled</th>
              <th className="px-4 py-2 font-medium">Created</th>
            </tr>
          </thead>
          <tbody>
            {projects.map((p, i) => {
              const enabled = Number(p.enabled ?? 0) === 1;
              return (
                <tr
                  key={String(p.project_id ?? `${p.repo}-${i}`)}
                  className="border-b border-slate-100 last:border-0 dark:border-slate-800/60"
                >
                  <td className="px-4 py-2 font-mono text-xs text-slate-800 dark:text-slate-100">
                    {String(p.repo ?? '—')}
                  </td>
                  <td className="px-4 py-2 text-slate-500 dark:text-slate-400">
                    {String(p.project_id ?? '—')}
                  </td>
                  <td className="px-4 py-2 font-mono text-xs text-slate-500 dark:text-slate-400">
                    {p.gh_project_node_id ? String(p.gh_project_node_id).slice(0, 12) + '…' : '—'}
                  </td>
                  <td className="px-4 py-2">
                    <span
                      className={`inline-flex rounded-full px-2 py-0.5 text-xs font-medium ${statusClass(
                        enabled ? 'done' : 'cancelled',
                      )}`}
                    >
                      {enabled ? 'enabled' : 'disabled'}
                    </span>
                  </td>
                  <td className="px-4 py-2 text-slate-500 dark:text-slate-400">
                    {fmtDateTime(p.created_at as string | null | undefined)}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
    </Card>
  );
}

/* ------------------------------------------------- Activity & alerts */
function ActivityView() {
  const { data, error, isLoading } = useQuery({
    queryKey: ['overview'],
    queryFn: api.overview,
    refetchInterval: 30000,
  });

  if (isLoading) return <Loading label="Loading activity…" />;
  if (error) return <ErrorNote error={error} />;
  if (!data) return null;

  const alerts = data.alerts ?? [];
  const open = alerts.filter((a) => a.status === 'open');
  const outbox = Object.entries(data.outbox ?? {});

  return (
    <div className="space-y-4">
      <Card>
        <SectionTitle
          right={
            <span className="text-xs text-slate-400">
              {open.length} open / {alerts.length} total
            </span>
          }
        >
          Alerts
        </SectionTitle>
        {alerts.length === 0 ? (
          <Empty>No alerts. All quiet.</Empty>
        ) : (
          <ul className="divide-y divide-slate-100 dark:divide-slate-800/60">
            {alerts.slice(0, 50).map((a) => (
              <li key={String(a.alert_id)} className="flex items-start gap-3 px-4 py-2.5">
                <Badge status={a.severity} />
                <div className="min-w-0 flex-1">
                  <div className="break-words text-sm text-slate-700 dark:text-slate-200">
                    {a.message}
                  </div>
                  <div className="text-xs text-slate-400">
                    {a.probe ? `${a.probe} · ` : ''}
                    {a.status} · {timeAgo(a.created_at)}
                  </div>
                </div>
              </li>
            ))}
          </ul>
        )}
      </Card>

      <Card>
        <SectionTitle right={<span className="text-xs text-slate-400">delivery queue</span>}>
          Outbox
        </SectionTitle>
        {outbox.length === 0 ? (
          <Empty>Nothing queued for delivery.</Empty>
        ) : (
          <div className="flex flex-wrap gap-2 px-4 py-3">
            {outbox.map(([status, n]) => (
              <span key={status} className="inline-flex items-center gap-1.5">
                <Badge status={status} />
                <span className="text-sm font-semibold text-slate-700 dark:text-slate-200">{n}</span>
              </span>
            ))}
          </div>
        )}
      </Card>

      <p className="px-1 text-xs text-slate-500 dark:text-slate-400">
        Alert and outbox counts come from <code>/api/v1/overview</code> and refresh over the live
        event stream. Per-task detail opens from Workflows or the Questions inbox.
      </p>
    </div>
  );
}

/* --------------------------------------------------------- Claudio UI */
function ClaudioUIView() {
  const { data, error, isLoading } = useQuery({
    queryKey: ['config'],
    queryFn: api.config,
  });

  if (isLoading) return <Loading label="Loading integration details…" />;
  if (error) return <ErrorNote error={error} />;

  const url = data?.claudio_ui_url || data?.ui?.claudio_ui_url || '';
  return (
    <div className="space-y-4">
      <Card>
        <SectionTitle right={<span className="text-xs text-slate-400">agent console</span>}>
          Claudio UI
        </SectionTitle>
        <div className="space-y-3 px-4 py-4">
          <p className="text-sm text-slate-600 dark:text-slate-300">
            Claudio UI is the separate agent console (sessions and transcripts). Clams links to it
            with <code>claudio_ui_url</code>; the URL is set in the backend environment and is not
            editable from this page.
          </p>
          {url ? (
            <a
              href={url}
              target="_blank"
              rel="noreferrer"
              className="inline-flex items-center gap-2 rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-white hover:bg-primary-strong"
            >
              <Icon name="external" className="h-4 w-4" />
              Open {url}
            </a>
          ) : (
            <p className="rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-sm text-amber-800 dark:border-amber-800 dark:bg-amber-950 dark:text-amber-200">
              <code>claudio_ui_url</code> is not configured, so there is no console link to open.
            </p>
          )}
          <p className="text-xs text-slate-500 dark:text-slate-400">
            Task transcripts stay inside Clams: open a task in Workflows to read its session
            transcript in the task drawer.
          </p>
        </div>
      </Card>
    </div>
  );
}

/* -------------------------------------------------------- CLI runner */
function CliRunnerView() {
  const [targets, setTargets] = useState<Record<string, string>>({});
  const [running, setRunning] = useState<string | null>(null);
  const [result, setResult] = useState<OpsRunResult | null>(null);
  const [runError, setRunError] = useState<string | null>(null);

  const { data, error, isLoading } = useQuery({
    queryKey: ['ops'],
    queryFn: () => opsRequest<OpsCatalog>('/ops'),
    staleTime: 60000,
  });

  if (isLoading) return <Loading label="Loading approved operations…" />;
  if (error) return <ErrorNote error={error} />;

  const ops = data?.operations ?? [];

  async function run(operationId: string) {
    setRunning(operationId);
    setRunError(null);
    setResult(null);
    try {
      const target = targets[operationId];
      const res = await opsRequest<OpsRunResult>('/ops/run', {
        method: 'POST',
        body: JSON.stringify({ operation_id: operationId, target: target || null }),
      });
      setResult(res);
    } catch (e) {
      setRunError(e instanceof Error ? e.message : String(e));
    } finally {
      setRunning(null);
    }
  }

  return (
    <div className="space-y-4">
      <Card>
        <SectionTitle
          right={
            <span className="text-xs text-slate-400">
              {data?.timeout_seconds ?? 30}s timeout ·{' '}
              {Math.round((data?.max_output_bytes ?? 65536) / 1024)} KiB output cap
            </span>
          }
        >
          Approved operator commands
        </SectionTitle>
        <p className="px-4 pt-3 text-sm text-slate-600 dark:text-slate-300">
          These run on the host through a fixed allowlist: the id and target are matched against a
          closed set, nothing is passed through a shell, output is bounded and secret-redacted.
          Destructive operations (down, restart, exec, …) are not offered.
        </p>
        <ul className="divide-y divide-slate-100 dark:divide-slate-800/60">
          {ops.map((op) => {
            const needsTarget = op.requires_target;
            const chosen = targets[op.operation_id] ?? op.allowed_targets?.[0] ?? '';
            const busy = running === op.operation_id;
            return (
              <li key={op.operation_id} className="flex flex-wrap items-center gap-3 px-4 py-3">
                <div className="min-w-0 flex-1">
                  <div className="font-mono text-sm text-slate-800 dark:text-slate-100">
                    {op.argv_label}
                    {needsTarget ? ' …' : ''}
                  </div>
                  <div className="text-xs text-slate-500 dark:text-slate-400">
                    {op.description}
                  </div>
                </div>
                {needsTarget ? (
                  <label className="text-xs text-slate-500 dark:text-slate-400">
                    <span className="sr-only">Target for {op.argv_label}</span>
                    <select
                      value={chosen}
                      onChange={(e) =>
                        setTargets((t) => ({ ...t, [op.operation_id]: e.target.value }))
                      }
                      className="rounded-md border border-slate-300 bg-white px-2 py-1 text-sm text-slate-800 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-100"
                    >
                      {(op.allowed_targets ?? []).map((t) => (
                        <option key={t} value={t}>
                          {t}
                        </option>
                      ))}
                    </select>
                  </label>
                ) : null}
                <button
                  type="button"
                  onClick={() => void run(op.operation_id)}
                  disabled={busy}
                  aria-label={`Run ${op.argv_label}`}
                  title={`Run ${op.argv_label}`}
                  className="inline-flex items-center gap-1.5 rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-white hover:bg-primary-strong disabled:opacity-50"
                >
                  {busy ? <Spinner /> : <Icon name="play" className="h-3.5 w-3.5" />}
                  Run
                </button>
              </li>
            );
          })}
        </ul>
      </Card>

      {runError ? <ErrorNote error={runError} /> : null}

      {result ? (
        <Card>
          <SectionTitle
            right={
              <span
                className={`rounded-full px-2 py-0.5 text-xs font-medium ${statusClass(
                  result.exit_code === 0 ? 'done' : 'failed',
                )}`}
              >
                exit {result.exit_code ?? '—'}
                {result.truncated ? ' · truncated' : ''}
              </span>
            }
          >
            {result.argv_label}
          </SectionTitle>
          {result.error ? (
            <p className="px-4 pt-3 text-sm text-rose-700 dark:text-rose-300">{result.error}</p>
          ) : null}
          <pre className="mx-4 my-3 max-h-96 overflow-auto whitespace-pre-wrap break-words rounded-md bg-slate-50 p-3 font-mono text-xs text-slate-700 dark:bg-slate-950 dark:text-slate-300">
            {result.output || <Empty>No output.</Empty>}
          </pre>
        </Card>
      ) : null}
    </div>
  );
}

/* --------------------------------------------------- Agents & health */
function AgentsView() {
  const { data, error, isLoading } = useQuery({
    queryKey: ['overview'],
    queryFn: api.overview,
    refetchInterval: 30000,
  });

  if (isLoading) return <Loading label="Loading agents…" />;
  if (error) return <ErrorNote error={error} />;
  if (!data) return null;

  const executors = data.executors ?? [];
  const live = executors.filter((e) => isLive(e.last_seen));
  const openAlerts = (data.alerts ?? []).filter((a) => a.status === 'open');

  return (
    <div className="space-y-4">
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
        <Card className="p-4">
          <div className="text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
            Registered agents
          </div>
          <div className="text-3xl font-bold text-slate-800 dark:text-slate-100">
            {executors.length}
          </div>
        </Card>
        <Card className="p-4">
          <div className="text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
            Heartbeating
          </div>
          <div
            className={`text-3xl font-bold ${
              live.length > 0
                ? 'text-emerald-600 dark:text-emerald-400'
                : 'text-rose-600 dark:text-rose-400'
            }`}
          >
            {live.length}
          </div>
        </Card>
        <Card className="p-4">
          <div className="text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
            Open alerts
          </div>
          <div
            className={`text-3xl font-bold ${
              openAlerts.length > 0
                ? 'text-amber-600 dark:text-amber-400'
                : 'text-emerald-600 dark:text-emerald-400'
            }`}
          >
            {openAlerts.length}
          </div>
        </Card>
      </div>

      <Card>
        <SectionTitle right={<span className="text-xs text-slate-400">heartbeat &lt; 60s = live</span>}>
          Executors
        </SectionTitle>
        {executors.length === 0 ? (
          <Empty>No executors registered.</Empty>
        ) : (
          <table className="w-full text-left text-sm">
            <thead>
              <tr className="border-b border-slate-200 text-xs uppercase tracking-wide text-slate-400 dark:border-slate-800">
                <th className="px-4 py-2 font-medium">Agent</th>
                <th className="px-4 py-2 font-medium">Executor id</th>
                <th className="px-4 py-2 font-medium">Version</th>
                <th className="px-4 py-2 font-medium">Capacity</th>
                <th className="px-4 py-2 font-medium">Last seen</th>
                <th className="px-4 py-2 font-medium">Health</th>
              </tr>
            </thead>
            <tbody>
              {executors.map((ex) => (
                <tr
                  key={ex.executor_id}
                  className="border-b border-slate-100 last:border-0 dark:border-slate-800/60"
                >
                  <td className="px-4 py-2 text-slate-800 dark:text-slate-100">
                    {ex.agent_label ?? ex.executor_id}
                  </td>
                  <td className="px-4 py-2 font-mono text-xs text-slate-500 dark:text-slate-400">
                    {ex.executor_id}
                  </td>
                  <td className="px-4 py-2">{ex.version ?? '—'}</td>
                  <td className="px-4 py-2">{ex.capacity ?? '—'}</td>
                  <td className="px-4 py-2 text-slate-500 dark:text-slate-400">
                    {timeAgo(ex.last_seen)}
                  </td>
                  <td className="px-4 py-2">
                    <Badge status={isLive(ex.last_seen) ? 'done' : 'expired'} />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Card>
    </div>
  );
}

/* ------------------------------------------------------------------ App */
export default function App() {
  const qc = useQueryClient();
  const { submit, pendingCount } = useCommand();

  const [view, setView] = useState<ViewId>(initialView);
  const [workflowId, setWorkflowId] = useState<string | null>(null);
  const [taskId, setTaskId] = useState<string | null>(null);
  const [adhocOpen, setAdhocOpen] = useState(false);
  const [token, setTokenState] = useState(getToken());
  const [theme, setTheme] = useState<'light' | 'dark'>(initialTheme);
  const [railCollapsed, setRailCollapsed] = useState(() => readStored(RAIL_KEY) === '1');
  const [drawerOpen, setDrawerOpen] = useState(false);

  const connected = useEventStream(token);
  const { data: overview } = useQuery({
    queryKey: ['overview'],
    queryFn: api.overview,
    refetchInterval: 30000,
  });
  const { data: openQuestions } = useQuery({
    queryKey: ['questions', 'open'],
    queryFn: () => api.questions('open'),
    refetchInterval: 60000,
  });

  useEffect(() => {
    document.documentElement.classList.toggle('dark', theme === 'dark');
  }, [theme]);

  // Follow the OS preference until the user picks one explicitly.
  useEffect(() => {
    if (readStored(THEME_KEY)) return;
    const mq = window.matchMedia('(prefers-color-scheme: dark)');
    const onChange = (e: MediaQueryListEvent) => setTheme(e.matches ? 'dark' : 'light');
    mq.addEventListener('change', onChange);
    return () => mq.removeEventListener('change', onChange);
  }, []);

  useEffect(() => {
    writeStored(VIEW_KEY, view);
  }, [view]);

  function toggleTheme() {
    const next = theme === 'dark' ? 'light' : 'dark';
    setTheme(next);
    writeStored(THEME_KEY, next);
  }

  function toggleRail() {
    setRailCollapsed((c) => {
      writeStored(RAIL_KEY, c ? '0' : '1');
      return !c;
    });
  }

  function navigate(next: ViewId) {
    setView(next);
    setWorkflowId(null);
    setDrawerOpen(false);
  }

  const paused = overview?.paused ?? false;
  const openAlerts = (overview?.alerts ?? []).filter((a) => a.status === 'open').length;
  const active = NAV_ITEMS.find((n) => n.id === view) ?? NAV_ITEMS[0];

  return (
    <div className="flex min-h-screen bg-slate-100 text-slate-900 dark:bg-slate-950 dark:text-slate-100">
      <Sidebar
        view={view}
        onNavigate={navigate}
        collapsed={railCollapsed}
        onToggleCollapsed={toggleRail}
        drawerOpen={drawerOpen}
        onCloseDrawer={() => setDrawerOpen(false)}
        badges={{ questions: openQuestions?.length ?? 0, activity: openAlerts }}
      />

      <div className="flex min-w-0 flex-1 flex-col">
        <Header
          section={active.label}
          description={active.hint}
          connected={connected}
          pendingCount={pendingCount}
          paused={paused}
          pausedBy={overview?.paused_by ?? null}
          onTogglePause={() =>
            void submit(paused ? 'resume' : 'pause', { label: paused ? 'Resume' : 'Pause' })
          }
          onNewWorkflow={() => setAdhocOpen(true)}
          theme={theme}
          onToggleTheme={toggleTheme}
          token={token}
          onTokenSaved={(t) => {
            setToken(t);
            setTokenState(t);
            qc.invalidateQueries();
          }}
          onOpenDrawer={() => setDrawerOpen(true)}
        />

        <main className="mx-auto w-full max-w-6xl flex-1 px-4 py-5">
          {view === 'overview' && <OverviewView />}
          {view === 'projects' && <ProjectsView />}
          {view === 'workflows' &&
            (workflowId ? (
              <WorkflowDetailView
                id={workflowId}
                onBack={() => setWorkflowId(null)}
                onOpenTask={setTaskId}
              />
            ) : (
              <WorkflowsView onOpen={setWorkflowId} />
            ))}
          {view === 'questions' && <QuestionsView onOpenTask={setTaskId} />}
          {view === 'activity' && <ActivityView />}
          {view === 'claudio-ui' && <ClaudioUIView />}
          {view === 'cli-runner' && <CliRunnerView />}
          {view === 'config' && <ConfigView />}
          {view === 'agents' && <AgentsView />}
        </main>
      </div>

      {taskId ? <TaskDrawer taskId={taskId} onClose={() => setTaskId(null)} /> : null}
      {adhocOpen ? <AdhocModal onClose={() => setAdhocOpen(false)} /> : null}
    </div>
  );
}
