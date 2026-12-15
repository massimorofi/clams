import { useEffect, useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { api, fmtServerUtc, serverAge } from '../api';
import { Badge, Card, Empty, ErrorNote, Loading, SectionTitle, shortId } from './ui';
import { InfoPanel } from './InfoPanel';
import { DagGraph, statusHex } from './DagGraph';
import { TaskDrawer } from './TaskDrawer';
import { useCommand } from '../commands';
import type { RecoveryPreview, TaskSummary, WorkflowDetail } from '../types';

/** 'landed' is terminal (work proven on the base branch); 'needs_landing' is
 * not — a landing follow-up is still pending for it. */
const TERMINAL_WF = new Set(['done', 'landed', 'failed', 'cancelled']);
/** Statuses the backend will accept a `replan` for (planner/commands.py). */
const REPLANNABLE = new Set(['failed', 'blocked', 'review', 'running']);
/** Statuses the backend will accept an operator `retry` (recovery) for. */
const RETRYABLE = new Set(['failed', 'blocked']);
/**
 * Statuses the backend will accept an `integrate` for (planner/commands.py
 * `_integrate`): gate-green work whose merge onto main must be (re)proven.
 */
const INTEGRATABLE = new Set(['needs_landing', 'done']);
/** Statuses that mean "queued, not yet handed to an agent". */
const QUEUED = new Set(['pending', 'ready', 'dispatched']);
/**
 * The replan message handed to the Planner with a `replan` command. On a
 * blocked workflow the Planner's own 'how to move forward' suggestion is sent
 * alongside it in the payload (`planner_suggestion`), so the replanning
 * conversation continues from the advice the operator just saw.
 */
const REPLAN_MESSAGE =
  'Operator requested a replan: re-read the goal and the current task ' +
  'results and propose the next plan.';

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

/** Task statuses that still represent work — recovery re-plans exactly these. */
const TAIL_STATUSES = new Set([
  'pending',
  'ready',
  'dispatched',
  'running',
  'waiting_input',
  'failed',
  'blocked',
]);

function num(value: number | null | undefined, fallback: number): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : fallback;
}

function isPublished(t: TaskSummary): boolean {
  return t.gh_issue_number !== null && t.gh_issue_number !== undefined;
}

/**
 * What a `recover` command would sweep, taken from the server preview when the
 * API sends one and otherwise derived from the task list, so the dialog still
 * renders against older payloads (every preview field is optional).
 */
function buildPreview(data: WorkflowDetail, tasks: TaskSummary[]): RecoveryPreview {
  const preview = data.recovery ?? {};
  const published = tasks.filter(isPublished);
  const tail = tasks.filter((t) => TAIL_STATUSES.has(t.status));
  return {
    orphan_count: num(
      preview.orphan_count ?? data.orphan_subissue_count,
      published.filter((t) => t.status === 'cancelled').length,
    ),
    stale_success_count: num(
      preview.stale_success_count ?? data.stale_success_subissue_count,
      published.filter((t) => t.status === 'success').length,
    ),
    preserved_success_count: num(
      preview.preserved_success_count,
      tasks.filter((t) => t.status === 'success').length,
    ),
    replanned_count: num(
      preview.replanned_count ?? data.replannable_task_count,
      tail.length,
    ),
    noop: preview.noop ?? null,
  };
}

function Line({ label, value }: { label: string; value: number }) {
  return (
    <div className="flex items-baseline justify-between gap-3 py-0.5">
      <span className="text-sm text-slate-600 dark:text-slate-300">{label}</span>
      <span className="shrink-0 font-mono text-sm text-slate-800 dark:text-slate-100">
        {value}
      </span>
    </div>
  );
}

/**
 * In-app confirmation for Replan/Cancel. window.confirm can be silently
 * suppressed by the browser ("prevent this page from creating additional
 * dialogs"), turning the click into a no-op with zero feedback while the
 * operator believes the command was sent — three replans on 2026-12-06 never
 * reached the API this way. An overlay always renders.
 */
export function ActionConfirmDialog({
  title,
  body,
  confirmLabel,
  danger,
  onConfirm,
  onClose,
}: {
  title: string;
  body: string;
  confirmLabel: string;
  danger?: boolean;
  onConfirm: () => void;
  onClose: () => void;
}) {
  // Escape must dismiss: window.confirm cancelled on Esc, and the codebase's
  // own overlays (Activity/Sidebar drawers) all handle it. Without this the
  // only exit is finding the ✕.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose]);
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
      <div
        className="absolute inset-0 bg-black/40"
        onClick={onClose}
        aria-hidden="true"
      />
      <div
        role="dialog"
        aria-modal="true"
        aria-label={title}
        className="relative w-full max-w-md rounded-xl border border-slate-200 bg-white p-5 shadow-2xl dark:border-slate-800 dark:bg-slate-900"
      >
        <div className="mb-3 flex items-start justify-between gap-3">
          <h2 className="text-base font-semibold text-slate-800 dark:text-slate-100">
            {title}
          </h2>
          <button
            onClick={onClose}
            aria-label="Close"
            className="rounded-md px-2 py-1 text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-800"
          >
            ✕
          </button>
        </div>
        <p className="mb-4 whitespace-pre-line text-sm text-slate-600 dark:text-slate-300">
          {body}
        </p>
        <div className="flex justify-end gap-2">
          <button
            onClick={onClose}
            autoFocus={danger}
            className="rounded-md border border-slate-300 px-3 py-1.5 text-sm font-medium text-slate-600 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
          >
            Dismiss
          </button>
          <button
            onClick={onConfirm}
            autoFocus={!danger}
            className={`rounded-md px-3 py-1.5 text-sm font-medium text-white ${
              danger
                ? 'bg-rose-600 hover:bg-rose-700'
                : 'bg-sky-600 hover:bg-sky-700'
            }`}
          >
            {confirmLabel}
          </button>
        </div>
      </div>
    </div>
  );
}

/**
 * Confirm dialog for the `recover` command (same overlay pattern as AdhocModal).
 * It spells out the two sub-issue sweeps and the plan tail that gets re-planned
 * before anything is queued.
 */
function RecoveryConfirmDialog({
  workflowId,
  goal,
  tasks,
  preview,
  onClose,
  onSubmitted,
}: {
  workflowId: string;
  goal: string;
  tasks: TaskSummary[];
  preview: RecoveryPreview;
  onClose: () => void;
  onSubmitted: () => void;
}) {
  const { submit } = useCommand();
  const [sending, setSending] = useState(false);

  const tail = tasks.filter((t) => TAIL_STATUSES.has(t.status));
  const stalled = tail.filter((t) => t.status === 'failed' || t.status === 'blocked');
  const orphans = num(preview.orphan_count, 0);
  const staleSuccess = num(preview.stale_success_count, 0);
  const preserved = num(preview.preserved_success_count, 0);

  async function confirm() {
    if (sending) return;
    setSending(true);
    try {
      await submit('recover', {
        target: workflowId,
        label: `recover workflow ${shortId(workflowId, 8)}`,
      });
      onSubmitted();
    } finally {
      setSending(false);
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
      <div
        className="absolute inset-0 bg-black/40"
        onClick={sending ? undefined : onClose}
        aria-hidden="true"
      />
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Confirm workflow retry"
        className="relative w-full max-w-lg rounded-xl border border-slate-200 bg-white p-5 shadow-2xl dark:border-slate-800 dark:bg-slate-900"
      >
        <div className="mb-4 flex items-start justify-between gap-3">
          <div>
            <h2 className="text-base font-semibold text-slate-800 dark:text-slate-100">
              Retry this workflow?
            </h2>
            <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
              Queues a <span className="font-mono">recover</span> command on{' '}
              {shortId(workflowId, 12)}. Nothing is deleted.
            </p>
          </div>
          <button
            onClick={onClose}
            aria-label="Close"
            className="rounded-md px-2 py-1 text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-800"
          >
            ✕
          </button>
        </div>

        <p className="mb-3 line-clamp-2 text-sm text-slate-700 dark:text-slate-200">{goal}</p>

        <div className="space-y-3">
          <div className="rounded-lg border border-slate-200 p-3 dark:border-slate-800">
            <h3 className="mb-1 text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
              Open sub-issues to close
            </h3>
            <Line label="Orphans — no live task owns them (superseded)" value={orphans} />
            <Line label="Stale successes — task already succeeded" value={staleSuccess} />
            <p className="mt-2 text-xs text-slate-500 dark:text-slate-400">
              Closes are queued on the outbox, so GitHub is still only touched by the relay.
            </p>
          </div>

          <div className="rounded-lg border border-slate-200 p-3 dark:border-slate-800">
            <h3 className="mb-1 text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
              Failed / blocked tail to re-plan
            </h3>
            {stalled.length === 0 ? (
              <p className="text-sm text-slate-500 dark:text-slate-400">
                No failed or blocked tasks — the plan tail is rebuilt from the tasks that still
                represent work ({tail.length}).
              </p>
            ) : (
              <ul className="max-h-40 space-y-1 overflow-auto">
                {stalled.map((t) => (
                  <li key={t.task_id} className="flex items-center gap-2 text-sm">
                    <span
                      className="h-2 w-2 shrink-0 rounded-full"
                      style={{ backgroundColor: statusHex(t.status) }}
                    />
                    <span className="w-8 shrink-0 font-mono text-xs text-slate-400">
                      #{t.sequence_index}
                    </span>
                    <span className="min-w-0 flex-1 truncate text-slate-700 dark:text-slate-200">
                      {t.title}
                    </span>
                    <Badge status={t.status} />
                  </li>
                ))}
              </ul>
            )}
            <p className="mt-2 text-xs text-slate-500 dark:text-slate-400">
              {preserved} succeeded task(s) are preserved; the workflow moves planning → running.
            </p>
          </div>
        </div>

        <div className="mt-5 flex justify-end gap-2">
          <button
            type="button"
            onClick={onClose}
            disabled={sending}
            className="rounded-md border border-slate-300 px-3 py-1.5 text-sm text-slate-600 hover:bg-slate-100 disabled:opacity-50 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
          >
            Cancel
          </button>
          <button
            type="button"
            onClick={() => void confirm()}
            disabled={sending}
            className="rounded-md bg-emerald-600 px-4 py-1.5 text-sm font-medium text-white hover:bg-emerald-700 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {sending ? 'Queuing…' : 'Confirm retry'}
          </button>
        </div>
      </div>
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
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [confirmAction, setConfirmAction] = useState<null | 'replan' | 'cancel' | 'integrate'>(null);
  const [retryTask, setRetryTask] = useState<TaskSummary | null>(null);
  const [recoverQueued, setRecoverQueued] = useState(false);
  const sawPending = useRef(false);

  // The command provider polls queued commands and invalidates the cache once
  // one settles (applied/rejected), so the refreshed `data.status` below is what
  // shows the planning -> running transition. The banner stays up while the
  // recover command is in flight: it clears once we have seen the command go
  // pending and then settle, so a fast settle cannot flicker it away early.
  useEffect(() => {
    if (!recoverQueued) return;
    if (pendingCount > 0) {
      sawPending.current = true;
      return;
    }
    if (sawPending.current) {
      sawPending.current = false;
      setRecoverQueued(false);
    }
  }, [pendingCount, recoverQueued]);

  // Safety net: if the command never showed up in the pending queue (e.g. the
  // POST failed), do not leave the "queued" banner stuck up.
  useEffect(() => {
    if (!recoverQueued) return;
    const t = window.setTimeout(() => setRecoverQueued(false), 30000);
    return () => window.clearTimeout(t);
  }, [recoverQueued]);

  const [localTask, setLocalTask] = useState<string | null>(null);

  if (isLoading) return <Loading label="Loading workflow…" />;
  if (error) return <ErrorNote error={error} />;
  if (!data) return null;

  const tasks = [...(data.tasks ?? [])].sort((a, b) => a.sequence_index - b.sequence_index);
  const recoverable = data.status === 'blocked' || data.status === 'failed';
  const preview = buildPreview(data, tasks);
  const busy = pendingCount > 0;
  // The goal doubles as the workflow's name and description: the first
  // non-empty line names the run, the full text describes it.
  const workflowName =
    data.goal.split(/\r?\n/).map((l) => l.trim()).filter(Boolean)[0] || data.goal;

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
        <div className="ml-auto flex flex-wrap items-center gap-2">
          {REPLANNABLE.has(data.status) && (
            <button
              disabled={busy}
              onClick={() => setConfirmAction('replan')}
              className={`${actionBtn} border-sky-300 text-sky-700 hover:bg-sky-50 dark:border-sky-800 dark:text-sky-300 dark:hover:bg-sky-950`}
            >
              Replan
            </button>
          )}
          {INTEGRATABLE.has(data.status) && (
            <button
              disabled={busy}
              onClick={() => setConfirmAction('integrate')}
              title="Re-queue the merge of this workflow's branch onto main"
              className={`${actionBtn} border-emerald-300 text-emerald-700 hover:bg-emerald-50 dark:border-emerald-800 dark:text-emerald-400 dark:hover:bg-emerald-950`}
            >
              Integrate
            </button>
          )}
          {recoverable && (
            <button
              disabled={pendingCount > 0}
              onClick={() => setConfirmOpen(true)}
              title="Sweep orphan sub-issues and re-plan the failed tail"
              className="rounded-md border border-emerald-300 px-3 py-1.5 text-sm font-medium text-emerald-700 hover:bg-emerald-50 disabled:opacity-50 dark:border-emerald-800 dark:text-emerald-400 dark:hover:bg-emerald-950"
            >
              Retry workflow
            </button>
          )}
          {!TERMINAL_WF.has(data.status) && (
            <button
              disabled={busy}
              onClick={() => setConfirmAction('cancel')}
              className={`${actionBtn} border-rose-300 text-rose-600 hover:bg-rose-50 dark:border-rose-800 dark:text-rose-400 dark:hover:bg-rose-950`}
            >
              Cancel workflow
            </button>
          )}
        </div>
      </div>

      {recoverQueued && (
        <div className="rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-sm text-amber-800 dark:border-amber-800 dark:bg-amber-950 dark:text-amber-200">
          Recovery command queued (pending) — waiting for the planner to apply it.
        </div>
      )}
      {!recoverQueued && data.status === 'planning' && (
        <div className="rounded-md border border-sky-300 bg-sky-50 px-3 py-2 text-sm text-sky-800 dark:border-sky-800 dark:bg-sky-950 dark:text-sky-200">
          The workflow is back with the planner (status <span className="font-mono">planning</span>)
          and moves to <span className="font-mono">running</span> on its own — no action needed here.
        </div>
      )}
      {(data.status === 'failed' || data.status === 'blocked') && data.failure_reason && (
        <div className="rounded-md border border-rose-300 bg-rose-50 px-4 py-3 text-sm dark:border-rose-800 dark:bg-rose-950">
          <div className="flex flex-wrap items-baseline gap-2">
            <span className="font-semibold text-rose-800 dark:text-rose-200">
              {data.status === 'blocked' ? 'Why this workflow is blocked' : 'Why this issue was not fixed'}
            </span>
            <span className="rounded bg-rose-100 px-1.5 py-0.5 font-mono text-xs text-rose-700 dark:bg-rose-900 dark:text-rose-300">
              {data.failure_reason.code}
            </span>
          </div>
          {data.failure_message && (
            <p className="mt-1 text-rose-800 dark:text-rose-200">{data.failure_message}</p>
          )}
          {(data.failure_reason.missing?.length ?? 0) > 0 && (
            <div className="mt-2">
              <span className="text-xs font-semibold uppercase tracking-wide text-rose-700 dark:text-rose-300">
                Still missing
              </span>
              <ul className="mt-1 space-y-0.5">
                {data.failure_reason.missing!.map((k) => (
                  <li key={k} className="font-mono text-xs text-rose-800 dark:text-rose-200">
                    {k}
                  </li>
                ))}
              </ul>
            </div>
          )}
          {(data.failure_reason.rejected?.length ?? 0) > 0 && (
            <div className="mt-2">
              <span className="text-xs font-semibold uppercase tracking-wide text-rose-700 dark:text-rose-300">
                Rejected evidence
              </span>
              <ul className="mt-1 space-y-1">
                {data.failure_reason.rejected!.map((r, i) => (
                  <li key={i} className="text-xs text-rose-800 dark:text-rose-200">
                    <span className="font-mono">{r.kind}</span> <span className="font-mono">"{r.reference}"</span>
                    {' — '}
                    {r.reason}
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      )}

      <Card className="workflow-info p-4">
        <InfoPanel
          title="Workflow"
          description="Goal, identity and timestamps for this run. Use the header buttons to replan, retry or cancel."
        />
        <div className="workflow-info-field">
          <span className="workflow-info-label">Name</span>
          <h1 className="workflow-info-name">{workflowName}</h1>
        </div>
        <div className="workflow-info-field">
          <span className="workflow-info-label">Status</span>
          <div className="workflow-info-status">
            <Badge status={data.status} />
            <span className="workflow-info-meta">
              {data.source}
              {data.gh_issue_number ? ` · issue #${data.gh_issue_number}` : ''}
              {data.replans ? ` · ${data.replans} replans` : ''}
              {` · workflow id ${id}`}
            </span>
          </div>
          {data.status === 'blocked' && (
            <div
              className="mt-2 rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-sm dark:border-amber-800 dark:bg-amber-950"
              data-testid="block-reason"
            >
              <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
                <span className="font-semibold text-amber-800 dark:text-amber-200">
                  Blocked at step
                </span>
                <span className="rounded bg-amber-100 px-1.5 py-0.5 font-mono text-xs text-amber-700 dark:bg-amber-900 dark:text-amber-300">
                  {data.block_reason?.step_id || '—'}
                </span>
              </div>
              {data.block_reason?.cause && (
                <p className="mt-1 text-amber-800 dark:text-amber-200">
                  <span className="font-semibold">Cause:</span>{' '}
                  {data.block_reason.cause}
                </p>
              )}
              {data.planner_suggestion && (
                <div className="mt-2 border-t border-amber-200 pt-2 dark:border-amber-900">
                  <span className="font-semibold text-amber-700 dark:text-amber-300">
                    Planner suggestion
                  </span>
                  <p className="mt-1 whitespace-pre-line text-amber-800 dark:text-amber-200">
                    {data.planner_suggestion}
                  </p>
                </div>
              )}
            </div>
          )}
        </div>
        <div className="workflow-info-field">
          <span className="workflow-info-label">Description</span>
          <p className="workflow-info-description">{data.goal}</p>
        </div>
        <dl className="workflow-info-grid grid grid-cols-1 gap-x-6 gap-y-1 text-xs text-slate-500 sm:grid-cols-2 lg:grid-cols-4 dark:text-slate-400">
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
        <InfoPanel
          title="Task graph"
          description="The plan as a directed graph of tasks and their dependencies. Select a node to open the task drawer."
        />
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
        <InfoPanel
          title="Tasks"
          description="Every task in sequence order with status, dependencies and attempt count. Select a row to open the task drawer; recoverable tasks can be retried here."
        />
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
                        onClick={() => setRetryTask(t)}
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

      {confirmOpen && (
        <RecoveryConfirmDialog
          workflowId={id}
          goal={data.goal}
          tasks={tasks}
          preview={preview}
          onClose={() => setConfirmOpen(false)}
          onSubmitted={() => {
            setConfirmOpen(false);
            setRecoverQueued(true);
          }}
        />
      )}
      {confirmAction === 'replan' && (
        <ActionConfirmDialog
          title="Replan this workflow?"
          body={
            'The planner re-reads the goal and the current task results and ' +
            'may add, reorder or drop tasks.'
          }
          confirmLabel="Replan"
          onConfirm={() => {
            setConfirmAction(null);
            void submit('replan', {
              target: id,
              // The Planner suggestion recorded at the block travels with the
              // replan message; null when the workflow carries none.
              payload: {
                message: REPLAN_MESSAGE,
                planner_suggestion: data.planner_suggestion ?? null,
              },
              label: `replan ${id.slice(0, 8)}`,
            });
          }}
          onClose={() => setConfirmAction(null)}
        />
      )}
      {confirmAction === 'integrate' && (
        <ActionConfirmDialog
          title="Integrate this workflow?"
          body={
            'Re-queues the merge of the workflow branch onto main. The ' +
            'executor reports the result and the workflow moves to landed; ' +
            'if the branch is already on main this completes as already-landed.'
          }
          confirmLabel="Integrate"
          onConfirm={() => {
            setConfirmAction(null);
            void submit('integrate', { target: id, label: `integrate ${id.slice(0, 8)}` });
          }}
          onClose={() => setConfirmAction(null)}
        />
      )}
      {confirmAction === 'cancel' && (
        <ActionConfirmDialog
          title="Cancel this ENTIRE workflow?"
          body={
            'Running agent work is aborted (best-effort stop of the Claudio ' +
            'run), all non-terminal tasks become cancelled and dispatch stops. ' +
            'This is for extreme cases and cannot be undone.'
          }
          confirmLabel="Cancel workflow"
          danger
          onConfirm={() => {
            setConfirmAction(null);
            void submit('cancel', { target: id, label: `cancel workflow ${id.slice(0, 8)}` });
          }}
          onClose={() => setConfirmAction(null)}
        />
      )}
      {retryTask && (
        <ActionConfirmDialog
          title={`Recover task #${retryTask.sequence_index}?`}
          body={
            'The task is re-opened with a fresh attempt budget and re-queued ' +
            'for an executor.'
          }
          confirmLabel="Recover task"
          onConfirm={() => {
            const t = retryTask;
            setRetryTask(null);
            void submit('retry', { target: t.task_id, label: `retry task ${t.task_id.slice(0, 8)}` });
          }}
          onClose={() => setRetryTask(null)}
        />
      )}
      {localTask ? <TaskDrawer taskId={localTask} onClose={() => setLocalTask(null)} /> : null}
    </div>
  );
}
