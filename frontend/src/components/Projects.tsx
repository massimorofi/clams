import { useEffect, useMemo, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { api, fmtServerUtc, serverAge } from '../api';
import { useCommand } from '../commands';
import type { Command, Project, Workflow } from '../types';
import { Badge, Card, Empty, ErrorNote, Loading, SectionTitle, Spinner } from './ui';
import { InfoPanel } from './InfoPanel';

/* ------------------------------------------------------------------ helpers */

const inputCls =
  'w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm ' +
  'text-slate-800 placeholder:text-slate-400 dark:border-slate-700 dark:bg-slate-800 ' +
  'dark:text-slate-100';

/** Workflow statuses that no longer occupy the pipeline. 'landed' is terminal
 * (work proven on the base branch); 'needs_landing' stays active — a landing
 * follow-up task is still pending for it. */
const TERMINAL_WF = new Set(['done', 'landed', 'failed', 'cancelled']);

/** `enabled` arrives as 0/1 from SQLite, true/false from a config payload. */
export function isEnabled(p: Project): boolean {
  const v: unknown = p['enabled'];
  if (typeof v === 'string') return v !== '0' && v.toLowerCase() !== 'false';
  return !(v === false || v === 0);
}

/** Friendly name if the operator set one, else the repository's `name` part. */
export function displayName(p: Project): string {
  const explicit = p['display_name'] ?? p['name'];
  if (typeof explicit === 'string' && explicit.trim()) return explicit.trim();
  const repo = String(p['repo'] ?? '');
  const parts = repo.split('/');
  return parts.length > 1 ? parts[parts.length - 1] : repo || '—';
}

export function repoOf(p: Project): string {
  return String(p['repo'] ?? '').trim();
}

function describeResult(result: unknown): string {
  if (result === null || result === undefined || result === '') return 'no reason given';
  if (typeof result === 'string') return result;
  try {
    const json = JSON.stringify(result);
    return json.length > 200 ? `${json.slice(0, 197)}…` : json;
  } catch {
    return String(result);
  }
}

/* ------------------------------------------------------- command feedback
 * Register / enable / disable all ride the existing `config_patch` command
 * (the same payload shape the Configuration page already used). The ack from
 * POST /commands only means "queued", so each send is tracked per repository:
 * the ack id is polled through `api.command` until it leaves status 'new', and
 * the row shows the applied / rejected outcome inline.
 */

export interface TrackedCommand {
  id: string;
  repo: string;
  action: string;
  state: 'pending' | 'applied' | 'rejected';
  detail: string;
}

export function useProjectCommands() {
  const qc = useQueryClient();
  const { pendingCount } = useCommand();
  const [tracked, setTracked] = useState<TrackedCommand[]>([]);
  const handled = useRef<Set<string>>(new Set());

  const pendingIds = useMemo(
    () => tracked.filter((t) => t.state === 'pending').map((t) => t.id),
    [tracked],
  );

  const settled = useQuery({
    queryKey: ['project-commands', pendingIds],
    queryFn: async () => {
      const rows = await Promise.all(
        pendingIds.map((id) => api.command(id).catch(() => null)),
      );
      return rows.filter((c): c is Command => c !== null);
    },
    enabled: pendingIds.length > 0,
    refetchInterval: 1500,
  });

  useEffect(() => {
    const rows = settled.data ?? [];
    const fresh = rows.filter(
      (c) => c.status !== 'new' && !handled.current.has(String(c.command_id)),
    );
    if (fresh.length === 0) return;
    for (const c of fresh) handled.current.add(String(c.command_id));
    setTracked((prev) =>
      prev.map((t): TrackedCommand => {
        const c = fresh.find((r) => String(r.command_id) === t.id);
        if (!c || t.state !== 'pending') return t;
        return c.status === 'applied'
          ? { ...t, state: 'applied', detail: `${t.action}: applied` }
          : {
              ...t,
              state: 'rejected',
              detail: `${t.action}: rejected — ${describeResult(c.result)}`,
            };
      }),
    );
    if (fresh.some((c) => c.status === 'applied')) void qc.invalidateQueries();
  }, [settled.data, qc]);

  /** Sends one project command and starts tracking it. Returns the ack id. */
  async function run(
    repo: string,
    action: string,
    payload: Record<string, unknown>,
  ): Promise<string | null> {
    const placeholderId = `sending-${Date.now()}`;
    const start: TrackedCommand = {
      id: placeholderId,
      repo,
      action,
      state: 'pending',
      detail: `${action}: sending…`,
    };
    setTracked((prev) => [...prev.filter((t) => t.repo !== repo), start].slice(-8));
    try {
      const ack = await api.sendCommand({
        kind: 'config_patch',
        payload: { projects: [payload] },
        issued_by: 'web-ui',
      });
      const id = String(ack.command_id);
      setTracked((prev) =>
        prev.map((t): TrackedCommand =>
          t.id === placeholderId
            ? { ...t, id, detail: `${action}: queued, waiting for the planner…` }
            : t,
        ),
      );
      return id;
    } catch (e) {
      const message = e instanceof Error ? e.message : String(e);
      setTracked((prev) =>
        prev.map((t): TrackedCommand =>
          t.id === placeholderId
            ? { ...t, state: 'rejected', detail: `${action}: could not be queued — ${message}` }
            : t,
        ),
      );
      return null;
    }
  }

  function statusFor(repo: string): TrackedCommand | undefined {
    return tracked.filter((t) => t.repo === repo).at(-1);
  }

  function clear(repo: string) {
    setTracked((prev) => prev.filter((t) => t.repo !== repo));
  }

  return { run, statusFor, clear, globalPending: pendingCount > 0 };
}

/* -------------------------------------------------------------- add modal */

function AddProjectModal({
  onClose,
  onRegister,
}: {
  onClose: () => void;
  onRegister: (repo: string, action: string, payload: Record<string, unknown>) => Promise<string | null>;
}) {
  const [repo, setRepo] = useState('');
  const [name, setName] = useState('');
  const [boardUrl, setBoardUrl] = useState('');
  const [sending, setSending] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);

  const repoOk = /^\S+\/\S+$/.test(repo.trim());

  async function send() {
    if (!repoOk || sending) return;
    setSending(true);
    setFailure(null);
    const entry: Record<string, unknown> = { repo: repo.trim(), enabled: true };
    if (name.trim()) entry.display_name = name.trim();
    if (boardUrl.trim()) entry.gh_board_url = boardUrl.trim();
    const id = await onRegister(repo.trim(), 'register', entry);
    setSending(false);
    if (id) onClose();
    else setFailure('The register command could not be queued. Check the API token.');
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
      <div className="absolute inset-0 bg-black/40" onClick={onClose} aria-hidden="true" />
      <div className="relative w-full max-w-lg rounded-xl border border-slate-200 bg-white p-5 shadow-2xl dark:border-slate-800 dark:bg-slate-900">
        <div className="mb-4 flex items-center justify-between">
          <h2 className="text-base font-semibold text-slate-800 dark:text-slate-100">Add project</h2>
          <button
            onClick={onClose}
            aria-label="Close"
            className="rounded-md px-2 py-1 text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-800"
          >
            ✕
          </button>
        </div>
        <form
          className="space-y-4"
          onSubmit={(e) => {
            e.preventDefault();
            void send();
          }}
        >
          <label className="block text-sm">
            <span className="mb-1 block font-medium text-slate-700 dark:text-slate-200">
              Owner/repository
            </span>
            <input
              value={repo}
              onChange={(e) => setRepo(e.target.value)}
              placeholder="octocat/hello-world"
              autoFocus
              className={`${inputCls} font-mono`}
            />
          </label>
          <label className="block text-sm">
            <span className="mb-1 block font-medium text-slate-700 dark:text-slate-200">
              Display name (optional)
            </span>
            <input
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="Hello World"
              className={inputCls}
            />
          </label>
          <label className="block text-sm">
            <span className="mb-1 block font-medium text-slate-700 dark:text-slate-200">
              GitHub Projects V2 board URL (optional)
            </span>
            <input
              value={boardUrl}
              onChange={(e) => setBoardUrl(e.target.value)}
              placeholder="https://github.com/users/you/projects/2"
              className={inputCls}
            />
          </label>
          <p className="text-xs text-slate-400">
            Clams starts reading issues labelled <code className="font-mono">status:Ready</code> on
            the next planner cycle. Registration is a <code className="font-mono">config_patch</code>{' '}
            command, so it stays pending until the planner acknowledges it.
          </p>
          {failure ? <ErrorNote error={new Error(failure)} /> : null}
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={onClose}
              className="rounded-md border border-slate-300 px-3 py-1.5 text-sm text-slate-600 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={!repoOk || sending}
              className="rounded-md bg-emerald-600 px-4 py-1.5 text-sm font-medium text-white hover:bg-emerald-700 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {sending ? 'Submitting…' : 'Add project'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------- page */

export function ProjectsView({ embedded = false }: { embedded?: boolean }) {
  const tracker = useProjectCommands();

  const { data, error, isLoading } = useQuery({
    queryKey: ['projects'],
    queryFn: api.projects,
    refetchInterval: 60000,
  });
  const { data: workflows } = useQuery({
    queryKey: ['workflows', ''],
    queryFn: () => api.workflows(),
    refetchInterval: 60000,
  });

  const [query, setQuery] = useState('');
  const [enabledFilter, setEnabledFilter] = useState<'all' | 'enabled' | 'disabled'>('all');
  const [addOpen, setAddOpen] = useState(false);

  const activeByRepo = useMemo(() => {
    const counts = new Map<string, number>();
    for (const w of (workflows ?? []) as Workflow[]) {
      if (TERMINAL_WF.has(w.status)) continue;
      const repo = String(w.repository ?? '').trim();
      if (!repo) continue;
      counts.set(repo, (counts.get(repo) ?? 0) + 1);
    }
    return counts;
  }, [workflows]);

  if (isLoading) return <Loading label="Loading projects…" />;
  if (error) return <ErrorNote error={error} />;

  const projects = (data ?? []) as Project[];
  const q = query.trim().toLowerCase();
  const visible = projects.filter((p) => {
    if (enabledFilter === 'enabled' && !isEnabled(p)) return false;
    if (enabledFilter === 'disabled' && isEnabled(p)) return false;
    if (!q) return true;
    return repoOf(p).toLowerCase().includes(q) || displayName(p).toLowerCase().includes(q);
  });

  const rowBtn =
    'rounded-md border px-2 py-1 text-xs font-medium disabled:cursor-not-allowed disabled:opacity-40';

  return (
    <div className={embedded ? '' : 'space-y-4'}>
      <Card>
        <InfoPanel
          title="Projects"
          description="Repositories Clams reads issues from. Register, enable, disable or remove a project; changes are queued as a config_patch command and applied on the planner's next cycle."
        />
        <SectionTitle
          right={
            <button
              onClick={() => setAddOpen(true)}
              className="rounded-md bg-emerald-600 px-3 py-1.5 text-sm font-medium text-white hover:bg-emerald-700"
            >
              + Add project
            </button>
          }
        >
          Projects ({projects.length})
        </SectionTitle>

        <div className="flex flex-wrap items-center gap-2 border-b border-slate-200 px-4 py-3 dark:border-slate-800">
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Search display name or owner/repository…"
            aria-label="Search projects"
            className={`${inputCls} max-w-sm flex-1`}
          />
          <select
            value={enabledFilter}
            onChange={(e) => setEnabledFilter(e.target.value as typeof enabledFilter)}
            aria-label="Filter by status"
            className="rounded-md border border-slate-300 bg-white px-2 py-1.5 text-sm dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200"
          >
            <option value="all">All statuses</option>
            <option value="enabled">Enabled only</option>
            <option value="disabled">Disabled only</option>
          </select>
          <span className="text-xs text-slate-400">
            {visible.length} shown · {projects.filter(isEnabled).length} enabled
          </span>
        </div>

        {visible.length === 0 ? (
          <Empty>
            {projects.length === 0
              ? 'No projects registered — add one to start reading issues.'
              : 'No project matches this search or filter.'}
          </Empty>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[760px] text-left text-sm">
              <thead>
                <tr className="border-b border-slate-200 text-xs uppercase tracking-wide text-slate-400 dark:border-slate-800">
                  <th className="px-4 py-2 font-medium">Display name</th>
                  <th className="px-4 py-2 font-medium">Owner/repository</th>
                  <th className="px-4 py-2 font-medium">Status</th>
                  <th className="px-4 py-2 font-medium">Active workflows</th>
                  <th className="px-4 py-2 font-medium">Created</th>
                  <th className="px-4 py-2 text-right font-medium">Actions</th>
                </tr>
              </thead>
              <tbody>
                {visible.map((p, i) => {
                  const repo = repoOf(p) || `project ${String(p['project_id'] ?? i)}`;
                  const on = isEnabled(p);
                  const status = tracker.statusFor(repo);
                  const rowBusy = status?.state === 'pending';
                  return (
                    <tr
                      key={String(p['project_id'] ?? `${repo}-${i}`)}
                      className="border-b border-slate-100 last:border-0 dark:border-slate-800/60"
                    >
                      <td className="px-4 py-2.5 text-slate-800 dark:text-slate-100">
                        {displayName(p)}
                      </td>
                      <td className="break-all px-4 py-2.5 font-mono text-xs text-slate-600 dark:text-slate-300">
                        {repo}
                      </td>
                      <td className="px-4 py-2.5">
                        <Badge status={on ? 'done' : 'cancelled'} />
                        <span className="ml-2 text-xs text-slate-400">
                          {on ? 'enabled' : 'disabled'}
                        </span>
                      </td>
                      <td className="px-4 py-2.5 text-slate-700 dark:text-slate-200">
                        {activeByRepo.get(repo) ?? 0}
                      </td>
                      <td className="px-4 py-2.5 text-xs text-slate-500 dark:text-slate-400">
                        {fmtServerUtc(p['created_at'] as string | null | undefined)}
                        <span className="ml-1 text-slate-400">
                          ({serverAge(p['created_at'] as string | null | undefined)})
                        </span>
                      </td>
                      <td className="px-4 py-2.5">
                        <div className="flex flex-col items-end gap-1">
                          <div className="flex gap-2">
                            <button
                              onClick={() =>
                                void tracker.run(repo, on ? 'disable' : 'enable', {
                                  repo,
                                  enabled: !on,
                                })
                              }
                              disabled={rowBusy || tracker.globalPending}
                              title={
                                on
                                  ? 'Stop reading issues from this project'
                                  : 'Resume reading issues from this project'
                              }
                              className={`${rowBtn}${
                                on
                                  ? ' border-amber-300 text-amber-700 hover:bg-amber-50 dark:border-amber-800 dark:text-amber-400 dark:hover:bg-amber-950'
                                  : ' border-emerald-300 text-emerald-700 hover:bg-emerald-50 dark:border-emerald-800 dark:text-emerald-400 dark:hover:bg-emerald-950'
                              }`}
                            >
                              {rowBusy ? (
                                <span className="inline-flex items-center gap-1">
                                  <Spinner className="h-3 w-3" />
                                  {status?.action}…
                                </span>
                              ) : on ? (
                                'Disable'
                              ) : (
                                'Enable'
                              )}
                            </button>
                            <button
                              onClick={() => {
                                if (
                                  window.confirm(
                                    `Remove ${repo} from Clams?\n\nIntake stops and the registration is deleted. This is refused while the project has any workflows.`,
                                  )
                                ) {
                                  void tracker.run(repo, 'remove', { repo, remove: true });
                                }
                              }}
                              disabled={rowBusy || tracker.globalPending}
                              title="Remove this project from Clams"
                              className={`${rowBtn} border-rose-300 text-rose-600 hover:bg-rose-50 dark:border-rose-800 dark:text-rose-400 dark:hover:bg-rose-950`}
                            >
                              Remove
                            </button>
                          </div>
                          {status ? (
                            <span
                              className={`text-[11px] ${
                                status.state === 'rejected'
                                  ? 'text-rose-600 dark:text-rose-400'
                                  : status.state === 'applied'
                                    ? 'text-emerald-600 dark:text-emerald-400'
                                    : 'text-slate-400'
                              }`}
                            >
                              {status.detail}
                            </span>
                          ) : null}
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
        <p className="px-4 pb-3 text-xs text-slate-400">
          Register, enable, disable and remove all reuse the existing{' '}
          <code className="font-mono">config_patch</code> command and are applied by the planner on
          its next cycle, so a row stays pending until the command is acknowledged.
        </p>
      </Card>

      {addOpen ? (
        <AddProjectModal onClose={() => setAddOpen(false)} onRegister={tracker.run} />
      ) : null}
    </div>
  );
}

export default ProjectsView;
