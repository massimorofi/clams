import { useEffect, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { api, getToken, setToken } from './api';
import { useCommand } from './commands';
import { useEventStream } from './useSse';
import { OverviewView } from './components/Overview';
import { WorkflowsView } from './components/Workflows';
import { WorkflowDetailView } from './components/WorkflowDetail';
import { QuestionsView } from './components/Questions';
import { AgentsView } from './components/Agents';
import { ImprovementsView } from './components/Improvements';
import { ConfigView } from './components/Config';
import { ActivityView } from './components/Activity';
import { ClaudioFrameView } from './components/ClaudioFrame';
import { CliRunnerView } from './components/CliRunner';
import { TaskDrawer } from './components/TaskDrawer';
import { AdhocModal } from './components/AdhocModal';
import { Header } from './components/Header';
import { NAV_ITEMS, Sidebar, type ViewId } from './components/Sidebar';
import {
  Card,
  Empty,
  ErrorNote,
  Loading,
  SectionTitle,
  fmtDateTime,
  statusClass,
} from './components/ui';
import type { Project } from './types';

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

        <main className="w-full flex-1 px-4 py-5">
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
          {view === 'improvements' && (
            <ImprovementsView
              onOpenWorkflow={(id) => {
                setView('workflows');
                setWorkflowId(id);
              }}
            />
          )}
          {view === 'activity' && (
            <ActivityView
              onOpenWorkflow={(id) => {
                setView('workflows');
                setWorkflowId(id);
              }}
              onOpenTask={setTaskId}
            />
          )}
          {view === 'claudio-ui' && <ClaudioFrameView />}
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
