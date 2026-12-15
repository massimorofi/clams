import { useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { api, fmtServerUtc, parseServerTime, serverAge } from '../api';
import type { Workflow } from '../types';
import { Badge, Card, Empty, ErrorNote, Loading } from './ui';
import { InfoPanel } from './InfoPanel';
import { ActionConfirmDialog } from './WorkflowDetail';
import { useCommand } from '../commands';

/** Statuses the planner accepts a replan for (mirrors WorkflowDetail). */
const REPLANNABLE = new Set(['failed', 'blocked', 'review', 'running']);
/** Statuses the planner accepts an integrate for (mirrors WorkflowDetail). */
const INTEGRATABLE = new Set(['needs_landing', 'done']);

const STATUSES = [
  'intake',
  'planning',
  'running',
  'review',
  'needs_landing',
  'landed',
  'done',
  'failed',
  'blocked',
  'paused',
  'cancelled',
];

/** Bucket key for grouping: the owning `owner/repository`. */
const UNATTRIBUTED = 'unattributed';

function repoKey(w: Workflow): string {
  return String(w.repository ?? '').trim() || UNATTRIBUTED;
}

/**
 * Newest activity first. `updated_at` is the last time anything about the
 * workflow changed, which is the best available "activity" signal — the
 * workflows table has no finish column of its own.
 */
function activityMs(w: Workflow): number {
  return Math.max(parseServerTime(w.updated_at) ?? 0, parseServerTime(w.created_at) ?? 0);
}

function WorkflowRow({ w, onOpen, onReplan, onIntegrate }: { w: Workflow; onOpen: (id: string) => void; onReplan: (w: Workflow) => void; onIntegrate: (w: Workflow) => void }) {
  // Same URL shape the backend uses for issue links (src/clams/outbox.py).
  const issueUrl =
    w.gh_issue_number && w.repository
      ? `https://github.com/${w.repository}/issues/${w.gh_issue_number}`
      : null;
  return (
    <tr
      onClick={() => onOpen(w.workflow_id)}
      className="cursor-pointer border-b border-slate-100 align-top last:border-0 hover:bg-slate-50 dark:border-slate-800/60 dark:hover:bg-slate-800/40"
    >
      <td className="px-4 py-2.5">
        {/* FULL workflow id, wrapped rather than ellipsised: it is the handle
            operators copy into `clamsctl` and log greps. */}
        <div className="break-all font-mono text-xs text-sky-700 dark:text-sky-300">
          {w.workflow_id}
        </div>
        <div className="mt-0.5 text-[11px] text-slate-400">
          {w.source}
          {w.gh_issue_number ? (
            <>
              {' · '}
              {issueUrl ? (
                <a
                  href={issueUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  title="Open issue on GitHub"
                  onClick={(e) => e.stopPropagation()}
                  className="cursor-pointer text-slate-500 underline-offset-2 hover:text-sky-600 hover:underline dark:text-slate-400 dark:hover:text-sky-300"
                >
                  issue #{w.gh_issue_number}
                </a>
              ) : (
                `issue #${w.gh_issue_number}`
              )}
            </>
          ) : (
            ''
          )}
          {w.replans ? ` · ${w.replans} replans` : ''}
        </div>
      </td>
      <td className="max-w-[340px] px-4 py-2.5 text-slate-700 dark:text-slate-200">
        <div className="line-clamp-2">{w.goal}</div>
      </td>
      <td className="px-4 py-2.5">
        <Badge status={w.status} />
        {(REPLANNABLE.has(w.status) || INTEGRATABLE.has(w.status)) && (
          <div className="mt-1.5 flex flex-wrap gap-1.5">
            {REPLANNABLE.has(w.status) && (
              <button
                onClick={(e) => {
                  e.stopPropagation();
                  onReplan(w);
                }}
                title="Ask the planner to re-plan this workflow"
                className="rounded border border-sky-300 px-1.5 py-0.5 text-[11px] font-medium text-sky-700 hover:bg-sky-50 dark:border-sky-800 dark:text-sky-300 dark:hover:bg-sky-950"
              >
                Replan
              </button>
            )}
            {INTEGRATABLE.has(w.status) && (
              <button
                onClick={(e) => {
                  e.stopPropagation();
                  onIntegrate(w);
                }}
                title="Re-queue the merge of this workflow's branch onto main"
                className="rounded border border-emerald-300 px-1.5 py-0.5 text-[11px] font-medium text-emerald-700 hover:bg-emerald-50 dark:border-emerald-800 dark:text-emerald-300 dark:hover:bg-emerald-950"
              >
                Integrate
              </button>
            )}
          </div>
        )}
      </td>
      <td className="whitespace-nowrap px-4 py-2.5 text-xs text-slate-500 dark:text-slate-400">
        <div title={fmtServerUtc(w.created_at)}>Created {serverAge(w.created_at)}</div>
        <div title={fmtServerUtc(w.updated_at)} className="text-slate-400">
          Last updated {serverAge(w.updated_at)}
        </div>
      </td>
    </tr>
  );
}

/**
 * Per-project collapse state for the collapsible project sections. A project
 * is collapsed only while its key is present in the set, so the default state
 * is expanded and collapsing one project never affects the others.
 */
function collapseKey(name: string): string {
  return name.replace(/[^a-zA-Z0-9_-]/g, '-');
}

export function WorkflowsView({ onOpen }: { onOpen: (workflowId: string) => void }) {
  const [status, setStatus] = useState('');
  const [repo, setRepo] = useState('');
  const [query, setQuery] = useState('');
  const [collapsedRepos, setCollapsedRepos] = useState<Set<string>>(new Set());

  const toggleCollapsed = (name: string) =>
    setCollapsedRepos((prev) => {
      const next = new Set(prev);
      if (next.has(name)) next.delete(name);
      else next.add(name);
      return next;
    });
  // replan is confirm-gated here too: a single mis-click on a row button
  // silently reset that workflow's replan budget and re-queued the planner
  const [replanTarget, setReplanTarget] = useState<Workflow | null>(null);
  // integrate is confirm-gated too: it re-queues a merge onto main
  const [integrateTarget, setIntegrateTarget] = useState<Workflow | null>(null);
  const { submit } = useCommand();

  const { data, error, isLoading } = useQuery({
    queryKey: ['workflows', status],
    queryFn: () => api.workflows(status || undefined),
  });

  const all = data ?? [];

  const repositories = useMemo(
    () => [...new Set(all.map(repoKey))].sort((a, b) => a.localeCompare(b)),
    [all],
  );

  const groups = useMemo(() => {
    const q = query.trim().toLowerCase();
    const filtered = all.filter((w) => {
      if (repo && repoKey(w) !== repo) return false;
      if (!q) return true;
      // Search covers the FULL workflow id, the goal text and the repository.
      return (
        w.workflow_id.toLowerCase().includes(q) ||
        String(w.goal ?? '').toLowerCase().includes(q) ||
        repoKey(w).toLowerCase().includes(q)
      );
    });
    const byRepo = new Map<string, Workflow[]>();
    for (const w of filtered) {
      const key = repoKey(w);
      const bucket = byRepo.get(key) ?? [];
      bucket.push(w);
      byRepo.set(key, bucket);
    }
    return [...byRepo.entries()]
      .map(([name, items]) => [
        name,
        [...items].sort((a, b) => activityMs(b) - activityMs(a)),
      ] as [string, Workflow[]])
      .sort((a, b) => a[0].localeCompare(b[0]));
  }, [all, query, repo]);

  const shown = groups.reduce((n, [, items]) => n + items.length, 0);

  const selectCls =
    'rounded-md border border-slate-300 bg-white px-2 py-1.5 text-sm dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200';

  return (
    <Card>
      <InfoPanel
        title="Workflow list"
        description="All runs across repositories. Filter by status or repository, or search by full id, goal or repo; select a row to open the run."
      />
      <div className="flex flex-wrap items-center gap-2 border-b border-slate-200 py-3 pl-4 pr-10 dark:border-slate-800">
        <h2 className="mr-auto text-sm font-semibold text-slate-700 dark:text-slate-200">
          Workflows
          <span className="ml-2 text-xs font-normal text-slate-400">
            {shown} shown / {all.length} total
          </span>
        </h2>
        <input
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="Search full id, goal or repository…"
          aria-label="Search workflows"
          className="min-w-[220px] flex-1 rounded-md border border-slate-300 bg-white px-3 py-1.5 text-sm text-slate-800 placeholder:text-slate-400 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-100"
        />
        <select
          value={repo}
          onChange={(e) => setRepo(e.target.value)}
          aria-label="Filter by repository"
          className={selectCls}
        >
          <option value="">All repositories</option>
          {repositories.map((r) => (
            <option key={r} value={r}>
              {r}
            </option>
          ))}
        </select>
        <select
          value={status}
          onChange={(e) => setStatus(e.target.value)}
          aria-label="Filter by status"
          className={selectCls}
        >
          <option value="">All statuses</option>
          {STATUSES.map((s) => (
            <option key={s} value={s}>
              {s}
            </option>
          ))}
        </select>
      </div>

      {isLoading ? (
        <Loading label="Loading workflows…" />
      ) : error ? (
        <div className="p-4">
          <ErrorNote error={error} />
        </div>
      ) : groups.length === 0 ? (
        <Empty>
          {all.length === 0 ? 'No workflows.' : 'No workflow matches this search or filter.'}
        </Empty>
      ) : (
        <div className="divide-y divide-slate-200 dark:divide-slate-800">
          {groups.map(([name, items]) => {
            const isCollapsed = collapsedRepos.has(name);
            const panelId = `workflows-list-${collapseKey(name)}`;
            return (
              <section key={name} className="collapsible-project">
                <button
                  type="button"
                  onClick={() => toggleCollapsed(name)}
                  aria-expanded={!isCollapsed}
                  aria-controls={panelId}
                  title={isCollapsed ? 'Expand workflow list' : 'Collapse workflow list'}
                  className="flex w-full cursor-pointer items-center gap-2 bg-slate-50 px-4 py-2 text-left hover:bg-slate-100 dark:bg-slate-900/60 dark:hover:bg-slate-800/60"
                >
                  <svg
                    viewBox="0 0 16 16"
                    aria-hidden="true"
                    className={`h-3.5 w-3.5 shrink-0 fill-slate-400 transition-transform duration-150 ${
                      isCollapsed ? '-rotate-90' : ''
                    }`}
                  >
                    <path d="M4.5 6l3.5 4 3.5-4z" />
                  </svg>
                  <span className="font-mono text-xs font-semibold text-slate-700 dark:text-slate-200">
                    {name}
                  </span>
                  <span className="text-xs text-slate-400">
                    {items.length} workflow{items.length === 1 ? '' : 's'} · newest activity first
                  </span>
                  <span className="ml-auto text-[11px] text-slate-400">
                    {isCollapsed ? 'collapsed' : ''}
                  </span>
                </button>
                {!isCollapsed && (
                  <div id={panelId} className="overflow-x-auto">
                    <table className="w-full min-w-[720px] text-left text-sm">
                      <thead>
                        <tr className="border-b border-slate-200 text-xs uppercase tracking-wide text-slate-400 dark:border-slate-800">
                          <th className="px-4 py-2 font-medium">Workflow id</th>
                          <th className="px-4 py-2 font-medium">Goal</th>
                          <th className="px-4 py-2 font-medium">Status</th>
                          <th className="px-4 py-2 font-medium">Created / Last updated</th>
                        </tr>
                      </thead>
                      <tbody>
                        {items.map((w) => (
                          <WorkflowRow key={w.workflow_id} w={w} onOpen={onOpen} onReplan={setReplanTarget} onIntegrate={setIntegrateTarget} />
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </section>
            );
          })}
        </div>
      )}
      {replanTarget && (
        <ActionConfirmDialog
          title="Replan this workflow?"
          body={`The planner will re-plan ${replanTarget.workflow_id.slice(0, 8)} (currently ${replanTarget.status}). This resets its replan budget and re-queues failed tasks.`}
          confirmLabel="Replan"
          onConfirm={() => {
            const w = replanTarget;
            setReplanTarget(null);
            void submit('replan', {
              target: w.workflow_id,
              label: `replan ${w.workflow_id.slice(0, 8)}`,
            });
          }}
          onClose={() => setReplanTarget(null)}
        />
      )}
      {integrateTarget && (
        <ActionConfirmDialog
          title="Integrate this workflow?"
          body={`Re-queues the merge of ${integrateTarget.workflow_id.slice(0, 8)} (currently ${integrateTarget.status}) onto main. The executor reports the result and the workflow moves to landed; if the branch is already on main this completes as already-landed.`}
          confirmLabel="Integrate"
          onConfirm={() => {
            const w = integrateTarget;
            setIntegrateTarget(null);
            void submit('integrate', {
              target: w.workflow_id,
              label: `integrate ${w.workflow_id.slice(0, 8)}`,
            });
          }}
          onClose={() => setIntegrateTarget(null)}
        />
      )}
    </Card>
  );
}
