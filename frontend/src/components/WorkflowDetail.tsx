import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { api, fmtServerUtc, serverAge } from '../api';
import { Badge, Card, Empty, ErrorNote, Loading, SectionTitle } from './ui';
import { DagGraph, statusHex } from './DagGraph';
import { TaskDrawer } from './TaskDrawer';
import { useCommand } from '../commands';
import type { TaskSummary } from '../types';

const TERMINAL_WF = new Set(['done', 'failed', 'cancelled']);
/** Statuses the backend will accept a `replan` for (planner/commands.py). */
const REPLANNABLE = new Set(['failed', 'blocked', 'review', 'running']);
/** Statuses the backend will accept an operator `retry` (recovery) for. */
const RETRYABLE = new Set(['failed', 'blocked']);
/** Statuses that mean "queued, not yet handed to an agent". */
const QUEUED = new Set(['pending', 'ready', 'dispatched']);

/**
 * Task clock line.
 *
 * `started_at` is stamped on dispatched->running and `finished_at` on a terminal
 * transition; both are NULL until they apply. So a queued task shows no start
 * time and a running task shows no finish time — nothing is ever back-computed
 * from `updated_at` or from "now".
 */
function TaskClocks({ t }: { t: TaskSummary }) {
  const started = t.started_at ?? null;
  const finished = t.finished_at ?? null;
  return (
    <div className="mt-0.5 flex flex-wrap gap-x-3 text-[11px] text-slate-400">
      {started ? (
        <span title={fmtServerUtc(started)}>Started {fmtServerUtc(started)}</span>
      ) : QUEUED.has(t.status) ? (
        <span>Queued — not started yet</span>
      ) : (
        <span>No start time recorded</span>
      )}
      {finished ? (
        <span title={fmtServerUtc(finished)}>Finished {fmtServerUtc(finished)}</span>
      ) : (
        <span>No finish time yet</span>
      )}
    </div>
  );
}

export function WorkflowDetailView({
  id,
  onBack,
  onOpenTask,
}: {
  id: string;
  onBack: () => void;
  /** Opens the shared TaskDrawer. When absent, this view renders its own. */
  onOpenTask?: (taskId: string) => void;
}) {
  const { data, error, isLoading } = useQuery({
    queryKey: ['workflow', id],
    queryFn: () => api.workflow(id),
  });
  const { submit, pendingCount } = useCommand();
  const [localTask, setLocalTask] = useState<string | null>(null);

  if (isLoading) return <Loading label="Loading workflow…" />;
  if (error) return <ErrorNote error={error} />;
  if (!data) return null;

  const tasks = [...(data.tasks ?? [])].sort((a, b) => a.sequence_index - b.sequence_index);
  const busy = pendingCount > 0;

  function openTask(taskId: string) {
    if (onOpenTask) onOpenTask(taskId);
    else setLocalTask(taskId);
  }

  const actionBtn =
    'rounded-md border px-3 py-1.5 text-sm font-medium disabled:cursor-not-allowed disabled:opacity-50';

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-3">
        <button
          onClick={onBack}
          className="rounded-md border border-slate-300 px-3 py-1.5 text-sm font-medium text-slate-600 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
        >
          ← Workflows
        </button>
        <Badge status={data.status} />
        <span className="text-xs text-slate-500 dark:text-slate-400">
          {data.source}
          {data.gh_issue_number ? ` · issue #${data.gh_issue_number}` : ''}
          {data.replans ? ` · ${data.replans} replans` : ''}
        </span>
        <div className="ml-auto flex flex-wrap gap-2">
          {REPLANNABLE.has(data.status) && (
            <button
              disabled={busy}
              onClick={() => {
                if (
                  window.confirm(
                    'Replan this workflow?\n\nThe planner re-reads the goal and the ' +
                      'current task results and may add, reorder or drop tasks.',
                  )
                ) {
                  void submit('replan', { target: id, label: `replan ${id.slice(0, 8)}` });
                }
              }}
              className={`${actionBtn} border-sky-300 text-sky-700 hover:bg-sky-50 dark:border-sky-800 dark:text-sky-300 dark:hover:bg-sky-950`}
            >
              Replan
            </button>
          )}
          {!TERMINAL_WF.has(data.status) && (
            <button
              disabled={busy}
              onClick={() => {
                if (
                  window.confirm(
                    'Cancel this ENTIRE workflow?\n\nRunning agent work is aborted ' +
                      '(best-effort stop of the Claudio run), all non-terminal tasks ' +
                      'become cancelled and dispatch stops. This is for extreme ' +
                      'cases and cannot be undone.',
                  )
                ) {
                  void submit('cancel', { target: id, label: `cancel workflow ${id.slice(0, 8)}` });
                }
              }}
              className={`${actionBtn} border-rose-300 text-rose-600 hover:bg-rose-50 dark:border-rose-800 dark:text-rose-400 dark:hover:bg-rose-950`}
            >
              Cancel workflow
            </button>
          )}
        </div>
      </div>

      <Card className="p-4">
        <h1 className="text-lg font-semibold text-slate-800 dark:text-slate-100">{data.goal}</h1>
        <div className="mt-1 break-all font-mono text-xs text-slate-500 dark:text-slate-400">
          workflow id {id}
        </div>
        <dl className="mt-3 grid grid-cols-1 gap-x-6 gap-y-1 text-xs text-slate-500 sm:grid-cols-2 lg:grid-cols-4 dark:text-slate-400">
          <div>
            <dt className="inline text-slate-400">Repository: </dt>
            <dd className="inline font-mono text-slate-700 dark:text-slate-200">
              {data.repository ?? '—'}
            </dd>
          </div>
          <div>
            <dt className="inline text-slate-400">Project: </dt>
            <dd className="inline text-slate-700 dark:text-slate-200">{String(data.project_id)}</dd>
          </div>
          <div>
            <dt className="inline text-slate-400">Created: </dt>
            <dd className="inline text-slate-700 dark:text-slate-200">
              {fmtServerUtc(data.created_at)} ({serverAge(data.created_at)})
            </dd>
          </div>
          <div>
            <dt className="inline text-slate-400">Last updated: </dt>
            <dd className="inline text-slate-700 dark:text-slate-200">
              {fmtServerUtc(data.updated_at)} ({serverAge(data.updated_at)})
            </dd>
          </div>
        </dl>
        {data.finished_at && TERMINAL_WF.has(data.status) ? (
          <p className="mt-1 text-xs text-slate-400">
            Finished {fmtServerUtc(data.finished_at)} — server-derived from the last task finish.
          </p>
        ) : (
          <p className="mt-1 text-xs text-slate-400">
            No finish time: this workflow is not terminal, and <code>updated_at</code> is only a
            last-updated marker.
          </p>
        )}
      </Card>

      <Card>
        <SectionTitle>Task graph</SectionTitle>
        {tasks.length === 0 ? (
          <Empty>No tasks yet.</Empty>
        ) : (
          <div className="p-4">
            <DagGraph tasks={tasks} onSelect={openTask} />
          </div>
        )}
      </Card>

      <Card>
        <SectionTitle right={<span className="text-xs text-slate-400">{tasks.length} tasks</span>}>
          Tasks
        </SectionTitle>
        {tasks.length === 0 ? (
          <Empty>No tasks yet.</Empty>
        ) : (
          <ul className="divide-y divide-slate-100 dark:divide-slate-800/60">
            {tasks.map((t) => (
              <li key={t.task_id}>
                <div className="flex items-start gap-3 px-4 py-2.5">
                  <button
                    onClick={() => openTask(t.task_id)}
                    className="flex min-w-0 flex-1 items-start gap-3 text-left hover:opacity-80"
                    title="Open the task drawer"
                  >
                    <span
                      className="mt-1 h-2.5 w-2.5 shrink-0 rounded-full"
                      style={{ backgroundColor: statusHex(t.status) }}
                    />
                    <span className="w-8 shrink-0 font-mono text-xs text-slate-400">
                      #{t.sequence_index}
                    </span>
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-sm text-slate-700 dark:text-slate-200">
                        {t.title}
                      </span>
                      <span className="mt-0.5 block break-all font-mono text-[11px] text-slate-400">
                        {t.task_id}
                      </span>
                      <TaskClocks t={t} />
                    </span>
                  </button>
                  <div className="flex shrink-0 flex-col items-end gap-1">
                    <Badge status={t.status} />
                    <span className="text-[11px] text-slate-400">
                      {t.depends_on?.length ? `after ${t.depends_on.map((d) => `#${d}`).join(', ')} · ` : ''}
                      attempt {t.attempt}
                      {t.commit_sha ? ` · ${t.commit_sha.slice(0, 7)}` : ''}
                    </span>
                    {RETRYABLE.has(t.status) && (
                      <button
                        disabled={busy}
                        onClick={() => {
                          if (
                            window.confirm(
                              `Recover task #${t.sequence_index}?\n\nThe task is re-opened with a fresh attempt budget and re-queued for an executor.`,
                            )
                          ) {
                            void submit('retry', {
                              target: t.task_id,
                              label: `retry task ${t.task_id.slice(0, 8)}`,
                            });
                          }
                        }}
                        className={`${actionBtn} border-amber-300 px-2 py-1 text-xs text-amber-700 hover:bg-amber-50 dark:border-amber-800 dark:text-amber-400 dark:hover:bg-amber-950`}
                      >
                        Recover
                      </button>
                    )}
                  </div>
                </div>
              </li>
            ))}
          </ul>
        )}
      </Card>

      {localTask ? <TaskDrawer taskId={localTask} onClose={() => setLocalTask(null)} /> : null}
    </div>
  );
}
