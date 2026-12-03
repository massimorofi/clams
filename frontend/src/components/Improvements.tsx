import { useMemo, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { api } from '../api';
import type {
  ImprovementAction,
  ImprovementDecision,
  ImprovementItem,
  ImprovementLearning,
  ImprovementProject,
  ImprovementProposal,
} from '../types';
import { Badge, Card, Empty, ErrorNote, Loading, shortId, timeAgo } from './ui';
import { InfoPanel } from './InfoPanel';

/** Proposal target -> the human name the section shows. */
const TARGET_LABEL: Record<string, string> = { clams: 'Clams', claudio: 'Claudio' };

/** The projects a learning action can target, spelled as the API expects. */
const PROJECTS: ImprovementProject[] = ['Claudio', 'Clams'];

function targetLabel(target: string | undefined): string {
  if (!target) return '—';
  return TARGET_LABEL[target.toLowerCase()] ?? target;
}

/** enhancement / bugfix -> a badge-ish class (Bugfix reads as a defect). */
function kindClass(kind: string | undefined): string {
  return String(kind ?? '')
    .toLowerCase()
    .includes('bug')
    ? 'border-rose-300 bg-rose-50 text-rose-700 dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-300'
    : 'border-sky-300 bg-sky-50 text-sky-700 dark:border-sky-800 dark:bg-sky-950/40 dark:text-sky-300';
}

/**
 * The listing merges two item shapes: queued proposals (``title``/``kind``)
 * and synced Claudio learnings (``text``/``source``). Discriminate on the
 * learning's ``text`` field — never assume proposal fields exist on every
 * item: reading ``kind.toLowerCase()`` on a learning crashed the render and
 * blanked the whole page.
 */
function isLearning(item: ImprovementItem): item is ImprovementLearning {
  return (
    typeof (item as ImprovementLearning).text === 'string' &&
    (item as ImprovementProposal).title === undefined
  );
}

function isProposal(item: ImprovementItem): item is ImprovementProposal {
  return !isLearning(item);
}

function ProposalRow({
  proposal,
  checked,
  onToggle,
  onOpenWorkflow,
}: {
  proposal: ImprovementProposal;
  checked: boolean;
  onToggle: (id: number, next: boolean) => void;
  onOpenWorkflow?: (workflowId: string) => void;
}) {
  const id = Number(proposal.id);
  const workflowId = proposal.workflow_id ?? '';

  return (
    <Card className="p-4">
      <InfoPanel
        title="Proposal"
        description="One self-improvement proposal. Select it and use Accept or Refuse in the header: accepting files a GitHub backlog issue, refusing deletes it."
      />
      <label className="flex cursor-pointer items-start gap-3 pr-8">
        <input
          type="checkbox"
          className="mt-1 h-4 w-4 shrink-0 accent-emerald-600"
          checked={checked}
          onChange={(e) => onToggle(id, e.target.checked)}
          aria-label={`Select proposal ${id}: ${proposal.title}`}
        />
        <span className="min-w-0 flex-1">
          <span className="flex flex-wrap items-center gap-2">
            <span className="text-sm font-semibold text-slate-800 dark:text-slate-100">
              {proposal.title}
            </span>
            <span
              className={`rounded-full border px-2 py-0.5 text-xs font-medium ${kindClass(
                proposal.kind,
              )}`}
            >
              {proposal.kind || 'unknown'}
            </span>
            <Badge status={proposal.status} />
          </span>

          <span className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-slate-500 dark:text-slate-400">
            <span>
              target{' '}
              <strong className="text-slate-700 dark:text-slate-200">{targetLabel(proposal.target)}</strong>
            </span>
            <span>
              source{' '}
              <span className="font-mono">{proposal.source || '—'}</span>
            </span>
            {workflowId ? (
              onOpenWorkflow ? (
                <button
                  onClick={(e) => {
                    e.preventDefault();
                    onOpenWorkflow(workflowId);
                  }}
                  className="font-mono text-sky-700 hover:underline dark:text-sky-300"
                >
                  workflow {shortId(workflowId, 10)}
                </button>
              ) : (
                <span className="font-mono">workflow {shortId(workflowId, 10)}</span>
              )
            ) : null}
            <span>proposed {timeAgo(proposal.created_at)}</span>
          </span>

          {proposal.detail ? (
            <span className="mt-2 block whitespace-pre-wrap text-sm text-slate-600 dark:text-slate-300">
              {proposal.detail}
            </span>
          ) : null}
        </span>
      </label>
    </Card>
  );
}

/**
 * One synced Claudio learning with its two actions: create a skill or create
 * an issue in the selected project. The server only flips the learning to
 * done once the artifact exists, so a success removes the row from the
 * pending listing (we invalidate the query); a failure keeps it pending and
 * shows the error inline.
 */
function LearningRow({
  learning,
}: {
  learning: ImprovementLearning;
}) {
  const qc = useQueryClient();
  const [project, setProject] = useState<ImprovementProject>('Claudio');
  const [busy, setBusy] = useState<ImprovementAction | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [done, setDone] = useState(false);

  const id = Number(learning.id);

  async function act(action: ImprovementAction) {
    if (busy) return;
    setBusy(action);
    setError(null);
    try {
      await api.improvementAction(id, action, project);
      setDone(true);
      await qc.invalidateQueries({ queryKey: ['improvements'] });
    } catch (e) {
      setError(e);
    } finally {
      setBusy(null);
    }
  }

  const btn =
    'rounded-md px-3 py-1.5 text-sm font-medium text-white disabled:cursor-not-allowed disabled:opacity-50';

  return (
    <Card className="p-4">
      <InfoPanel
        title="Claudio learning"
        description="A learning recorded by the Claudio Executor or Planner. Create a skill from it, or file it as an issue in the target project; the learning is marked done only once the artifact exists."
      />
      <div className="flex flex-wrap items-start justify-between gap-3 pr-8">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="rounded-full border border-slate-300 bg-slate-100 px-2 py-0.5 text-xs font-medium text-slate-700 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-200">
              {learning.source || 'claudio'}
            </span>
            {done ? <Badge status="done" /> : <Badge status={learning.status || 'pending'} />}
            <span className="text-xs text-slate-500 dark:text-slate-400">
              learned {timeAgo(learning.created_at)}
            </span>
          </div>
          <p className="mt-2 whitespace-pre-wrap text-sm text-slate-700 dark:text-slate-200">
            {learning.text}
          </p>
        </div>

        {!done && (
          <div className="flex shrink-0 flex-wrap items-center gap-2">
            <label className="flex items-center gap-1.5 text-xs text-slate-500 dark:text-slate-400">
              project{' '}
              <select
                value={project}
                onChange={(e) => setProject(e.target.value as ImprovementProject)}
                className="rounded-md border border-slate-300 bg-white px-2 py-1 text-xs text-slate-700 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-200"
              >
                {PROJECTS.map((p) => (
                  <option key={p} value={p}>
                    {p}
                  </option>
                ))}
              </select>
            </label>
            <button
              onClick={() => void act('create_skill')}
              disabled={busy !== null}
              className={`${btn} bg-emerald-600 hover:bg-emerald-700`}
            >
              {busy === 'create_skill' ? 'Creating…' : 'Create skill'}
            </button>
            <button
              onClick={() => void act('create_issue')}
              disabled={busy !== null}
              className={`${btn} bg-sky-600 hover:bg-sky-700`}
            >
              {busy === 'create_issue' ? 'Creating…' : 'Create issue'}
            </button>
          </div>
        )}
      </div>
      {error ? <ErrorNote error={error} /> : null}
    </Card>
  );
}

export function ImprovementsView({
  onOpenWorkflow,
}: {
  onOpenWorkflow?: (workflowId: string) => void;
}) {
  const qc = useQueryClient();
  const [checkedIds, setCheckedIds] = useState<Set<number>>(new Set());
  const [busy, setBusy] = useState<ImprovementDecision | null>(null);
  const [error, setError] = useState<unknown>(null);

  const { data, error: listError, isLoading } = useQuery({
    queryKey: ['improvements'],
    queryFn: () => api.improvements('pending'),
    refetchInterval: 30000,
  });

  const items = useMemo<ImprovementItem[]>(() => data ?? [], [data]);
  const proposals = useMemo(() => items.filter(isProposal), [items]);
  const learnings = useMemo(() => items.filter(isLearning), [items]);

  // Selection (accept/refuse) is a proposal flow only: decisions act on the
  // proposal queue, never on synced learnings.
  const ids = useMemo(() => proposals.map((p) => Number(p.id)), [proposals]);
  const selected = ids.filter((id) => checkedIds.has(id));
  const allChecked = ids.length > 0 && selected.length === ids.length;

  function toggle(id: number, next: boolean) {
    setCheckedIds((prev) => {
      const copy = new Set(prev);
      if (next) copy.add(id);
      else copy.delete(id);
      return copy;
    });
  }

  function toggleAll(next: boolean) {
    setCheckedIds(next ? new Set(ids) : new Set());
  }

  /** Send the checked ids to POST /api/improvements/decisions, then refresh. */
  async function decide(decision: ImprovementDecision) {
    if (busy || selected.length === 0) return;
    setBusy(decision);
    setError(null);
    try {
      await api.improvementDecisions(selected, decision);
      setCheckedIds(new Set());
      await qc.invalidateQueries({ queryKey: ['improvements'] });
    } catch (e) {
      setError(e);
    } finally {
      setBusy(null);
    }
  }

  if (isLoading) return <Loading label="Loading improvements…" />;
  if (listError) return <ErrorNote error={listError} />;

  const btn =
    'rounded-md px-3 py-1.5 text-sm font-medium text-white disabled:cursor-not-allowed disabled:opacity-50';

  return (
    <div className="space-y-3">
      <Card className="p-4">
        <InfoPanel
          title="Self-improvement"
          description="Proposals raised by the postmortem and feedback loop on finished workflows. Accept files a GitHub backlog issue; refuse deletes the proposal."
        />
        <div className="flex flex-wrap items-center justify-between gap-3 pr-10">
          <div>
            <h2 className="text-sm font-semibold text-slate-700 dark:text-slate-200">
              Self-improvement
            </h2>
            <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
              Proposals raised by the postmortem + feedback loop on finished
              workflows. Accept files a GitHub backlog issue; refuse deletes the
              proposal.
            </p>
          </div>

          <div className="flex items-center gap-2">
            <label className="mr-1 flex items-center gap-1.5 text-xs text-slate-500 dark:text-slate-400">
              <input
                type="checkbox"
                className="h-4 w-4 accent-emerald-600"
                checked={allChecked}
                onChange={(e) => toggleAll(e.target.checked)}
              />
              select all ({selected.length}/{ids.length})
            </label>
            <button
              onClick={() => void decide('accept')}
              disabled={selected.length === 0 || busy !== null}
              className={`${btn} bg-emerald-600 hover:bg-emerald-700`}
            >
              {busy === 'accept' ? 'Accepting…' : `Accept (${selected.length})`}
            </button>
            <button
              onClick={() => void decide('refuse')}
              disabled={selected.length === 0 || busy !== null}
              className={`${btn} bg-rose-600 hover:bg-rose-700`}
            >
              {busy === 'refuse' ? 'Refusing…' : `Refuse (${selected.length})`}
            </button>
          </div>
        </div>
        {error ? <ErrorNote error={error} /> : null}
      </Card>

      {proposals.length === 0 && learnings.length === 0 ? (
        <Card>
          <Empty>
            No pending improvements. Neither the self-improvement loop nor the
            Claudio agents have anything queued for review.
          </Empty>
        </Card>
      ) : null}

      {proposals.map((p) => (
        <ProposalRow
          key={`proposal-${String(p.id)}`}
          proposal={p}
          checked={checkedIds.has(Number(p.id))}
          onToggle={toggle}
          onOpenWorkflow={onOpenWorkflow}
        />
      ))}

      {learnings.length > 0 && (
        <div className="pt-1 text-xs font-semibold uppercase tracking-wide text-slate-500 dark:text-slate-400">
          Claudio learnings ({learnings.length})
        </div>
      )}
      {learnings.map((l) => (
        <LearningRow key={`learning-${String(l.id)}`} learning={l} />
      ))}
    </div>
  );
}

export default ImprovementsView;
