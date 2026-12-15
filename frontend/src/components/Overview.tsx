import { useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { api, fmtServerUtc, parseServerTime, serverAge, withinSeconds } from '../api';
import type { Alert, Workflow } from '../types';
import { Badge, Card, Empty, ErrorNote, Loading, SectionTitle } from './ui';
import { InfoPanel } from './InfoPanel';
import { StatusGraphModal } from './StatusGraph';
import { DeploymentServiceHealthPanel } from './DeploymentServiceHealth';

/**
 * Workflow statuses that still occupy the pipeline. Anything else (done,
 * landed, failed, cancelled) is terminal and no longer counts as "active".
 * 'landed' is the strongest terminal state — the work is proven on the base
 * branch and its issue is closed. 'needs_landing' deliberately stays active:
 * the work is green but not yet on main, and the planner keeps a landing
 * follow-up task pending for it.
 */
const TERMINAL_WF = new Set(['done', 'landed', 'failed', 'cancelled']);
/** Task statuses that mean an agent is actually burning cycles right now. */
const RUNNING_TASK = new Set(['running']);

/** Workflows without a resolvable `projects.repo` land under this bucket. */
const UNATTRIBUTED = 'unattributed';

function CountChips({ counts }: { counts: Record<string, number> }) {
  const entries = Object.entries(counts ?? {}).sort((a, b) => b[1] - a[1]);
  if (entries.length === 0) {
    return <div className="text-sm text-slate-400 dark:text-slate-500">none</div>;
  }
  return (
    <div className="flex flex-wrap gap-1.5">
      {entries.map(([status, n]) => (
        <span key={status} className="inline-flex items-center gap-1.5">
          <Badge status={status} />
          <span className="text-sm font-semibold text-slate-700 dark:text-slate-200">{n}</span>
        </span>
      ))}
    </div>
  );
}

function Kpi({
  label,
  value,
  tone,
  hint,
  infoTitle,
  info,
  graphLabel,
  onShowGraph,
}: {
  label: string;
  value: string | number;
  tone: string;
  hint: string;
  infoTitle: string;
  info: string;
  graphLabel?: string;
  onShowGraph?: () => void;
}) {
  return (
    <Card className="p-4">
      <InfoPanel title={infoTitle} description={info} graphLabel={graphLabel} onShowGraph={onShowGraph} />
      <div className="mb-1 text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
        {label}
      </div>
      <div className={`text-3xl font-bold ${tone}`}>{value}</div>
      <div className="mt-1 text-xs text-slate-400">{hint}</div>
    </Card>
  );
}

function rateColor(rate: number): string {
  if (rate >= 0.9) return 'text-emerald-600 dark:text-emerald-400';
  if (rate >= 0.6) return 'text-amber-600 dark:text-amber-400';
  return 'text-rose-600 dark:text-rose-400';
}

/** `owner/repository` bucket key for a workflow row. */
function repoKey(w: Workflow): string {
  const repo = (w.repository ?? '').trim();
  return repo || UNATTRIBUTED;
}

/** Newest activity first: last-updated wins, created breaks the tie. */
function activityMs(w: Workflow): number {
  return Math.max(parseServerTime(w.updated_at) ?? 0, parseServerTime(w.created_at) ?? 0);
}

function WorkflowRow({ w }: { w: Workflow }) {
  const finished = w.finished_at && TERMINAL_WF.has(w.status) ? w.finished_at : null;
  return (
    <li className="flex flex-wrap items-start justify-between gap-x-4 gap-y-1 px-4 py-2.5">
      <div className="min-w-0 flex-1">
        {/* FULL workflow id — never truncated on the overview, it is the
            operator's only handle for grepping logs and issuing commands. */}
        <div className="break-all font-mono text-xs text-slate-800 dark:text-slate-100">
          {w.workflow_id}
        </div>
        <div className="mt-0.5 line-clamp-2 text-sm text-slate-600 dark:text-slate-300">
          {w.goal}
        </div>
        <div className="mt-1 flex flex-wrap gap-x-3 gap-y-0.5 text-xs text-slate-400">
          <span title={fmtServerUtc(w.created_at)}>Created {fmtServerUtc(w.created_at)}</span>
          <span title={fmtServerUtc(w.updated_at)}>Last updated {fmtServerUtc(w.updated_at)}</span>
          {finished ? (
            <span title={fmtServerUtc(finished)}>Finished {fmtServerUtc(finished)}</span>
          ) : (
            <span>No finish time yet</span>
          )}
        </div>
      </div>
      <div className="flex shrink-0 flex-col items-end gap-1">
        <Badge status={w.status} />
        <span className="text-xs text-slate-400">
          {w.source}
          {w.gh_issue_number ? ` · #${w.gh_issue_number}` : ''}
        </span>
      </div>
    </li>
  );
}

export function OverviewView({
  onNavigate,
}: {
  /** Optional in-app navigation to the Outbox view; falls back to a hash link. */
  onNavigate?: (view: string) => void;
} = {}) {
  const [graphOpen, setGraphOpen] = useState(false);
  const { data, error, isLoading } = useQuery({
    queryKey: ['overview'],
    queryFn: api.overview,
    refetchInterval: 30000,
  });
  const { data: workflows } = useQuery({
    queryKey: ['workflows', ''],
    queryFn: () => api.workflows(),
    refetchInterval: 30000,
  });

  const recent = useMemo(() => {
    // Overview panel shows only currently active/running workflows: terminal
    // ones (done, landed, failed, cancelled) are excluded here. The dedicated
    // Workflows tab keeps the full list and its own status filter.
    const all = [...(workflows ?? [])]
      .filter((w) => !TERMINAL_WF.has(w.status))
      .sort((a, b) => activityMs(b) - activityMs(a));
    const groups = new Map<string, Workflow[]>();
    for (const w of all.slice(0, 40)) {
      const key = repoKey(w);
      const bucket = groups.get(key) ?? [];
      bucket.push(w);
      groups.set(key, bucket);
    }
    return [...groups.entries()].sort((a, b) => a[0].localeCompare(b[0]));
  }, [workflows]);

  if (isLoading) return <Loading label="Loading overview…" />;
  if (error) return <ErrorNote error={error} />;
  if (!data) return null;

  const all = workflows ?? [];
  const activeWorkflows = all.filter((w) => !TERMINAL_WF.has(w.status)).length;
  const runningTasks = Object.entries(data.tasks ?? {})
    .filter(([status]) => RUNNING_TASK.has(status))
    .reduce((sum, [, n]) => sum + n, 0);
  const rate =
    data.success_rate > 1 ? data.success_rate : Math.round(data.success_rate * 1000) / 10;
  const openAlerts = (data.alerts ?? []).filter((a) => a.status === 'open');
  const outboxEntries = Object.entries(data.outbox ?? {}).sort((a, b) => b[1] - a[1]);
  const outboxTotal = outboxEntries.reduce((sum, [, n]) => sum + n, 0);
  const outboxPending = outboxEntries
    .filter(([status]) => status !== 'sent' && status !== 'dead')
    .reduce((sum, [, n]) => sum + n, 0);
  const outboxDead = data.outbox?.['dead'] ?? 0;

  const outboxLink = (
    <a
      href="#activity"
      onClick={(e) => {
        if (onNavigate) {
          e.preventDefault();
          onNavigate('activity');
        }
      }}
      className="text-xs font-medium text-sky-700 hover:underline dark:text-sky-300"
    >
      Open the Outbox view →
    </a>
  );

  return (
    <div className="space-y-4">
      {graphOpen && <StatusGraphModal onClose={() => setGraphOpen(false)} />}
      {data.paused && (
        <div className="flex items-center gap-2 rounded-lg border border-amber-300 bg-amber-50 px-4 py-3 text-sm text-amber-900 dark:border-amber-800 dark:bg-amber-950 dark:text-amber-200">
          <span className="font-semibold">Orchestrator is paused.</span>
          {data.paused_by ? <span>Paused by {data.paused_by}.</span> : null}
          <span>Use Resume in the header to continue.</span>
        </div>
      )}

      {/* ----------------------------------------------------------- KPIs */}
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <Kpi
          label="Active workflows"
          value={activeWorkflows}
          tone="text-sky-600 dark:text-sky-400"
          hint={`of ${all.length} total · excludes done / landed / failed / cancelled`}
          infoTitle="Active runs"
          info="Workflows still occupying the pipeline — intake, planning, running, review, needs_landing, blocked or paused. Terminal runs (done, landed, failed, cancelled) are excluded."
          graphLabel="Status graph"
          onShowGraph={() => setGraphOpen(true)}
        />
        <Kpi
          label="Running tasks"
          value={runningTasks}
          tone="text-indigo-600 dark:text-indigo-400"
          hint="tasks with status running right now"
          infoTitle="Running tasks"
          info="Tasks an executor is actively working on right now (status = running)."
        />
        <Kpi
          label="Gated success rate"
          value={Number.isFinite(rate) ? `${rate}%` : '—'}
          tone={rateColor(data.success_rate)}
          hint="finished tasks only · counted after the evidence gate"
          infoTitle="Gated success rate"
          info="Share of finished tasks that passed the evidence gate. Counted only after verification, not on self-reported success."
        />
        <Kpi
          label="Open alerts"
          value={openAlerts.length}
          tone={
            openAlerts.length > 0
              ? 'text-amber-600 dark:text-amber-400'
              : 'text-emerald-600 dark:text-emerald-400'
          }
          hint={`${(data.alerts ?? []).length} alerts returned by the probe loop`}
          infoTitle="Open alerts"
          info="Unacknowledged alerts raised by the probe loop. Acknowledge them from the Activity screen."
        />
      </div>

      {/* ------------------------------------------ deployment service health */}
      <DeploymentServiceHealthPanel />

      {/* ------------------------------------------------- recent workflows */}
      <Card>
        <InfoPanel
          title="Active runs"
          description="Currently non-terminal workflows grouped by owner/repository, newest activity first. Select a row to open the run."
        />
        <SectionTitle
          right={
            <span className="text-xs text-slate-400">
              active only · grouped by owner/repository · newest activity first
            </span>
          }
        >
          Active workflows
        </SectionTitle>
        {recent.length === 0 ? (
          <Empty>No active workflows.</Empty>
        ) : (
          <div className="divide-y divide-slate-200 dark:divide-slate-800">
            {recent.map(([repo, items]) => (
              <section key={repo}>
                <div className="flex items-center gap-2 bg-slate-50 px-4 py-2 dark:bg-slate-900/60">
                  <span className="font-mono text-xs font-semibold text-slate-700 dark:text-slate-200">
                    {repo}
                  </span>
                  <span className="text-xs text-slate-400">{items.length}</span>
                </div>
                <ul className="divide-y divide-slate-100 dark:divide-slate-800/60">
                  {items.map((w) => (
                    <WorkflowRow key={w.workflow_id} w={w} />
                  ))}
                </ul>
              </section>
            ))}
          </div>
        )}
      </Card>

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        {/* ----------------------------------------------------- executors */}
        <Card>
          <InfoPanel
            title="Executors"
            description="Registered executors and their last heartbeat. A heartbeat under 60s means the executor is live and can receive tasks."
          />
          <SectionTitle
            right={
              <span className="text-xs text-slate-400">heartbeat &lt; 60s = live</span>
            }
          >
            Executors ({(data.executors ?? []).length})
          </SectionTitle>
          {(data.executors ?? []).length === 0 ? (
            <Empty>No executors registered.</Empty>
          ) : (
            <table className="w-full text-left text-sm">
              <thead>
                <tr className="border-b border-slate-200 text-xs uppercase tracking-wide text-slate-400 dark:border-slate-800">
                  <th className="px-4 py-2 font-medium">Executor id</th>
                  <th className="px-4 py-2 font-medium">Agent label</th>
                  <th className="px-4 py-2 font-medium">Version</th>
                  <th className="px-4 py-2 font-medium">Capacity</th>
                  <th className="px-4 py-2 font-medium">Last seen</th>
                </tr>
              </thead>
              <tbody>
                {(data.executors ?? []).map((ex) => (
                  <tr
                    key={ex.executor_id}
                    className="border-b border-slate-100 last:border-0 dark:border-slate-800/60"
                  >
                    <td className="break-all px-4 py-2 font-mono text-xs text-slate-800 dark:text-slate-100">
                      {ex.executor_id}
                    </td>
                    <td className="px-4 py-2 text-slate-700 dark:text-slate-200">
                      {ex.agent_label ?? '—'}
                    </td>
                    <td className="px-4 py-2">{ex.version ?? '—'}</td>
                    <td className="px-4 py-2">{ex.capacity ?? '—'}</td>
                    <td className="px-4 py-2 text-slate-500 dark:text-slate-400">
                      <span className={withinSeconds(ex.last_seen, 60) ? 'text-emerald-600 dark:text-emerald-400' : ''}>
                        {serverAge(ex.last_seen)}
                      </span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </Card>

        {/* -------------------------------------------------------- alerts */}
        <Card>
          <InfoPanel
            title="Latest alerts"
            description="Most recent probe alerts with severity and status. Open the Activity screen to acknowledge or filter them."
          />
          <SectionTitle
            right={
              <span className="text-xs text-slate-400">
                {openAlerts.length} open / {(data.alerts ?? []).length} total
              </span>
            }
          >
            Latest alerts
          </SectionTitle>
          {(data.alerts ?? []).length === 0 ? (
            <Empty>No alerts. All quiet.</Empty>
          ) : (
            <ul className="divide-y divide-slate-100 dark:divide-slate-800/60">
              {(data.alerts as Alert[])
                .slice()
                .sort((a, b) => (parseServerTime(b.created_at) ?? 0) - (parseServerTime(a.created_at) ?? 0))
                .slice(0, 20)
                .map((a) => (
                  <li key={String(a.alert_id)} className="flex items-start gap-3 px-4 py-2.5">
                    <Badge status={a.severity} />
                    <div className="min-w-0 flex-1">
                      <div className="break-words text-sm text-slate-700 dark:text-slate-200">
                        {a.message}
                      </div>
                      <div className="text-xs text-slate-400">
                        {a.probe ? `${a.probe} · ` : ''}
                        {a.status} · created {fmtServerUtc(a.created_at)} ·{' '}
                        {serverAge(a.created_at)}
                      </div>
                    </div>
                  </li>
                ))}
            </ul>
          )}
        </Card>
      </div>

      {/* --------------------------------------------------------- outbox */}
      <Card>
        <InfoPanel
          title="Outbox"
          description="Outbound messages queued for delivery to GitHub and other integrations, with delivery-status counts."
        />
        <SectionTitle right={outboxLink}>Outbox</SectionTitle>
        <div className="flex flex-wrap items-center gap-x-6 gap-y-2 px-4 py-3">
          <div>
            <span className="text-2xl font-bold text-slate-800 dark:text-slate-100">
              {outboxTotal}
            </span>
            <span className="ml-2 text-xs text-slate-400">
              messages queued / delivered · {outboxPending} awaiting delivery
              {outboxDead > 0 ? ` · ${outboxDead} dead` : ''}
            </span>
          </div>
          <CountChips counts={data.outbox ?? {}} />
        </div>
      </Card>
    </div>
  );
}
